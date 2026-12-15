package io.github.hermesandroid

import io.github.hermesandroid.ui.ApplyResult
import io.github.hermesandroid.ui.ComposerState
import io.github.hermesandroid.ui.ConditionalSessionRepository
import io.github.hermesandroid.ui.ConnectionState
import io.github.hermesandroid.ui.ConnectionStatus
import io.github.hermesandroid.ui.HermesUiState
import io.github.hermesandroid.ui.InMemoryHermesUiRepository
import io.github.hermesandroid.ui.MessageRole
import io.github.hermesandroid.ui.MessageState

import io.github.hermesandroid.ui.SendFailed
import io.github.hermesandroid.ui.SendMessageIntent
import io.github.hermesandroid.ui.SessionFence
import io.github.hermesandroid.ui.SessionReadSnapshot
import io.github.hermesandroid.ui.SessionReadSucceeded
import io.github.hermesandroid.ui.SessionState
import io.github.hermesandroid.ui.SessionStatus
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test

class NativeSessionInitialAdmissionTest {
    private val candidate = "created"
    private val token = "initial-read"

    private fun result(handle: ConditionalSessionRepository.InitialAdmission, text: String = "history") =
        SessionReadSucceeded(
            handle.intent.fence,
            handle.intent.operationToken,
            SessionReadSnapshot(
                SessionState(handle.intent.fence, status = SessionStatus.READY),
                listOf(MessageState("message-${handle.intent.fence.generation}", MessageRole.USER, text)),
            ),
        )

    private fun absentRepository() = InMemoryHermesUiRepository(
        HermesUiState(connection = ConnectionState(ConnectionStatus.CONNECTED)),
    )

    @Test
    fun trueAbsenceCanBeCapturedAndAdoptedExactlyOnce() {
        val repository = absentRepository()
        val handle = checkNotNull(repository.prepareInitialAdmission(null, candidate, token))
        assertNull(repository.state.sessionFence)
        assertEquals(SessionFence(candidate, 0L), handle.intent.fence)
        assertTrue(handle.commit(result(handle)))
        assertEquals(handle.intent.fence, repository.state.sessionFence)
        assertEquals("history", repository.state.messages.single().text)
        val owner = repository.attachmentOwner
        assertFalse(handle.commit(result(handle, "duplicate")))
        assertEquals("history", repository.state.messages.single().text)
        assertSame(owner, repository.attachmentOwner)
    }

    @Test
    fun matchingOriginalBindsTheExistingOwnerUntilSuccessfulCommit() {
        val original = SessionFence("original", 4L)
        val repository = InMemoryHermesUiRepository(
            HermesUiState(
                connection = ConnectionState(ConnectionStatus.CONNECTED),
                session = SessionState(original, status = SessionStatus.READY),
                composer = ComposerState(draftText = "keep"),
            ),
        )
        val owner = repository.attachmentOwner
        val handle = checkNotNull(repository.prepareInitialAdmission(original, candidate, token))
        assertSame(owner, repository.attachmentOwner)
        assertTrue(handle.commit(result(handle)))
        assertNotEquals(owner, repository.attachmentOwner)
        assertEquals(SessionFence(candidate, 5L), repository.state.sessionFence)
    }

    @Test
    fun wrongFenceTokenSnapshotAndStaleHandlePreserveState() {
        val repository = absentRepository()
        val handle = checkNotNull(repository.prepareInitialAdmission(null, candidate, token))
        val before = repository.state
        assertFalse(handle.commit(result(handle).copy(operationToken = "wrong")))
        assertSame(before, repository.state)
        assertFalse(handle.commit(result(handle).copy(fence = SessionFence("other", 0L))))
        assertSame(before, repository.state)
        handle.invalidate()
        assertFalse(handle.commit(result(handle)))
        assertSame(before, repository.state)
        assertNull(repository.state.sessionFence)
    }

    @Test
    fun interveningSendInvalidatesEvenAfterItSettlesAndKeepsState() {
        val sendFence = SessionFence("send", 0L)
        val ready = InMemoryHermesUiRepository(
            HermesUiState(
                connection = ConnectionState(ConnectionStatus.CONNECTED),
                session = SessionState(sendFence, status = SessionStatus.READY),
            ),
        )
        val admitted = checkNotNull(ready.prepareInitialAdmission(sendFence, candidate, token))
        assertTrue(ready.begin(SendMessageIntent(sendFence, "send", "text")))
        assertEquals(
            ApplyResult.APPLIED,
            ready.apply(SendFailed(sendFence, "send", HermesErrorForTest.error)),
        )
        assertFalse(admitted.isCurrent())
        assertFalse(admitted.commit(result(admitted)))
        assertEquals(sendFence, ready.state.sessionFence)
    }

    @Test
    fun supersedingCheckpointRetiresTheOlderEqualFenceAttempt() {
        val repository = absentRepository()
        val old = checkNotNull(repository.prepareInitialAdmission(null, candidate, token))
        val fresh = checkNotNull(repository.prepareInitialAdmission(null, candidate, "new-token"))
        assertFalse(old.isCurrent())
        assertTrue(fresh.isCurrent())
        assertFalse(old.commit(result(old, "old")))
        assertTrue(fresh.commit(result(fresh, "new")))
        assertEquals("new", repository.state.messages.single().text)
    }

    private object HermesErrorForTest {
        val error = io.github.hermesandroid.ui.HermesFeatureError(
            io.github.hermesandroid.ui.HermesErrorCode.FAILED,
            "send failed",
        )
    }
}
