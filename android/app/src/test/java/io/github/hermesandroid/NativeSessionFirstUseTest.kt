package io.github.hermesandroid

import io.github.hermesandroid.ui.ConditionalSessionRepository
import io.github.hermesandroid.ui.ConnectionState
import io.github.hermesandroid.ui.ConnectionStatus
import io.github.hermesandroid.ui.HermesUiState
import io.github.hermesandroid.ui.InMemoryHermesUiRepository
import io.github.hermesandroid.ui.MessageRole
import io.github.hermesandroid.ui.MessageState
import io.github.hermesandroid.ui.ReadSessionIntent
import io.github.hermesandroid.ui.SessionFence
import io.github.hermesandroid.ui.SessionReadSnapshot
import io.github.hermesandroid.ui.SessionReadSucceeded
import io.github.hermesandroid.ui.SessionState
import io.github.hermesandroid.ui.SessionStatus
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Test

class NativeSessionFirstUseTest {
    private val candidate = "created"

    private fun absent() = InMemoryHermesUiRepository(
        HermesUiState(connection = ConnectionState(ConnectionStatus.CONNECTED)),
    )

    private fun history(handle: ConditionalSessionRepository.InitialAdmission, text: String = "history") =
        SessionReadSucceeded(
            handle.intent.fence,
            handle.intent.operationToken,
            SessionReadSnapshot(
                SessionState(handle.intent.fence, status = SessionStatus.READY),
                listOf(MessageState("history", MessageRole.USER, text)),
            ),
        )

    @Test
    fun nullFirstUseUsesExactFenceTokenAndOneCommit() {
        val repository = absent()
        val handle = checkNotNull(repository.prepareInitialAdmission(null, candidate, "native-initial-1"))
        assertEquals(ReadSessionIntent(handle.intent.fence, "native-initial-1"), handle.intent)
        assertEquals(SessionFence(candidate, 0L), handle.intent.fence)
        assertNull(repository.state.sessionFence)
        assertTrue(handle.commit(history(handle)))
        assertFalse(handle.commit(history(handle, "second")))
        assertEquals("history", repository.state.messages.single().text)
    }

    @Test
    fun priorSelectionRetainsCustodyUntilValidatedHistoryAdoption() {
        val original = SessionFence("prior", 3L)
        val repository = InMemoryHermesUiRepository(
            HermesUiState(
                connection = ConnectionState(ConnectionStatus.CONNECTED),
                session = SessionState(original, status = SessionStatus.READY),
            ),
        )
        val custody = repository.attachmentOwner
        val handle = checkNotNull(repository.prepareInitialAdmission(original, candidate, "initial"))
        assertSame(custody, repository.attachmentOwner)
        assertTrue(handle.commit(history(handle)))
        assertNotEquals(custody, repository.attachmentOwner)
        assertEquals(SessionFence(candidate, 4L), repository.state.sessionFence)
    }

    @Test
    fun failedMismatchedAndInvalidatedReadsPreserveThePriorState() {
        val repository = absent()
        val handle = checkNotNull(repository.prepareInitialAdmission(null, candidate, "initial"))
        val before = repository.state
        assertFalse(handle.commit(history(handle).copy(operationToken = "wrong")))
        assertSame(before, repository.state)
        val mismatchedFence = SessionFence("other", 0L)
        val mismatched = SessionReadSucceeded(
            mismatchedFence,
            handle.intent.operationToken,
            SessionReadSnapshot(
                SessionState(mismatchedFence, status = SessionStatus.READY),
                listOf(MessageState("history", MessageRole.USER, "mismatched")),
            ),
        )
        assertFalse(handle.commit(mismatched))
        assertSame(before, repository.state)
        handle.invalidate()
        assertFalse(handle.commit(history(handle)))
        assertNull(repository.state.sessionFence)
    }

    @Test
    fun custodyMutationInvalidatesTheReadAndDoesNotAdopt() {
        val original = SessionFence("prior", 0L)
        val repository = InMemoryHermesUiRepository(
            HermesUiState(
                connection = ConnectionState(ConnectionStatus.CONNECTED),
                session = SessionState(original, status = SessionStatus.READY),
            ),
        )
        val handle = checkNotNull(repository.prepareInitialAdmission(original, candidate, "initial"))
        repository.attachmentOwner.coordinator.editedText = "changed"
        assertFalse(handle.isCurrent())
        assertFalse(handle.commit(history(handle)))
        assertEquals(original, repository.state.sessionFence)
    }
}