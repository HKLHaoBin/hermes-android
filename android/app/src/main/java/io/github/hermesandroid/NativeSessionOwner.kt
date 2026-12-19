package io.github.hermesandroid

import io.github.hermesandroid.ui.ApplyResult
import io.github.hermesandroid.ui.ConditionalSessionRepository
import io.github.hermesandroid.ui.HermesErrorCode
import io.github.hermesandroid.ui.HermesFeatureError
import io.github.hermesandroid.ui.HermesUiRepository
import io.github.hermesandroid.ui.ReadSessionIntent
import io.github.hermesandroid.ui.SessionFence
import io.github.hermesandroid.ui.SessionReadFailed
import io.github.hermesandroid.ui.SessionReadResult
import io.github.hermesandroid.ui.SessionReadSucceeded
import io.github.hermesandroid.ui.SessionStatus
import java.util.Collections
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.Executor
import java.util.concurrent.ThreadFactory
import java.util.concurrent.ThreadPoolExecutor
import java.util.concurrent.TimeUnit

/**
 * One binding per running runtime. Close on host stop; bind afresh on restart.
 * Share the repository monitor with other writers. Only project its transcript for the
 * selected fence; history phase (not repository session status) settles a failed read.
 * The injectable worker must enqueue or throw, never run on the submitting thread.
 */
internal class NativeSessionOwner(
    private val repository: HermesUiRepository,
    private val worker: Executor,
    private val current: () -> Boolean,
    private val listSessions: () -> NativeSessionListResult,
    private val readSession: (ReadSessionIntent) -> SessionReadResult,
) : AutoCloseable {
    sealed interface Phase {
        object Idle : Phase
        object Loading : Phase
        object Empty : Phase
        object Ready : Phase
        data class Failed(val code: HermesErrorCode) : Phase
    }

    class Catalog(rows: List<NativeSessionRow>) {
        val rows: List<NativeSessionRow> = Collections.unmodifiableList(ArrayList(rows))
    }

    data class State(
        val catalog: Catalog = Catalog(emptyList()),
        val listing: Phase = Phase.Idle,
        val selected: SessionFence? = null,
        val history: Phase = Phase.Idle,
        val stopped: Boolean = false,
    )

    private var snapshot = State()
    private var listGeneration = 0L
    private var readGeneration = 0L
    private var candidateGeneration = 0L
    private var candidateNotification: (() -> Unit)? = null
    private var initialAdmissionHandle: ConditionalSessionRepository.InitialAdmission? = null
    // Only a verified empty creation from a listed selection can survive a missing row on refresh.
    private var awaitingListing: SessionFence? = null
    private var observer: ((State) -> Unit)? = null
    private var detach: (() -> Unit)? = null

    private fun selectionIsStale() =
        snapshot.selected != null && snapshot.selected != repository.state.sessionFence

    // Other repository writers can replace a session between owner transitions.
    // Project only current history without changing request ownership on a read.
    val state: State get() = synchronized(repository) {
        if (selectionIsStale()) snapshot.copy(selected = null, history = Phase.Idle) else snapshot
    }

    /** Single host subscription. Callback runs on the publishing thread; do not block. */
    fun observe(listener: ((State) -> Unit)?): Unit = synchronized(repository) {
        observer = if (snapshot.stopped) null else listener
        listener?.invoke(state)
    }

    fun refreshList(requestedId: String? = null) = change {
        // Retire the old read before capturing the generation for this restore request.
        if (selectionIsStale()) forgetSelection()
        val ticket = ++listGeneration
        val selection = readGeneration
        val originalFence = repository.state.sessionFence
        val restore = requestedId?.takeIf { it.length in 1..1024 }
        snapshot = snapshot.copy(listing = Phase.Loading)
        submit({ ticket == listGeneration }, listSessions, NativeSessionListResult.Failed(unavailable)) { result ->
            when (result) {
                is NativeSessionListResult.Failed -> {
                    val selected = snapshot.selected
                    if (selected != null && selected != repository.state.sessionFence) forgetSelection()
                    snapshot = snapshot.copy(listing = Phase.Failed(result.error.code))
                }
                is NativeSessionListResult.Loaded -> {
                    // A user choice or external replacement since admission wins over restoration.
                    val unchanged = selection == readGeneration && originalFence == repository.state.sessionFence
                    snapshot = snapshot.copy(
                        catalog = Catalog(result.rows),
                        listing = if (result.rows.isEmpty()) Phase.Empty else Phase.Ready,
                    )
                    val selected = snapshot.selected
                    if (selected != null) {
                        val listed = snapshot.catalog.rows.any { it.sessionId == selected.sessionId }
                        if (listed) awaitingListing = null
                        if (selected != repository.state.sessionFence || (!listed && selected != awaitingListing)) {
                            forgetSelection()
                        }
                    }
                    if (restore != null && unchanged) selectAdmitted(restore)
                }
            }
        }
    }

    fun select(id: String) = change { selectAdmitted(id) }

    sealed interface CandidateResult {
        data class Adopted(val fence: SessionFence, val history: Phase) : CandidateResult
        data class ReadFailed(val code: HermesErrorCode) : CandidateResult
        object Rejected : CandidateResult
    }

    /** Admit a created result without selecting a catalog row or replacing the repository early. */
    fun admitInitialCandidate(
        candidateId: String,
        expectedSelection: SessionFence?,
        choiceStillCurrent: () -> Boolean,
        completion: (CandidateResult) -> Unit,
    ): Boolean {
        var accepted = false
        change {
            val port = repository as? ConditionalSessionRepository ?: return@change
            if (candidateId.length !in 1..1024) return@change
            if (expectedSelection != null && (snapshot.catalog.rows.none { it.sessionId == expectedSelection.sessionId } ||
                    snapshot.catalog.rows.any { it.sessionId == candidateId })) return@change
            val listing = listGeneration
            val selection = readGeneration
            fun eligible() = listing == listGeneration && selection == readGeneration &&
                (snapshot.listing == Phase.Ready || snapshot.listing == Phase.Empty)
            fun exact() = eligible() && snapshot.selected == expectedSelection &&
                repository.state.sessionFence == expectedSelection && choiceStillCurrent()
            if (!exact()) return@change
            val ticket = ++candidateGeneration
            val token = "native-initial-$ticket"
            val admission = port.prepareInitialAdmission(expectedSelection, candidateId, token) ?: return@change
            val intent = admission.intent
            if (intent.sessionId != candidateId || intent.operationToken != token || !admission.isCurrent()) {
                admission.invalidate()
                return@change
            }
            accepted = true
            initialAdmissionHandle = admission
            fun admissionIsCurrent(): Boolean {
                val current = ticket == candidateGeneration && exact() && admission.isCurrent()
                if (!current) {
                    // An editor mutation need not publish a repository event. Settle its loading
                    // indicator, but never deliver a callback over a newer list or selection.
                    if (expectedSelection != null && ticket == candidateGeneration && eligible() &&
                        initialAdmissionHandle === admission) {
                        candidateNotification = { completion(CandidateResult.Rejected) }
                    }
                    admission.invalidate()
                    if (initialAdmissionHandle === admission) initialAdmissionHandle = null
                }
                return current
            }
            val failure = SessionReadFailed(intent.fence, intent.operationToken, unavailable)
            submit(::admissionIsCurrent, { readSession.invoke(intent) }, failure) { reply ->
                val result = when {
                    reply.fence != intent.fence || reply.operationToken != token -> {
                        admission.invalidate()
                        CandidateResult.Rejected
                    }
                    reply is SessionReadFailed -> {
                        admission.invalidate()
                        CandidateResult.ReadFailed(reply.error.code)
                    }
                    reply is SessionReadSucceeded && expectedSelection != null &&
                        (reply.snapshot.messages.isNotEmpty() || reply.snapshot.session.running ||
                            reply.snapshot.session.status != SessionStatus.READY) -> {
                        admission.invalidate()
                        CandidateResult.Rejected
                    }
                    reply is SessionReadSucceeded && admission.commit(reply) -> {
                        initialAdmissionHandle = null
                        awaitingListing = intent.fence.takeIf { expectedSelection != null }
                        ++readGeneration
                        val phase = if (reply.snapshot.messages.isEmpty()) Phase.Empty else Phase.Ready
                        snapshot = snapshot.copy(selected = intent.fence, history = phase)
                        CandidateResult.Adopted(intent.fence, phase)
                    }
                    else -> {
                        admission.invalidate()
                        CandidateResult.Rejected
                    }
                }
                candidateNotification = { completion(result) }
            }
        }
        return accepted
    }

    /** Cancel a first-use handle when its Actions choice is retired before completion. */
    fun invalidateInitialAdmission() = synchronized(repository) {
        initialAdmissionHandle?.invalidate()
        initialAdmissionHandle = null
    }

    /**
     * False means refused before dispatch. A current attempt may complete synchronously on
     * queue rejection. Retry ReadFailed by requesting only this history again, never creation.
     * Superseded/stopped work is silent. Invalidate choices under the repository monitor;
     * the guard must be pure and both callbacks nonblocking on the publishing thread.
     */
    fun admitListedCandidate(
        candidateId: String,
        expectedSelection: SessionFence,
        choiceStillCurrent: () -> Boolean,
        completion: (CandidateResult) -> Unit,
    ): Boolean {
        var accepted = false
        change {
            val port = repository as? ConditionalSessionRepository ?: return@change
            if (candidateId.length !in 1..1024 || candidateId == expectedSelection.sessionId) return@change
            val listing = listGeneration
            val selection = readGeneration
            fun eligible() = listing == listGeneration && selection == readGeneration &&
                snapshot.listing == Phase.Ready && snapshot.selected == expectedSelection &&
                repository.state.sessionFence == expectedSelection &&
                snapshot.catalog.rows.any { it.sessionId == candidateId } && choiceStillCurrent()

            if (!eligible()) return@change
            val ticket = ++candidateGeneration
            val token = "native-candidate-$ticket"
            val candidate = port.prepareCandidate(expectedSelection, candidateId, token) ?: return@change
            val intent = candidate.intent
            if (intent.sessionId != candidateId || intent.operationToken != token) return@change
            accepted = true
            // Ordinary begin/apply would require B to have already displaced A.
            submitHistory(intent, { ticket == candidateGeneration && eligible() && candidate.isCurrent() }) { reply ->
                val result = when {
                    reply.fence != intent.fence || reply.operationToken != token -> CandidateResult.Rejected
                    reply is SessionReadFailed -> CandidateResult.ReadFailed(reply.error.code)
                    reply is SessionReadSucceeded && candidate.commit(reply) -> {
                        ++readGeneration // Retire any prior A read, including one still in flight.
                        val phase = if (reply.snapshot.messages.isEmpty()) Phase.Empty else Phase.Ready
                        snapshot = snapshot.copy(selected = intent.fence, history = phase)
                        CandidateResult.Adopted(intent.fence, phase)
                    }
                    else -> CandidateResult.Rejected
                }
                candidateNotification = { completion(result) }
            }
        }
        return accepted
    }

    fun refreshHistory() = change {
        val selected = snapshot.selected ?: return@change
        if (selected == repository.state.sessionFence) startRead(selected) else forgetSelection()
    }

    private fun selectAdmitted(id: String) {
        if (id.length !in 1..1024) return
        val row = snapshot.catalog.rows.firstOrNull { it.sessionId == id } ?: return
        awaitingListing = null
        val selected = snapshot.selected
        val fence = if (selected != null && selected.sessionId == id && selected == repository.state.sessionFence) {
            selected
        } else {
            repository.replaceSession(row.sessionId, row.title)
        }
        startRead(fence)
    }

    private fun forgetSelection() {
        awaitingListing = null
        ++readGeneration
        snapshot = snapshot.copy(selected = null, history = Phase.Idle)
    }

    private fun startRead(fence: SessionFence) {
        val ticket = ++readGeneration
        val intent = ReadSessionIntent(fence, "native-history-$ticket")
        if (!repository.begin(intent)) {
            snapshot = snapshot.copy(selected = fence, history = Phase.Failed(HermesErrorCode.CONFLICT))
            return
        }
        snapshot = snapshot.copy(selected = fence, history = Phase.Loading)
        submitHistory(intent, { ticket == readGeneration }) { reply ->
            if (repository.state.sessionFence != fence) {
                forgetSelection()
                return@submitHistory
            }
            val result = if (reply.fence == fence && reply.operationToken == intent.operationToken) reply
                else SessionReadFailed(fence, intent.operationToken, unavailable)
            val phase = when {
                repository.apply(result) != ApplyResult.APPLIED -> Phase.Failed(HermesErrorCode.CONFLICT)
                result is SessionReadSucceeded -> if (repository.state.messages.isEmpty()) Phase.Empty else Phase.Ready
                else -> Phase.Failed(result.error?.code ?: HermesErrorCode.FAILED)
            }
            snapshot = snapshot.copy(history = phase)
        }
    }

    private fun submitHistory(intent: ReadSessionIntent, owns: () -> Boolean, finish: (SessionReadResult) -> Unit) {
        val failure = SessionReadFailed(intent.fence, intent.operationToken, unavailable)
        submit(owns, { readSession(intent) }, failure, finish)
    }

    // No second executor/post for delivery: rejection and worker failure both settle the
    // exact request on the same serialized path, including a read already begun in the repository.
    private fun <T> submit(owns: () -> Boolean, read: () -> T, failure: T, finish: (T) -> Unit) {
        try {
            worker.execute {
                var admitted = false
                change { admitted = owns() }
                if (!admitted) return@execute
                val reply = try { read() } catch (_: Exception) { failure }
                change { if (owns()) finish(reply) }
            }
        } catch (_: Exception) {
            finish(failure)
        }
    }

    private fun change(action: () -> Unit): Unit = synchronized(repository) {
        if (snapshot.stopped) return@synchronized
        val before = snapshot
        // Runtime.update uses this monitor to replace the live snapshot. Keep read I/O
        // and host notifications outside it, but admission and repository apply atomic.
        synchronized(HermesRuntime) {
            if (current()) action() else invalidate()
        }
        // Drain before host re-entry and outside the runtime lock. A nested selection
        // publishes its own state and must not receive a second notification here.
        val settled = snapshot
        val completion = candidateNotification
        candidateNotification = null
        try {
            completion?.invoke()
        } finally {
            if (before !== settled && settled === snapshot) {
                val notify = observer
                if (snapshot.stopped) observer = null
                notify?.invoke(state)
            }
        }
    }

    private fun invalidate() {
        initialAdmissionHandle?.invalidate()
        initialAdmissionHandle = null
        awaitingListing = null
        snapshot = State(stopped = true)
        detach?.invoke()
        detach = null
    }

    override fun close(): Unit = synchronized(repository) {
        observer = null
        if (!snapshot.stopped) invalidate()
    }

    companion object {
        private val unavailable = HermesFeatureError(HermesErrorCode.FAILED, "Session data unavailable")
        private val workers = ThreadPoolExecutor(
            2, 2, 30L, TimeUnit.SECONDS, ArrayBlockingQueue<Runnable>(4),
            ThreadFactory { task -> Thread(task, "native-session-owner").apply { isDaemon = true } },
        ).apply { allowCoreThreadTimeOut(true) }

        fun bind(repository: HermesUiRepository): NativeSessionOwner {
            val admitted = HermesRuntime.snapshot
            val reader = NativeSessionReader(admitted)
            val owner = NativeSessionOwner(repository, workers, {
                val live = HermesRuntime.snapshot
                admitted.phase == HermesRuntime.Phase.RUNNING && live.phase == admitted.phase &&
                    live.startedAt == admitted.startedAt &&
                    live.port == admitted.port && live.pid == admitted.pid && live.runtimeJobId == admitted.runtimeJobId &&
                    live.payloadId == admitted.payloadId && live.webCookie == admitted.webCookie && live.token == admitted.token
            }, reader::listSessions, reader::readSession)
            val listener: (HermesRuntime.Snapshot) -> Unit = { owner.change {} }
            owner.detach = { HermesRuntime.removeListener(listener) }
            HermesRuntime.addListener(listener)
            owner.change {} // Close the gap between capturing the runtime and registering.
            return owner
        }
    }
}
