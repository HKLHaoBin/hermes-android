package io.github.hermesandroid

import io.github.hermesandroid.ui.HermesErrorCode
import io.github.hermesandroid.ui.HermesFeatureError
import io.github.hermesandroid.ui.InMemoryHermesUiRepository
import io.github.hermesandroid.ui.SendFailed
import io.github.hermesandroid.ui.SendMessageIntent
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
    private var projection: NativeTurnProjection? = null
    private var closed = false

    private fun owns(intent: SendMessageIntent): Boolean {
        val state = repository.state
        return active === intent && state.sessionFence == intent.fence && state.composer.isSending &&
            state.composer.activeOperationToken == intent.operationToken && NativeChatRuntimeIdentity.admit(runtime()) == identity
    }

    fun submit(intent: SendMessageIntent): Boolean {
        if (closed || active != null || intent.attachmentOperation != null || intent.attachmentSendRequest != null ||
            !repository.state.modelReady() || NativeChatRuntimeIdentity.admit(runtime()) != identity
        ) return false
        val exchange = NativeTurnExchange(
            ownsSend = { fence, token -> fence == intent.fence && token == intent.operationToken && owns(intent) },
            ownsStop = { false }, admitted = admitted, runtime = runtime,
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
                            refresh()
                        }
                    }
                    true
                }
                projection = binding
                if (binding.attach(intent, outcome)) {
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
        if (!owns(intent)) {
            active = null
            projection?.close()
            projection = null
        }
    }

    override fun close() {
        closed = true
        active = null
        projection?.close()
        projection = null
        if (queue.isInitialized()) queue.value.close()
    }
}
