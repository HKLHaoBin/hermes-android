package io.github.hermesandroid

import io.github.hermesandroid.ui.ApplyResult
import io.github.hermesandroid.ui.AttachmentOperationBinding
import io.github.hermesandroid.ui.ComposerState
import io.github.hermesandroid.ui.HermesErrorCode
import io.github.hermesandroid.ui.HermesFeatureError
import io.github.hermesandroid.ui.HermesUiState
import io.github.hermesandroid.ui.InMemoryHermesUiRepository
import io.github.hermesandroid.ui.MessageRole
import io.github.hermesandroid.ui.MessageState
import io.github.hermesandroid.ui.MessageStatus
import io.github.hermesandroid.ui.ModelRef
import io.github.hermesandroid.ui.ModelSelectionSucceeded
import io.github.hermesandroid.ui.NativeTurn
import io.github.hermesandroid.ui.NativeTurnEvent
import io.github.hermesandroid.ui.NativeTurnOwner
import io.github.hermesandroid.ui.ReadSessionIntent
import io.github.hermesandroid.ui.SelectModelIntent
import io.github.hermesandroid.ui.SendFailed
import io.github.hermesandroid.ui.SendMessageIntent
import io.github.hermesandroid.ui.SendSucceeded
import io.github.hermesandroid.ui.SessionFence
import io.github.hermesandroid.ui.SessionReadFailed
import io.github.hermesandroid.ui.SessionReadSnapshot
import io.github.hermesandroid.ui.SessionReadSucceeded
import io.github.hermesandroid.ui.SessionState
import io.github.hermesandroid.ui.SessionStatus
import io.github.hermesandroid.ui.StopFailed
import io.github.hermesandroid.ui.StopIntent
import io.github.hermesandroid.ui.StopSucceeded
import io.github.hermesandroid.ui.WorkspaceState
import java.util.concurrent.ConcurrentLinkedQueue
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test

class NativeTurnProjectionTest {
    private class Fixture(retainedDraft: String? = null) {
        val fence = SessionFence("session", 3L)
        val intent = SendMessageIntent(fence, "send", "question")
        val owner = NativeTurnOwner(fence, intent.operationToken, "local")
        val admission = NativeTurnExchange.Admission(owner, "reader")
        val history = MessageState("old", MessageRole.ASSISTANT, "previous", MessageStatus.STREAMING)
        val repo = InMemoryHermesUiRepository(HermesUiState(
            session = SessionState(fence), messages = listOf(history), composer = ComposerState(retainedDraft ?: intent.text),
        ))
        val lane = ConcurrentLinkedQueue<() -> Unit>()
        var live = true
        var sameEdit = true
        var changes = 0
        var closes = 0
        lateinit var reduced: NativeTurn
        lateinit var offer: (NativeTurn) -> Unit

        fun bind(
            send: SendMessageIntent = intent,
            failImmediately: Boolean = false,
            source: NativeTurnExchange.Admission = admission,
        ): NativeTurnProjection? {
            val reader = NativeTurnProjection.Reader({ initial, callback ->
                assertFalse(Thread.holdsLock(repo))
                reduced = initial
                offer = callback
                if (failImmediately) emit(NativeTurnEvent.Failed)
            }, {
                assertFalse(Thread.holdsLock(repo))
                closes++
            })
            return NativeTurnProjection.bind(repo, send, source, reader, { live }, { sameEdit },
                { lane.add(it) }, { changes++ })
        }

        fun start(): NativeTurnProjection {
            assertTrue(repo.begin(intent))
            return requireNotNull(bind())
        }

        fun emit(event: NativeTurnEvent) {
            reduced = reduced.reduce(owner, event)
            offer(reduced)
        }

        fun drain() {
            while (true) (lane.poll() ?: return).invoke()
        }
    }

    @Test fun onePairUntilDefinitiveCompletion() = with(Fixture()) {
        start()
        val ids = repo.state.messages.map { it.id }
        assertEquals(3, ids.toSet().size)
        assertEquals(MessageRole.USER, repo.state.messages[1].role)
        assertEquals(intent.text, repo.state.messages[1].text)
        assertEquals(MessageRole.ASSISTANT, repo.state.messages.last().role)
        assertTrue(repo.state.composer.isSending)
        assertEquals(intent.text, repo.state.composer.draftText)
        assertEquals(ApplyResult.REJECTED, repo.apply(SendSucceeded(fence, "send", history)))
        emit(NativeTurnEvent.Delta(0, "a"))
        emit(NativeTurnEvent.Delta(1, "b"))
        assertEquals(1, lane.size)
        drain()
        assertEquals("ab", repo.state.messages.last().text)
        repeat(2) {
            emit(NativeTurnEvent.Done("ab"))
            drain()
            assertEquals(MessageStatus.STREAMING, repo.state.messages.last().status)
            assertTrue(repo.state.composer.isSending)
            assertEquals("send", repo.state.composer.activeOperationToken)
            assertEquals(intent.text, repo.state.composer.draftText)
        }
        val late = reduced.reduce(owner, NativeTurnEvent.Failed)
        emit(NativeTurnEvent.Completed("ab"))
        offer(late)
        drain()
        val settled = repo.state
        assertEquals(ids, settled.messages.map { it.id })
        assertSame(history, settled.messages.first())
        assertEquals("ab", settled.messages.last().text)
        assertEquals(MessageStatus.COMPLETE, settled.messages.last().status)
        assertEquals(SessionStatus.READY, settled.session?.status)
        assertEquals(ComposerState(), settled.composer)
        offer(reduced)
        offer(late)
        drain()
        assertSame(settled, repo.state)
        assertEquals(1, closes)
        assertEquals(4, changes)
    }

    @Test fun defaultTargetStopUsesOnlyTheExactAdmittedRequest() = with(Fixture()) {
        val binding = start()
        val previous = StopIntent(fence, "previous")
        assertTrue(repo.begin(previous))
        val stop = StopIntent(fence, "stop")
        assertTrue(repo.begin(stop))
        val running = repo.state
        assertEquals(SessionStatus.RUNNING, running.session?.status)
        val mismatch = StopIntent(fence, "wrong", "other-send")
        assertFalse(repo.begin(mismatch))
        binding.stopUncertain(mismatch)
        binding.stopUncertain(previous)
        binding.stopUncertain(stop.copy())
        assertEquals(ApplyResult.REJECTED, repo.apply(StopSucceeded(fence, "stop", true)))
        assertSame(running, repo.state)

        binding.stopUncertain(stop)
        assertEquals(SessionStatus.STOPPING, repo.state.session?.status)
        assertTrue(repo.state.composer.isSending)
        assertEquals(intent.operationToken, repo.state.composer.activeOperationToken)
        assertEquals(intent.text, repo.state.composer.draftText)
        binding.close()
    }

    @Test fun uncertainStopSticksUntilMatchingEnd() {
        for (event in listOf(NativeTurnEvent.Interrupted, NativeTurnEvent.Failed, NativeTurnEvent.Completed())) {
            with(Fixture()) {
                val binding = start()
                val stop = StopIntent(fence, "stop", "send")
                assertTrue(repo.begin(stop))
                binding.stopUncertain(stop.copy())
                assertEquals(SessionStatus.RUNNING, repo.state.session?.status)
                binding.stopUncertain(stop)
                assertEquals(ApplyResult.REJECTED, repo.apply(StopSucceeded(fence, "stop", true)))
                emit(NativeTurnEvent.Delta(0, "partial"))
                drain()
                emit(NativeTurnEvent.Done())
                drain()
                assertEquals(SessionStatus.STOPPING, repo.state.session?.status)
                assertTrue(repo.state.composer.isSending)
                assertEquals(intent.text, repo.state.composer.draftText)
                val late = reduced.reduce(owner, NativeTurnEvent.Completed())
                emit(event)
                drain()
                val settled = repo.state
                offer(late)
                binding.stopUncertain(stop)
                drain()
                assertSame(settled, repo.state)
                assertEquals(reduced.assistant, settled.messages.last())
                assertEquals("partial", settled.messages.last().text)
                assertEquals(reduced.sessionStatus, settled.session?.status)
                assertFalse(settled.composer.isSending)
                assertNull(settled.composer.activeOperationToken)
                assertEquals(if (event is NativeTurnEvent.Completed) "" else intent.text, settled.composer.draftText)
                assertSame(history, settled.messages.first())
                assertTrue(repo.begin(intent.copy()))
                assertTrue(repo.begin(stop.copy()))
            }
        }
    }

    @Test fun rejectedSubscriptionPublishesFailureOnOwnerOnly() = with(Fixture()) {
        assertTrue(repo.begin(intent))
        requireNotNull(bind(failImmediately = true))
        assertTrue(repo.state.composer.isSending)
        drain()
        assertEquals(MessageStatus.FAILED, repo.state.messages.last().status)
        assertEquals(SessionStatus.ERROR, repo.state.session?.status)
        assertEquals(intent.text, repo.state.composer.draftText)
        assertEquals(1, closes)
    }

    @Test fun admissionAndSnapshotIdentityAreExact() = with(Fixture()) {
        assertNull(bind())
        assertTrue(repo.begin(intent))
        assertNull(bind(intent.copy()))
        val binding = requireNotNull(bind())
        assertNull(bind())
        val before = repo.state
        for (foreign in listOf(owner.copy(streamOwner = "other"), owner.copy(operationToken = "other"),
            owner.copy(fence = fence.copy(generation = 4L)))) {
            offer(NativeTurn.pending(foreign, reduced.assistant.id).reduce(foreign, NativeTurnEvent.Completed()))
        }
        offer(NativeTurn.pending(owner, "wrong-row").reduce(owner, NativeTurnEvent.Completed()))
        drain()
        assertSame(before, repo.state)
        emit(NativeTurnEvent.Completed())
        live = false
        drain()
        assertSame(before, repo.state)
        assertEquals(0, changes)
        binding.close()
        live = true
        assertNull(bind())
    }

    @Test fun delayedCompletionAfterReplacementOrCloseCannotRetireSuccessor() {
        for (mode in listOf("session", "operation", "close")) with(Fixture()) {
            val binding = start()
            emit(NativeTurnEvent.Completed("late"))
            when (mode) {
                "session" -> repo.replaceSession(fence.sessionId)
                "operation" -> {
                    assertTrue(repo.begin(intent.copy(operationToken = "next")))
                    assertTrue(repo.begin(intent))
                }
                else -> binding.close()
            }
            val before = repo.state
            drain()
            binding.close()
            assertSame(before, repo.state)
            assertEquals(0, changes)
            assertEquals(1, closes)
        }
    }

    @Test fun oldStopCannotFollowReusedSendTokenAfterClose() = with(Fixture()) {
        val original = start()
        val oldStop = StopIntent(fence, "stop", intent.operationToken)
        assertTrue(repo.begin(oldStop))
        original.close()
        assertStopRetiredOnReuse(oldStop)
    }

    @Test fun replacementRetiresStopBeforeBindAndAfterDetach() {
        for (detached in listOf(false, true)) with(Fixture()) {
            if (detached) start().close() else assertTrue(repo.begin(intent))
            val oldStop = StopIntent(fence, "stop", intent.operationToken)
            assertTrue(repo.begin(oldStop))
            assertStopRetiredOnReuse(oldStop)
        }
    }

    @Test fun failedPreBindSendCannotPassStopToImmediateRetry() = with(Fixture()) {
        assertTrue(repo.begin(intent))
        val oldStop = StopIntent(fence, "stop", intent.operationToken)
        assertTrue(repo.begin(oldStop))
        val error = HermesFeatureError(HermesErrorCode.FAILED, "send failed")
        assertEquals(ApplyResult.APPLIED, repo.apply(SendFailed(fence, intent.operationToken, error)))
        assertNull(repo.state.composer.activeOperationToken)
        assertFalse(repo.state.composer.isSending)
        assertEquals(intent.text, repo.state.composer.draftText)
        assertSuccessorOwnsStop(oldStop)
    }

    @Test fun reusedStopBeforeRetryBindRejectsAllGenericOutcomes() = with(Fixture()) {
        assertTrue(repo.begin(intent))
        val oldStop = StopIntent(fence, "stop", intent.operationToken)
        assertTrue(repo.begin(oldStop))
        val error = HermesFeatureError(HermesErrorCode.FAILED, "previous request failed")
        assertEquals(ApplyResult.APPLIED, repo.apply(SendFailed(fence, intent.operationToken, error)))

        val retry = intent.copy(text = "retry")
        assertTrue(repo.begin(retry))
        val currentStop = oldStop.copy()
        assertTrue(repo.begin(currentStop))
        val stale = listOf(
            StopSucceeded(fence, oldStop.operationToken, stopped = true),
            StopFailed(fence, oldStop.operationToken, error),
            StopSucceeded(fence, oldStop.operationToken, stopped = false),
        )
        fun rejectStaleResults() {
            val pending = repo.state
            for (result in stale) {
                assertEquals(ApplyResult.REJECTED, repo.apply(result))
                assertSame(pending, repo.state)
            }
            assertTrue(repo.state.composer.isSending)
            assertEquals(retry.operationToken, repo.state.composer.activeOperationToken)
        }
        rejectStaleResults()
        val fresh = NativeTurnExchange.Admission(owner.copy(streamOwner = "retry"), "retry-reader")
        val successor = requireNotNull(bind(retry, source = fresh))
        rejectStaleResults()
        successor.stopUncertain(oldStop)
        assertEquals(SessionStatus.RUNNING, repo.state.session?.status)
        successor.stopUncertain(currentStop)
        assertEquals(SessionStatus.STOPPING, repo.state.session?.status)
        successor.close()
    }

    @Test fun unrelatedStopSettlesWithoutForgettingAnOutstandingToken() = with(Fixture()) {
        assertTrue(repo.begin(intent))
        val first = StopIntent(fence, "first", intent.operationToken)
        assertTrue(repo.begin(first))
        val next = intent.copy(operationToken = "next")
        assertTrue(repo.begin(next))
        assertTrue(repo.begin(StopIntent(fence, "unique", next.operationToken)))
        assertEquals(ApplyResult.APPLIED, repo.apply(StopSucceeded(fence, "unique", stopped = true)))
        assertFalse(repo.state.composer.isSending)
        assertTrue(repo.begin(intent.copy()))
        assertTrue(repo.begin(first.copy()))
        val pending = repo.state
        assertEquals(ApplyResult.REJECTED, repo.apply(StopSucceeded(fence, "first", stopped = true)))
        assertSame(pending, repo.state)

        val rotated = repo.replaceSession(fence.sessionId)
        assertTrue(repo.begin(intent.copy(fence = rotated)))
        assertTrue(repo.begin(first.copy(fence = rotated)))
        assertEquals(ApplyResult.STALE_SESSION, repo.apply(StopSucceeded(fence, "first", stopped = true)))
        assertEquals(ApplyResult.APPLIED, repo.apply(StopSucceeded(rotated, "first", stopped = true)))
    }

    @Test fun freshThirtyThirdCollidingStopSettlesBeforeReplacement() {
        for (stopped in listOf(true, false, null)) with(Fixture()) {
            assertTrue(repo.begin(intent))
            // Distinct tokens with the same low hash byte as stop-A.
            fun token(index: Int) = "stop-" + ('A'.code + (index shl 8)).toChar()
            repeat(32) { assertTrue(repo.begin(StopIntent(fence, token(it), intent.operationToken))) }
            val fresh = token(32)
            val failure = HermesFeatureError(HermesErrorCode.FAILED, "stop failed")
            val result = if (stopped == null) StopFailed(fence, fresh, failure)
                else StopSucceeded(fence, fresh, stopped)
            assertTrue(repo.begin(StopIntent(fence, fresh, intent.operationToken)))
            assertEquals(ApplyResult.APPLIED, repo.apply(result))
            assertEquals(ApplyResult.REJECTED, repo.apply(result))
            if (stopped == true) {
                assertFalse(repo.state.composer.isSending)
                assertNull(repo.state.composer.activeOperationToken)
                assertTrue(repo.begin(intent.copy()))
            } else {
                assertTrue(repo.state.composer.isSending)
                assertEquals(intent.operationToken, repo.state.composer.activeOperationToken)
                assertEquals(if (stopped == null) failure else null, repo.state.lastError)
                assertFalse(repo.begin(intent.copy()))
            }
        }
    }

    @Test fun fullStopHistoryRejectsOnlyNewTokensWithoutDisplacingCurrentOwner() = with(Fixture()) {
        assertTrue(repo.begin(intent))
        val first = StopIntent(fence, "stop-0", intent.operationToken)
        repeat(8192) { assertTrue(repo.begin(first.copy(operationToken = "stop-$it"))) }
        val overflow = first.copy(operationToken = "overflow")
        val pending = repo.state
        assertFalse(repo.begin(overflow))
        assertSame(pending, repo.state)
        assertEquals(ApplyResult.REJECTED, repo.apply(StopSucceeded(fence, "overflow", stopped = true)))
        assertEquals(ApplyResult.APPLIED, repo.apply(StopSucceeded(fence, "stop-8191", stopped = false)))
        assertTrue(repo.begin(overflow))
        assertEquals(ApplyResult.APPLIED, repo.apply(StopSucceeded(fence, "overflow", stopped = false)))
        assertTrue(repo.begin(first.copy(operationToken = "refill")))
        val reused = first.copy()
        assertTrue(repo.begin(reused))
        assertFalse(repo.begin(overflow.copy()))
        assertEquals(ApplyResult.REJECTED, repo.apply(StopSucceeded(fence, first.operationToken, stopped = true)))
        val binding = requireNotNull(bind())
        binding.stopUncertain(first)
        assertEquals(SessionStatus.RUNNING, repo.state.session?.status)
        binding.stopUncertain(reused)
        assertEquals(SessionStatus.STOPPING, repo.state.session?.status)
        binding.close()
    }

    @Test fun fullStopBucketDoesNotEvictAnOlderRequestOrBlockOtherBuckets() = with(Fixture()) {
        assertTrue(repo.begin(intent))
        val first = StopIntent(fence, "stop-A", intent.operationToken)
        assertTrue(repo.begin(first))
        // Vary only the high bits of the last character to fill the same bucket.
        for (index in 1..32) {
            val suffix = ('A'.code + (index shl 8)).toChar()
            assertTrue(repo.begin(first.copy(operationToken = "stop-$suffix")))
        }
        assertTrue(repo.begin(first.copy(operationToken = "stop-B")))
        assertEquals(ApplyResult.APPLIED, repo.apply(StopSucceeded(fence, "stop-B", stopped = false)))
        val current = first.copy()
        assertTrue(repo.begin(current))
        val before = repo.state
        assertEquals(ApplyResult.REJECTED, repo.apply(StopSucceeded(fence, first.operationToken, stopped = true)))
        assertSame(before, repo.state)
        val binding = requireNotNull(bind())
        binding.stopUncertain(current)
        assertEquals(SessionStatus.STOPPING, repo.state.session?.status)
        binding.close()
    }

    @Test fun rejectedReplacementPreservesPreBindStop() = with(Fixture()) {
        assertTrue(repo.begin(intent))
        val stop = StopIntent(fence, "stop", intent.operationToken)
        assertTrue(repo.begin(stop))
        assertFalse(repo.begin(intent.copy(text = "duplicate")))
        assertFalse(repo.begin(intent.copy(fence = fence.copy(generation = 4L), operationToken = "other")))
        val current = requireNotNull(bind())
        current.stopUncertain(stop)
        assertEquals(SessionStatus.STOPPING, repo.state.session?.status)
        current.close()
    }

    private fun Fixture.assertStopRetiredOnReuse(oldStop: StopIntent) {
        assertTrue(repo.begin(intent.copy(operationToken = "middle")))
        assertSuccessorOwnsStop(oldStop)
    }

    private fun Fixture.assertSuccessorOwnsStop(oldStop: StopIntent) {
        val reused = intent.copy(text = "successor")
        assertTrue(repo.begin(reused))
        val fresh = NativeTurnExchange.Admission(owner.copy(streamOwner = "next"), "next-reader")
        val successor = requireNotNull(bind(reused, source = fresh))
        val before = repo.state
        successor.stopUncertain(oldStop)
        assertSame(before, repo.state)
        assertEquals(SessionStatus.RUNNING, repo.state.session?.status)
        val currentStop = oldStop.copy()
        assertTrue(repo.begin(currentStop))
        val pending = repo.state
        val staleError = HermesFeatureError(HermesErrorCode.FAILED, "previous stop failed")
        val failure = StopFailed(fence, oldStop.operationToken, staleError)
        val declined = StopSucceeded(fence, oldStop.operationToken, stopped = false)
        assertEquals(ApplyResult.REJECTED, repo.apply(failure))
        assertSame(pending, repo.state)
        assertEquals(ApplyResult.REJECTED, repo.apply(declined))
        assertSame(pending, repo.state)
        assertEquals(pending.lastError, repo.state.lastError)
        successor.stopUncertain(oldStop)
        assertEquals(SessionStatus.RUNNING, repo.state.session?.status)
        successor.stopUncertain(currentStop)
        assertEquals(SessionStatus.STOPPING, repo.state.session?.status)
        successor.close()
    }

    @Test fun genericStopNegativesStillSettleWithoutProjection() = with(Fixture()) {
        assertTrue(repo.begin(intent))
        val stop = StopIntent(fence, "stop", intent.operationToken)
        val error = HermesFeatureError(HermesErrorCode.FAILED, "stop failed")
        assertTrue(repo.begin(stop))
        assertEquals(ApplyResult.APPLIED, repo.apply(StopFailed(fence, stop.operationToken, error)))
        assertEquals(error, repo.state.lastError)
        assertTrue(repo.begin(stop.copy()))
        assertEquals(ApplyResult.APPLIED, repo.apply(StopSucceeded(fence, stop.operationToken, stopped = false)))
        assertTrue(repo.state.composer.isSending)
        assertTrue(repo.begin(stop.copy()))
    }

    @Test fun queuedOldCloseCannotDiscardSuccessorStop() = with(Fixture()) {
        start()
        assertTrue(repo.begin(intent.copy(operationToken = "middle")))
        val reused = intent.copy()
        assertTrue(repo.begin(reused))
        val fresh = NativeTurnExchange.Admission(owner.copy(streamOwner = "new"), "new-reader")
        val successor = requireNotNull(bind(reused, source = fresh))
        val stop = StopIntent(fence, "new-stop", reused.operationToken)
        assertTrue(repo.begin(stop))
        drain()
        successor.stopUncertain(stop)
        assertEquals(SessionStatus.STOPPING, repo.state.session?.status)
        successor.close()
    }

    @Test fun closedProjectionRejectsDelayedGenericResultsForReusedSend() {
        for (success in listOf(true, false)) with(Fixture()) {
            assertTrue(repo.begin(intent))
            val late = if (success) {
                SendSucceeded(fence, intent.operationToken, MessageState("late", MessageRole.ASSISTANT, "old reply"))
            } else {
                SendFailed(fence, intent.operationToken, HermesFeatureError(HermesErrorCode.FAILED, "old failure"))
            }
            assertTrue(repo.begin(intent.copy(operationToken = "middle")))
            val successor = intent.copy(text = "successor")
            assertTrue(repo.begin(successor))
            val binding = requireNotNull(bind(successor))
            emit(NativeTurnEvent.Delta(0, "partial"))
            drain()
            val pending = repo.state
            binding.close()
            assertSame(pending, repo.state)
            assertEquals(ApplyResult.REJECTED, repo.apply(late))
            assertSame(pending, repo.state)
            assertEquals("partial", repo.state.messages.last().text)
            assertEquals(successor.text, repo.state.composer.draftText)
            assertEquals(SessionStatus.RUNNING, repo.state.session?.status)
            assertTrue(repo.state.composer.isSending)
            assertEquals(successor.operationToken, repo.state.composer.activeOperationToken)
            assertFalse(repo.begin(successor.copy()))

            assertTrue(repo.begin(ReadSessionIntent(fence, "fresh")))
            val idle = SessionReadSnapshot(SessionState(fence, status = SessionStatus.READY))
            assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(fence, "fresh", idle)))
            assertEquals(SessionStatus.READY, repo.state.session?.status)
            assertEquals(ComposerState(), repo.state.composer)
            assertTrue(repo.state.messages.isEmpty())

            val ordinary = intent.copy(operationToken = "ordinary", text = "next")
            assertTrue(repo.begin(ordinary))
            val reply = MessageState("new", MessageRole.ASSISTANT, "new reply")
            assertEquals(ApplyResult.APPLIED, repo.apply(SendSucceeded(fence, ordinary.operationToken, reply)))
            assertEquals(listOf(reply), repo.state.messages)
            assertFalse(repo.state.composer.isSending)
            assertNull(repo.state.composer.activeOperationToken)
        }
    }

    @Test fun freshGenericStopsCannotSettleADetachedProjection() {
        for (explicit in listOf(false, true)) with(Fixture()) {
            val binding = start()
            emit(NativeTurnEvent.Delta(0, "partial"))
            drain()
            val pending = repo.state
            binding.close()
            val outcomes = listOf(
                StopSucceeded(fence, "confirmed", stopped = true),
                StopSucceeded(fence, "declined", stopped = false),
                StopFailed(fence, "failed", HermesFeatureError(HermesErrorCode.FAILED, "stop failed")),
            )
            for (result in outcomes) {
                val stop = if (explicit) StopIntent(fence, result.operationToken, intent.operationToken)
                    else StopIntent(fence, result.operationToken)
                assertTrue(repo.begin(stop))
                assertEquals(ApplyResult.REJECTED, repo.apply(result))
                assertSame(pending, repo.state)
                assertSame(history, repo.state.messages.first())
                assertEquals(MessageStatus.STREAMING, repo.state.messages.first().status)
                assertEquals("partial", repo.state.messages.last().text)
                assertEquals(SessionStatus.RUNNING, repo.state.session?.status)
                assertEquals(intent.text, repo.state.composer.draftText)
                assertTrue(repo.state.composer.isSending)
                assertEquals(intent.operationToken, repo.state.composer.activeOperationToken)
                assertFalse(repo.begin(intent.copy()))
            }

            // The adopted send still blocks selection until its own STOP settles.
            val fresh = SessionReadSnapshot(
                SessionState(fence, status = SessionStatus.RUNNING, running = true),
                composer = ComposerState(isSending = true, activeOperationToken = "other"),
            )
            assertTrue(repo.begin(ReadSessionIntent(fence, "refresh")))
            assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(fence, "refresh", fresh)))
            assertEquals(fresh.composer, repo.state.composer)
            assertNull(repo.prepareCandidate(fence, "next", "busy"))
            assertTrue(repo.begin(StopIntent(fence, "other-stop", "other")))
            assertEquals(ApplyResult.APPLIED, repo.apply(StopSucceeded(fence, "other-stop", stopped = true)))
            assertFalse(repo.state.composer.isSending)
            assertTrue(requireNotNull(repo.prepareCandidate(fence, "next", "after-stop")).isCurrent())

            assertTrue(repo.begin(intent.copy(operationToken = "ordinary")))
            assertTrue(repo.begin(StopIntent(fence, "ordinary-stop")))
            assertEquals(ApplyResult.APPLIED, repo.apply(StopSucceeded(fence, "ordinary-stop", stopped = true)))
            assertNull(repo.state.composer.activeOperationToken)
        }
    }

    @Test fun closeFencesOnlyReadsAlreadyBegun() = with(Fixture()) {
        val binding = start()
        emit(NativeTurnEvent.Delta(0, "partial"))
        drain()
        assertTrue(repo.begin(ReadSessionIntent(fence, "overlap")))
        val idle = SessionReadSnapshot(SessionState(fence, status = SessionStatus.READY))
        val before = repo.state
        binding.close()
        assertSame(before, repo.state)
        assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(fence, "overlap", idle)))
        assertEquals(before.messages, repo.state.messages)
        assertEquals(before.composer, repo.state.composer)
        assertTrue(repo.state.composer.isSending)
        assertEquals(intent.operationToken, repo.state.composer.activeOperationToken)
        assertEquals(SessionStatus.RUNNING, repo.state.session?.status)
        assertFalse(repo.begin(intent.copy()))
        assertNull(repo.prepareCandidate(fence, "next", "overlapping"))
        assertTrue(repo.begin(ReadSessionIntent(fence, "reconcile")))
        assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(fence, "reconcile", idle)))
        assertTrue(repo.state.messages.isEmpty())
        assertEquals(ComposerState(), repo.state.composer)
        assertEquals(SessionStatus.READY, repo.state.session?.status)
        val candidate = requireNotNull(repo.prepareCandidate(fence, "next", "after-idle"))
        assertTrue(candidate.isCurrent())
        assertEquals(ApplyResult.REJECTED, repo.apply(SendSucceeded(fence, intent.operationToken, history)))
        assertTrue(repo.begin(intent.copy(text = "retry")))
        assertFalse(candidate.isCurrent())
    }

    @Test fun runningHistoryWithoutTokenRetainsDetachedClaimUntilIdle() = with(Fixture()) {
        start().close()
        val runningWithoutToken = SessionReadSnapshot(
            SessionState(fence, status = SessionStatus.RUNNING, running = true),
            composer = ComposerState(isSending = true),
        )
        assertTrue(repo.begin(ReadSessionIntent(fence, "running-without-token")))
        assertEquals(
            ApplyResult.APPLIED,
            repo.apply(SessionReadSucceeded(fence, "running-without-token", runningWithoutToken)),
        )
        val claimed = repo.state
        assertEquals(runningWithoutToken.messages, claimed.messages)
        assertEquals(runningWithoutToken.composer, claimed.composer)
        assertTrue(repo.begin(StopIntent(fence, "default-stop")))
        assertEquals(
            ApplyResult.REJECTED,
            repo.apply(StopSucceeded(fence, "default-stop", stopped = true)),
        )
        assertSame(claimed, repo.state)
        assertNull(repo.prepareCandidate(fence, "next", "blocked"))

        val idle = SessionReadSnapshot(SessionState(fence, status = SessionStatus.READY))
        assertTrue(repo.begin(ReadSessionIntent(fence, "authoritative-idle")))
        assertEquals(
            ApplyResult.APPLIED,
            repo.apply(SessionReadSucceeded(fence, "authoritative-idle", idle)),
        )
        assertTrue(requireNotNull(repo.prepareCandidate(fence, "next", "available")).isCurrent())

        val known = intent.copy(operationToken = "known")
        assertTrue(repo.begin(known))
        assertTrue(repo.begin(StopIntent(fence, "known-stop", known.operationToken)))
        assertEquals(ApplyResult.APPLIED, repo.apply(StopSucceeded(fence, "known-stop", stopped = true)))

        val ordinary = intent.copy(operationToken = "ordinary")
        assertTrue(repo.begin(ordinary))
        assertTrue(repo.begin(StopIntent(fence, "ordinary-stop")))
        assertEquals(ApplyResult.APPLIED, repo.apply(StopSucceeded(fence, "ordinary-stop", stopped = true)))
    }

    @Test fun onlyAuthoritativeHistoryRetiresTheDetachedOwner() = with(Fixture()) {
        start().close()
        val idle = SessionReadSnapshot(SessionState(fence, status = SessionStatus.READY))
        val running = SessionState(fence, status = SessionStatus.RUNNING, running = true)
        val same = SessionReadSnapshot(running, composer = repo.state.composer.copy())
        assertTrue(repo.begin(ReadSessionIntent(fence, "stale")))
        assertTrue(repo.begin(ReadSessionIntent(fence, "failed")))
        assertEquals(ApplyResult.REJECTED, repo.apply(SessionReadSucceeded(fence, "stale", idle)))
        val error = HermesFeatureError(HermesErrorCode.FAILED, "read failed")
        assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadFailed(fence, "failed", error)))
        assertFalse(repo.begin(intent.copy()))
        assertTrue(repo.begin(ReadSessionIntent(fence, "same")))
        assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(fence, "same", same)))
        assertFalse(repo.begin(intent.copy()))
        assertTrue(repo.begin(StopIntent(fence, "pending-stop")))
        val late = StopSucceeded(fence, "pending-stop", stopped = true)
        assertEquals(ApplyResult.REJECTED, repo.apply(late))
        assertTrue(repo.begin(ReadSessionIntent(fence, "unknown")))
        assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(fence, "unknown", SessionReadSnapshot(running))))
        assertNull(repo.prepareCandidate(fence, "next", "unresolved"))
        assertTrue(repo.begin(ReadSessionIntent(fence, "idle")))
        assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(fence, "idle", idle)))
        assertTrue(requireNotNull(repo.prepareCandidate(fence, "next", "available")).isCurrent())
        assertTrue(repo.begin(ReadSessionIntent(fence, "reuse")))
        assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(fence, "reuse", same)))
        assertEquals(ApplyResult.REJECTED, repo.apply(late))
    }

    @Test fun lateUnresolvedStopCannotSettleReusedSuccessorStopAfterIdleRetirement() = with(Fixture()) {
        val original = start()
        val stopA = StopIntent(fence, "stop", intent.operationToken)
        assertTrue(repo.begin(stopA))
        original.close()

        val idle = SessionReadSnapshot(SessionState(fence, status = SessionStatus.READY))
        assertTrue(repo.begin(ReadSessionIntent(fence, "authoritative-idle")))
        assertEquals(
            ApplyResult.APPLIED,
            repo.apply(SessionReadSucceeded(fence, "authoritative-idle", idle)),
        )

        // The successor deliberately reuses both the SEND and STOP tokens.
        val successorIntent = intent.copy(text = "successor")
        assertTrue(repo.begin(successorIntent))
        val successorAdmission = NativeTurnExchange.Admission(
            owner.copy(streamOwner = "successor"),
            "successor-reader",
        )
        val successor = requireNotNull(bind(successorIntent, source = successorAdmission))
        emit(NativeTurnEvent.Delta(0, "partial"))
        drain()

        val stopB = StopIntent(fence, stopA.operationToken, successorIntent.operationToken)
        assertTrue(repo.begin(stopB))
        successor.stopUncertain(stopB)
        val beforeLateA = repo.state
        val lateA = StopSucceeded(fence, stopA.operationToken, stopped = true, stopIntent = stopA)
        assertEquals(ApplyResult.REJECTED, repo.apply(lateA))
        assertSame(beforeLateA, repo.state)
        assertEquals(SessionStatus.STOPPING, repo.state.session?.status)
        assertEquals(MessageStatus.STREAMING, repo.state.messages.last().status)
        assertEquals(successorIntent.operationToken, repo.state.composer.activeOperationToken)

        assertEquals(
            ApplyResult.APPLIED,
            repo.apply(StopSucceeded(fence, stopB.operationToken, stopped = true, stopIntent = stopB)),
        )
        successor.close()
    }

    @Test fun reconciliationCannotRetireNewerOrUnprojectedSends() = with(Fixture()) {
        start().close()
        val idle = SessionReadSnapshot(SessionState(fence, status = SessionStatus.READY))
        assertTrue(repo.begin(ReadSessionIntent(fence, "older")))
        assertTrue(repo.begin(intent.copy(operationToken = "middle")))
        val reused = intent.copy(text = "next")
        assertTrue(repo.begin(reused))
        val fresh = NativeTurnExchange.Admission(owner.copy(streamOwner = "next"), "reader-2")
        requireNotNull(bind(reused, source = fresh)).close()
        assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(fence, "older", idle)))
        assertFalse(repo.begin(reused.copy()))
        val ordinary = intent.copy(operationToken = "ordinary")
        assertTrue(repo.begin(ordinary))
        assertTrue(repo.begin(ReadSessionIntent(fence, "ordinary-read")))
        assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(fence, "ordinary-read", idle)))
        assertFalse(repo.begin(ordinary.copy()))
    }

    @Test fun submittedEditReplacesOnlyOwnedRetainedDraft() {
        for (event in listOf(NativeTurnEvent.Failed, NativeTurnEvent.Interrupted, NativeTurnEvent.Completed())) {
            with(Fixture(retainedDraft = "old")) {
                repo.attachmentOwner.coordinator.editedText = intent.text
                start()
                assertEquals(intent.text, repo.state.composer.draftText)
                emit(event)
                drain()
                repo.attachmentOwner.coordinator.editedText = null
                val expected = if (event is NativeTurnEvent.Completed) "" else intent.text
                assertEquals(expected, repo.attachmentOwner.coordinator.draftText(repo.state.composer))
            }
        }
        with(Fixture(retainedDraft = "newer")) {
            sameEdit = false
            start()
            assertEquals("newer", repo.state.composer.draftText)
            emit(NativeTurnEvent.Completed())
            drain()
            assertEquals("newer", repo.state.composer.draftText)
        }
    }

    @Test fun overlappingReadsAndEditsDoNotRollBackTheConversation() = with(Fixture()) {
        start()
        val first = ReadSessionIntent(fence, "first")
        val snapshot = SessionReadSnapshot(SessionState(fence), workspace = WorkspaceState(displayName = "fresh"))
        assertTrue(repo.begin(first))
        assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(fence, "first", snapshot)))
        assertTrue(repo.state.composer.isSending)
        assertEquals("fresh", repo.state.workspace.displayName)
        assertTrue(repo.begin(ReadSessionIntent(fence, "second")))
        val model = ModelRef("selected")
        assertTrue(repo.begin(SelectModelIntent(fence, "model", model)))
        assertEquals(ApplyResult.APPLIED, repo.apply(ModelSelectionSucceeded(fence, "model", model)))
        emit(NativeTurnEvent.Completed("fallback"))
        sameEdit = false
        repo.attachmentOwner.coordinator.editedText = "new edit"
        drain()
        assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(fence, "second", snapshot)))
        assertEquals("fallback", repo.state.messages.last().text)
        assertEquals(model, repo.state.models.currentModel)
        assertEquals(intent.text, repo.state.composer.draftText)
        assertEquals("new edit", repo.attachmentOwner.coordinator.draftText(repo.state.composer))
        assertTrue(repo.begin(ReadSessionIntent(fence, "fresh")))
        assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(fence, "fresh", snapshot)))
        assertTrue(repo.state.messages.isEmpty())
    }

    @Test fun attachmentSendCannotClaimPlainSlot() = with(Fixture()) {
        val attached = intent.copy(attachmentOperation = AttachmentOperationBinding(fence.sessionId, "send"))
        assertTrue(repo.begin(attached))
        val before = repo.state
        assertNull(bind(attached))
        assertNull(bind(intent))
        assertSame(before, repo.state)
        assertEquals(attached.attachmentOperation, repo.state.composer.attachmentOperation)
    }

    @Test fun readerDoesNotWaitForRepositoryMonitor() = with(Fixture()) {
        val binding = start()
        val posted = CountDownLatch(1)
        synchronized(repo) {
            Thread {
                emit(NativeTurnEvent.Completed())
                posted.countDown()
            }.start()
            assertTrue(posted.await(3, TimeUnit.SECONDS))
        }
        binding.close()
        drain()
        assertEquals(0, changes)
        assertEquals(1, closes)
    }
}
