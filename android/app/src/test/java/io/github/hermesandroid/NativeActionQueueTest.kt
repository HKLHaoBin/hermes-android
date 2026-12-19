package io.github.hermesandroid

import io.github.hermesandroid.NativeActionQueue.Admission
import io.github.hermesandroid.NativeActionQueue.Outcome
import io.github.hermesandroid.NativeActionQueue.Refusal
import io.github.hermesandroid.NativeActionQueue.Status
import io.github.hermesandroid.NativeActionQueue.Ticket
import io.github.hermesandroid.ui.ApplyResult
import io.github.hermesandroid.ui.DefaultModelSucceeded
import io.github.hermesandroid.ui.HermesFeatureResult
import io.github.hermesandroid.ui.InMemoryHermesUiRepository
import io.github.hermesandroid.ui.ModelRef
import io.github.hermesandroid.ui.ModelSelectionSucceeded
import io.github.hermesandroid.ui.SelectModelIntent
import io.github.hermesandroid.ui.SendMessageIntent
import io.github.hermesandroid.ui.SessionFence
import java.util.concurrent.Executor
import java.util.concurrent.RejectedExecutionException
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test

class NativeActionQueueTest {
    private class Steps : Executor {
        val pending = ArrayDeque<Runnable>()
        var reject = false
        override fun execute(command: Runnable) {
            if (reject) throw RejectedExecutionException()
            pending.addLast(command)
        }
        fun step() = pending.removeFirst().run()
    }

    private val worker = Steps()
    private val owner = Steps()
    private var onOwner = true
    private val repository = InMemoryHermesUiRepository()
    private val fence = repository.replaceSession("session")
    private val intent = SelectModelIntent(fence, "selection", ModelRef("choice"))
    private var live: SessionFence? = fence
    private val queue = NativeActionQueue(worker, owner, { onOwner }, { live })
    private val events = mutableListOf<String>()
    private val outcomes = mutableListOf<Outcome<HermesFeatureResult>>()

    private fun runWorker() {
        onOwner = false
        try { worker.step() } finally { onOwner = true }
    }

    private fun success(request: SelectModelIntent) =
        ModelSelectionSucceeded(request.fence, request.operationToken, request.model)

    private fun submit(
        request: SelectModelIntent = intent,
        begin: (SelectModelIntent) -> Boolean = { true },
        task: (SelectModelIntent) -> HermesFeatureResult = ::success,
    ): Admission = queue.submit(request, {
        events.add("begin:$onOwner")
        begin(it)
    }, {
        events.add("work:$onOwner")
        task(it)
    }) {
        events.add("complete:$onOwner")
        outcomes.add(it)
    }

    @Test fun admissionIsNotCompletionAndOnlyOwnerApplies() {
        val ticket = queue.submit(intent, repository::begin, ::success) { result ->
            assertTrue(onOwner)
            assertTrue(result is Outcome.Returned)
            if (result is Outcome.Returned) assertEquals(ApplyResult.APPLIED, repository.apply(result.value))
        } as Ticket
        assertFalse(ticket.started)
        assertEquals(Status.PENDING, ticket.status)
        assertTrue(owner.pending.isEmpty())
        assertNull(repository.state.models.currentModel)
        runWorker()
        assertTrue(ticket.started)
        assertNull(repository.state.models.currentModel)
        owner.step()
        assertEquals(intent.model, repository.state.models.currentModel)
        assertEquals(Status.DELIVERED, ticket.status)
        assertTrue(owner.pending.isEmpty())
    }

    @Test fun duplicateBlockedThroughOwnerDeliveryAndSlotReleasedOnce() {
        val first = submit() as Ticket
        assertSame(Refusal.DUPLICATE, submit())
        assertEquals(listOf("begin:true"), events)
        runWorker()
        assertSame(Refusal.DUPLICATE, submit())
        assertSame(Refusal.BUSY, submit(intent.copy(operationToken = "next")))
        assertTrue(outcomes.isEmpty())
        owner.step()
        assertEquals(listOf("begin:true", "work:false", "complete:true"), events)
        assertEquals(success(intent), (outcomes.single() as Outcome.Returned<*>).value)
        assertEquals(Status.DELIVERED, first.status)
        assertTrue(submit() is Ticket)
    }

    @Test fun unavailableStaleAndDeniedDoNotDispatch() {
        live = null
        assertSame(Refusal.UNAVAILABLE, submit())
        live = fence.copy(generation = fence.generation + 1)
        assertSame(Refusal.STALE, submit())
        live = fence
        assertSame(Refusal.DENIED, submit(begin = { false }))
        assertEquals(listOf("begin:true"), events)
        assertTrue(worker.pending.isEmpty())
        assertTrue(owner.pending.isEmpty())
    }

    @Test fun replacedGenerationBeforeWorkAndAfterPostCannotPublish() {
        val queued = submit() as Ticket
        live = repository.replaceSession(fence.sessionId)
        runWorker()
        assertFalse(queued.started)
        assertEquals(Status.STALE, queued.status)
        val posted = submit(intent.copy(fence = checkNotNull(live))) as Ticket
        runWorker()
        live = repository.replaceSession(fence.sessionId)
        owner.step()
        assertEquals(Status.STALE, posted.status)
        assertTrue(outcomes.isEmpty())
    }

    @Test fun invalidatedPostCannotRetireSameTokenSuccessor() {
        val old = submit() as Ticket
        runWorker()
        queue.invalidate(old)
        val next = submit() as Ticket
        runWorker()
        owner.step()
        queue.invalidate(old)
        assertEquals(Status.INVALIDATED, old.status)
        assertEquals(Status.PENDING, next.status)
        assertTrue(outcomes.isEmpty())
        owner.step()
        assertEquals(Status.DELIVERED, next.status)
        assertEquals(1, outcomes.size)
    }

    @Test fun workerRefusalAfterBeginPostsOneFailure() {
        worker.reject = true
        val ticket = submit() as Ticket
        assertTrue(ticket.workerRejected)
        assertFalse(ticket.started)
        assertTrue(outcomes.isEmpty())
        owner.step()
        assertSame(Outcome.WorkerRejected, outcomes.single())
        assertEquals(listOf("begin:true", "complete:true"), events)
        assertEquals(Status.DELIVERED, ticket.status)
    }

    @Test fun postRefusalIsObservableWithoutWorkerFallback() {
        owner.reject = true
        val started = submit() as Ticket
        val signals = mutableListOf<Boolean>()
        queue.observePostRejection(started) { signals.add(onOwner) }
        runWorker()
        assertEquals(listOf(false), signals)
        assertEquals(Status.POST_REJECTED, started.status)
        assertTrue(started.started)
        worker.reject = true
        val refused = submit() as Ticket
        assertEquals(Status.POST_REJECTED, refused.status)
        queue.observePostRejection(refused) { signals.add(onOwner) }
        assertEquals(listOf(false, true), signals)
        assertTrue(refused.workerRejected)
        assertFalse(refused.started)
        assertTrue(outcomes.isEmpty())
        assertTrue(owner.pending.isEmpty())
    }

    @Test fun thrownWorkDoesNotReplayOrReportSuccess() {
        val ticket = submit { error("synthetic failure") } as Ticket
        runWorker()
        assertTrue(outcomes.isEmpty())
        owner.step()
        assertSame(Outcome.TaskFailed, outcomes.single())
        assertEquals(Status.DELIVERED, ticket.status)
        assertTrue(worker.pending.isEmpty())
        assertEquals(listOf("begin:true", "work:false", "complete:true"), events)
    }

    @Test fun wrongFamilyTokenOrFenceNeverReachesApply() {
        val replies = listOf(
            DefaultModelSucceeded(fence, intent.operationToken, intent.model, intent.model),
            success(intent).copy(operationToken = "other"),
            success(intent).copy(fence = fence.copy(generation = fence.generation + 1)),
        )
        for (reply in replies) {
            submit { reply }
            runWorker()
            owner.step()
        }
        assertEquals(replies.size, outcomes.size)
        assertTrue(outcomes.all { it === Outcome.Mismatched })
    }

    @Test fun closeDropsQueuedWorkAndPostedDelivery() {
        val posted = submit() as Ticket
        runWorker()
        val send = SendMessageIntent(fence, "send", "fixture")
        val queued = queue.submitTurn(send, { true }, { error("must not run") }) {
            error("must not publish")
        } as Ticket
        queue.close()
        queue.close()
        runWorker()
        owner.step()
        assertFalse(queued.started)
        assertEquals(Status.CLOSED, queued.status)
        assertEquals(Status.CLOSED, posted.status)
        assertTrue(outcomes.isEmpty())
        assertTrue(owner.pending.isEmpty())
        assertSame(Refusal.CLOSED, submit())
    }

    @Test fun stopReceiptCannotCompleteSendEvenWithMatchingToken() {
        val send = SendMessageIntent(fence, "turn", "fixture")
        val wrong = NativeTurnExchange.Receipt(fence, send.operationToken, NativeTurnExchange.StopAcknowledged)
        var received: Outcome<NativeTurnExchange.Receipt>? = null
        queue.submitTurn(send, { true }, { wrong }) { received = it }
        runWorker()
        owner.step()
        assertSame(Outcome.Mismatched, received)
    }

    @Test fun receiptIsHandedToTurnOwnerWithoutFinalizingSend() {
        val send = SendMessageIntent(fence, "turn", "fixture")
        val receipt = NativeTurnExchange.Receipt(fence, send.operationToken, NativeTurnExchange.Uncertain)
        var received: NativeTurnExchange.Receipt? = null
        queue.submitTurn(send, repository::begin, { receipt }) {
            if (it is Outcome.Returned) received = it.value
        }
        runWorker()
        assertNull(received)
        owner.step()
        assertSame(receipt, received)
        assertTrue(repository.state.composer.isSending)
        assertTrue(repository.state.messages.isEmpty())
    }
}
