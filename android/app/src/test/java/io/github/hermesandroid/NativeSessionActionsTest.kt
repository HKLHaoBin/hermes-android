package io.github.hermesandroid

import io.github.hermesandroid.NativeSessionCreator.Result
import io.github.hermesandroid.ui.ApplyResult
import io.github.hermesandroid.ui.ComposerAttachmentStatus
import io.github.hermesandroid.ui.HermesErrorCode
import io.github.hermesandroid.ui.HermesFeatureError
import io.github.hermesandroid.ui.HermesUiRepository
import io.github.hermesandroid.ui.InMemoryHermesUiRepository
import io.github.hermesandroid.ui.MessageRole
import io.github.hermesandroid.ui.MessageState
import io.github.hermesandroid.ui.ReadSessionIntent
import io.github.hermesandroid.ui.SendFailed
import io.github.hermesandroid.ui.SendMessageIntent
import io.github.hermesandroid.ui.SessionFence
import io.github.hermesandroid.ui.SessionReadFailed
import io.github.hermesandroid.ui.SessionReadSnapshot
import io.github.hermesandroid.ui.SessionReadSucceeded
import io.github.hermesandroid.ui.SessionState
import io.github.hermesandroid.ui.SessionStatus
import io.github.hermesandroid.ui.chat.AttachmentMutation
import io.github.hermesandroid.ui.chat.HermesChatActionDispatcher
import io.github.hermesandroid.ui.chat.HermesSessionActions
import io.github.hermesandroid.ui.chat.HermesSessionActions.Creation
import io.github.hermesandroid.ui.chat.HermesSessionActions.Intent
import io.github.hermesandroid.ui.chat.HermesSessionActions.Phase
import io.github.hermesandroid.ui.chat.IncomingShare
import io.github.hermesandroid.ui.chat.PendingAttachmentPick
import io.github.hermesandroid.ui.chat.Pick
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executor
import java.util.concurrent.FutureTask
import java.util.concurrent.RejectedExecutionException
import java.util.concurrent.TimeUnit
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test

class NativeSessionActionsTest {
    private val repository = InMemoryHermesUiRepository()
    private val tasks = mutableListOf<Runnable>()
    private val main = mutableListOf<Runnable>()
    private val rows = mutableListOf(NativeSessionRow("A", "First", ""), NativeSessionRow("B", "Second", ""))
    private val failure = HermesFeatureError(HermesErrorCode.FAILED, "Unavailable")
    private var generation = NativeSessionCreator.Generation()
    private val runtimeWrites = NativeSessionActions.RuntimeWrites()
    private val writes = mutableListOf<Long>()
    private val reads = mutableListOf<String>()
    private var live = true
    private var failList = false
    private var failHistory = false
    private var rejectRead = false
    private var duringRead: (String) -> Unit = {}
    private var history: (ReadSessionIntent) -> SessionReadSucceeded = { success(it) }
    private var reject = false
    private var create: (Long) -> Result = { Result.Created(it, generation, "B") }

    private fun next() = tasks.removeAt(0).run()

    private fun success(intent: ReadSessionIntent, messages: List<MessageState> = emptyList()) =
        SessionReadSucceeded(
            intent.fence, intent.operationToken,
            SessionReadSnapshot(SessionState(intent.fence, status = SessionStatus.READY), messages),
        )

    private fun bind(
        restored: String? = null,
        repository: HermesUiRepository = this.repository,
    ): NativeSessionActions {
        val owner = NativeSessionOwner(
            repository, Executor { if (rejectRead) throw RejectedExecutionException() else tasks.add(it) }, { live },
            { if (failList) NativeSessionListResult.Failed(failure) else NativeSessionListResult.Loaded(rows) },
            { intent ->
                reads.add(intent.sessionId)
                duringRead(intent.sessionId)
                if (failHistory) SessionReadFailed(intent.fence, intent.operationToken, failure)
                else history(intent)
            },
        )
        return NativeSessionActions(
            repository, owner, Executor { if (reject) throw RejectedExecutionException() else tasks.add(it) },
            Executor { main.add(it) }, { live }, { writes.add(it); create(it) },
            { result, ticket -> result.generation === generation && result.operationToken == ticket }, restored,
            runtimeWrites,
        )
    }

    private fun listedDraft(text: String): ComposerDraftSession {
        val drafts = ComposerDraftSession(null)
        val first = InMemoryHermesUiRepository(drafts = drafts)
        history = { intent ->
            SessionReadSucceeded(intent.fence, intent.operationToken, SessionReadSnapshot(
                SessionState(intent.fence, profileId = "default", status = SessionStatus.READY),
                listOf(MessageState("history", MessageRole.USER, "history ${intent.sessionId}")),
            ))
        }
        val actions = bind(repository = first)
        next()
        actions.state.dispatch(Intent.Select("A")); next()
        val fence = requireNotNull(actions.state.selected)
        assertTrue(requireNotNull(actions.state.editDraft)(fence, first.attachmentOwner.coordinator, text))
        actions.close()
        return drafts
    }

    @Test
    fun recreatedListedDraftReturnsOnlyAfterMatchingHistory() {
        val drafts = listedDraft("x")
        // Two configuration changes, one process. Neither new repository has a selection.
        val middle = InMemoryHermesUiRepository(drafts = drafts)
        val interim = bind(repository = middle)
        next()
        assertEquals("x", middle.attachmentOwner.coordinator.draftText(middle.state.composer))
        interim.close()
        val fresh = InMemoryHermesUiRepository(drafts = drafts)
        val actions = bind(repository = fresh)
        val shell = HermesChatActionDispatcher(fresh, null)
        next()
        val editor = requireNotNull(shell.attachmentsFor(null))
        assertEquals("x", editor.draftText(fresh.state.composer))
        rows[0] = rows[0].copy(title = "renamed")
        actions.state.dispatch(Intent.RetryList); next()
        actions.state.dispatch(Intent.Select("A"))
        assertNull(fresh.state.sessionFence)
        assertSame(editor, fresh.attachmentOwner.coordinator)
        next()
        val fence = requireNotNull(actions.state.selected)
        assertEquals("A", fence.sessionId)
        assertEquals("history A", fresh.state.messages.single().text)
        val adopted = requireNotNull(shell.attachmentsFor(fence))
        assertEquals("x", adopted.draftText(fresh.state.composer))
        assertFalse(requireNotNull(actions.state.editDraft)(null, editor, "late"))
        assertEquals("x", drafts.read())
        assertFalse(fresh.state.composer.isSending)
        assertTrue(writes.isEmpty() && tasks.isEmpty())
    }

    @Test
    fun sameTitleDifferentRowAndWrongProfileKeepTheDraftUnassigned() {
        val drafts = listedDraft(" first\nsecond ")
        val fresh = InMemoryHermesUiRepository(drafts = drafts)
        rows[1] = rows[1].copy(title = rows[0].title)
        val actions = bind(repository = fresh)
        next()
        val editor = fresh.attachmentOwner.coordinator
        actions.state.dispatch(Intent.Select("B"))
        assertNull(fresh.state.sessionFence)
        assertTrue(actions.state.draftRecovery)
        assertTrue(tasks.isEmpty())
        history = { intent -> SessionReadSucceeded(intent.fence, intent.operationToken,
            SessionReadSnapshot(SessionState(intent.fence, profileId = "different", status = SessionStatus.READY))) }
        actions.state.dispatch(Intent.Select("A")); next()
        assertNull(fresh.state.sessionFence)
        assertTrue(actions.state.draftRecovery)
        assertSame(editor, fresh.attachmentOwner.coordinator)
        assertEquals(" first\nsecond ", editor.draftText(fresh.state.composer))
        assertTrue(requireNotNull(actions.state.editDraft)(null, editor, ""))
        actions.state.dispatch(Intent.Select("B")); next()
        assertEquals("B", actions.state.selected?.sessionId)
        assertEquals("", fresh.attachmentOwner.coordinator.draftText(fresh.state.composer))
    }

    @Test
    fun unboundEditDuringReturnWinsEvenWhenItRestoresTheSameText() {
        val drafts = listedDraft("x")
        val fresh = InMemoryHermesUiRepository(drafts = drafts)
        val actions = bind(repository = fresh)
        next()
        val editor = fresh.attachmentOwner.coordinator
        val edit = requireNotNull(actions.state.editDraft)
        duringRead = {
            assertTrue(edit(null, editor, "newer"))
            assertTrue(edit(null, editor, "x"))
        }
        actions.state.dispatch(Intent.Select("A")); next()
        assertNull(fresh.state.sessionFence)
        assertSame(editor, fresh.attachmentOwner.coordinator)
        actions.state.dispatch(Intent.Select("A"))
        assertTrue(actions.state.draftRecovery)
        assertTrue(tasks.isEmpty())
        assertEquals("x", editor.draftText(fresh.state.composer))
    }

    @Test
    fun emptyErrorAndAbsentRestoreNeverCreateOrReadHistory() {
        failList = true
        val actions = bind("missing")
        next()
        assertEquals(Phase.Failed, actions.state.listing)
        failList = false
        actions.state.dispatch(Intent.RetryList)
        next()
        assertEquals(Phase.Ready, actions.state.listing)
        rows.clear()
        assertEquals(2, actions.state.catalog.rows.size)
        actions.dispatch(Intent.RetryList)
        next()
        assertEquals(Phase.Empty, actions.state.listing)
        actions.dispatch(Intent.Select("missing"))
        assertNull(repository.state.sessionFence)
        assertTrue(writes.isEmpty() && reads.isEmpty() && tasks.isEmpty())
    }

    @Test
    fun explicitCreateNeedsFreshListAndSuccessfulHistory() {
        rows.clear()
        val actions = bind()
        next()
        assertTrue(writes.isEmpty())
        actions.state.dispatch(Intent.New)
        actions.dispatch(Intent.New)
        assertTrue(writes.isEmpty())
        next()
        assertEquals(Creation.CheckingList, actions.state.creation)
        assertNull(repository.state.sessionFence)
        rows.add(NativeSessionRow("B", "Second", ""))
        next()
        assertNull(actions.state.selected)
        assertEquals(Phase.Loading, actions.state.history)
        failHistory = true
        next()
        assertEquals(Phase.Failed, actions.state.history)
        assertNull(actions.state.selected)
        failHistory = false
        actions.dispatch(Intent.RetryHistory)
        next()
        assertEquals(Phase.Empty, actions.state.history)
        assertEquals("B", actions.state.selected?.sessionId)
        assertEquals(listOf("B", "B"), reads)
        assertEquals(listOf(1L), writes)
    }

    @Test
    fun firstUseWithNullSelectionReadsOnceAndAdoptsEmptyHistoryWithoutCatalogRow() {
        rows.clear()
        val actions = bind()
        next()
        actions.dispatch(Intent.New)
        next()
        assertNull(repository.state.sessionFence)
        next()
        next()
        assertEquals(listOf("B"), reads)
        assertEquals("B", actions.state.selected?.sessionId)
        assertEquals(Phase.Empty, actions.state.history)
        assertTrue(actions.state.catalog.rows.none { it.id == "B" })
        assertEquals(listOf(1L), writes)
        assertTrue(tasks.isEmpty())
    }

    @Test
    fun firstUseReadFailurePreservesNullSelectionAndDoesNotRetryCreate() {
        rows.clear()
        failHistory = true
        val actions = bind()
        next()
        actions.dispatch(Intent.New)
        next()
        next()
        next()
        assertNull(repository.state.sessionFence)
        assertNull(actions.state.selected)
        assertEquals(Phase.Failed, actions.state.history)
        assertEquals(Creation.CreatedUnverified, actions.state.creation)
        assertEquals(listOf("B"), reads)
        assertEquals(listOf(1L), writes)
        actions.dispatch(Intent.RetryHistory)
        assertTrue(tasks.isEmpty())
    }

    @Test
    fun firstUseCustodyMutationInvalidatesAdmissionBeforeHistory() {
        rows.clear()
        val actions = bind()
        next()
        actions.dispatch(Intent.New)
        next()
        val custody = repository.attachmentOwner
        custody.coordinator.editedText = "changed"
        next()
        assertNull(repository.state.sessionFence)
        assertTrue(reads.isEmpty())
        assertEquals(listOf(1L), writes)
    }

    @Test
    fun createdRowWithoutPriorRowKeepsDraftUntilExplicitSelection() {
        val actions = bind("A")
        next(); next()
        val original = requireNotNull(actions.state.selected)
        val before = repository.state
        val custody = repository.attachmentOwner
        custody.coordinator.editedText = "unsent draft"
        fun assertPreserved() {
            assertNull(actions.state.selected)
            assertEquals(Phase.Idle, actions.state.history)
            assertEquals(Creation.CreatedUnverified, actions.state.creation)
            assertEquals(original, repository.state.sessionFence)
            assertSame(before, repository.state)
            assertSame(custody, repository.attachmentOwner)
            assertEquals("unsent draft", custody.coordinator.draftText(before.composer))
            assertEquals(listOf("A"), reads)
            assertEquals(listOf(1L), writes)
            assertTrue(tasks.isEmpty())
        }

        actions.dispatch(Intent.New)
        next()
        val prior = rows.removeAt(0)
        failHistory = true
        next()
        assertEquals(listOf("B"), actions.state.catalog.rows.map { it.id })
        assertPreserved()
        actions.dispatch(Intent.Select("A"))
        actions.dispatch(Intent.RetryHistory)
        assertPreserved()

        failList = true
        actions.state.dispatch(Intent.RetryList)
        next()
        assertEquals(Phase.Failed, actions.state.listing)
        assertPreserved()
        failList = false
        rows.add(prior) // Listing A again does not restore its forgotten admission.
        actions.state.dispatch(Intent.RetryList)
        next()
        assertEquals(Phase.Ready, actions.state.listing)
        assertPreserved()

        actions.state.dispatch(Intent.Select("B"))
        next()
        assertEquals(Phase.Failed, actions.state.history)
        assertNull(actions.state.selected)
        failHistory = false
        actions.state.dispatch(Intent.RetryHistory)
        next()
        assertEquals("B", actions.state.selected?.sessionId)
        assertEquals(listOf("A", "B", "B"), reads)
        assertEquals(listOf(1L), writes)
        assertTrue(tasks.isEmpty())
    }

    @Test
    fun refreshDroppingPriorRowRetiresFailedCandidateRetryWithoutReplacingDraft() {
        val actions = bind("A")
        next(); next()
        val before = repository.state
        val custody = repository.attachmentOwner
        custody.coordinator.editedText = "local edit"
        failHistory = true
        actions.dispatch(Intent.New)
        next(); next(); next()
        val failed = actions.state
        assertEquals(Phase.Failed, failed.history)
        rows.removeAt(0)
        failed.dispatch(Intent.RetryList)
        next()
        failed.dispatch(Intent.RetryHistory)
        actions.dispatch(Intent.RetryHistory)
        assertNull(actions.state.selected)
        assertEquals(Phase.Idle, actions.state.history)
        assertEquals(Creation.CreatedUnverified, actions.state.creation)
        assertSame(before, repository.state)
        assertSame(custody, repository.attachmentOwner)
        assertEquals("local edit", custody.coordinator.draftText(before.composer))
        assertEquals(listOf("A", "B"), reads)
        assertEquals(listOf(1L), writes)
        assertTrue(tasks.isEmpty())
    }

    @Test
    fun failedCreatedHistoryKeepsAAndRetryAdoptsBWithoutAnotherCreation() {
        val actions = bind("A")
        next(); next()
        val original = requireNotNull(actions.state.selected)
        val before = repository.state
        val custody = repository.attachmentOwner
        custody.coordinator.editedText = "local edit"
        val published = mutableListOf<HermesSessionActions>()
        actions.observe { published.add(it) }
        actions.dispatch(Intent.New)
        next(); next() // Created and listed, but B's history has not committed.
        assertSame(before, repository.state)
        assertEquals(original, actions.state.selected)
        assertEquals(Phase.Loading, actions.state.history)
        assertEquals(Creation.CheckingList, actions.state.creation)
        failHistory = true
        next()
        main.removeAt(0).run()
        val failed = published.last()
        assertEquals(Phase.Failed, failed.history)
        assertEquals(Creation.CreatedUnverified, failed.creation)
        assertEquals(original, failed.selected)
        assertSame(before, repository.state)
        assertSame(custody, repository.attachmentOwner)
        assertEquals("local edit", custody.coordinator.draftText(before.composer))
        assertEquals(listOf("A", "B"), reads)
        assertTrue(tasks.isEmpty())

        failHistory = false
        failed.dispatch(Intent.RetryHistory)
        actions.dispatch(Intent.RetryHistory)
        assertSame(before, repository.state)
        assertEquals(original, actions.state.selected)
        assertEquals(Phase.Loading, actions.state.history)
        next()
        main.removeAt(0).run()
        val adopted = published.last()
        assertEquals("B", adopted.selected?.sessionId)
        assertEquals(repository.state.sessionFence, adopted.selected)
        assertEquals(Phase.Empty, adopted.history)
        assertEquals(Creation.Idle, adopted.creation)
        assertEquals(listOf("A", "B", "B"), reads)
        assertEquals(listOf(1L), writes)
        assertTrue(tasks.isEmpty())
    }

    @Test
    fun synchronousCandidateFailureCannotRetryOverNewerSelection() {
        val actions = bind("A")
        next(); next()
        val original = actions.state.selected
        actions.dispatch(Intent.New)
        next()
        rejectRead = true // Reject the history enqueue inside the successful list callback.
        next()
        val failed = actions.state
        assertEquals(original, failed.selected)
        assertEquals(Phase.Failed, failed.history)
        assertEquals(Creation.CreatedUnverified, failed.creation)
        rejectRead = false
        failHistory = true
        actions.dispatch(Intent.Select("A"))
        next()
        failed.dispatch(Intent.RetryHistory)
        assertTrue(tasks.isEmpty())
        assertEquals(listOf("A", "A"), reads)
        assertEquals(listOf(1L), writes)
    }

    @Test
    fun unsupportedCandidateAdmissionNeverFallsBackToDestructiveSelection() {
        val plain = object : HermesUiRepository by repository {}
        val actions = bind("A", plain)
        next(); next()
        val original = actions.state.selected
        val before = repository.state
        actions.dispatch(Intent.New)
        next(); next()
        assertSame(before, repository.state)
        assertEquals(original, actions.state.selected)
        assertEquals(Creation.CreatedUnverified, actions.state.creation)
        assertEquals(listOf("A"), reads)
        assertTrue(tasks.isEmpty())
    }

    @Test
    fun sameFenceReselectionDuringCandidateReadWins() {
        val actions = bind("A")
        next(); next()
        val original = requireNotNull(actions.state.selected)
        duringRead = { if (it == "B") actions.dispatch(Intent.Select("A")) }
        actions.dispatch(Intent.New)
        next(); next(); next(); next()
        assertEquals(original, actions.state.selected)
        assertEquals(original, repository.state.sessionFence)
        assertEquals(listOf("A", "B", "A"), reads)
        assertEquals(listOf(1L), writes)
        assertTrue(tasks.isEmpty())
    }

    @Test
    fun listRejectionAndHiddenRefreshRetireTheHistoryRetry() {
        val actions = bind("A")
        next(); next()
        val original = requireNotNull(actions.state.selected)
        failHistory = true
        actions.dispatch(Intent.New)
        next(); next(); next()
        val failed = actions.state
        assertEquals(Phase.Failed, failed.history)
        rejectRead = true
        actions.dispatch(Intent.RetryList)
        assertEquals(Phase.Failed, actions.state.listing)
        assertEquals(Phase.Empty, actions.state.history)
        rejectRead = false
        rows.removeAt(1)
        actions.dispatch(Intent.RetryList)
        next()
        failed.dispatch(Intent.RetryHistory)
        assertEquals(Creation.CreatedNotListed, actions.state.creation)
        assertEquals(original, actions.state.selected)
        assertEquals(listOf("A", "B"), reads)
        assertTrue(tasks.isEmpty())
    }

    @Test
    fun sendDuringCandidateReadRetiresAutoSelectionEvenAfterSendSettles() {
        val actions = bind("A")
        next(); next()
        val original = requireNotNull(actions.state.selected)
        duringRead = {
            synchronized(repository) {
                assertTrue(repository.begin(SendMessageIntent(original, "send", "test")))
                actions.repositoryChanged()
                assertEquals(ApplyResult.APPLIED, repository.apply(SendFailed(original, "send", failure)))
                actions.repositoryChanged()
            }
        }
        actions.dispatch(Intent.New)
        next(); next(); next()
        assertEquals(original, actions.state.selected)
        assertEquals(Creation.CreatedUnverified, actions.state.creation)
        assertEquals(listOf("A", "B"), reads)
        assertTrue(tasks.isEmpty())
    }

    private fun listedOrigin(): NativeSessionActions {
        rows.removeAt(1) // Only A is known before New and on the post-create list.
        val actions = bind("A")
        next(); next()
        return actions
    }

    @Test
    fun listedOriginOpensOnlyVerifiedEmptyCreationAndCanReturnToPriorTranscript() {
        val transcript = listOf(MessageState("reply", MessageRole.ASSISTANT, "Only in A"))
        history = { success(it, if (it.sessionId == "A") transcript else emptyList()) }
        val actions = listedOrigin()
        val original = requireNotNull(actions.state.selected)
        val custody = repository.attachmentOwner
        custody.coordinator.editedText = "" // An explicitly cleared editor is clean.
        val before = actions.state
        before.dispatch(Intent.Select("B"))
        assertTrue(tasks.isEmpty())
        before.dispatch(Intent.New)
        next(); next()
        assertEquals(Phase.Loading, actions.state.history)
        assertEquals(original, actions.state.selected)
        assertSame(custody, repository.attachmentOwner)
        assertEquals(transcript, repository.state.messages)
        assertEquals(listOf("A"), reads)
        assertTrue(!actions.state.canCreate)
        actions.dispatch(Intent.New)
        next()
        val created = SessionFence("B", original.generation + 1)
        assertEquals(created, actions.state.selected)
        assertEquals(created, repository.state.sessionFence)
        assertEquals(Phase.Empty, actions.state.history)
        assertEquals(Creation.Idle, actions.state.creation)
        assertTrue(repository.state.messages.isEmpty())
        assertTrue(repository.attachmentOwner !== custody)
        before.dispatch(Intent.New)
        actions.dispatch(Intent.RetryList)
        next()
        assertEquals(created, actions.state.selected)
        assertEquals(listOf("A"), actions.state.catalog.rows.map { it.id })
        actions.state.dispatch(Intent.Select("A"))
        next()
        assertEquals("A", actions.state.selected?.sessionId)
        assertEquals(transcript, repository.state.messages)
        assertEquals(listOf("A", "B", "A"), reads)
        assertEquals(listOf(1L), writes)
        assertTrue(tasks.isEmpty())
    }

    @Test
    fun hiddenCreationCannotDiscardAnExistingDraftOrLocalAttachment() {
        val actions = listedOrigin()
        val original = actions.state.selected
        val custody = repository.attachmentOwner
        val editor = custody.coordinator
        editor.editedText = "unsent draft"
        actions.dispatch(Intent.New)
        next(); next()
        assertEquals(Creation.CreatedNotListed, actions.state.creation)
        assertEquals("unsent draft", editor.draftText(repository.state.composer))
        assertEquals(original, actions.state.selected)
        assertTrue(tasks.isEmpty())

        editor.editedText = ""
        editor.pick(AttachmentOperation("A", "pick"), "content://local/file", "file", repository.state.composer) {
            Pick.Failed("retained")
        }
        create = { Result.Created(it, generation, "C") }
        actions.dispatch(Intent.New)
        next(); next()
        assertEquals(original, actions.state.selected)
        assertSame(custody, repository.attachmentOwner)
        assertEquals("file", editor.project(repository.state.composer).single().filename)
        assertEquals(listOf("A"), reads)
        assertEquals(listOf(1L, 2L), writes)
        assertTrue(tasks.isEmpty())
    }

    @Test
    fun hiddenReadCannotOutliveAnEditEvenIfTheEditorIsClearedAgain() {
        val actions = listedOrigin()
        val before = repository.state
        val custody = repository.attachmentOwner
        duringRead = {
            custody.coordinator.editedText = "intervening edit"
            custody.coordinator.editedText = ""
        }
        actions.dispatch(Intent.New)
        next(); next(); next()
        assertSame(before, repository.state)
        assertSame(custody, repository.attachmentOwner)
        assertEquals(before.sessionFence, actions.state.selected)
        assertEquals(Creation.CreatedUnverified, actions.state.creation)
        assertEquals(listOf(1L), writes)
        assertTrue(tasks.isEmpty())
    }

    @Test(timeout = 10_000L)
    fun acceptedEditorCallbackDuringHiddenHistoryKeepsTheDraftAndOriginalOwner() {
        val actions = listedOrigin()
        val original = requireNotNull(actions.state.selected)
        val editor = repository.attachmentOwner.coordinator
        val edit = requireNotNull(actions.state.editDraft)
        val reading = CountDownLatch(1)
        val resume = CountDownLatch(1)
        duringRead = {
            reading.countDown()
            assertTrue(resume.await(5, TimeUnit.SECONDS))
        }
        actions.dispatch(Intent.New)
        next(); next()
        val historyTask = FutureTask(tasks.removeAt(0), Unit)
        Thread(historyTask).apply { isDaemon = true; start() }
        try {
            assertTrue(reading.await(5, TimeUnit.SECONDS))
            assertTrue(edit(original, editor, "typed during history"))
        } finally {
            resume.countDown()
        }
        historyTask.get(5, TimeUnit.SECONDS)
        assertEquals(original, actions.state.selected)
        assertSame(editor, repository.attachmentOwner.coordinator)
        assertEquals("typed during history", editor.draftText(repository.state.composer))
        assertEquals(Creation.CreatedUnverified, actions.state.creation)
        assertEquals(listOf(1L), writes)
        assertTrue(tasks.isEmpty())
    }

    @Test(timeout = 10_000L)
    fun editorCallbackQueuedBehindHiddenCommitCannotWriteThroughDetachedCustody() {
        val actions = listedOrigin()
        val original = requireNotNull(actions.state.selected)
        val editor = repository.attachmentOwner.coordinator
        val edit = requireNotNull(actions.state.editDraft)
        actions.dispatch(Intent.New)
        next(); next()
        val started = CountDownLatch(1)
        val queued = FutureTask<Boolean> {
            started.countDown()
            edit(original, editor, "late A")
        }
        // Hold the admission monitor until the real history task has rotated custody.
        synchronized(repository) {
            Thread(queued).apply { isDaemon = true; start() }
            assertTrue(started.await(5, TimeUnit.SECONDS))
            next()
        }
        assertFalse(queued.get(5, TimeUnit.SECONDS))
        val created = requireNotNull(actions.state.selected)
        assertEquals("B", created.sessionId)
        val current = repository.attachmentOwner.coordinator
        val detachedRevision = editor.custodyRevision
        assertTrue(requireNotNull(actions.state.editDraft)(created, current, "only B"))
        assertFalse(edit(original, editor, ""))
        assertFalse(edit(created, editor, "stale owner"))
        assertFalse(edit(original, current, "stale fence"))
        assertEquals(detachedRevision, editor.custodyRevision)
        assertEquals("only B", current.draftText(repository.state.composer))
        assertEquals(listOf(1L), writes)
        assertTrue(tasks.isEmpty())
    }

    @Test(timeout = 10_000L)
    fun pickerReservesAWhileHiddenHistoryFinishesOutsidePreparation() {
        val pending = PendingAttachmentPick()
        val request = pending.begin(AttachmentOperation("A", "picker"))
        assertTrue(pending.consume(request))
        assertAttachmentWins(request.operation, "content://picker/one")
        assertFalse(pending.consume(request))
    }

    @Test(timeout = 10_000L)
    fun uriOnlyShareReservesAWithoutDependingOnAnEditorMutation() {
        val share = IncomingShare(uri = "content://share/one")
        assertNull(share.text)
        assertAttachmentWins(AttachmentOperation("A", "share"), requireNotNull(share.uri))
    }

    private fun assertAttachmentWins(operation: AttachmentOperation, uri: String) {
        val actions = listedOrigin()
        val original = requireNotNull(actions.state.selected)
        val editor = repository.attachmentOwner.coordinator
        val composer = repository.state.composer
        val guard = requireNotNull(actions.state.withAttachmentOwner)
        val withOwner: (AttachmentMutation) -> Unit = { change ->
            guard(original, editor) { current ->
                assertTrue(Thread.holdsLock(repository))
                change(current)
            }
        }
        val reading = CountDownLatch(1)
        val resume = CountDownLatch(1)
        duringRead = { reading.countDown(); assertTrue(resume.await(5, TimeUnit.SECONDS)) }
        actions.dispatch(Intent.New)
        next(); next()
        val historyTask = FutureTask(tasks.removeAt(0), Unit)
        Thread(historyTask).apply { isDaemon = true; start() }
        try {
            assertTrue(reading.await(5, TimeUnit.SECONDS))
            editor.pick(operation, uri, "one", composer, withOwner) {
                assertFalse(Thread.holdsLock(repository))
                assertFalse(Thread.holdsLock(editor))
                assertEquals(ComposerAttachmentStatus.PREPARING, editor.project(composer).single().status)
                editor.pick(operation, uri, "one", composer, withOwner) { error("duplicate preparation") }
                resume.countDown()
                historyTask.get(5, TimeUnit.SECONDS)
                assertEquals(original, actions.state.selected)
                assertEquals(Creation.CreatedUnverified, actions.state.creation)
                // The reservation alone won. A later edit must also survive settlement.
                assertTrue(requireNotNull(actions.state.editDraft)(original, editor, "still A"))
                Pick.Failed("read")
            }
        } finally {
            resume.countDown()
        }
        assertSame(editor, repository.attachmentOwner.coordinator)
        assertEquals("still A", editor.draftText(repository.state.composer))
        assertEquals("read", editor.project(composer).single().failureCode)
        assertEquals(listOf("A", "B"), reads)
        assertEquals(listOf(1L), writes)
        assertTrue(tasks.isEmpty())
    }

    @Test(timeout = 10_000L)
    fun callbacksQueuedBehindHiddenCommitNeverPrepareOnEitherOwner() {
        val actions = listedOrigin()
        val original = requireNotNull(actions.state.selected)
        val editor = repository.attachmentOwner.coordinator
        val composer = repository.state.composer
        val guard = requireNotNull(actions.state.withAttachmentOwner)
        actions.dispatch(Intent.New)
        next(); next()
        val started = CountDownLatch(1)
        val callback = FutureTask<Unit> {
            editor.pick(AttachmentOperation("A", "picker"), "content://picker/one", "one", composer, {
                started.countDown()
                guard(original, editor, it)
            }) { error("stale picker") }
        }
        synchronized(repository) {
            Thread(callback).apply { isDaemon = true; start() }
            assertTrue(started.await(5, TimeUnit.SECONDS))
            next()
        }
        callback.get(5, TimeUnit.SECONDS)
        val created = requireNotNull(actions.state.selected)
        assertEquals("B", created.sessionId)
        val current = repository.attachmentOwner.coordinator
        editor.pick(AttachmentOperation("A", "share"), "content://share/one", "one", composer,
            { guard(original, editor, it) }) { error("stale share") }
        guard(original, current) { error("stale fence") }
        guard(created, editor) { error("detached owner") }
        assertTrue(editor.project(composer).isEmpty())
        assertTrue(current.project(repository.state.composer).isEmpty())
        assertEquals(listOf(1L), writes)
        assertTrue(tasks.isEmpty())
    }

    @Test
    fun latePreparationCannotRestoreAReleasedReservation() {
        val actions = listedOrigin()
        val original = requireNotNull(actions.state.selected)
        val editor = repository.attachmentOwner.coordinator
        val composer = repository.state.composer
        val guard = requireNotNull(actions.state.withAttachmentOwner)
        val operation = AttachmentOperation("A", "share")
        editor.pick(operation, "content://share/one", "one", composer, { guard(original, editor, it) }) {
            repository.replaceSession("A") // Same ID, new generation and coordinator.
            Pick.Failed("late")
        }
        assertTrue(editor.project(composer).isEmpty())
        assertTrue(repository.attachmentOwner.coordinator.project(repository.state.composer).isEmpty())
    }

    @Test
    fun hiddenReadRechecksCreatorGenerationBeforeCommit() {
        val actions = listedOrigin()
        val before = repository.state
        duringRead = { generation = NativeSessionCreator.Generation() }
        actions.dispatch(Intent.New)
        next(); next(); next()
        assertSame(before, repository.state)
        assertEquals(before.sessionFence, actions.state.selected)
        assertEquals(listOf("A", "B"), reads)
        assertEquals(listOf(1L), writes)
        assertTrue(tasks.isEmpty())
    }

    @Test
    fun failedHiddenReadShowsPriorHistoryAndRefreshNoticeWithoutOfferingRetry() {
        history = { success(it, listOf(MessageState("reply", MessageRole.ASSISTANT, "A reply"))) }
        val actions = listedOrigin()
        val before = repository.state
        failHistory = true
        actions.dispatch(Intent.New)
        next(); next(); next()
        val failed = actions.state
        assertEquals(Creation.CreatedUnverified, failed.creation)
        assertEquals(Phase.Ready, failed.history)
        assertEquals(before.sessionFence, failed.selected)
        failHistory = false
        failed.dispatch(Intent.RetryList)
        next()
        assertEquals(Phase.Ready, actions.state.history)
        assertSame(before, repository.state)
        assertEquals(before.sessionFence, actions.state.selected)
        assertEquals(listOf("A", "B"), reads)
        assertEquals(listOf(1L), writes)
        assertTrue(tasks.isEmpty())
    }

    @Test
    fun hiddenReadRejectsWrongTokenFenceAndUnexpectedTranscript() {
        val actions = listedOrigin()
        val before = repository.state
        fun rejected(id: String, reply: (ReadSessionIntent) -> SessionReadSucceeded) {
            history = reply
            create = { Result.Created(it, generation, id) }
            actions.dispatch(Intent.New)
            next(); next(); next()
            assertSame(before, repository.state)
            assertEquals(before.sessionFence, actions.state.selected)
            assertEquals(Creation.CreatedUnverified, actions.state.creation)
            assertTrue(tasks.isEmpty())
        }
        rejected("B") { success(it.copy(operationToken = "stale")) }
        rejected("C") { success(it.copy(fence = requireNotNull(before.sessionFence))) }
        rejected("D") { success(it, listOf(MessageState("other", MessageRole.USER, "unexpected"))) }
        assertEquals(listOf("A", "B", "C", "D"), reads)
        assertEquals(listOf(1L, 2L, 3L), writes)
    }

    @Test
    fun previouslyListedIdentityCannotBecomeANewHiddenChatByDisappearing() {
        val actions = bind("A")
        next(); next()
        val before = repository.state
        actions.dispatch(Intent.New)
        next()
        rows.removeAt(1)
        next()
        assertSame(before, repository.state)
        assertEquals(listOf("A"), reads)
        assertTrue(tasks.isEmpty())
    }

    @Test
    fun listingPromotionRetiresTheInFlightHiddenReadWithoutAnotherWrite() {
        val actions = listedOrigin()
        val original = actions.state.selected
        actions.dispatch(Intent.New)
        next(); next()
        rows.add(NativeSessionRow("B", "Second", ""))
        actions.dispatch(Intent.RetryList)
        next(); next() // Superseded history, then the list that explicitly includes B.
        assertEquals(original, actions.state.selected)
        assertEquals(listOf("A"), reads)
        next()
        assertEquals("B", actions.state.selected?.sessionId)
        assertEquals(listOf("A", "B"), reads)
        assertEquals(listOf(1L), writes)
        assertTrue(tasks.isEmpty())
    }

    @Test
    fun readyChoiceWinsDuringCreateButCachedChoiceCannotOverrideItsList() {
        val actions = bind()
        next()
        create = { actions.dispatch(Intent.Select("A")); Result.Created(it, generation, "B") }
        actions.dispatch(Intent.New)
        next()
        next()
        val first = requireNotNull(actions.state.selected)
        create = { Result.Created(it, generation, "B") }
        actions.dispatch(Intent.New)
        next()
        assertTrue(!actions.state.canSelect)
        actions.dispatch(Intent.Select("A"))
        assertEquals(first, actions.state.selected)
        next()
        next()
        assertEquals("B", actions.state.selected?.sessionId)
        assertEquals(listOf("A", "B"), reads)
        assertEquals(listOf(1L, 2L), writes)
        assertTrue(tasks.isEmpty())
    }

    @Test
    fun failedListRetryCannotSelectRemovedCachedRow() {
        val actions = bind("A")
        next()
        next()
        val ready = actions.state
        val original = requireNotNull(ready.selected)
        assertTrue(ready.canSelect)
        failList = true
        actions.dispatch(Intent.RetryList)
        next()
        assertTrue(!actions.state.canSelect)
        actions.dispatch(Intent.Select("B"))
        rows.removeAt(1)
        failList = false
        actions.dispatch(Intent.RetryList)
        assertEquals(Phase.Loading, actions.state.listing)
        assertTrue(!actions.state.canSelect)
        ready.dispatch(Intent.Select("B"))
        actions.dispatch(Intent.Select("B"))
        assertEquals(original, repository.state.sessionFence)
        next()
        assertTrue(actions.state.canSelect)
        actions.dispatch(Intent.Select("B"))
        assertEquals(original, actions.state.selected)
        assertEquals(listOf("A"), reads)
        assertTrue(tasks.isEmpty())
    }

    @Test
    fun uncertainWriteRequiresExplicitSuccessfulListBeforeFreshNew() {
        val actions = bind()
        next()
        val before = actions.state
        create = { Result.Uncertain(it, generation) }
        before.dispatch(Intent.New)
        next()
        val uncertain = actions.state
        assertTrue(!uncertain.canCreate)
        before.dispatch(Intent.RetryList)
        actions.dispatch(Intent.New)
        assertTrue(tasks.isEmpty())
        actions.dispatch(Intent.Select("A"))
        next()
        assertTrue(!actions.state.canCreate)
        actions.dispatch(Intent.New)
        assertTrue(tasks.isEmpty())
        failList = true
        actions.dispatch(Intent.RetryList)
        next()
        assertEquals(Creation.Uncertain, actions.state.creation)
        assertTrue(!actions.state.canCreate)
        actions.dispatch(Intent.New)
        failList = false
        actions.dispatch(Intent.RetryList)
        assertTrue(!actions.state.canCreate)
        actions.dispatch(Intent.New)
        next()
        assertEquals(Creation.Uncertain, actions.state.creation)
        assertTrue(actions.state.canCreate)
        before.dispatch(Intent.New)
        uncertain.dispatch(Intent.New)
        assertTrue(tasks.isEmpty())
        assertEquals(listOf(1L), writes)
        actions.state.dispatch(Intent.New)
        next()
        assertEquals(listOf(1L, 2L), writes)
        assertTrue(!actions.state.canCreate)
        rows.clear()
        actions.state.dispatch(Intent.RetryList)
        next()
        assertEquals(Phase.Empty, actions.state.listing)
        assertEquals(Creation.Uncertain, actions.state.creation)
        assertTrue(actions.state.canCreate && !actions.state.canSelect)
        assertTrue(tasks.isEmpty())
    }

    @Test
    fun selectingDuringDispatchedCreateKeepsUncertaintyUntilLaterRefresh() {
        val actions = bind()
        next()
        val published = mutableListOf<HermesSessionActions>()
        actions.observe { published.add(it) }
        create = { ticket ->
            actions.dispatch(Intent.Select("A"))
            next() // Finish the chosen history before the write returns.
            main.removeAt(0).run()
            val during = published.last()
            assertEquals("A", during.selected?.sessionId)
            assertEquals(Creation.Creating, during.creation)
            assertTrue(!during.canCreate)
            during.dispatch(Intent.New)
            actions.dispatch(Intent.New)
            assertTrue(tasks.isEmpty())
            Result.Uncertain(ticket, generation)
        }
        actions.dispatch(Intent.New)
        next()
        main.removeAt(0).run()
        val settled = published.last()
        assertEquals(Creation.Uncertain, settled.creation)
        assertTrue(!settled.canCreate)
        actions.dispatch(Intent.New)
        assertTrue(tasks.isEmpty())
        settled.dispatch(Intent.RetryList)
        next()
        main.removeAt(0).run()
        assertTrue(published.last().canCreate)
        assertEquals("A", published.last().selected?.sessionId)
        assertEquals(listOf(1L), writes)
    }

    @Test
    fun historyRetrySupersedesAutoSelectionEvenWithoutChangingTheFence() {
        failHistory = true
        val actions = bind("A")
        next()
        next()
        val original = requireNotNull(repository.state.sessionFence)
        assertEquals(Phase.Failed, actions.state.history)
        failHistory = false
        create = { ticket ->
            actions.dispatch(Intent.RetryHistory)
            next()
            assertEquals(original, actions.state.selected)
            assertTrue(!actions.state.canCreate)
            actions.dispatch(Intent.New)
            assertTrue(tasks.isEmpty())
            Result.Created(ticket, generation, "B")
        }
        actions.dispatch(Intent.New)
        next()
        assertEquals(Creation.CreatedUnverified, actions.state.creation)
        assertEquals(original, actions.state.selected)
        assertEquals(listOf("A", "A"), reads)
        assertTrue(tasks.isEmpty())
    }

    @Test
    fun completedSendCannotAuthorizeRefreshBeforeCreateSettles() {
        val actions = bind("A")
        next()
        next()
        val original = requireNotNull(actions.state.selected)
        val published = mutableListOf<HermesSessionActions>()
        actions.observe { published.add(it) }
        create = { ticket ->
            synchronized(repository) {
                assertTrue(repository.begin(SendMessageIntent(original, "sending", "test")))
                actions.repositoryChanged()
                assertTrue(actions.state.busy)
                assertEquals(ApplyResult.APPLIED, repository.apply(SendFailed(original, "sending", failure)))
                actions.repositoryChanged()
            }
            main.removeAt(0).run()
            val during = published.last()
            assertTrue(!during.busy && !during.canCreate)
            assertEquals(Creation.Creating, during.creation)
            during.dispatch(Intent.RetryList)
            actions.dispatch(Intent.RetryList)
            actions.dispatch(Intent.New)
            assertTrue(tasks.isEmpty())
            Result.Uncertain(ticket, generation)
        }
        actions.dispatch(Intent.New)
        next()
        main.removeAt(0).run()
        assertEquals(Creation.Uncertain, published.last().creation)
        assertTrue(!published.last().canCreate)
        published.first().dispatch(Intent.RetryList)
        actions.dispatch(Intent.New)
        assertTrue(tasks.isEmpty())
        actions.dispatch(Intent.RetryList)
        assertTrue(!actions.state.canCreate)
        next()
        main.removeAt(0).run()
        assertTrue(published.last().canCreate)
        assertEquals(original, published.last().selected)
        assertEquals(listOf(1L), writes)
        assertTrue(tasks.isEmpty())
    }

    @Test
    fun replacementListFinishesBeforeOldWriteButCannotAuthorizeAnotherCreate() {
        val original = bind()
        next()
        val retired = mutableListOf<HermesSessionActions>()
        val published = mutableListOf<HermesSessionActions>()
        original.observe { retired.add(it) }
        lateinit var replacement: NativeSessionActions
        create = { ticket ->
            original.close()
            replacement = bind(repository = InMemoryHermesUiRepository())
            replacement.observe { published.add(it) }
            next() // The reader completes independently while the old creator is still running.
            while (main.isNotEmpty()) main.removeAt(0).run()
            val during = published.last()
            assertEquals(Phase.Ready, during.listing)
            assertEquals(Creation.Creating, during.creation)
            assertTrue(!during.canCreate)
            during.dispatch(Intent.New)
            replacement.dispatch(Intent.New)
            replacement.dispatch(Intent.RetryList)
            assertTrue(tasks.isEmpty())
            Result.Uncertain(ticket, generation)
        }
        original.dispatch(Intent.New)
        next()
        while (main.isNotEmpty()) main.removeAt(0).run()
        assertTrue(retired.isEmpty())
        assertEquals(Creation.Uncertain, published.last().creation)
        assertTrue(!published.last().canCreate)
        published.first().dispatch(Intent.RetryList)
        published.last().dispatch(Intent.New)
        replacement.dispatch(Intent.New)
        assertTrue(tasks.isEmpty())
        failList = true
        replacement.dispatch(Intent.RetryList)
        next()
        assertTrue(!replacement.state.canCreate)
        failList = false
        replacement.state.dispatch(Intent.RetryList)
        replacement.dispatch(Intent.New)
        next()
        while (main.isNotEmpty()) main.removeAt(0).run()
        assertTrue(published.last().canCreate && tasks.isEmpty())
        assertEquals(listOf(1L), writes)
        create = { Result.NotDispatched(it, generation) }
        published.last().dispatch(Intent.New)
        next()
        assertEquals(listOf(1L, 2L), writes)
    }

    @Test
    fun initialReadReturningAfterSettlementIsNotExplicitReconciliation() {
        val original = bind()
        next()
        lateinit var replacement: NativeSessionActions
        create = { ticket ->
            original.close()
            replacement = bind()
            Result.Uncertain(ticket, generation)
        }
        original.dispatch(Intent.New)
        next()
        next()
        assertEquals(Creation.Uncertain, replacement.state.creation)
        assertTrue(!replacement.state.canCreate)
        replacement.dispatch(Intent.New)
        replacement.close()
        val again = bind()
        next()
        assertTrue(!again.state.canCreate)
        again.dispatch(Intent.New)
        assertTrue(tasks.isEmpty())
        again.dispatch(Intent.RetryList)
        next()
        assertTrue(again.state.canCreate)
        assertEquals(listOf(1L), writes)
    }

    @Test
    fun closeDuringCreateDropsResultAndQueuedPublication() {
        val actions = bind()
        next()
        val observed = mutableListOf<HermesSessionActions>()
        actions.observe { observed.add(it) }
        create = { actions.close(); Result.Created(it, generation, "B") }
        actions.dispatch(Intent.New)
        next()
        main.single().run()
        assertTrue(actions.state.stopped && observed.isEmpty() && tasks.isEmpty())
        assertNull(repository.state.sessionFence)
    }

    @Test
    fun queuedCreateAndDeliveryRecheckRuntime() {
        val actions = bind()
        next()
        val observed = mutableListOf<HermesSessionActions>()
        actions.observe { observed.add(it) }
        actions.dispatch(Intent.New)
        live = false
        next()
        main.single().run()
        assertTrue(observed.single().stopped && observed.single().catalog.rows.isEmpty())
        assertTrue(writes.isEmpty())
    }

    @Test
    fun rejectionAndUncertaintyAreDistinctAndNeverReplayed() {
        val actions = bind()
        next()
        reject = true
        actions.dispatch(Intent.New)
        assertEquals(Creation.NotDispatched, actions.state.creation)
        reject = false
        create = { Result.Uncertain(it, generation) }
        actions.dispatch(Intent.New)
        next()
        actions.dispatch(Intent.RetryList)
        next()
        assertEquals(Creation.Uncertain, actions.state.creation)
        assertNull(actions.state.selected)
        actions.close()
        bind()
        next()
        assertEquals(listOf(2L), writes)
        assertTrue(tasks.isEmpty())
    }

    @Test
    fun sendStartingBeforeAdmissionBlocksSwitchAndNewWork() {
        val actions = bind("A")
        next()
        next()
        val fence = requireNotNull(actions.state.selected)
        actions.dispatch(Intent.New)
        next()
        assertTrue(repository.begin(SendMessageIntent(fence, "sending", "test")))
        next()
        actions.dispatch(Intent.Select("B"))
        actions.dispatch(Intent.New)
        assertTrue(actions.state.busy && repository.state.composer.isSending)
        assertEquals(fence, actions.state.selected)
        assertEquals(listOf("A"), reads)
        assertTrue(tasks.isEmpty())
    }

    @Test
    fun externalReplacementDuringCreateCannotBeUndoneByItsReply() {
        val actions = bind()
        next()
        create = {
            repository.replaceSession("A", "First")
            Result.Created(it, generation, "B")
        }
        actions.dispatch(Intent.New)
        next()
        assertEquals("A", repository.state.sessionFence?.sessionId)
        assertNull(actions.state.selected)
        assertTrue(tasks.isEmpty())
    }
}
