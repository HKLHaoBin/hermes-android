package io.github.hermesandroid.ui

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test

class NativeTurnEventsTest {
    private val owner = NativeTurnOwner(SessionFence("session", 1L), "send", "stream")
    private val pending = NativeTurn.pending(owner, "answer")

    @Test
    fun acceptanceKeepsOneRunningAssistantUntilStreamEnd() {
        assertEquals(MessageStatus.PENDING, pending.assistant.status)
        val accepted = pending.reduce(owner, NativeTurnEvent.Accepted)
        assertTrue(accepted.running)
        assertEquals(SessionStatus.RUNNING, accepted.sessionStatus)
        assertEquals(MessageStatus.STREAMING, accepted.assistant.status)
        assertEquals("", accepted.assistant.text)
        assertSame(accepted, accepted.reduce(owner, NativeTurnEvent.Accepted))

        val first = accepted.reduce(owner, NativeTurnEvent.Delta(0L, "ha"))
        val second = first.reduce(owner, NativeTurnEvent.Delta(1L, "ha"))
        assertEquals("ha", first.assistant.text)
        assertEquals("haha", second.assistant.text)
        assertSame(second, second.reduce(owner, NativeTurnEvent.Delta(1L, "ha")))
        assertSame(second, second.reduce(owner, NativeTurnEvent.Delta(0L, "changed")))

        val done = second.reduce(owner, NativeTurnEvent.Done("haha"))
        assertTrue(done.running)
        assertEquals(MessageStatus.STREAMING, done.assistant.status)
        assertEquals("haha", done.assistant.text)
        val end = done.reduce(owner, NativeTurnEvent.Completed("haha"))
        assertFalse(end.running)
        assertEquals(SessionStatus.READY, end.sessionStatus)
        assertEquals(MessageStatus.COMPLETE, end.assistant.status)
        assertEquals("haha", end.assistant.text)
        for (turn in listOf(pending, accepted, first, second, done, end)) {
            assertEquals("answer", turn.assistant.id)
            assertEquals(MessageRole.ASSISTANT, turn.assistant.role)
            assertEquals(owner, turn.owner)
        }
        assertSame(end, end.reduce(owner, NativeTurnEvent.Failed))
        assertSame(end, end.reduce(owner, NativeTurnEvent.Delta(2L, "late")))
    }

    @Test
    fun snapshotsOnlyFillMissingText() {
        val done = pending.reduce(owner, NativeTurnEvent.Done("fallback"))
        assertTrue(done.running)
        assertEquals("fallback", done.assistant.text)
        val repeated = done.reduce(owner, NativeTurnEvent.Done("other"))
        assertEquals("fallback", repeated.reduce(owner, NativeTurnEvent.Completed("other")).assistant.text)
        val terminalOnly = pending.reduce(owner, NativeTurnEvent.Completed("terminal"))
        assertEquals("terminal", terminalOnly.assistant.text)
        assertFalse(terminalOnly.running)
    }

    @Test
    fun failureAfterDonePreservesPartialTextAndCannotBecomeSuccess() {
        val partial = pending.reduce(owner, NativeTurnEvent.Delta(3L, "partial"))
        val done = partial.reduce(owner, NativeTurnEvent.Done("snapshot"))
        val failed = done.reduce(owner, NativeTurnEvent.Failed)
        assertFalse(failed.running)
        assertEquals(SessionStatus.ERROR, failed.sessionStatus)
        assertEquals(MessageStatus.FAILED, failed.assistant.status)
        assertEquals("partial", failed.assistant.text)
        assertSame(failed, failed.reduce(owner, NativeTurnEvent.Completed()))
        assertSame(failed, failed.reduce(owner, NativeTurnEvent.Accepted))
    }

    @Test
    fun uncertainStopStaysRunningUntilDefinitiveOutcome() {
        val accepted = pending.reduce(owner, NativeTurnEvent.Accepted)
        val uncertain = accepted.reduce(owner, NativeTurnEvent.StopUncertain)
        assertTrue(uncertain.running)
        assertEquals(SessionStatus.STOPPING, uncertain.sessionStatus)
        val more = uncertain.reduce(owner, NativeTurnEvent.Delta(1L, "partial"))
        val done = more.reduce(owner, NativeTurnEvent.Done())
        assertTrue(done.running)
        assertEquals(SessionStatus.STOPPING, done.sessionStatus)
        assertEquals(MessageStatus.STREAMING, done.assistant.status)
        val stopped = done.reduce(owner, NativeTurnEvent.Interrupted)
        assertFalse(stopped.running)
        assertEquals(MessageStatus.STOPPED, stopped.assistant.status)
        assertEquals("partial", stopped.assistant.text)
        assertSame(stopped, stopped.reduce(owner, NativeTurnEvent.Completed()))
        assertEquals(MessageStatus.FAILED, done.reduce(owner, NativeTurnEvent.Failed).assistant.status)
        assertEquals(MessageStatus.COMPLETE, done.reduce(owner, NativeTurnEvent.Completed()).assistant.status)
    }

    @Test
    fun replacementRejectsEveryMismatchedOwnerBeforeAdvancingOrder() {
        val replacements = listOf(
            owner.copy(fence = SessionFence("other", 1L)),
            owner.copy(fence = SessionFence("session", 2L)),
            owner.copy(operationToken = "next"),
            owner.copy(streamOwner = "replacement"),
        )
        val lateEvents = listOf(
            NativeTurnEvent.Accepted,
            NativeTurnEvent.Delta(9L, "old"),
            NativeTurnEvent.Done("old"),
            NativeTurnEvent.StopUncertain,
            NativeTurnEvent.Completed(),
            NativeTurnEvent.Failed,
            NativeTurnEvent.Interrupted,
        )
        for (replacement in replacements) {
            val next = NativeTurn.pending(replacement, "next-answer")
            for (late in lateEvents) assertSame(next, next.reduce(owner, late))
            val current = next.reduce(replacement, NativeTurnEvent.Delta(0L, "new"))
            for (late in lateEvents) assertSame(current, current.reduce(owner, late))
            assertEquals("new", current.assistant.text)
            assertEquals("next-answer", current.assistant.id)
            assertTrue(current.running)
        }
    }
}
