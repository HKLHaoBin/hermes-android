package io.github.hermesandroid

import io.github.hermesandroid.NativeSessionOwner.Phase
import io.github.hermesandroid.ui.HermesErrorCode
import io.github.hermesandroid.ui.HermesFeatureError
import io.github.hermesandroid.ui.InMemoryHermesUiRepository
import io.github.hermesandroid.ui.MessageRole
import io.github.hermesandroid.ui.MessageState
import io.github.hermesandroid.ui.ReadSessionIntent
import io.github.hermesandroid.ui.SessionReadFailed
import io.github.hermesandroid.ui.SessionReadResult
import io.github.hermesandroid.ui.SessionReadSnapshot
import io.github.hermesandroid.ui.SessionReadSucceeded
import io.github.hermesandroid.ui.SessionState
import io.github.hermesandroid.ui.SessionStatus
import java.util.concurrent.Executor
import java.util.concurrent.RejectedExecutionException
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class NativeSessionOwnerTest {
    private val repository = InMemoryHermesUiRepository()
    private val tasks = mutableListOf<Runnable>()
    private var reject = false
    private var live = true
    private val rows = mutableListOf(NativeSessionRow("A", "First", ""), NativeSessionRow("B", "Second", ""))
    private val failure = HermesFeatureError(HermesErrorCode.FAILED, "Unavailable")
    private val reads = mutableListOf<ReadSessionIntent>()
    private var list: () -> NativeSessionListResult = { NativeSessionListResult.Loaded(rows) }
    private var read: (ReadSessionIntent) -> SessionReadResult = { success(it, it.sessionId) }
    private val owner = NativeSessionOwner(
        repository,
        Executor { if (reject) throw RejectedExecutionException() else tasks.add(it) },
        { live },
        { list() },
        { reads.add(it); read(it) },
    )

    private fun next() = tasks.removeAt(0).run()

    private fun load() {
        owner.refreshList()
        next()
        assertEquals(Phase.Ready, owner.state.listing)
    }

    private fun success(intent: ReadSessionIntent, text: String?) = SessionReadSucceeded(
        intent.fence, intent.operationToken,
        SessionReadSnapshot(
            SessionState(intent.fence, status = SessionStatus.READY),
            if (text == null) emptyList() else listOf(MessageState("one", MessageRole.USER, text)),
        ),
    )

    @Test
    fun emptyFailureAndAbsentRestoreNeverStartHistory() {
        list = { NativeSessionListResult.Failed(failure) }
        owner.refreshList("A")
        assertEquals(Phase.Loading, owner.state.listing)
        next()
        assertEquals(Phase.Failed(failure.code), owner.state.listing)
        list = { NativeSessionListResult.Loaded(emptyList()) }
        owner.refreshList("A")
        next()
        assertEquals(Phase.Empty, owner.state.listing)
        list = { NativeSessionListResult.Loaded(rows) }
        owner.refreshList("absent")
        next()
        owner.select("absent")
        assertNull(repository.state.session)
        assertNull(owner.state.selected)
        assertTrue(tasks.isEmpty())
    }

    @Test
    fun queuedRefreshDropsReplacedHistoryBeforePublishingAndStillRestores() {
        load()
        owner.select("A")
        next()
        val events = mutableListOf<NativeSessionOwner.State>()
        owner.observe { events.add(it) }
        assertEquals(Phase.Ready, events.single().history)
        events.clear()

        val replacement = repository.replaceSession("A")
        owner.refreshList("B")
        // The list worker has not run. Inspect the existing observer before polling state.
        assertEquals(1, tasks.size)
        val loading = events.single()
        assertEquals(Phase.Loading, loading.listing)
        assertNull(loading.selected)
        assertEquals(Phase.Idle, loading.history)
        assertEquals(loading, owner.state)
        assertEquals(replacement, repository.state.sessionFence)
        next()
        assertEquals("B", owner.state.selected?.sessionId)
        next()
        assertEquals(Phase.Ready, owner.state.history)
        assertEquals("B", repository.state.messages.single().text)
    }

    @Test
    fun readsAndNewObserversHideReplacedHistoryWithoutWaitingForRefresh() {
        load()
        owner.select("A")
        next()
        val ready = owner.state
        owner.refreshList("A")
        assertEquals(ready.copy(listing = Phase.Loading), owner.state)
        repository.replaceSession("B")
        val events = mutableListOf<NativeSessionOwner.State>()
        owner.observe { events.add(it) }
        assertNull(events.single().selected)
        assertEquals(Phase.Idle, events.single().history)
        assertEquals(events.single(), owner.state)
        next()
        assertNull(owner.state.selected)
        assertTrue(tasks.isEmpty())

        owner.select("A")
        next()
        repository.replaceSession("A")
        assertNull(owner.state.selected)
        assertEquals(Phase.Idle, owner.state.history)
        owner.refreshList("A")
        owner.select("B")
        next()
        next()
        assertEquals("B", owner.state.selected?.sessionId)
        assertEquals("B", repository.state.messages.single().text)
        assertTrue(tasks.isEmpty())
    }

    @Test
    fun failedRefreshDropsReplacedReadySelectionBeforeNotification() {
        load()
        owner.select("A")
        next()
        assertEquals(Phase.Ready, owner.state.history)
        assertEquals("A", repository.state.messages.single().text)
        assertTrue(tasks.isEmpty())

        val events = mutableListOf<NativeSessionOwner.State>()
        owner.observe { events.add(it) }
        list = { NativeSessionListResult.Failed(failure) }
        owner.refreshList()
        // Even a replacement with the same ID invalidates the completed transcript.
        val replacement = repository.replaceSession("A")
        assertNotEquals(replacement, owner.state.selected)
        events.clear()
        next()

        val published = events.single()
        assertEquals(Phase.Failed(failure.code), published.listing)
        assertNull(published.selected)
        assertEquals(Phase.Idle, published.history)
        assertEquals(published, owner.state)
        assertEquals(replacement, repository.state.sessionFence)
        assertTrue(repository.state.messages.isEmpty())
        assertTrue(tasks.isEmpty())
    }

    @Test
    fun failedRefreshKeepsCurrentAndNewlySelectedHistory() {
        load()
        owner.select("A")
        next()
        val ready = owner.state
        list = { NativeSessionListResult.Failed(failure) }
        owner.refreshList()
        next()
        assertEquals(ready.copy(listing = Phase.Failed(failure.code)), owner.state)

        owner.refreshList()
        owner.select("B")
        val pending = owner.state
        next() // Only the list has failed; B must still own the queued read.
        assertEquals(pending.copy(listing = Phase.Failed(failure.code)), owner.state)
        next()
        assertEquals(Phase.Failed(failure.code), owner.state.listing)
        assertEquals(Phase.Ready, owner.state.history)
        assertEquals("B", owner.state.selected?.sessionId)
        assertEquals("B", repository.state.messages.single().text)
    }

    @Test
    fun restorationWaitsForAdmissionAndPublishesImmutableRows() {
        val events = mutableListOf<NativeSessionOwner.State>()
        owner.observe { events.add(it) }
        owner.refreshList("B")
        assertNull(repository.state.session)
        next()
        rows.clear()
        assertEquals(listOf("A", "B"), events.last().catalog.rows.map { it.sessionId })
        assertEquals("B", events.last().selected?.sessionId)
        assertEquals(Phase.Loading, events.last().history)
        assertTrue(reads.isEmpty())
        next()
        assertEquals(Phase.Ready, events.last().history)
        assertEquals(repository.state.sessionFence, events.last().selected)
        assertEquals("B", repository.state.messages.single().text)
        owner.observe(null)
        owner.refreshList()
        next()
        assertNull(owner.state.selected)
        assertEquals(Phase.Ready, events.last().history)
    }

    @Test
    fun newerListAndManualSelectionDefeatLateRestore() {
        list = {
            list = { NativeSessionListResult.Loaded(rows) }
            load()
            NativeSessionListResult.Loaded(emptyList())
        }
        owner.refreshList("A")
        next()
        assertEquals(Phase.Ready, owner.state.listing)
        owner.refreshList("A")
        owner.select("B")
        next()
        next()
        assertEquals("B", owner.state.selected?.sessionId)
        assertEquals("B", repository.state.messages.single().text)
        assertTrue(tasks.isEmpty())
    }

    @Test
    fun lateAAfterBDoesNotPublishOrApply() {
        load()
        read = { intent ->
            if (intent.sessionId == "A") {
                owner.select("B")
                next() // B completes while A is already inside the reader.
            }
            success(intent, intent.sessionId)
        }
        owner.select("A")
        next()
        assertEquals(listOf("A", "B"), reads.map { it.sessionId })
        assertNotEquals(reads.first().fence, reads.last().fence)
        assertEquals(reads.last().fence, owner.state.selected)
        assertEquals(owner.state.selected, repository.state.sessionFence)
        assertEquals("B", repository.state.messages.single().text)
        assertEquals(Phase.Ready, owner.state.history)
    }

    @Test
    fun sameSessionRefreshSupersedesInFlightFailure() {
        load()
        read = { intent ->
            read = { success(it, "new") }
            owner.refreshHistory()
            next()
            SessionReadFailed(intent.fence, intent.operationToken, failure)
        }
        owner.select("A")
        next()
        assertEquals(reads.first().fence, reads.last().fence)
        assertNotEquals(reads.first().operationToken, reads.last().operationToken)
        assertEquals(Phase.Ready, owner.state.history)
        assertNull(repository.state.lastError)
        assertEquals("new", repository.state.messages.single().text)
    }

    @Test
    fun replacementAndListRemovalInvalidatePendingHistory() {
        load()
        read = {
            repository.replaceSession("A")
            success(it, "old generation")
        }
        owner.select("A")
        next()
        assertNull(owner.state.selected)
        assertTrue(repository.state.messages.isEmpty())
        read = {
            rows.clear()
            owner.refreshList()
            next()
            success(it, "removed")
        }
        owner.select("B")
        next()
        assertNull(owner.state.selected)
        assertEquals(Phase.Idle, owner.state.history)
        assertTrue(repository.state.messages.isEmpty())
    }

    @Test
    fun schedulingAndReaderFailureSettleAndAllowRetry() {
        reject = true
        owner.refreshList()
        assertEquals(Phase.Failed(failure.code), owner.state.listing)
        reject = false
        load()
        reject = true
        owner.select("A")
        assertEquals(Phase.Failed(failure.code), owner.state.history)
        assertEquals(failure.code, repository.state.lastError?.code)
        reject = false
        read = { SessionReadFailed(it.fence, it.operationToken, failure) }
        owner.refreshHistory()
        next()
        assertEquals(Phase.Failed(failure.code), owner.state.history)
        read = { success(it, null) }
        owner.refreshHistory()
        next()
        assertEquals(Phase.Empty, owner.state.history)
        assertNull(repository.state.lastError)
    }

    @Test
    fun closingDuringReadDropsCompletionAndQueuedList() {
        load()
        read = {
            owner.refreshList()
            owner.close()
            success(it, "late")
        }
        owner.select("A")
        next()
        next()
        owner.refreshList()
        assertTrue(owner.state.stopped)
        assertTrue(owner.state.catalog.rows.isEmpty())
        assertTrue(repository.state.messages.isEmpty())
        assertTrue(tasks.isEmpty())
    }

    @Test
    fun queuedReadDoesNotStartAfterRuntimeChange() {
        load()
        owner.select("A")
        live = false
        next()
        assertTrue(reads.isEmpty())
        assertTrue(owner.state.stopped)
        assertNull(owner.state.selected)
    }

    @Test
    fun runtimeReplacementBeforeApplyStopsBinding() {
        load()
        read = { live = false; success(it, "old runtime") }
        owner.select("A")
        next()
        assertTrue(owner.state.stopped)
        assertNull(owner.state.selected)
        assertTrue(owner.state.catalog.rows.isEmpty())
        assertTrue(repository.state.messages.isEmpty())
    }
}
