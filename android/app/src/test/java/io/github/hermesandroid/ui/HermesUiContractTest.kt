package io.github.hermesandroid.ui

import io.github.hermesandroid.AttachmentDeliveryResult
import io.github.hermesandroid.AttachmentDraft
import io.github.hermesandroid.AttachmentDraftRetention
import io.github.hermesandroid.AttachmentEnvelope
import io.github.hermesandroid.AttachmentFailureCode
import io.github.hermesandroid.AttachmentIdentity
import io.github.hermesandroid.AttachmentOperation
import io.github.hermesandroid.AttachmentTurnReference
import io.github.hermesandroid.AttachmentUploadReceipt
import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import io.github.hermesandroid.ui.chat.HermesChatActionDispatcher
import io.github.hermesandroid.ui.chat.HermesChatActionResult
import io.github.hermesandroid.ui.chat.HermesComposerAttachmentCoordinator
import io.github.hermesandroid.ui.chat.clearsDraft
import io.github.hermesandroid.ui.chat.modelControlTag
import io.github.hermesandroid.ui.chat.modelControlsAvailable
import io.github.hermesandroid.ui.chat.sendResult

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

        assertTrue(repository.begin(ReadSessionIntent(fence, "read")))
        assertEquals(
            ApplyResult.APPLIED,
            repository.apply(
                SessionReadSucceeded(
                    fence,
                    "read",
                    SessionReadSnapshot(
                        SessionState(fence, status = SessionStatus.READY),
                        models = ModelInventoryState(
                            availableModels = listOf(
                                ModelOption(
                                    ModelRef("available"),
                                    supportedThinkingLengths = ThinkingLength.entries.toSet(),
                                ),
                                ModelOption(
                                    current,
                                    supportedThinkingLengths = ThinkingLength.entries.toSet(),
                                ),
                                ModelOption(
                                    selected,
                                    supportedThinkingLengths = ThinkingLength.entries.toSet(),
                                ),
                            ),
                            currentModel = current,
                            defaultModel = default,
                            thinkingLength = ThinkingLength.LONG,
                        ),
                    ),
                ),
            ),
        )
        assertTrue(repository.begin(SelectModelIntent(fence, "select", selected)))
        assertEquals(
            ApplyResult.APPLIED,
            repository.apply(ModelSelectionSucceeded(fence, "select", selected)),
        )
        assertEquals(selected, repository.state.models.currentModel)
        assertEquals(default, repository.state.models.defaultModel)
        assertEquals(ThinkingLength.LONG, repository.state.models.thinkingLength)

        assertTrue(repository.begin(SetDefaultModelIntent(fence, "default", replacementDefault)))
        assertEquals(
            ApplyResult.APPLIED,
            repository.apply(
                DefaultModelSucceeded(
                    fence,
                    "default",
                    replacementDefault,
                    readBackModel = replacementDefault,
                ),
            ),
        )
        assertEquals(selected, repository.state.models.currentModel)
        assertEquals(replacementDefault, repository.state.models.defaultModel)
        assertEquals(ThinkingLength.LONG, repository.state.models.thinkingLength)

        assertTrue(repository.begin(SetThinkingLengthIntent(fence, "thinking", ThinkingLength.SHORT)))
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
    fun providerUnsupportedThinkingLengthPreservesTheLastAcceptedValue() {
        val repository = InMemoryHermesUiRepository()
        val fence = repository.replaceSession("session")
        val model = ModelRef("reasoning")
        assertTrue(repository.begin(ReadSessionIntent(fence, "read")))
        assertEquals(
            ApplyResult.APPLIED,
            repository.apply(
                SessionReadSucceeded(
                    fence,
                    "read",
                    SessionReadSnapshot(
                        SessionState(fence, status = SessionStatus.READY),
                        models = ModelInventoryState(
                            availableModels = listOf(
                                ModelOption(model, supportedThinkingLengths = setOf(ThinkingLength.AUTO)),
                            ),
                            currentModel = model,
                            thinkingLength = ThinkingLength.AUTO,
                        ),
                    ),
                ),
            ),
        )
        assertTrue(repository.begin(SetThinkingLengthIntent(fence, "thinking", ThinkingLength.LONG)))
        assertEquals(
            ApplyResult.UNSUPPORTED,
            repository.apply(
                ThinkingLengthFailed(
                    fence,
                    "thinking",
                    HermesFeatureError(HermesErrorCode.UNSUPPORTED, "provider rejected thinking length"),
                ),
            ),
        )
        assertEquals(ThinkingLength.AUTO, repository.state.models.thinkingLength)
        assertEquals(HermesErrorCode.UNSUPPORTED, repository.state.lastError?.code)
    }

    @Test
    fun providerSuccessThinkingLengthIsAcceptedWithoutLocalCapabilityMetadata() {
        val repository = InMemoryHermesUiRepository()
        val fence = repository.replaceSession("session")
        val model = ModelRef("reasoning")
        assertTrue(repository.begin(ReadSessionIntent(fence, "read")))
        assertEquals(
            ApplyResult.APPLIED,
            repository.apply(
                SessionReadSucceeded(
                    fence,
                    "read",
                    SessionReadSnapshot(
                        SessionState(fence, status = SessionStatus.READY),
                        models = ModelInventoryState(
                            currentModel = model,
                            thinkingLength = ThinkingLength.AUTO,
                        ),
                    ),
                ),
            ),
        )
        assertTrue(repository.begin(SetThinkingLengthIntent(fence, "thinking", ThinkingLength.LONG)))
        assertEquals(
            ApplyResult.APPLIED,
            repository.apply(ThinkingLengthSucceeded(fence, "thinking", ThinkingLength.LONG)),
        )
        assertEquals(ThinkingLength.LONG, repository.state.models.thinkingLength)
        assertNull(repository.state.lastError)
    }

    @Test
    fun defaultModelResultRequiresProviderReadback() {
        val fence = SessionFence("session", 0)
        assertThrows(IllegalArgumentException::class.java) {
            DefaultModelSucceeded(
                fence = fence,
                operationToken = "default",
                model = ModelRef("requested"),
                readBackModel = ModelRef("different"),
            )
        }
    }

    @Test
    fun modelControlFailuresRemainFailuresAtTheComposeActionBoundary() {
        val repository = InMemoryHermesUiRepository()
        val fence = repository.replaceSession("session")
        val dispatcher = HermesChatActionDispatcher(repository, FailingModelPort)

        assertEquals(
            HermesChatActionResult.PROVIDER_UNAVAILABLE,
            dispatcher.selectModel(
                SelectModelIntent(fence, "select-provider-down", ModelRef("model", "provider")),
            ),
        )
        assertEquals(
            HermesChatActionResult.UNSUPPORTED,
            dispatcher.setThinkingLength(
                SetThinkingLengthIntent(fence, "thinking-unsupported", ThinkingLength.LONG),
            ),
        )
        assertEquals(
            HermesChatActionResult.REJECTED,
            dispatcher.setDefaultModel(
                SetDefaultModelIntent(fence, "default-failed", ModelRef("model", "provider")),
            ),
        )
    }

    @Test
    fun ownedModelUnsupportedErrorsRemainRejectedAtTheComposeActionBoundary() {
        val repository = InMemoryHermesUiRepository()
        val fence = repository.replaceSession("session")
        val dispatcher = HermesChatActionDispatcher(repository, UnsupportedModelPort)

        assertEquals(
            HermesChatActionResult.REJECTED,
            dispatcher.selectModel(
                SelectModelIntent(fence, "select-unsupported", ModelRef("model", "provider")),
            ),
        )
        assertEquals(
            HermesChatActionResult.REJECTED,
            dispatcher.setDefaultModel(
                SetDefaultModelIntent(fence, "default-unsupported", ModelRef("model", "provider")),
            ),
        )
    }

    @Test
    fun staleApplyWinsOverProviderErrorAtTheComposeActionBoundary() {
        val repository = InMemoryHermesUiRepository()
        val fence = repository.replaceSession("session")
        val dispatcher = HermesChatActionDispatcher(repository, ModelPortWithSelect { intent ->
            repository.replaceSession("replacement")
            ModelSelectionFailed(
                intent.fence,
                intent.operationToken,
                HermesFeatureError(HermesErrorCode.PROVIDER_UNAVAILABLE, "provider unavailable"),
            )
        })

        assertEquals(
            HermesChatActionResult.STALE_SESSION,
            dispatcher.selectModel(SelectModelIntent(fence, "stale-provider-error", ModelRef("model"))),
        )
    }

    @Test
    fun rejectedApplyWinsOverUnsupportedErrorAtTheComposeActionBoundary() {
        val repository = InMemoryHermesUiRepository()
        val fence = repository.replaceSession("session")
        val dispatcher = HermesChatActionDispatcher(repository, ModelPortWithSelect { intent ->
            repository.begin(SelectModelIntent(intent.fence, "newer-operation", ModelRef("newer")))
            ModelSelectionFailed(
                intent.fence,
                intent.operationToken,
                HermesFeatureError(HermesErrorCode.UNSUPPORTED, "unsupported model"),
            )
        })

        assertEquals(
            HermesChatActionResult.REJECTED,
            dispatcher.selectModel(SelectModelIntent(fence, "rejected-unsupported", ModelRef("model"))),
        )
    }

    @Test
    fun staleThinkingLengthResultRemainsRejectedAtTheComposeActionBoundary() {
        val repository = InMemoryHermesUiRepository()
        val fence = repository.replaceSession("session")
        val dispatcher = HermesChatActionDispatcher(repository, ModelPortWithThinking { intent ->
            repository.begin(SetThinkingLengthIntent(intent.fence, "newer-operation", ThinkingLength.SHORT))
            ThinkingLengthSucceeded(intent.fence, intent.operationToken, ThinkingLength.LONG)
        })

        assertEquals(
            HermesChatActionResult.REJECTED,
            dispatcher.setThinkingLength(
                SetThinkingLengthIntent(fence, "replaced-operation", ThinkingLength.LONG),
            ),
        )
    }

    @Test
    fun modelControlsDisableWhileInventoryLoadsOrReportsAnError() {
        val model = ModelRef("same-id", "provider-a")
        assertFalse(
            modelControlsAvailable(
                ModelInventoryState(
                    availableModels = listOf(ModelOption(model)),
                    currentModel = model,
                    isLoading = true,
                ),
            ),
        )
        assertFalse(
            modelControlsAvailable(
                ModelInventoryState(
                    availableModels = listOf(ModelOption(model)),
                    currentModel = model,
                    error = "provider unavailable",
                ),
            ),
        )
        assertTrue(
            modelControlsAvailable(
                ModelInventoryState(
                    availableModels = listOf(ModelOption(model)),
                    currentModel = model,
                ),
            ),
        )
    }

    @Test
    fun modelControlTagsPreserveStructuredModelIdentity() {
        val nullProvider = modelControlTag(ModelRef("a-b"))
        val namedProvider = modelControlTag(ModelRef("b", "a"))
        val otherNamedProvider = modelControlTag(ModelRef("b", "ab"))

        assertFalse(nullProvider == namedProvider)
        assertFalse(namedProvider == otherNamedProvider)
        assertTrue(nullProvider.contains("provider-length=-1"))
        assertTrue(namedProvider.contains("provider-length=1"))
    }

    private object FailingModelPort : HermesFeaturePort {
        override fun readSession(intent: ReadSessionIntent): SessionReadResult = error("unused")

        override fun selectModel(intent: SelectModelIntent): ModelSelectionResult =
            ModelSelectionFailed(
                intent.fence,
                intent.operationToken,
                HermesFeatureError(HermesErrorCode.PROVIDER_UNAVAILABLE, "provider unavailable"),
            )

        override fun setDefaultModel(intent: SetDefaultModelIntent): DefaultModelResult =
            DefaultModelFailed(
                intent.fence,
                intent.operationToken,
                HermesFeatureError(HermesErrorCode.FAILED, "default rejected"),
            )

        override fun setThinkingLength(intent: SetThinkingLengthIntent): ThinkingLengthResult =
            ThinkingLengthFailed(
                intent.fence,
                intent.operationToken,
                HermesFeatureError(HermesErrorCode.UNSUPPORTED, "provider rejected thinking length"),
            )

        override fun send(intent: SendMessageIntent): SendResult = error("unused")

        override fun stop(intent: StopIntent): StopResult = error("unused")
    }

    private object UnsupportedModelPort : HermesFeaturePort {
        override fun readSession(intent: ReadSessionIntent): SessionReadResult = error("unused")

        override fun selectModel(intent: SelectModelIntent): ModelSelectionResult =
            ModelSelectionFailed(
                intent.fence,
                intent.operationToken,
                HermesFeatureError(HermesErrorCode.UNSUPPORTED, "unsupported model"),
            )

        override fun setDefaultModel(intent: SetDefaultModelIntent): DefaultModelResult =
            DefaultModelFailed(
                intent.fence,
                intent.operationToken,
                HermesFeatureError(HermesErrorCode.UNSUPPORTED, "unsupported default model"),
            )

        override fun setThinkingLength(intent: SetThinkingLengthIntent): ThinkingLengthResult = error("unused")

        override fun send(intent: SendMessageIntent): SendResult = error("unused")

        override fun stop(intent: StopIntent): StopResult = error("unused")
    }

    private class ModelPortWithSelect(
        private val select: (SelectModelIntent) -> ModelSelectionResult,
    ) : HermesFeaturePort {
        override fun readSession(intent: ReadSessionIntent): SessionReadResult = FailingModelPort.readSession(intent)

        override fun selectModel(intent: SelectModelIntent): ModelSelectionResult = select(intent)

        override fun setDefaultModel(intent: SetDefaultModelIntent): DefaultModelResult =
            FailingModelPort.setDefaultModel(intent)

        override fun setThinkingLength(intent: SetThinkingLengthIntent): ThinkingLengthResult =
            FailingModelPort.setThinkingLength(intent)

        override fun send(intent: SendMessageIntent): SendResult = FailingModelPort.send(intent)

        override fun stop(intent: StopIntent): StopResult = FailingModelPort.stop(intent)
    }

    private class ModelPortWithThinking(
        private val setThinking: (SetThinkingLengthIntent) -> ThinkingLengthResult,
    ) : HermesFeaturePort {
        override fun readSession(intent: ReadSessionIntent): SessionReadResult = FailingModelPort.readSession(intent)

        override fun selectModel(intent: SelectModelIntent): ModelSelectionResult = FailingModelPort.selectModel(intent)

        override fun setDefaultModel(intent: SetDefaultModelIntent): DefaultModelResult =
            FailingModelPort.setDefaultModel(intent)

        override fun setThinkingLength(intent: SetThinkingLengthIntent): ThinkingLengthResult = setThinking(intent)

        override fun send(intent: SendMessageIntent): SendResult = FailingModelPort.send(intent)

        override fun stop(intent: StopIntent): StopResult = FailingModelPort.stop(intent)
    }

    @Test
    fun attachmentBindingWithoutConfirmedDeliveryIsRejected() {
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
        assertEquals(ApplyResult.REJECTED, repository.apply(result))
        assertTrue(repository.state.messages.isEmpty())
        assertEquals(binding, repository.state.composer.attachmentOperation)
    }

    @Test
    fun unconfirmedStopPreservesRunningPresentationState() {
        val repository = InMemoryHermesUiRepository()
        val fence = repository.replaceSession("session")
        assertTrue(repository.begin(ReadSessionIntent(fence, "read")))
        assertEquals(
            ApplyResult.APPLIED,
            repository.apply(
                SessionReadSucceeded(
                    fence,
                    "read",
                    SessionReadSnapshot(
                        SessionState(fence, status = SessionStatus.RUNNING, running = true),
                        messages = listOf(
                            MessageState("stream", MessageRole.ASSISTANT, "partial", MessageStatus.STREAMING),
                        ),
                    ),
                ),
            ),
        )
        val send = SendMessageIntent(fence, "send", "in progress")
        assertTrue(repository.begin(send))
        val before = repository.state
        assertTrue(repository.begin(StopIntent(fence, "stop")))
        assertEquals(ApplyResult.APPLIED, repository.apply(StopSucceeded(fence, "stop", stopped = false)))
        assertEquals(before, repository.state)
    }

    @Test
    fun lateSendResultIsRejectedWhenNoOperationIsActive() {
        val repository = InMemoryHermesUiRepository()
        val fence = repository.replaceSession("session")
        val result = SendSucceeded(fence, "late", MessageState("reply", MessageRole.ASSISTANT, "late"))
        assertEquals(ApplyResult.REJECTED, repository.apply(result))
        assertTrue(repository.state.messages.isEmpty())
    }

    @Test
    fun staleStopAfterNewSendCannotMutateSuccessor() {
        val fence = SessionFence("session", 0)
        val repository = InMemoryHermesUiRepository(
            HermesUiState(
                session = SessionState(fence, status = SessionStatus.RUNNING, running = true),
                messages = listOf(MessageState("stream", MessageRole.ASSISTANT, "partial", MessageStatus.STREAMING)),
            ),
        )
        assertTrue(repository.begin(SendMessageIntent(fence, "old", "old")))
        assertTrue(repository.begin(StopIntent(fence, "stop", targetOperationToken = "old")))
        assertTrue(repository.begin(SendMessageIntent(fence, "new", "new")))
        assertEquals(ApplyResult.REJECTED, repository.apply(StopSucceeded(fence, "stop", stopped = true)))
        assertEquals("new", repository.state.composer.activeOperationToken)
        assertEquals(MessageStatus.STREAMING, repository.state.messages.single().status)
    }

    @Test
    fun successfulStopReleasesTargetedSendForReuse() {
        val repository = InMemoryHermesUiRepository()
        val fence = repository.replaceSession("session")
        assertTrue(repository.begin(SendMessageIntent(fence, "send", "first")))
        assertTrue(repository.begin(StopIntent(fence, "stop", targetOperationToken = "send")))
        assertEquals(ApplyResult.APPLIED, repository.apply(StopSucceeded(fence, "stop", stopped = true)))
        assertTrue(repository.begin(SendMessageIntent(fence, "send", "second")))
        assertEquals(
            ApplyResult.APPLIED,
            repository.apply(SendSucceeded(fence, "send", MessageState("reply", MessageRole.ASSISTANT, "done"))),
        )
        assertEquals(listOf("reply"), repository.state.messages.map { it.id })
    }

    @Test
    fun staleNonSendResultAfterNewerOperationIsRejected() {
        val repository = InMemoryHermesUiRepository()
        val fence = repository.replaceSession("session")
        assertTrue(repository.begin(SelectModelIntent(fence, "old", ModelRef("old"))))
        assertTrue(repository.begin(SelectModelIntent(fence, "new", ModelRef("new"))))
        assertEquals(
            ApplyResult.REJECTED,
            repository.apply(ModelSelectionSucceeded(fence, "old", ModelRef("old"))),
        )
    }

    @Test
    fun duplicateActiveTokenForOneOperationKindIsRejected() {
        val repository = InMemoryHermesUiRepository()
        val fence = repository.replaceSession("session")
        assertTrue(repository.begin(SelectModelIntent(fence, "same", ModelRef("first"))))
        assertFalse(repository.begin(SelectModelIntent(fence, "same", ModelRef("second"))))
        assertEquals(
            ApplyResult.APPLIED,
            repository.apply(ModelSelectionSucceeded(fence, "same", ModelRef("first"))),
        )
    }

    @Test
    fun sessionReadPreservesNewerIndependentPresentationState() {
        val repository = InMemoryHermesUiRepository()
        val fence = repository.replaceSession("session")
        val selected = ModelRef("selected")
        assertTrue(repository.begin(ReadSessionIntent(fence, "read")))
        assertTrue(repository.begin(SendMessageIntent(fence, "send", "prompt")))
        assertTrue(repository.begin(SelectModelIntent(fence, "model", selected)))
        assertEquals(
            ApplyResult.APPLIED,
            repository.apply(SendSucceeded(fence, "send", MessageState("reply", MessageRole.ASSISTANT, "current"))),
        )
        assertEquals(
            ApplyResult.APPLIED,
            repository.apply(ModelSelectionSucceeded(fence, "model", selected)),
        )
        val staleRead = SessionReadSucceeded(
            fence,
            "read",
            SessionReadSnapshot(
                SessionState(fence, status = SessionStatus.RUNNING, running = true),
                messages = listOf(MessageState("stale", MessageRole.ASSISTANT, "old")),
                models = ModelInventoryState(currentModel = ModelRef("stale")),
            ),
        )
        assertEquals(ApplyResult.APPLIED, repository.apply(staleRead))
        assertEquals("reply", repository.state.messages.single().id)
        assertEquals(selected, repository.state.models.currentModel)
        assertEquals(SessionStatus.READY, repository.state.session?.status)
        assertFalse(repository.state.session?.running ?: true)
    }

    @Test
    fun staleReadFailurePreservesNewerErrorWhileCurrentFailureApplies() {
        val currentRepository = InMemoryHermesUiRepository()
        val currentFence = currentRepository.replaceSession("current")
        val currentError = HermesFeatureError(HermesErrorCode.FAILED, "current read failed")
        assertTrue(currentRepository.begin(ReadSessionIntent(currentFence, "read")))
        assertEquals(
            ApplyResult.APPLIED,
            currentRepository.apply(SessionReadFailed(currentFence, "read", currentError)),
        )
        assertEquals(currentError, currentRepository.state.lastError)

        val repository = InMemoryHermesUiRepository()
        val fence = repository.replaceSession("session")
        val newerError = HermesFeatureError(HermesErrorCode.FAILED, "newer operation failed")
        assertTrue(repository.begin(ReadSessionIntent(fence, "read")))
        assertTrue(repository.begin(SelectModelIntent(fence, "model", ModelRef("model"))))
        assertEquals(
            ApplyResult.APPLIED,
            repository.apply(ModelSelectionFailed(fence, "model", newerError)),
        )
        val before = repository.state
        assertEquals(
            ApplyResult.APPLIED,
            repository.apply(
                SessionReadFailed(
                    fence,
                    "read",
                    HermesFeatureError(HermesErrorCode.FAILED, "obsolete read failed"),
                ),
            ),
        )
        assertEquals(before, repository.state)
    }

    @Test
    fun sendResultRejectsSameSessionWrongOperationAttachment() {
        val repository = InMemoryHermesUiRepository()
        val fence = repository.replaceSession("session")
        assertTrue(repository.begin(SendMessageIntent(fence, "current", "send")))
        val wrongBinding = AttachmentOperationBinding(fence.sessionId, "other")
        assertThrows(IllegalArgumentException::class.java) {
            SendSucceeded(
                fence,
                "current",
                MessageState("reply", MessageRole.ASSISTANT, "done", attachmentBindings = listOf(wrongBinding)),
            )
        }
    }

    @Test
    fun currentOperationAttachmentBindingIsAccepted() {
        val repository = InMemoryHermesUiRepository()
        val fence = repository.replaceSession("session")
        val operation = AttachmentOperation(fence.sessionId, "current")
        val attachmentId = "43fe60de6d78242e309bcabcda0f8ccf72583fc7ad949aff1a97e12d3e5281d3"
        val identity = AttachmentIdentity(operation, attachmentId, attachmentId, size = 18L)
        val receipt = AttachmentUploadReceipt(
            operation = operation,
            identity = identity,
            remoteReference = "remote-current",
            confirmedSize = identity.size,
            confirmedSha256 = identity.sha256,
        )
        val delivery = AttachmentDeliveryResult.Confirmed(
            operation = operation,
            identities = listOf(identity),
            uploadReceipts = listOf(receipt),
            turnReference = AttachmentTurnReference(operation, listOf(identity), "turn-current"),
            draftRetention = AttachmentDraftRetention.CLEARED,
        )
        val binding = AttachmentOperationBinding(
            sessionId = operation.sessionId,
            operationToken = operation.operationToken,
            attachmentId = identity.attachmentId,
            remoteReference = receipt.remoteReference,
        )
        assertTrue(repository.begin(SendMessageIntent(fence, "current", "send", binding)))
        val result = SendSucceeded(
            fence,
            "current",
            MessageState("reply", MessageRole.ASSISTANT, "done", attachmentBindings = listOf(binding)),
            attachmentDelivery = delivery,
        )
        assertEquals(ApplyResult.APPLIED, repository.apply(result))
        assertNull(repository.state.composer.attachmentOperation)
        assertTrue(repository.state.composer.attachmentOperations.isEmpty())
    }

    @Test
    fun confirmedDeliveryWithoutClearedDraftRetentionPreservesComposerCustody() {
        listOf(AttachmentDraftRetention.PRESERVED, AttachmentDraftRetention.UNKNOWN).forEachIndexed { index, retention ->
            val repository = InMemoryHermesUiRepository()
            val fence = repository.replaceSession("session-$index")
            val operation = AttachmentOperation(fence.sessionId, "retained-$index")
            val attachmentId = "${index + 1}".repeat(64)
            val identity = AttachmentIdentity(operation, attachmentId, attachmentId, size = 0L)
            val receipt = AttachmentUploadReceipt(
                operation = operation,
                identity = identity,
                remoteReference = "remote-retained-$index",
                confirmedSize = identity.size,
                confirmedSha256 = identity.sha256,
            )
            val delivery = AttachmentDeliveryResult.Confirmed(
                operation = operation,
                identities = listOf(identity),
                uploadReceipts = listOf(receipt),
                turnReference = AttachmentTurnReference(operation, listOf(identity), "turn-retained-$index"),
                draftRetention = retention,
            )
            val binding = AttachmentOperationBinding(
                sessionId = operation.sessionId,
                operationToken = operation.operationToken,
                attachmentId = identity.attachmentId,
                remoteReference = receipt.remoteReference,
            )
            assertTrue(repository.begin(SendMessageIntent(fence, operation.operationToken, "send", binding)))
            assertEquals(
                ApplyResult.APPLIED,
                repository.apply(
                    SendSucceeded(
                        fence,
                        operation.operationToken,
                        MessageState(
                            "reply-$index",
                            MessageRole.ASSISTANT,
                            "done",
                            attachmentBindings = listOf(binding),
                        ),
                        attachmentDelivery = delivery,
                    ),
                ),
            )
            assertEquals(binding, repository.state.composer.attachmentOperation)
        }
    }

    @Test
    fun attachmentCustodyRejectsBindinglessSendSuccess() {
        val repository = InMemoryHermesUiRepository()
        val fence = repository.replaceSession("session")
        val binding = AttachmentOperationBinding(fence.sessionId, "attachment", attachmentId = "attachment-ref")
        assertTrue(repository.begin(SendMessageIntent(fence, binding.operationToken, "send", binding)))

        assertEquals(
            ApplyResult.REJECTED,
            repository.apply(
                SendSucceeded(
                    fence,
                    binding.operationToken,
                    MessageState("reply", MessageRole.ASSISTANT, "done"),
                ),
            ),
        )
        assertTrue(repository.state.messages.isEmpty())
        assertEquals(binding, repository.state.composer.attachmentOperation)
    }

    @Test
    fun composeAttachmentStateIsTypedAndFailClosed() {
        val preparing = ComposerAttachmentState(
            selectionId = "content://picker/one",
            filename = "one.txt",
            status = ComposerAttachmentStatus.PREPARING,
        )
        val failed = ComposerAttachmentState(
            selectionId = "content://picker/two",
            filename = "two.txt",
            status = ComposerAttachmentStatus.FAILED,
            failureCode = "attachment_preparation_failed",
        )
        val state = HermesUiState(
            composer = ComposerState(attachments = listOf(preparing, failed)),
        )
        assertEquals(listOf(preparing, failed), state.composer.attachments)
        assertThrows(IllegalArgumentException::class.java) {
            ComposerAttachmentState("content://picker/three", "three.txt", ComposerAttachmentStatus.CONFIRMED)
        }
        assertThrows(IllegalArgumentException::class.java) {
            ComposerAttachmentState("content://picker/four", "four.txt", ComposerAttachmentStatus.UNCERTAIN)
        }
    }

    @Test
    fun composeSendProjectsEveryReceiptAndRequiresExactClearedDelivery() {
        val fence = SessionFence("session", 2L)
        val operation = AttachmentOperation(fence.sessionId, "batch")
        val ids = listOf("a", "b").map { AttachmentIdentity(operation, it.repeat(64), it.repeat(64), 1L) }
        val draft = AttachmentDraft(operation, "final text", ids.map {
            AttachmentEnvelope(operation, it, "${it.attachmentId}.txt", "text/plain")
        })
        val receipts = ids.map {
            AttachmentUploadReceipt(operation, it, "remote-${it.attachmentId}", it.size, it.sha256)
        }
        fun confirmed(retention: AttachmentDraftRetention, uploads: List<AttachmentUploadReceipt> = receipts) =
            AttachmentDeliveryResult.Confirmed(operation, ids, uploads, AttachmentTurnReference(operation, ids, "turn"), retention)

        val delivery = confirmed(AttachmentDraftRetention.CLEARED, receipts.reversed())
        val result = draft.sendResult(fence, delivery) as SendSucceeded
        assertEquals("turn", result.message.id)
        assertEquals(MessageRole.USER, result.message.role)
        assertEquals(draft.text, result.message.text)
        assertEquals(receipts.associate { it.identity.attachmentId to it.remoteReference },
            result.message.attachmentBindings.associate { it.attachmentId to it.remoteReference })
        assertTrue(result.clearsDraft(draft))
        assertFalse(result.clearsDraft(null))
        assertFalse(result.clearsDraft(draft.copy(text = "changed")))
        val subset = draft.copy(attachments = draft.attachments.take(1))
        assertFalse(result.clearsDraft(subset))
        assertTrue(subset.sendResult(fence, delivery) is SendFailed)
        assertTrue(draft.sendResult(fence, confirmed(AttachmentDraftRetention.CLEARED,
            listOf(receipts[0], receipts[0]))) is SendFailed)
        for (retention in listOf(AttachmentDraftRetention.PRESERVED, AttachmentDraftRetention.UNKNOWN)) {
            val retained = draft.sendResult(fence, confirmed(retention))
            assertTrue(retained is SendSucceeded)
            assertFalse(retained.clearsDraft(draft))
        }
        for (failure in listOf(
            AttachmentDeliveryResult.Rejected(operation, ids, AttachmentFailureCode.TURN_REJECTED),
            AttachmentDeliveryResult.Uncertain(operation, ids, AttachmentFailureCode.TURN_UNCERTAIN, receipts),
            AttachmentDeliveryResult.Unsupported(operation, ids, AttachmentFailureCode.CAPABILITY_UNSUPPORTED),
            null,
        )) {
            val failed = draft.sendResult(fence, failure) as SendFailed
            assertEquals(failure, failed.attachmentDelivery)
            assertFalse(failed.clearsDraft(draft))
        }
    }

    @Test
    fun retainedSelectionsBlockPlainSendAndSessionReplacementInvalidatesPicker() {
        val fence = SessionFence("session", 1L)
        val coordinator = HermesComposerAttachmentCoordinator()
        val retained = listOf(
            ComposerAttachmentState("one", "one", ComposerAttachmentStatus.PREPARING),
            ComposerAttachmentState("two", "two", ComposerAttachmentStatus.FAILED, failureCode = "read"),
            ComposerAttachmentState("three", "three", ComposerAttachmentStatus.UNCERTAIN, failureCode = "turn"),
        )
        assertEquals(retained, coordinator.project(retained))
        val retry = ComposerState(
            attachments = listOf(retained[1]),
            attachmentOperations = listOf(AttachmentOperationBinding(fence.sessionId, "retry", "file")),
        )
        assertEquals(AttachmentOperation(fence.sessionId, "retry"), coordinator.retryOperation(retry, fence))
        assertNull(coordinator.retryOperation(retry.copy(attachments = listOf(retained[2])), fence))
        assertNull(coordinator.retryOperation(retry, SessionFence("other", 2L)))
        for (item in retained) {
            val composer = ComposerState(draftText = "keep", attachments = listOf(item))
            val repository = InMemoryHermesUiRepository(HermesUiState(session = SessionState(fence), composer = composer))
            val actions = HermesChatActionDispatcher(repository, FailingModelPort)
            assertTrue(actions.isCurrent(fence))
            val outcome = actions.sendDraft(SendMessageIntent(fence, "plain", "keep"), null, coordinator)
            assertEquals(HermesChatActionResult.REJECTED, outcome.action)
            assertFalse(outcome.clearDraft)
            assertEquals(composer, repository.state.composer)
            repository.replaceSession(fence.sessionId)
            assertFalse(actions.isCurrent(fence))
        }
    }

    @Test
    fun ordinaryTextDispatchClearsTheLocalDraft() {
        val repository = InMemoryHermesUiRepository()
        val fence = repository.replaceSession("session")
        val plain = object : HermesFeaturePort by FailingModelPort {
            override fun send(intent: SendMessageIntent): SendResult =
                SendSucceeded(intent.fence, intent.operationToken, MessageState("reply", MessageRole.ASSISTANT, "done"))
        }
        val outcome = HermesChatActionDispatcher(repository, plain).sendDraft(
            SendMessageIntent(fence, "plain", "send"), null, HermesComposerAttachmentCoordinator(),
        )
        assertEquals(HermesChatActionResult.APPLIED, outcome.action)
        assertTrue(outcome.clearDraft)
        assertEquals(1, repository.state.messages.size)
    }

    @Test
    fun ordinaryZeroAttachmentSuccessStillAppliesWithoutCustody() {
        val repository = InMemoryHermesUiRepository()
        val fence = repository.replaceSession("session")
        assertTrue(repository.begin(SendMessageIntent(fence, "plain", "plain")))

        assertEquals(
            ApplyResult.APPLIED,
            repository.apply(
                SendSucceeded(fence, "plain", MessageState("reply", MessageRole.ASSISTANT, "done")),
            ),
        )
        assertEquals(listOf("reply"), repository.state.messages.map { it.id })
        assertNull(repository.state.composer.attachmentOperation)
        assertTrue(repository.state.composer.attachmentOperations.isEmpty())
    }

    @Test
    fun differentConfirmedAttachmentSuccessPreservesRetainedCustody() {
        val repository = InMemoryHermesUiRepository()
        val fence = repository.replaceSession("session")
        val attachmentA = AttachmentIdentity(
            AttachmentOperation(fence.sessionId, "attachment-a"),
            "43fe60de6d78242e309bcabcda0f8ccf72583fc7ad949aff1a97e12d3e5281d3",
            "43fe60de6d78242e309bcabcda0f8ccf72583fc7ad949aff1a97e12d3e5281d3",
            size = 18L,
        )
        val retainedA = AttachmentOperationBinding(
            sessionId = attachmentA.operation.sessionId,
            operationToken = attachmentA.operation.operationToken,
            attachmentId = attachmentA.attachmentId,
        )
        assertTrue(repository.begin(SendMessageIntent(fence, "attachment-a", "send A", retainedA)))
        assertEquals(
            ApplyResult.APPLIED,
            repository.apply(
                SendFailed(
                    fence,
                    "attachment-a",
                    HermesFeatureError(HermesErrorCode.FAILED, "attachment A uncertain"),
                    attachmentDelivery = AttachmentDeliveryResult.Uncertain(
                        operation = attachmentA.operation,
                        identities = listOf(attachmentA),
                        code = io.github.hermesandroid.AttachmentFailureCode.TURN_UNCERTAIN,
                    ),
                ),
            ),
        )
        assertEquals(retainedA, repository.state.composer.attachmentOperation)

        val operationB = AttachmentOperation(fence.sessionId, "attachment-b")
        val attachmentBId = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        val attachmentB = AttachmentIdentity(operationB, attachmentBId, attachmentBId, size = 18L)
        val receiptB = AttachmentUploadReceipt(
            operation = operationB,
            identity = attachmentB,
            remoteReference = "remote-b",
            confirmedSize = attachmentB.size,
            confirmedSha256 = attachmentB.sha256,
        )
        val deliveryB = AttachmentDeliveryResult.Confirmed(
            operation = operationB,
            identities = listOf(attachmentB),
            uploadReceipts = listOf(receiptB),
            turnReference = AttachmentTurnReference(operationB, listOf(attachmentB), "turn-b"),
            draftRetention = AttachmentDraftRetention.CLEARED,
        )
        val messageBindingB = AttachmentOperationBinding(
            sessionId = operationB.sessionId,
            operationToken = operationB.operationToken,
            attachmentId = attachmentB.attachmentId,
            remoteReference = receiptB.remoteReference,
        )
        assertTrue(repository.begin(SendMessageIntent(fence, "attachment-b", "send B")))
        assertEquals(
            ApplyResult.APPLIED,
            repository.apply(
                SendSucceeded(
                    fence,
                    "attachment-b",
                    MessageState(
                        "reply-b",
                        MessageRole.ASSISTANT,
                        "done B",
                        attachmentBindings = listOf(messageBindingB),
                    ),
                    attachmentDelivery = deliveryB,
                ),
            ),
        )
        assertEquals(retainedA, repository.state.composer.attachmentOperation)
        assertEquals(listOf("reply-b"), repository.state.messages.map { it.id })
    }
}
