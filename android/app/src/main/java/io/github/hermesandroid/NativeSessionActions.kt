package io.github.hermesandroid

import android.os.Handler
import android.os.Looper
import io.github.hermesandroid.NativeSessionCreator.Result
import io.github.hermesandroid.NativeSessionOwner.CandidateResult
import io.github.hermesandroid.NativeSessionOwner.Phase as ReadPhase
import io.github.hermesandroid.ui.ComposerAttachmentOwner
import io.github.hermesandroid.ui.HermesUiRepository
import io.github.hermesandroid.ui.SessionFence
import io.github.hermesandroid.ui.SessionStatus
import io.github.hermesandroid.ui.chat.HermesSessionActions
import io.github.hermesandroid.ui.chat.HermesSessionActions.Catalog
import io.github.hermesandroid.ui.chat.HermesSessionActions.Creation
import io.github.hermesandroid.ui.chat.HermesSessionActions.Intent
import io.github.hermesandroid.ui.chat.HermesSessionActions.Phase
import io.github.hermesandroid.ui.chat.HermesSessionActions.Row
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.CopyOnWriteArraySet
import java.util.concurrent.Executor
import java.util.concurrent.ThreadFactory
import java.util.concurrent.ThreadPoolExecutor
import java.util.concurrent.TimeUnit

/** One binding per running host. Other writers synchronize on the same repository and call
 * repositoryChanged after transitions. Project chat only for state.selected == the live fence
 * (both non-null). Neither a create acknowledgement nor a history request is that admission. */
internal class NativeSessionActions(
    private val repository: HermesUiRepository,
    private val owner: NativeSessionOwner,
    private val worker: Executor,
    private val main: Executor,
    private val live: () -> Boolean,
    private val create: (Long) -> Result,
    private val isCurrent: (Result, Long) -> Boolean,
    restoredId: String?,
    private val writes: RuntimeWrites,
) : AutoCloseable {
    // Shared across repositories for one runtime. No session identity or selection crosses hosts.
    internal class RuntimeWrites {
        // Opaque lifetime only. Never retain a host, credentials or a selection in this scope.
        val draftScope = Any()
        class Status(val ticket: Long, val phase: Creation)
        @Volatile var status = Status(0L, Creation.Idle)
            private set
        val listeners = CopyOnWriteArraySet<() -> Unit>()

        fun move(expected: Status, next: Status, origin: () -> Unit): Boolean {
            synchronized(this) {
                if (status !== expected) return false
                status = next
            }
            // Only enqueue invalidations; never acquire another host's monitor here.
            listeners.forEach { if (it !== origin) it() }
            return true
        }
    }

    private data class Candidate(
        val id: String,
        val original: SessionFence?,
        val created: Boolean,
        val priorSelection: SessionFence? = null,
        val history: Phase? = null,
        val initialAdmission: Boolean = false,
        val creatorTicket: Long? = null,
        val createdResult: Result.Created? = null,
        val custodyRevision: Long? = null,
        val historyAttempted: Boolean = false,
        val unlistedOrigin: ComposerAttachmentOwner? = null,
    )

    // Only the worker settles an admitted write. A newer choice can revoke selection independently.
    private class PendingCreate(
        val ticket: Long,
        val original: SessionFence?,
        val priorSelection: SessionFence?,
        val custodyRevision: Long,
    ) {
        var maySelect = true
    }

    private var pendingCreate: PendingCreate? = null
    private var candidate: Candidate? = null
    private var draftReturn = Phase.Idle
    private var seen = writes.status
    private var operation = seen.ticket
    private var creation = seen.phase
    private var reconciling: Long? = null
    private var reconciledOperation: Long? = null
    private var source: NativeSessionOwner.Catalog? = null
    private var catalog = Catalog(emptyList())
    private var observer: ((HermesSessionActions) -> Unit)? = null
    private var posted = false
    private var closed = false
    private val invalidate: () -> Unit = {
        main.execute { synchronized(repository) { if (!closed) observer?.invoke(state) } }
    }

    private fun syncWrites() {
        val current = writes.status
        if (seen === current || closed) return
        seen = current
        operation = current.ticket
        creation = current.phase
        reconciling = null
        reconciledOperation = null
        if (candidate?.created == true) {
            if (candidate?.initialAdmission == true) owner.invalidateInitialAdmission()
            candidate = null
        }
    }

    private fun advance(ticket: Long, phase: Creation): Boolean {
        // A settled host's list/selection result belongs to that host, not to later bindings.
        val shared = if (phase == Creation.Creating || phase == Creation.Uncertain) phase else Creation.Idle
        val next = RuntimeWrites.Status(ticket, shared)
        if (!writes.move(seen, next, invalidate)) return false
        if (!closed) seen = next
        return true
    }

    init {
        synchronized(repository) {
            writes.listeners.add(invalidate)
            owner.observe(::onRead)
            if (!stopped()) {
                if (restoredId != null && restoredId.length in 1..1024 && !busy()) {
                    candidate = Candidate(restoredId, repository.state.sessionFence, false)
                }
                owner.refreshList()
            }
        }
    }

    private fun stopped() = closed || owner.state.stopped || !live()

    private fun busy(): Boolean {
        val current = repository.state
        return current.composer.isSending || current.composer.activeOperationToken != null ||
            current.session?.status == SessionStatus.STOPPING
    }

    private fun canCreate(read: NativeSessionOwner.State) =
        pendingCreate == null && seen.phase != Creation.Creating && read.listing != ReadPhase.Loading &&
            candidate?.let { it.initialAdmission && it.original != null && it.history == Phase.Loading } != true &&
            (creation != Creation.Uncertain || reconciledOperation == operation)

    val state: HermesSessionActions get() = synchronized(repository) {
        syncWrites()
        val snapshot = seen
        val read = owner.state
        val stopped = stopped()
        val history = if (stopped) Phase.Idle else read.history.presentation()
        // The retry control describes B's read, but selection still follows A's admitted history.
        val shownCandidate = candidate
        val ticket = operation
        val shown = catalog
        val enabled = !stopped && !busy()
        val allowNew = enabled && canCreate(read)
        val allowRefresh = enabled && pendingCreate == null && seen.phase != Creation.Creating &&
            read.listing != ReadPhase.Loading
        HermesSessionActions(
            catalog = if (stopped) Catalog(emptyList()) else catalog,
            selected = read.selected?.takeIf { history == Phase.Ready || history == Phase.Empty },
            listing = if (stopped) Phase.Idle else read.listing.presentation(),
            history = if (stopped) Phase.Idle else if (draftReturn == Phase.Loading) Phase.Loading
                else shownCandidate?.history ?: history,
            creation = if (stopped) Creation.Idle else creation,
            stopped = stopped,
            busy = busy(),
            canCreate = allowNew,
            draftRecovery = !stopped && draftReturn == Phase.Failed,
            withAttachmentOwner = { fence, editor, change ->
                // Reserve and settle against the same monitor as admission.commit. Acquire
                // the repository before touching the coordinator's custody revision.
                synchronized(repository) {
                    val current = repository.state
                    if (!stopped() && current.sessionFence == fence && repository.attachmentOwner.coordinator === editor) {
                        change(current.composer)
                    }
                }
            },
            editDraft = { fence, editor, text ->
                // Serialize the entire edit with admission.commit, repository first. An old
                // callback must not write to a detached editor or its shared persisted draft.
                synchronized(repository) {
                    if (stopped() || repository.state.sessionFence != fence ||
                        repository.attachmentOwner.coordinator !== editor) {
                        false
                    } else {
                        val admitted = owner.state
                        val profile = repository.state.session?.profileId
                        if (fence != null && admitted.selected == fence && !profile.isNullOrBlank() &&
                            (admitted.history == ReadPhase.Ready || admitted.history == ReadPhase.Empty)) {
                            editor.editBoundText(text, ComposerDraftSession.Origin(writes.draftScope, fence.sessionId, profile))
                        } else {
                            editor.editedText = text
                        }
                        if (draftReturn != Phase.Idle) {
                            retireDraftReturn()
                            if (text.isNotEmpty()) draftReturn = Phase.Failed
                            publish()
                        }
                        true
                    }
                }
            },
            dispatch = { intent ->
                synchronized(repository) {
                    // A retained callback must not turn into a fresh action after reconciliation.
                    val current = ticket == operation && shown === catalog
                    when {
                        intent == Intent.New && !(current && allowNew) -> Unit
                        intent == Intent.RetryList && !(current && allowRefresh) -> Unit
                        intent == Intent.RetryHistory && shownCandidate !== candidate -> Unit
                        intent == Intent.New || intent == Intent.RetryList -> dispatch(intent, snapshot)
                        else -> dispatch(intent)
                    }
                }
            },
        )
    }

    /** Single main-thread subscriber. Assign the input synchronously; never queue a second snapshot. */
    fun observe(listener: ((HermesSessionActions) -> Unit)?) = synchronized(repository) {
        if (!closed) {
            observer = listener
            publish()
        }
    }

    // Coalesce invalidations, not snapshots. Re-read the fence and lifetime at delivery.
    private fun publish() {
        if (posted || observer == null) return
        posted = true
        main.execute {
            synchronized(repository) {
                posted = false
                if (!closed) observer?.invoke(state)
            }
        }
    }

    fun repositoryChanged() = synchronized(repository) {
        val custodyRevision = repository.attachmentOwner.coordinator.custodyRevision
        pendingCreate?.let { write ->
            if (busy() || write.original != repository.state.sessionFence ||
                write.priorSelection != owner.state.selected ||
                write.custodyRevision != custodyRevision
            ) {
                write.maySelect = false
            }
        }
        if (busy() || candidate?.let {
                it.created && (it.original != repository.state.sessionFence ||
                    it.custodyRevision != null && it.custodyRevision != custodyRevision)
            } == true) {
            if (candidate?.created == true) {
                if (candidate?.initialAdmission == true) owner.invalidateInitialAdmission()
                creation = Creation.CreatedUnverified
            }
            candidate = null
        }
        publish()
    }

    private fun exactCreation(pending: Candidate): Boolean {
        val result = pending.createdResult ?: return false
        return pending.created && result.sessionId == pending.id && pending.creatorTicket == operation &&
            result.operationToken == operation && isCurrent(result, operation)
    }

    // An unlisted destination cannot justify discarding even an unchanged draft or local pick.
    // Capture the live owner at New and require it again before the read and at commit.
    private fun cleanListedOwner(original: SessionFence?): ComposerAttachmentOwner? {
        val read = owner.state
        val current = repository.state
        val session = current.session ?: return null
        if (session.fence != original || read.selected != original || read.listing != ReadPhase.Ready ||
            (read.history != ReadPhase.Ready && read.history != ReadPhase.Empty) ||
            read.catalog.rows.none { it.sessionId == session.sessionId } ||
            session.status != SessionStatus.READY || session.running) return null
        val composer = current.composer
        val custody = repository.attachmentOwner
        val coordinator = custody.coordinator
        return custody.takeIf {
            composer.draftText.isEmpty() && coordinator.draftText(composer).isEmpty() &&
                composer.attachments.isEmpty() && composer.attachmentOperation == null &&
                composer.attachmentOperations.isEmpty() && coordinator.canDispatch(composer, null, null)
        }
    }

    // The owner publishes under the repository monitor. Only a successful list replaces its
    // Catalog instance; history notifications must never consume a pending choice.
    private fun onRead(read: NativeSessionOwner.State) {
        syncWrites()
        val fresh = source !== read.catalog
        if (fresh) {
            source = read.catalog
            catalog = Catalog(read.catalog.rows.map { Row(it.sessionId, it.title.take(120)) })
        }
        // A new catalog settles the explicit read, not the outcome of the uncertain write.
        if (fresh && reconciling == operation && creation == Creation.Uncertain && !read.stopped && live() &&
            (read.listing == ReadPhase.Ready || read.listing == ReadPhase.Empty)) {
            if (advance(operation, Creation.Idle)) reconciledOperation = operation
        }
        if (read.listing != ReadPhase.Loading) reconciling = null
        val pending = candidate
        if (read.stopped) {
            writes.listeners.remove(invalidate)
            candidate = null
        } else if (pending != null) {
            val exactCreated = exactCreation(pending) &&
                pending.custodyRevision == repository.attachmentOwner.coordinator.custodyRevision
            when {
                busy() || pending.original != repository.state.sessionFence ||
                    pending.priorSelection != owner.state.selected || !exactCreated && pending.created || !live() -> {
                    if (pending.initialAdmission) owner.invalidateInitialAdmission()
                    candidate = null
                    if (pending.created) creation = Creation.CreatedUnverified
                }
                read.listing == ReadPhase.Loading && pending.history != null -> {
                    // A new listing supersedes the owner's candidate read, which then completes silently.
                    candidate = if (pending.initialAdmission) pending else pending.copy(history = null)
                    creation = Creation.CheckingList
                }
                read.listing is ReadPhase.Failed && pending.created -> {
                    // Queue rejection can skip the Loading notification entirely.
                    candidate = pending.copy(history = null)
                    creation = Creation.CreatedUnverified
                }
                fresh -> {
                    val listed = catalog.rows.any { it.id == pending.id }
                    val original = pending.original
                    when {
                        listed && pending.created && original != null -> {
                            // A list can forget the selection without releasing its draft. Only
                            // an uninterrupted admission may authorize a conditional switch.
                            if (pending.priorSelection == original && read.selected == original) {
                                // This is an explicit handoff from the one-shot path. The listed
                                // admission's generation guard retires its late callback.
                                admitCreated(pending, original)
                            } else {
                                creation = Creation.CreatedUnverified
                            }
                        }
                        pending.created && original == null && !pending.historyAttempted &&
                            pending.priorSelection == null && read.selected == null -> {
                            // Null-origin creation has no listed conditional path. Reuse the
                            // repository-owned initial admission instead of selecting a row.
                            admitInitialCreated(pending, original)
                        }
                        pending.created && original == null -> {
                            // A spent or refused null-origin admission fails closed; it must not
                            // fall through to the ordinary listed-row selection path.
                            owner.invalidateInitialAdmission()
                            candidate = pending.copy(history = null)
                            creation = Creation.CreatedUnverified
                        }
                        pending.created && pending.initialAdmission -> {
                            // An exact listed promotion is handled above. A later unlisted or
                            // already-attempted list cannot reuse the one-shot admission, so
                            // retire it without a second history request or an implicit selection.
                            owner.invalidateInitialAdmission()
                            candidate = pending.copy(history = null)
                            creation = Creation.CreatedUnverified
                        }
                        pending.created && !listed && original != null && !pending.historyAttempted &&
                            pending.unlistedOrigin != null && pending.unlistedOrigin === cleanListedOwner(original) -> {
                            admitInitialCreated(pending, original)
                        }
                        pending.created && !listed -> {
                            candidate = null
                            creation = Creation.CreatedNotListed
                        }
                        else -> {
                            candidate = null
                            if (pending.created) creation = Creation.Idle
                            // A saved selection is not permission to discard an unassigned edit.
                            if (hasUnselectedDraft()) draftReturn = Phase.Failed
                            else if (listed) owner.select(pending.id)
                        }
                    }
                }
            }
        }
        publish()
    }

    // Called under the repository monitor. Install the attempt before the owner can reject
    // the enqueue synchronously. Only the owner can commit the matching history and fence.
    private fun admitCreated(pending: Candidate, original: SessionFence) {
        val attempt = pending.copy(history = Phase.Loading, initialAdmission = false, historyAttempted = true)
        candidate = attempt
        creation = Creation.CheckingList
        fun currentChoice() = candidate === attempt && writes.status === seen && !stopped() && !busy()
        val accepted = owner.admitListedCandidate(attempt.id, original, ::currentChoice) { result ->
            if (!currentChoice()) return@admitListedCandidate
            when (result) {
                is CandidateResult.Adopted -> {
                    candidate = null
                    creation = Creation.Idle
                }
                is CandidateResult.ReadFailed -> {
                    candidate = attempt.copy(history = Phase.Failed)
                    creation = Creation.CreatedUnverified
                }
                CandidateResult.Rejected -> {
                    candidate = attempt.copy(history = null)
                    creation = Creation.CreatedUnverified
                }
            }
            publish()
        }
        if (!accepted && currentChoice()) {
            candidate = attempt.copy(history = null)
            creation = Creation.CreatedUnverified
        }
        publish()
    }

    fun dispatch(intent: Intent): Unit = dispatch(intent, null)

    private fun dispatch(intent: Intent, expected: RuntimeWrites.Status?): Unit = synchronized(repository) {
        if (stopped() || busy()) return@synchronized
        syncWrites()
        if (expected != null && expected !== seen) return@synchronized
        val read = owner.state
        when (intent) {
            Intent.RetryList -> if (pendingCreate == null && seen.phase != Creation.Creating &&
                read.listing != ReadPhase.Loading) {
                retireDraftReturn()
                reconciledOperation = null
                reconciling = if (creation == Creation.Uncertain) operation else null
                owner.refreshList()
            }
            Intent.RetryHistory -> {
                val pending = candidate
                val original = read.selected ?: return@synchronized
                if (pending != null && pending.history == Phase.Failed) {
                    if (!pending.initialAdmission && read.listing == ReadPhase.Ready && pending.original == original) {
                        admitCreated(pending, original)
                    }
                } else if (pending != null && pending.history == null && !pending.initialAdmission &&
                    read.history is ReadPhase.Failed) {
                    retireChoice()
                    owner.refreshHistory()
                }
            }
            is Intent.Select -> {
                if (intent.id.length !in 1..1024 || read.listing != ReadPhase.Ready ||
                    catalog.rows.none { it.id == intent.id }) return@synchronized
                retireChoice() // Even a same-fence re-selection wins over a delayed create.
                if (!recoverListedDraft(intent.id)) owner.select(intent.id)
            }
            Intent.New -> if (canCreate(read)) {
                if (!advance(operation + 1, Creation.Creating)) return@synchronized
                retireDraftReturn()
                candidate = null
                startCreate(++operation, repository.state.sessionFence, read.selected)
            }
        }
        Unit
    }

    private fun hasUnselectedDraft(): Boolean = repository.state.sessionFence == null &&
        repository.attachmentOwner.coordinator.draftText(repository.state.composer).isNotEmpty()

    // A fresh host has no selection. Ordinary replaceSession would erase the process draft
    // before the first history read. Use the existing atomic null-origin admission instead.
    private fun recoverListedDraft(id: String): Boolean {
        if (!hasUnselectedDraft()) return false
        val editor = repository.attachmentOwner.coordinator
        val origin = editor.restoredOrigin()
        if (origin == null || origin.scope !== writes.draftScope || origin.sessionId != id) {
            draftReturn = Phase.Failed
        } else {
            draftReturn = Phase.Loading
            fun current() = draftReturn == Phase.Loading && !stopped() && !busy() &&
                editor.restoredOrigin() === origin
            val accepted = owner.admitInitialCandidate(id, null, ::current) { result ->
                draftReturn = if (result is CandidateResult.Adopted) Phase.Idle else Phase.Failed
                publish()
            }
            if (!accepted) draftReturn = Phase.Failed
        }
        publish()
        return true
    }

    private fun retireDraftReturn() {
        if (draftReturn == Phase.Loading) owner.invalidateInitialAdmission()
        draftReturn = Phase.Idle
    }

    private fun retireChoice() {
        retireDraftReturn()
        if (candidate?.initialAdmission == true) owner.invalidateInitialAdmission()
        candidate = null
        pendingCreate?.maySelect = false
        if (pendingCreate == null && creation != Creation.Uncertain && creation != Creation.Creating) creation = Creation.Idle
    }

    private fun admitInitialCreated(pending: Candidate, original: SessionFence?) {
        val attempt = pending.copy(history = Phase.Loading, initialAdmission = true, historyAttempted = true)
        candidate = attempt
        creation = Creation.CheckingList
        fun currentChoice() = pending.priorSelection == original && candidate === attempt &&
            writes.status === seen && !stopped()
        // The completion runs after adoption has rotated custody; check the old owner only before commit.
        fun canRead() = currentChoice() && !busy() && (original == null ||
            (exactCreation(attempt) && attempt.unlistedOrigin != null &&
                attempt.unlistedOrigin === cleanListedOwner(original) &&
                attempt.custodyRevision == attempt.unlistedOrigin.coordinator.custodyRevision))
        val accepted = owner.admitInitialCandidate(attempt.id, original, ::canRead) { result ->
            if (!currentChoice()) return@admitInitialCandidate
            when (result) {
                is CandidateResult.Adopted -> { candidate = null; creation = Creation.Idle }
                is CandidateResult.ReadFailed -> {
                    // The hidden read is spent. Show A's admitted history and the list-refresh
                    // notice, not a Retry history action that cannot be dispatched for B.
                    candidate = attempt.copy(history = if (original == null) Phase.Failed else null)
                    creation = Creation.CreatedUnverified
                }
                CandidateResult.Rejected -> {
                    candidate = attempt.copy(history = null)
                    creation = Creation.CreatedUnverified
                }
            }
            publish()
        }
        if (!accepted && currentChoice()) {
            candidate = attempt.copy(history = null)
            creation = Creation.CreatedUnverified
        }
        publish()
    }

    private fun owns(ticket: Long) = !stopped() && pendingCreate?.ticket == ticket

    private fun startCreate(ticket: Long, original: SessionFence?, priorSelection: SessionFence?) {
        val write = PendingCreate(
            ticket,
            original,
            priorSelection,
            repository.attachmentOwner.coordinator.custodyRevision,
        )
        val previousCatalog = catalog
        val unlistedOrigin = cleanListedOwner(original)
        pendingCreate = write
        creation = Creation.Creating
        try {
            worker.execute {
                synchronized(repository) {
                    if (!owns(ticket)) {
                        advance(ticket, Creation.NotDispatched)
                        return@execute
                    }
                    if (!write.maySelect || busy() || original != repository.state.sessionFence ||
                        priorSelection != owner.state.selected ||
                        write.custodyRevision != repository.attachmentOwner.coordinator.custodyRevision) {
                        advance(ticket, Creation.NotDispatched)
                        pendingCreate = null
                        creation = Creation.NotDispatched
                        publish()
                        return@execute
                    }
                }
                val result = try { create(ticket) } catch (_: Exception) { null }
                synchronized(repository) {
                    // Settle the runtime fence even after close, before considering local selection.
                    val outcome = when {
                        result == null || !isCurrent(result, ticket) -> Creation.Uncertain
                        result is Result.NotDispatched -> Creation.NotDispatched
                        result is Result.Uncertain -> Creation.Uncertain
                        else -> Creation.CreatedUnverified
                    }
                    if (!advance(ticket, outcome)) return@execute
                    if (!owns(ticket)) return@execute
                    pendingCreate = null
                    when {
                        outcome == Creation.CreatedUnverified && result is Result.Created -> {
                            if (!write.maySelect || busy() || original != repository.state.sessionFence ||
                                priorSelection != owner.state.selected ||
                                write.custodyRevision != repository.attachmentOwner.coordinator.custodyRevision) {
                                creation = Creation.CreatedUnverified
                            } else {
                                creation = Creation.CheckingList
                                candidate = Candidate(
                                    result.sessionId, original, true, priorSelection,
                                    creatorTicket = ticket,
                                    createdResult = result,
                                    custodyRevision = write.custodyRevision,
                                    unlistedOrigin = unlistedOrigin?.takeIf {
                                        previousCatalog.rows.none { it.id == result.sessionId }
                                    },
                                )
                                owner.refreshList()
                            }
                        }
                        else -> creation = outcome
                    }
                    publish()
                }
            }
        } catch (_: Exception) {
            advance(ticket, Creation.NotDispatched)
            pendingCreate = null
            creation = Creation.NotDispatched
        }
        publish()
    }

    override fun close() = synchronized(repository) {
        closed = true
        writes.listeners.remove(invalidate)
        observer = null
        candidate = null
        source = null
        catalog = Catalog(emptyList())
        owner.close()
    }

    private fun ReadPhase.presentation() = when (this) {
        ReadPhase.Idle -> Phase.Idle
        ReadPhase.Loading -> Phase.Loading
        ReadPhase.Empty -> Phase.Empty
        ReadPhase.Ready -> Phase.Ready
        is ReadPhase.Failed -> Phase.Failed
    }

    companion object {
        private data class RuntimeKey(val job: String, val startedAt: Long, val pid: Int, val port: Int)
        private var active: Pair<RuntimeKey, RuntimeWrites>? = null

        // Called under HermesRuntime's monitor. A restarted service never inherits an old result.
        private fun writesFor(snapshot: HermesRuntime.Snapshot): RuntimeWrites {
            if (snapshot.phase != HermesRuntime.Phase.RUNNING) return RuntimeWrites()
            val key = RuntimeKey(snapshot.runtimeJobId, snapshot.startedAt, snapshot.pid, snapshot.port)
            return active?.takeIf { it.first == key }?.second ?: RuntimeWrites().also { active = key to it }
        }

        private val workers = ThreadPoolExecutor(
            1, 1, 30L, TimeUnit.SECONDS, ArrayBlockingQueue<Runnable>(2),
            ThreadFactory { task -> Thread(task, "native-session-actions").apply { isDaemon = true } },
        ).apply { allowCoreThreadTimeOut(true) }

        fun bind(repository: HermesUiRepository, restoredId: String? = null): NativeSessionActions =
            synchronized(repository) {
                synchronized(HermesRuntime) {
                    val admitted = HermesRuntime.snapshot
                    val creator = NativeSessionCreator(admitted)
                    val main = Handler(Looper.getMainLooper())
                    NativeSessionActions(
                        repository, NativeSessionOwner.bind(repository), workers, Executor { main.post(it) },
                        live = {
                            val now = HermesRuntime.snapshot
                            admitted.phase == HermesRuntime.Phase.RUNNING && now.phase == admitted.phase &&
                                now.startedAt == admitted.startedAt && now.port == admitted.port && now.pid == admitted.pid &&
                                now.runtimeJobId == admitted.runtimeJobId && now.payloadId == admitted.payloadId &&
                                now.webCookie == admitted.webCookie && now.token == admitted.token
                        },
                        create = { creator.create(it) }, isCurrent = creator::isCurrent, restoredId = restoredId,
                        writes = writesFor(admitted),
                    )
                }
            }
    }
}
