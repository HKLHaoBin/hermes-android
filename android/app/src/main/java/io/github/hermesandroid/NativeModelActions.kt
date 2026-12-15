package io.github.hermesandroid

import android.os.Looper
import io.github.hermesandroid.NativeActionQueue.Refusal
import io.github.hermesandroid.NativeActionQueue.Status
import io.github.hermesandroid.NativeModelPreferences.Access
import io.github.hermesandroid.NativeModelPreferences.Outcome
import io.github.hermesandroid.NativeModelPreferences.Problem
import io.github.hermesandroid.NativeModelPreferences.Write
import io.github.hermesandroid.ui.ApplyResult
import io.github.hermesandroid.ui.ConnectionStatus
import io.github.hermesandroid.ui.DefaultModelFailed
import io.github.hermesandroid.ui.DefaultModelResult
import io.github.hermesandroid.ui.DefaultModelSucceeded
import io.github.hermesandroid.ui.HermesFeatureError
import io.github.hermesandroid.ui.HermesFeatureIntent
import io.github.hermesandroid.ui.HermesFeatureResult
import io.github.hermesandroid.ui.HermesUiRepository
import io.github.hermesandroid.ui.HermesUiState
import io.github.hermesandroid.ui.ModelRef
import io.github.hermesandroid.ui.ModelSelectionFailed
import io.github.hermesandroid.ui.ModelSelectionResult
import io.github.hermesandroid.ui.ModelSelectionSucceeded
import io.github.hermesandroid.ui.ReadSessionIntent
import io.github.hermesandroid.ui.SelectModelIntent
import io.github.hermesandroid.ui.SessionStatus
import io.github.hermesandroid.ui.SetDefaultModelIntent
import io.github.hermesandroid.ui.SetThinkingLengthIntent
import io.github.hermesandroid.ui.ThinkingLengthFailed
import io.github.hermesandroid.ui.ThinkingLengthResult
import io.github.hermesandroid.ui.ThinkingLengthSucceeded

/**
 * One binding per admitted runtime. All entry points and completion callbacks are serial owner only.
 * Supply a nonblocking, thread-safe snapshot (null on detach), never a worker read of the repository.
 * Pass the selection captured with the gesture. Invalidate before replacing selection; gate sends
 * with busy(). Publish inventory from refresh on the host, separately from history. After a change
 * refresh with a fresh token; never resubmit a mutation, including across host recreation.
 */
internal class NativeModelActions(
    private val preferences: NativeModelPreferences,
    private val queue: NativeActionQueue,
    private val repository: HermesUiRepository,
    private val snapshot: () -> HermesUiState?,
    private val providerRejected: (ModelRef) -> Boolean,
    private val runtimeCurrent: () -> Boolean,
    private val onOwner: () -> Boolean,
) : AutoCloseable {
    sealed interface Admission
    class Refused(val reason: Refusal) : Admission
    enum class State { PENDING, COMPLETED, STALE, LOST, CLOSED }

    /** Pending through the callback. Completion means delivery; only CONFIRMED proves a write. */
    class Ticket internal constructor(internal val intent: HermesFeatureIntent, internal val selected: ModelRef?) : Admission {
        internal var scheduled: NativeActionQueue.Ticket? = null
        @Volatile internal var valid = true
        // A rejected owner post detaches the result. Retain only its non-executable diagnostic.
        @Volatile internal var evidence: Pair<Write, Problem?>? = null
        var state = State.PENDING
            internal set
        var write = Write.NONE
            internal set
        var problem: Problem? = null
            internal set
    }

    private var sequence = 0L
    private var active: Ticket? = null
    private var closed = false
    // The worker may reconcile before its read reaches this owner. Retain the original subject
    // across failed or interrupted reads, even when the mutation's diagnostic was delivered.
    private var lost: Ticket? = null

    fun refresh(intent: ReadSessionIntent, selected: ModelRef?, done: (Ticket, Outcome<NativeModelReadResult>) -> Unit) =
        submit(intent, selected, preferences::refresh, { NativeModelReadResult.Failed(intent.fence, intent.operationToken, it) }, done)

    fun selectModel(intent: SelectModelIntent, selected: ModelRef?, done: (Ticket, Outcome<ModelSelectionResult>) -> Unit) =
        submit(intent, selected, preferences::selectModel, { ModelSelectionFailed(intent.fence, intent.operationToken, it) }, done)

    fun setDefaultModel(intent: SetDefaultModelIntent, done: (Ticket, Outcome<DefaultModelResult>) -> Unit) =
        submit(intent, intent.model, preferences::setDefaultModel, { DefaultModelFailed(intent.fence, intent.operationToken, it) }, done)

    fun setThinkingLength(intent: SetThinkingLengthIntent, selected: ModelRef, done: (Ticket, Outcome<ThinkingLengthResult>) -> Unit) =
        submit(intent, selected, preferences::setThinkingLength, { ThinkingLengthFailed(intent.fence, intent.operationToken, it) }, done)

    private fun <I : HermesFeatureIntent, R> submit(
        intent: I, selected: ModelRef?, work: (I, NativeModelPreferences.Ticket) -> Outcome<R>,
        failed: (HermesFeatureError) -> R, done: (Ticket, Outcome<R>) -> Unit,
    ): Admission {
        if (busy()) return Refused(Refusal.BUSY)
        if (closed) return Refused(Refusal.CLOSED)
        if (lost != null && intent !is ReadSessionIntent) return Refused(Refusal.DENIED)
        val ticket = Ticket(intent, selected)
        active = ticket // reserve across kinds, including reentrant begin
        val request = NativeModelPreferences.Ticket(++sequence, selected) { access(ticket) }
        val admission = queue.submitModel<I, R>(intent, begin = {
            current(ticket) && (it is ReadSessionIntent || repository.begin(it))
        }, work = { action ->
            work(action, request).also { ticket.evidence = it.write to it.problem }
        }, onComplete = { delivery ->
            if (active === ticket) {
                val outcome: Outcome<R> = when (delivery) {
                    is NativeActionQueue.Outcome.Returned -> delivery.value
                    else -> {
                        val rejected = delivery === NativeActionQueue.Outcome.WorkerRejected
                        val problem = if (rejected) Problem.NOT_DISPATCHED else Problem.UNKNOWN
                        val write = if (rejected || intent is ReadSessionIntent) Write.NONE else Write.UNCERTAIN
                        Outcome(failed(HermesFeatureError(problem.code, problem.message)), write, problem)
                    }
                }
                ticket.write = outcome.write
                ticket.problem = outcome.problem
                if (!current(ticket, outcome) || !matchesChoice(intent, outcome.result)) {
                    retire(ticket, State.STALE)
                } else {
                    val result = outcome.result
                    val applied = if (result is HermesFeatureResult) repository.apply(result) else null
                    if (active !== ticket) return@submitModel // detached during synchronous repository notification
                    val accepted = applied == null || applied == ApplyResult.APPLIED ||
                        (applied == ApplyResult.UNSUPPORTED && result is ThinkingLengthFailed)
                    if (!accepted || !ticket.valid || !runtimeCurrent() || repository.state.sessionFence != intent.fence) {
                        retire(ticket, State.STALE)
                    } else {
                        val recovery = result is NativeModelReadResult.Loaded && reconciles(result, outcome)
                        // Hold the reservation through publication, even for inline executors where
                        // ticket.scheduled is not assigned yet. A callback can invalidate or close.
                        try {
                            done(ticket, outcome)
                            if (active !== ticket) return@submitModel
                            if (!ticket.valid || !runtimeCurrent() || snapshot()?.sessionFence != intent.fence ||
                                repository.state.sessionFence != intent.fence
                            ) {
                                retire(ticket, State.STALE)
                            } else {
                                if (recovery) lost = null
                                retire(ticket, State.COMPLETED)
                            }
                        } finally {
                            // Propagate callback failures to the queue without losing write evidence.
                            if (active === ticket) retire(ticket, State.LOST)
                        }
                    }
                }
            }
        })
        if (admission is NativeActionQueue.Refusal) {
            if (active === ticket) retire(ticket, State.STALE)
            return Refused(admission)
        }
        ticket.scheduled = admission as NativeActionQueue.Ticket
        settle()
        return ticket
    }

    private fun access(ticket: Ticket): Access? {
        if (!ticket.valid || !runtimeCurrent()) return null
        val state = snapshot() ?: return null
        val target = (ticket.intent as? SelectModelIntent)?.model ?: ticket.selected
        return Access(state, target != null && ticket.intent !is ReadSessionIntent && providerRejected(target))
    }

    private fun current(ticket: Ticket, delivery: Outcome<*>? = null): Boolean {
        val live = access(ticket) ?: return false
        if (live.providerRejected && delivery?.write == Write.CONFIRMED) return false
        return ready(live.state, ticket) && ready(repository.state, ticket) &&
            active === ticket && ticket.valid && runtimeCurrent()
    }

    private fun ready(state: HermesUiState, ticket: Ticket): Boolean {
        val session = state.session ?: return false
        return session.fence == ticket.intent.fence && state.models.currentModel == ticket.selected &&
            state.connection.status == ConnectionStatus.CONNECTED && session.status == SessionStatus.READY &&
            !session.running && !state.composer.isSending && state.composer.activeOperationToken == null &&
            (ticket.intent is ReadSessionIntent || (!state.models.isLoading && state.models.error == null))
    }

    private fun matchesChoice(intent: HermesFeatureIntent, result: Any?): Boolean = when (result) {
        is ModelSelectionSucceeded -> intent is SelectModelIntent && result.model == intent.model
        is DefaultModelSucceeded -> intent is SetDefaultModelIntent && result.readBackModel == intent.model
        is ThinkingLengthSucceeded -> intent is SetThinkingLengthIntent && result.thinkingLength == intent.thinkingLength
        else -> true // family, fence, token and confirmation checked by submitModel
    }

    private fun reconciles(read: NativeModelReadResult.Loaded, outcome: Outcome<*>): Boolean {
        val prior = lost ?: return false
        return when (val original = prior.intent) {
            is SelectModelIntent -> original.sessionId == read.fence.sessionId && outcome.problem == null
            is SetDefaultModelIntent -> read.models.defaultModel?.let { model ->
                model.providerId != null && read.models.availableModels.count { it.ref == model } == 1
            } == true
            is SetThinkingLengthIntent -> read.models.currentModel == prior.selected &&
                outcome.projection?.current is NativeReasoningOptions.Current.Known
            else -> false
        }
    }

    private fun retire(ticket: Ticket, state: State) {
        ticket.valid = false
        ticket.state = state
        when (ticket.write) {
            Write.UNCERTAIN, Write.UNCONFIRMED -> lost = ticket
            Write.CONFIRMED -> if (state != State.COMPLETED) lost = ticket
            Write.NONE -> Unit
        }
        active = null
    }

    private fun interrupted(ticket: Ticket, state: State) {
        val evidence = ticket.evidence
        if (evidence != null) {
            ticket.write = evidence.first
            ticket.problem = evidence.second
        } else if (ticket.scheduled?.started == true && ticket.intent !is ReadSessionIntent) {
            ticket.write = Write.UNCERTAIN
        } else if (ticket.scheduled?.workerRejected == true) {
            ticket.problem = Problem.NOT_DISPATCHED
        }
        retire(ticket, state)
    }

    /** Inspect on owner before reuse: stale fences and rejected owner posts have no callback. */
    fun settle() {
        check(onOwner())
        val ticket = active ?: return
        val scheduled = ticket.scheduled ?: return
        val status = scheduled.status
        if (status == Status.PENDING) return
        interrupted(ticket, if (status == Status.STALE || !ticket.valid) State.STALE else State.LOST)
    }

    fun busy(): Boolean {
        settle()
        return active != null
    }

    fun invalidate(ticket: Ticket) {
        check(onOwner())
        if (active !== ticket) return
        ticket.valid = false // keep the reservation until the worker drains
        settle()
    }

    override fun close() {
        settle()
        closed = true
        active?.valid = false
        queue.close()
        active?.let { interrupted(it, State.CLOSED) }
    }

    companion object {
        fun bind(
            admitted: HermesRuntime.Snapshot, repository: HermesUiRepository,
            snapshot: () -> HermesUiState?, providerRejected: (ModelRef) -> Boolean,
        ): NativeModelActions {
            val main = Looper.getMainLooper()
            check(Looper.myLooper() === main)
            fun current(): Boolean {
                val live = HermesRuntime.snapshot
                return live.phase == HermesRuntime.Phase.RUNNING && live.phase == admitted.phase &&
                    live.startedAt == admitted.startedAt && live.runtimeJobId == admitted.runtimeJobId &&
                    live.payloadId == admitted.payloadId && live.port == admitted.port && live.pid == admitted.pid &&
                    live.token == admitted.token && live.webCookie == admitted.webCookie
            }
            require(current())
            return NativeModelActions(NativeModelPreferences.bind(admitted),
                NativeActionQueue.bind { snapshot()?.sessionFence }, repository, snapshot, providerRejected,
                ::current, { Looper.myLooper() === main })
        }
    }
}
