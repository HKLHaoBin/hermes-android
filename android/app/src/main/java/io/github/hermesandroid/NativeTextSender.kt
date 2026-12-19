package io.github.hermesandroid

import io.github.hermesandroid.ui.HermesErrorCode
import io.github.hermesandroid.ui.ConnectionStatus
import io.github.hermesandroid.ui.HermesFeatureError
import io.github.hermesandroid.ui.InMemoryHermesUiRepository
import io.github.hermesandroid.ui.SendFailed
import io.github.hermesandroid.ui.SendMessageIntent
import io.github.hermesandroid.ui.SessionState
import io.github.hermesandroid.ui.SessionStatus
import io.github.hermesandroid.ui.StopFailed
import io.github.hermesandroid.ui.StopIntent
import io.github.hermesandroid.ui.chat.modelReady

/** Main-lane owner for one generation. Workers only read identity and synchronized snapshots. */
internal class NativeTextSender(
    private val admitted: HermesRuntime.Snapshot,
    private val runtime: () -> HermesRuntime.Snapshot,
    private val repository: InMemoryHermesUiRepository,
    private val postMain: (() -> Unit) -> Unit,
    private val refresh: () -> Unit,
    createQueue: () -> NativeActionQueue,
) : AutoCloseable {
    private val queue = lazy(createQueue)
    private val identity = requireNotNull(NativeChatRuntimeIdentity.admit(admitted))
    @Volatile private var active: SendMessageIntent? = null
    @Volatile private var stop: StopIntent? = null
    private var stopTicket: NativeActionQueue.Ticket? = null
    private var cancel: ((StopIntent) -> Unit)? = null
    private var projection: NativeTurnProjection? = null
    private var closed = false
    private var failedReply: SessionState? = null

    private fun owns(intent: SendMessageIntent): Boolean {
        val state = repository.state
        return active === intent && state.sessionFence == intent.fence && state.composer.isSending &&
            state.composer.activeOperationToken == intent.operationToken && NativeChatRuntimeIdentity.admit(runtime()) == identity
    }

    private fun readyForText(intent: SendMessageIntent): Boolean {
        val state = repository.state
        val session = state.session ?: return false
        if (session.fence != intent.fence) return false
        if (state.modelReady()) return true
        // Only a terminal failure observed on our projection permits another user submission.
        return session === failedReply && session.status == SessionStatus.ERROR && !session.running &&
            state.connection.status == ConnectionStatus.CONNECTED && !state.composer.isSending &&
            state.composer.activeOperationToken == null
    }

    fun submit(intent: SendMessageIntent): Boolean {
        if (closed || active != null || intent.attachmentOperation != null || intent.attachmentSendRequest != null ||
            !readyForText(intent) || NativeChatRuntimeIdentity.admit(runtime()) != identity
        ) return false
        val exchange = NativeTurnExchange(
            ownsSend = { fence, token -> fence == intent.fence && token == intent.operationToken && owns(intent) },
            ownsStop = { request -> stop === request && owns(intent) },
            admitted = admitted, runtime = runtime,
        )
        val ticket = queue.value.submitTurn(intent, begin = {
            if (!repository.begin(it)) false else {
                active = it
                true
            }
        }, work = exchange::start) { result ->
            if (!owns(intent)) return@submitTurn
            val outcome = (result as? NativeActionQueue.Outcome.Returned)?.value?.outcome
            if (outcome is NativeTurnExchange.Admission) {
                val binding = NativeTurnProjection(repository, exchange) { deliver ->
                    postMain {
                        if (owns(intent)) {
                            deliver()
                            val settled = repository.state
                            failedReply = settled.session?.takeIf {
                                it.fence == intent.fence && it.status == SessionStatus.ERROR && !it.running &&
                                    !settled.composer.isSending && settled.composer.activeOperationToken == null
                            }
                            refresh()
                        }
                    }
                    true
                }
                projection = binding
                if (binding.attach(intent, outcome)) {
                    cancel = { request -> dispatchStop(intent, request, exchange, outcome) }
                    stop?.let { request -> cancel?.invoke(request) }
                    refresh()
                    return@submitTurn
                }
            }
            fail(intent, outcome === NativeTurnExchange.NotDispatched || result === NativeActionQueue.Outcome.WorkerRejected)
        }
        if (ticket !is NativeActionQueue.Ticket || ticket.status == NativeActionQueue.Status.BEGIN_FAILED) return false
        queue.value.observePostRejection(ticket) {
            // Bypass the saturated queue post permits, never replay a possibly dispatched turn.
            postMain {
                if (owns(intent)) fail(intent, ticket.workerRejected && !ticket.started)
            }
        }
        refresh()
        return true
    }

    // Capture the exact send, even if a recreated composer later reuses its token.
    fun stopAction(): ((StopIntent) -> Unit)? {
        val send = active ?: return null
        return request@{ request ->
            if (!owns(send) || stop != null || request.fence != send.fence ||
                request.targetOperationToken != send.operationToken || request.operationToken == send.operationToken
            ) return@request
            if (!repository.begin(request)) return@request
            stop = request
            // During start, wait for this exchange's verified stream admission.
            cancel?.invoke(request)
        }
    }

    private fun dispatchStop(
        send: SendMessageIntent,
        request: StopIntent,
        exchange: NativeTurnExchange,
        admission: NativeTurnExchange.Admission,
    ) {
        fun current() = stop === request && owns(send)
        fun complete(outcome: NativeTurnExchange.Outcome) {
            if (!current()) return
            stopTicket = null
            // A cancellation acknowledgement is not a terminal stream event.
            if (outcome === NativeTurnExchange.StopAcknowledged || outcome === NativeTurnExchange.Uncertain) {
                projection?.stopUncertain(request)
            }
            if (outcome !== NativeTurnExchange.StopAcknowledged) {
                val message = when (outcome) {
                    NativeTurnExchange.NotDispatched -> "Stop not dispatched."
                    NativeTurnExchange.StopDeclined -> "Stop declined."
                    else -> "Stop unconfirmed. Waiting for the reply stream."
                }
                repository.apply(StopFailed(request.fence, request.operationToken, HermesFeatureError(HermesErrorCode.FAILED, message)))
                if (outcome === NativeTurnExchange.NotDispatched || outcome === NativeTurnExchange.StopDeclined) {
                    stop = null
                }
            }
            refresh()
        }
        val ticket = queue.value.submitTurn(request, begin = { current() }, work = { exchange.stop(it, admission) }) { result ->
            complete(when (result) {
                is NativeActionQueue.Outcome.Returned -> result.value.outcome
                NativeActionQueue.Outcome.WorkerRejected -> NativeTurnExchange.NotDispatched
                else -> NativeTurnExchange.Uncertain
            })
        }
        if (ticket !is NativeActionQueue.Ticket || ticket.status == NativeActionQueue.Status.BEGIN_FAILED) {
            complete(NativeTurnExchange.NotDispatched)
            return
        }
        if (!current() || ticket.status == NativeActionQueue.Status.DELIVERED) return
        stopTicket = ticket
        queue.value.observePostRejection(ticket) {
            postMain {
                complete(if (ticket.workerRejected) NativeTurnExchange.NotDispatched else NativeTurnExchange.Uncertain)
            }
        }
    }

    private fun fail(intent: SendMessageIntent, notDispatched: Boolean) {
        val message = if (notDispatched) {
            "Message not dispatched. Draft retained."
        } else {
            "Delivery unconfirmed. Check session history before retrying. Draft retained."
        }
        repository.apply(SendFailed(intent.fence, intent.operationToken, HermesFeatureError(HermesErrorCode.FAILED, message)))
        refresh()
    }

    fun synchronize() {
        val intent = active ?: return
        if (!owns(intent)) retireTurn()
    }

    private fun retireTurn() {
        active = null
        stop = null
        cancel = null
        stopTicket?.let { queue.value.invalidate(it) }
        stopTicket = null
        projection?.close()
        projection = null
    }

    override fun close() {
        closed = true
        retireTurn()
        if (queue.isInitialized()) queue.value.close()
    }
}
