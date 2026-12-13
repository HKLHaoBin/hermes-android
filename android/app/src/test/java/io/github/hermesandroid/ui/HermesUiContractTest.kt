package io.github.hermesandroid.ui

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class HermesUiContractTest {
    @Test
    fun sessionReplacementRejectsResultsFromThePreviousGeneration() {
        val repository = InMemoryHermesUiRepository()
        val firstFence = repository.replaceSession("first", title = "First")
        val firstMessage = MessageState("first-message", MessageRole.ASSISTANT, "old session")
        val oldRead = SessionReadSucceeded(
            fence = firstFence,
            operationToken = "read-first",
            snapshot = SessionReadSnapshot(
                session = SessionState(firstFence, title = "First", status = SessionStatus.READY),
                messages = listOf(firstMessage),
            ),
        )
        assertTrue(repository.begin(ReadSessionIntent(firstFence, "read-first")))

        val secondFence = repository.replaceSession("second", title = "Second")

        assertEquals(ApplyResult.STALE_SESSION, repository.apply(oldRead))
        assertEquals(secondFence, repository.state.sessionFence)
        assertTrue(repository.state.messages.isEmpty())
        assertEquals("Second", repository.state.session?.title)
    }

    @Test
    fun modelSelectionDefaultAndThinkingLengthRemainDistinct() {
        val repository = InMemoryHermesUiRepository()
        val fence = repository.replaceSession("session")
        val current = ModelRef("current", "provider-a")
        val default = ModelRef("default", "provider-a")
        val selected = ModelRef("selected", "provider-b")
        val replacementDefault = ModelRef("replacement-default", "provider-c")

        assertEquals(
            ApplyResult.APPLIED,
            repository.apply(
                SessionReadSucceeded(
                    fence,
                    "read",
                    SessionReadSnapshot(
                        SessionState(fence, status = SessionStatus.READY),
                        models = ModelInventoryState(
                            availableModels = listOf(ModelOption(ModelRef("available"))),
                            currentModel = current,
                            defaultModel = default,
                            thinkingLength = ThinkingLength.LONG,
                        ),
                    ),
                ),
            ),
        )
        assertEquals(
            ApplyResult.APPLIED,
            repository.apply(ModelSelectionSucceeded(fence, "select", selected)),
        )
        assertEquals(selected, repository.state.models.currentModel)
        assertEquals(default, repository.state.models.defaultModel)
        assertEquals(ThinkingLength.LONG, repository.state.models.thinkingLength)

        assertEquals(
            ApplyResult.APPLIED,
            repository.apply(DefaultModelSucceeded(fence, "default", replacementDefault)),
        )
        assertEquals(selected, repository.state.models.currentModel)
        assertEquals(replacementDefault, repository.state.models.defaultModel)
        assertEquals(ThinkingLength.LONG, repository.state.models.thinkingLength)

        assertEquals(
            ApplyResult.APPLIED,
            repository.apply(ThinkingLengthSucceeded(fence, "thinking", ThinkingLength.SHORT)),
        )
        assertEquals(selected, repository.state.models.currentModel)
        assertEquals(replacementDefault, repository.state.models.defaultModel)
        assertEquals(ThinkingLength.SHORT, repository.state.models.thinkingLength)
    }

    @Test
    fun operationTokensFenceConcurrentSendResults() {
        val repository = InMemoryHermesUiRepository()
        val fence = repository.replaceSession("session")
        val first = SendMessageIntent(fence, "send-one", "first")
        val second = SendMessageIntent(fence, "send-two", "second")
        assertTrue(repository.begin(first))
        assertTrue(repository.begin(second))

        val stale = SendSucceeded(
            fence,
            "send-one",
            MessageState("one", MessageRole.ASSISTANT, "late"),
        )
        assertEquals(ApplyResult.REJECTED, repository.apply(stale))
        assertTrue(repository.state.composer.isSending)
        assertEquals("send-two", repository.state.composer.activeOperationToken)
        assertTrue(repository.state.messages.isEmpty())

        val current = SendSucceeded(
            fence,
            "send-two",
            MessageState("two", MessageRole.ASSISTANT, "current"),
        )
        assertEquals(ApplyResult.APPLIED, repository.apply(current))
        assertFalse(repository.state.composer.isSending)
        assertNull(repository.state.composer.activeOperationToken)
        assertEquals(listOf("two"), repository.state.messages.map { it.id })
    }

    @Test
    fun attachmentBindingIsSessionAndOperationScopedWithoutUploadBehavior() {
        val repository = InMemoryHermesUiRepository()
        val fence = repository.replaceSession("session")
        val binding = AttachmentOperationBinding(
            sessionId = fence.sessionId,
            operationToken = "send",
            attachmentId = "attachment-ref",
        )
        val send = SendMessageIntent(fence, binding.operationToken, "with attachment", binding)
        assertTrue(repository.begin(send))
        assertEquals(binding, repository.state.composer.attachmentOperation)

        val result = SendSucceeded(
            fence,
            binding.operationToken,
            MessageState(
                id = "reply",
                role = MessageRole.ASSISTANT,
                text = "done",
                attachmentBindings = listOf(binding),
            ),
        )
        assertEquals(ApplyResult.APPLIED, repository.apply(result))
        assertEquals(binding, repository.state.messages.single().attachmentBindings.single())
        assertNull(repository.state.composer.attachmentOperation)
    }
}
