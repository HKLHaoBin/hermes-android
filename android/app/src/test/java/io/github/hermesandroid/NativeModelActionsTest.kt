package io.github.hermesandroid

import io.github.hermesandroid.NativeModelActions.Refused
import io.github.hermesandroid.NativeModelActions.State
import io.github.hermesandroid.NativeModelActions.Ticket
import io.github.hermesandroid.NativeModelExchange.Result as Wire
import io.github.hermesandroid.NativeModelPreferences.Outcome
import io.github.hermesandroid.NativeModelPreferences.Problem
import io.github.hermesandroid.NativeModelPreferences.Write
import io.github.hermesandroid.ui.ComposerState
import io.github.hermesandroid.ui.ConnectionState
import io.github.hermesandroid.ui.ConnectionStatus
import io.github.hermesandroid.ui.DefaultModelSucceeded
import io.github.hermesandroid.ui.HermesErrorCode
import io.github.hermesandroid.ui.HermesUiState
import io.github.hermesandroid.ui.InMemoryHermesUiRepository
import io.github.hermesandroid.ui.ModelInventoryState
import io.github.hermesandroid.ui.ModelOption
import io.github.hermesandroid.ui.ModelRef
import io.github.hermesandroid.ui.ModelSelectionSucceeded
import io.github.hermesandroid.ui.ReadSessionIntent
import io.github.hermesandroid.ui.SelectModelIntent
import io.github.hermesandroid.ui.SessionFence
import io.github.hermesandroid.ui.SessionState
import io.github.hermesandroid.ui.SessionStatus
import io.github.hermesandroid.ui.SetDefaultModelIntent
import io.github.hermesandroid.ui.SetThinkingLengthIntent
import io.github.hermesandroid.ui.ThinkingLength
import io.github.hermesandroid.ui.ThinkingLengthSucceeded
import java.util.concurrent.Executor
import java.util.concurrent.RejectedExecutionException
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test

class NativeModelActionsTest {
    private class Steps : Executor {
        val tasks = ArrayDeque<Runnable>()
        var reject = false
        override fun execute(command: Runnable) {
            if (reject) throw RejectedExecutionException()
            tasks.addLast(command)
        }
        fun step() = tasks.removeFirst().run()
    }

    private val worker = Steps()
    private val owner = Steps()
    private var onOwner = true
    private val fence = SessionFence("session", 1)
    private val a = ModelRef("shared", "a")
    private val b = ModelRef("shared", "b")
    private var catalog = ModelInventoryState(listOf(ModelOption(a), ModelOption(b)), a, b)
    private var live = HermesUiState(connection = ConnectionState(ConnectionStatus.CONNECTED),
        session = SessionState(fence, status = SessionStatus.READY), models = catalog)
    private val repository = InMemoryHermesUiRepository(live)
    private var current = true
    private var unavailable = false
    private var uncertain = false
    private var ignoreWrite = false
    private var effort = "high"
    private var missingEffort = false
    private var reads = 0
    private var writes = 0
    private val binding = Any()
    private val results = mutableListOf<Outcome<*>>()
    private val selection = SelectModelIntent(fence, "pick", b)
    private val default = SetDefaultModelIntent(fence, "default", a)
    private val thinking = SetThinkingLengthIntent(fence, "length", ThinkingLength.SHORT)

    private fun post(op: NativeModelExchange.Operation, change: () -> Unit): Wire {
        check(!onOwner)
        writes++
        if (uncertain) return Wire.Uncertain
        if (!ignoreWrite) change()
        return Wire.Decoded(binding, op, emptyMap<String, Any>())
    }

    private val preferences = NativeModelPreferences(
        readModels = {
            check(!onOwner)
            reads++
            NativeModelReadResult.Loaded(it.fence, it.operationToken, catalog)
        },
        updateSession = { op, _, model -> post(op) { catalog = catalog.copy(currentModel = model) } },
        updateDefault = { op, model -> post(op) { catalog = catalog.copy(defaultModel = model) } },
        readEffort = { op, _ ->
            check(!onOwner)
            if (missingEffort) Wire.ReadFailed else Wire.Decoded(binding, op, mapOf(
                "supports_reasoning_effort" to true, "supported_efforts" to listOf("low", "high"),
                "reasoning_effort" to effort))
        },
        writeEffort = { op, _, value -> post(op) { effort = value } },
        owns = { reply, op -> reply.owner === binding && reply.operation === op },
        runtimeCurrent = { current }, onWorker = { !onOwner },
    )
    private val queue = NativeActionQueue(worker, owner, { onOwner }, { live.sessionFence })
    private val actions = NativeModelActions(preferences, queue, repository, { live },
        { unavailable && it == b }, { current }, { onOwner })

    private fun record(ticket: Ticket, outcome: Outcome<*>) {
        check(onOwner && ticket.state == State.COMPLETED)
        results.add(outcome)
    }
    private fun work() {
        onOwner = false
        try { worker.step() } finally { onOwner = true }
    }
    private fun finish() {
        work()
        owner.step()
    }

    @Test fun selectionOnlyPublishesAfterOwnerDeliveryAndSerializesAllKinds() {
        val ticket = actions.selectModel(selection, a, ::record) as Ticket
        assertEquals(State.PENDING, ticket.state)
        assertEquals(0, reads)
        assertEquals(NativeActionQueue.Refusal.BUSY, (actions.setDefaultModel(default, ::record) as Refused).reason)
        work()
        assertEquals(1, writes)
        assertEquals(a, repository.state.models.currentModel)
        assertTrue(actions.busy())
        assertTrue(results.isEmpty())
        owner.step()
        assertEquals(Write.CONFIRMED, results.single().write)
        assertEquals(ModelSelectionSucceeded(fence, selection.operationToken, b), results.single().result)
        assertEquals(b, repository.state.models.currentModel)
        assertFalse(actions.busy())
    }

    @Test fun defaultAndThinkingVerifyDistinctChoices() {
        actions.setDefaultModel(default, ::record)
        finish()
        assertEquals(DefaultModelSucceeded(fence, default.operationToken, a, a), results.single().result)
        assertEquals(a, repository.state.models.defaultModel)
        live = repository.state
        actions.setThinkingLength(thinking, a, ::record)
        finish()
        assertEquals(ThinkingLengthSucceeded(fence, thinking.operationToken, ThinkingLength.SHORT), results.last().result)
        assertEquals(ThinkingLength.SHORT, repository.state.models.thinkingLength)
        assertTrue(results.all { it.write == Write.CONFIRMED })
    }

    @Test fun inventoryAndDiagnosticsStayOutsideHistory() {
        val before = repository.state
        val read = ReadSessionIntent(fence, "read")
        assertTrue(repository.begin(read)) // a real history owner must not be displaced
        actions.refresh(read, a, ::record)
        finish()
        val first = results.single()
        assertSame(first.projection?.inventory, (first.result as NativeModelReadResult.Loaded).models)
        assertEquals(setOf(ThinkingLength.SHORT, ThinkingLength.LONG), first.projection?.choices)
        assertEquals(NativeReasoningOptions.Current.Known(ThinkingLength.LONG), first.projection?.current)
        missingEffort = true
        actions.refresh(ReadSessionIntent(fence, "partial"), a, ::record)
        finish()
        assertEquals(Problem.UNKNOWN, results.last().problem)
        assertTrue(results.last().result is NativeModelReadResult.Loaded)
        assertNull(results.last().projection)
        assertSame(before, repository.state)
        assertFalse(repository.begin(read))
        assertEquals(0, writes)
    }

    @Test fun wrongProviderReadbackIsUnconfirmedNotSuccess() {
        ignoreWrite = true
        actions.selectModel(selection, a, ::record)
        finish()
        assertEquals(Problem.MISMATCH, results.single().problem)
        assertEquals(Write.UNCONFIRMED, results.single().write)
        assertEquals(a, repository.state.models.currentModel)
        actions.setDefaultModel(default, ::record)
        finish()
        assertEquals(Problem.REFRESH_REQUIRED, results.last().problem)
        assertEquals(1, writes)
    }

    @Test fun providerAndSendingRejectWithoutIo() {
        unavailable = true
        actions.selectModel(selection, a, ::record)
        finish()
        assertEquals(Problem.CONFIGURATION, results.single().problem)
        assertEquals(HermesErrorCode.PROVIDER_UNAVAILABLE, repository.state.lastError?.code)
        live = live.copy(composer = ComposerState(isSending = true))
        assertTrue(actions.setDefaultModel(default, ::record) is Refused)
        assertTrue(worker.tasks.isEmpty())
        assertEquals(0, reads)
        assertEquals(0, writes)
    }

    @Test fun staleSelectionAndReplacedRuntimeCannotPublish() {
        val first = actions.setThinkingLength(thinking, a, ::record) as Ticket
        live = live.copy(models = catalog.copy(currentModel = b))
        finish()
        assertEquals(State.STALE, first.state)
        assertEquals(0, writes)
        live = repository.state
        val second = actions.selectModel(selection, a, ::record) as Ticket
        work()
        current = false
        owner.step()
        assertEquals(State.STALE, second.state)
        assertEquals(a, repository.state.models.currentModel)
        assertTrue(results.isEmpty())
    }

    @Test fun latePostCannotReachNextGeneration() {
        val ticket = actions.selectModel(selection, a, ::record) as Ticket
        work()
        repository.replaceSession(fence.sessionId)
        live = repository.state
        owner.step()
        actions.settle()
        assertEquals(State.STALE, ticket.state)
        assertEquals(a, repository.state.models.currentModel)
        assertTrue(results.isEmpty())
    }

    @Test fun uncertainWriteCannotReplayEvenAfterReconciliation() {
        uncertain = true
        actions.selectModel(selection, a, ::record)
        finish()
        assertEquals(Write.UNCERTAIN, results.single().write)
        actions.refresh(ReadSessionIntent(fence, "reconcile"), a, ::record)
        finish()
        uncertain = false
        actions.selectModel(selection, a, ::record)
        finish()
        assertEquals(Problem.STALE_SESSION, results.last().problem)
        assertEquals(1, writes)
    }

    @Test fun rejectedWorkerAndLostOwnerPostSettleDifferently() {
        worker.reject = true
        actions.setDefaultModel(default, ::record)
        assertTrue(results.isEmpty())
        owner.step()
        assertEquals(Problem.NOT_DISPATCHED, results.single().problem)
        assertEquals(Write.NONE, results.single().write)
        worker.reject = false
        owner.reject = true
        val ticket = actions.selectModel(selection, a, ::record) as Ticket
        work()
        actions.settle()
        assertEquals(State.LOST, ticket.state)
        assertEquals(Write.CONFIRMED, ticket.write)
        assertEquals(a, repository.state.models.currentModel)
        assertTrue(actions.setThinkingLength(thinking, a, ::record) is Refused)
        assertEquals(1, writes)
        assertEquals(1, results.size)
    }

    @Test fun invalidateExactTicketAndCloseSuppressQueuedAndPostedCallbacks() {
        val first = actions.selectModel(selection, a, ::record) as Ticket
        actions.invalidate(first)
        finish()
        assertEquals(State.STALE, first.state)
        assertEquals(0, writes)
        val next = actions.setDefaultModel(default, ::record) as Ticket
        actions.invalidate(first)
        work()
        actions.close()
        actions.close()
        owner.step()
        assertEquals(1, writes)
        assertEquals(State.CLOSED, next.state)
        assertEquals(b, repository.state.models.defaultModel)
        assertEquals(NativeActionQueue.Refusal.CLOSED, (actions.selectModel(selection, a, ::record) as Refused).reason)
        assertTrue(results.isEmpty())
    }
}
