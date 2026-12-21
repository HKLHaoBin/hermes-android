package io.github.hermesandroid.ui

import android.net.Uri
import io.github.hermesandroid.AttachmentCapabilityAdapter
import io.github.hermesandroid.AttachmentDeliveryResult
import io.github.hermesandroid.AttachmentDraft
import io.github.hermesandroid.AttachmentDraftRetention
import io.github.hermesandroid.AttachmentEnvelope
import io.github.hermesandroid.AttachmentFailureCode
import io.github.hermesandroid.AttachmentIdentity
import io.github.hermesandroid.AttachmentOperation
import io.github.hermesandroid.AttachmentPreparationResult
import io.github.hermesandroid.AttachmentSendRequest
import io.github.hermesandroid.AttachmentTurnReference
import io.github.hermesandroid.AttachmentUploadReceipt
import io.github.hermesandroid.PreparedAttachment
import io.github.hermesandroid.R
import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import io.github.hermesandroid.ui.chat.HermesChatActionDispatcher
import io.github.hermesandroid.ui.chat.HermesChatActionResult
import io.github.hermesandroid.ui.chat.HermesComposerAttachmentCoordinator
import io.github.hermesandroid.ui.chat.ComposerAttachmentSelections
import io.github.hermesandroid.ui.chat.PendingAttachmentPick
import io.github.hermesandroid.ui.chat.Pick
import io.github.hermesandroid.ui.chat.clearsDraft
import io.github.hermesandroid.ui.chat.composerActionNotice
import io.github.hermesandroid.ui.chat.modelControlTag
import io.github.hermesandroid.ui.chat.modelControlsAvailable
import io.github.hermesandroid.ui.chat.rejectedSendNotice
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
        assertEquals(retained, coordinator.project(ComposerState(attachments = retained)))
        val retry = ComposerState(
            attachments = listOf(retained[1].copy(attachmentId = "file", failureCode = AttachmentFailureCode.DRAFT_SAVE_FAILED.value)),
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
            val outcome = actions.sendDraft(SendMessageIntent(fence, "plain", "keep"), null)
            assertEquals(HermesChatActionResult.REJECTED, outcome.action)
            assertFalse(outcome.clearDraft)
            assertEquals(composer, repository.state.composer)
            repository.replaceSession(fence.sessionId)
            assertFalse(actions.isCurrent(fence))
        }
    }

    private val pickFence = SessionFence("picks", 1L)
    private val batch = AttachmentOperation(pickFence.sessionId, "original-batch")

    private fun file(name: String, bytes: ByteArray = name.toByteArray()): AttachmentEnvelope {
        val id = java.security.MessageDigest.getInstance("SHA-256").digest(bytes).joinToString("") { "%02x".format(it) }
        return AttachmentEnvelope(batch, AttachmentIdentity(batch, id, id, bytes.size.toLong()), name, "text/plain")
    }

    private class Picks : ComposerAttachmentSelections<AttachmentEnvelope>({ it }) {
        fun add(file: AttachmentEnvelope, composer: ComposerState = ComposerState()) =
            pick(file.operation, "content://picker/${file.filename}", file.filename, composer) { Pick.Ready(file) }
        fun files() = readyAttachments()
        fun request(text: String) = readyBatch(text) { draft, prepared -> draft to prepared }
    }

    @Test
    fun preSendCustodySurvivesDispatcherRecreationButNotOwnerOrGenerationChange() {
        val initial = HermesUiState(session = SessionState(pickFence), composer = ComposerState(draftText = "keep"))
        val repository = InMemoryHermesUiRepository(initial)
        fun actions(owner: HermesUiRepository) = HermesChatActionDispatcher(owner, FailingModelPort)
        val original = requireNotNull(actions(repository).attachmentsFor(pickFence))
        // Exercise real owner routing without constructing an Android Uri in a JVM test.
        original.pick(batch, "content://picker/one", "one", initial.composer) { Pick.Failed("read") }
        original.editedText = "edited"
        val recreated = actions(repository)
        val retained = requireNotNull(recreated.attachmentsFor(pickFence))
        assertTrue(original === retained)
        assertEquals("edited", retained.draftText(recreated.composerFor(initial)))
        retained.editedText = ""
        assertEquals("", requireNotNull(actions(repository).attachmentsFor(pickFence)).draftText(initial.composer))
        assertEquals(batch, retained.operation)
        val plain = SendMessageIntent(pickFence, "plain", recreated.composerFor(initial).draftText)
        assertEquals(HermesChatActionResult.REJECTED, recreated.send(plain))
        assertEquals(initial, repository.state)
        val other = requireNotNull(actions(InMemoryHermesUiRepository(initial)).attachmentsFor(pickFence))
        assertEquals("keep", other.draftText(initial.composer))
        assertTrue(other !== retained && other.canSend(initial.composer, null))
        val next = repository.replaceSession(pickFence.sessionId)
        assertNull(recreated.attachmentsFor(pickFence))
        assertNull(retained.operation)
        assertNull(retained.editedText)
        assertTrue(retained.project(ComposerState()).isEmpty())
        val fresh = requireNotNull(recreated.attachmentsFor(next))
        assertTrue(fresh !== retained && fresh.canSend(repository.state.composer, null))
    }

    @Test
    fun firstSendUsesReadyBatchWithoutCompositionTokenOrAdmittedSnapshot() {
        val initial = HermesUiState(session = SessionState(pickFence), composer = ComposerState(draftText = "existing text"))
        val repo = InMemoryHermesUiRepository(initial)
        val files = listOf(file("one"), file("two"))
        val retained = Picks().apply { files.forEach { add(it, initial.composer) } }
        val composer = HermesChatActionDispatcher(repo, FailingModelPort).composerFor(initial)
        assertTrue(composer.attachments.isEmpty() && composer.attachmentOperations.isEmpty())
        assertFalse(retained.canSend(composer, null))
        assertTrue(retained.canSend(composer, retained.operation))
        val (draft, prepared) = requireNotNull(retained.request(composer.draftText))
        assertEquals(AttachmentDraft(batch, "existing text", files), draft)
        assertEquals(files, prepared)
        retained.release()
        assertNull(retained.request(composer.draftText))
        assertTrue(retained.canSend(composer, null))
    }

    @Test
    fun dispatchRequiresTheEntireLivePreparedBatchBeforeAdmission() {
        val composer = ComposerState(draftText = "keep")
        val picks = Picks()
        val a = file("a")
        val b = file("b")
        val c = file("c")
        assertTrue(picks.canDispatch(composer, null, null))
        picks.add(a)
        val (stale, subset) = requireNotNull(picks.request(composer.draftText))
        picks.add(b)
        val before = picks.project(composer)
        assertFalse(picks.canDispatch(composer, null, null))
        assertFalse(picks.canDispatch(composer, stale, subset))
        for (wrong in listOf(listOf(a, c), listOf(a, b, c))) {
            assertFalse(picks.canDispatch(composer, stale.copy(attachments = wrong), wrong))
        }
        assertEquals(before, picks.project(composer))
        val (full, prepared) = requireNotNull(picks.request(composer.draftText))
        assertEquals(listOf(a, b), prepared)
        assertFalse(picks.canDispatch(composer, full, listOf(a, b.copy())))
        assertFalse(picks.canDispatch(composer, full.copy(attachments = listOf(a, c)), prepared))
        assertTrue(picks.canDispatch(composer, full, prepared))
        picks.editedText = "new text"
        assertFalse(picks.canDispatch(composer, full, prepared))
        val edited = requireNotNull(picks.request(picks.draftText(composer))).first
        assertEquals("new text", edited.text)
        assertTrue(picks.canDispatch(composer, edited, prepared))
        picks.editedText = ""
        assertFalse(picks.canDispatch(composer, edited, prepared))
        assertEquals(before, picks.project(composer))
    }

    @Test
    fun differentUrisWithDuplicateBytesKeepFirstReadySelection() {
        val bytes = "same content".toByteArray()
        val first = file("original", bytes)
        val picks = Picks()
        picks.add(first)
        picks.add(file("alias", bytes.copyOf()))
        assertEquals(listOf(first), picks.files())
        assertTrue(picks.canSend(ComposerState(), batch))
    }

    @Test
    fun readyRemovalRequiresLiveLocalIdentityAndPreservesSiblingAndDraft() {
        val composer = ComposerState()
        val sibling = file("two")
        val picks = Picks().apply { editedText = "keep"; add(file("one")); add(sibling) }
        val rows = picks.project(composer)
        val first = rows.first()
        val revision = picks.custodyRevision
        picks.remove(first.copy(), composer)
        picks.remove(first, composer.copy(isSending = true))
        picks.remove(first, composer.copy(activeOperationToken = batch.operationToken))
        picks.remove(first, composer.copy(attachments = rows))
        assertEquals(revision, picks.custodyRevision)
        assertEquals(rows, picks.project(composer))
        assertTrue(picks.canRemove(first, composer))
        picks.remove(first, composer)
        assertTrue(picks.custodyRevision > revision)
        assertEquals(listOf(sibling), picks.files())
        assertTrue(picks.canSend(composer, batch))
        picks.remove(rows.last(), composer)
        assertNull(picks.operation)
        assertTrue(picks.project(composer).isEmpty())
        assertEquals("keep", picks.draftText(composer))
    }

    @Test
    fun invalidPickCanBeRemovedWithoutLosingReplacementOrText() {
        val composer = ComposerState(draftText = "keep")
        val picks = Picks()
        picks.pick(batch, "content://picker/large", "large", composer) { Pick.Failed("attachment_too_large") }
        val invalid = picks.project(composer).single()
        val replacement = file("replacement")
        picks.add(replacement, composer)
        assertFalse(picks.canSend(composer, batch))
        picks.remove(invalid)
        assertEquals(listOf(replacement), picks.files())
        assertTrue(picks.canSend(composer, batch))
        assertEquals("keep", composer.draftText)
    }

    // Exercise owned result application from the metadata-only admission snapshot, without Android URI stubs.
    private fun applyDraft(draft: AttachmentDraft, result: SendResult, previous: ComposerState = ComposerState()): ComposerState {
        val admitted = previous.withAttachmentDraft(draft).copy(attachmentOperations = draft.attachments.map {
            AttachmentOperationBinding(batch.sessionId, batch.operationToken, it.identity.attachmentId)
        })
        val initial = HermesUiState(session = SessionState(pickFence), composer = admitted)
        val repo = InMemoryHermesUiRepository(initial)
        assertTrue(repo.begin(SendMessageIntent(pickFence, batch.operationToken, draft.text)))
        assertEquals(ApplyResult.APPLIED, repo.apply(result))
        return HermesChatActionDispatcher(repo, FailingModelPort).composerFor(initial)
    }

    @Test
    fun unsupportedDeliverySurvivesRecreationWithoutRepickOrSend() {
        val file = file("one")
        val draft = AttachmentDraft(batch, "keep text", listOf(file))
        val delivery = AttachmentDeliveryResult.Unsupported(batch, listOf(file.identity), AttachmentFailureCode.CAPABILITY_UNSUPPORTED)
        val result = draft.sendResult(pickFence, delivery)
        val state = applyDraft(draft, result)
        assertEquals(draft.text, state.draftText)
        assertEquals(batch.operationToken, state.attachmentOperations.single().operationToken)
        val original = Picks().apply { add(file); finish(result, false) }
        for (picks in listOf(original, Picks())) {
            val item = picks.project(state).single()
            assertEquals(file.identity.attachmentId, item.attachmentId)
            assertEquals(ComposerAttachmentStatus.UNSUPPORTED, item.status)
            assertEquals(delivery.code.value, item.failureCode)
            assertFalse(picks.canRemove(item))
            assertNull(picks.retryOperation(state, pickFence))
            assertFalse(picks.canPick(state, pickFence))
            picks.pick(batch, "content://picker/one", file.filename, state) { error("unexpected preparation") }
            assertFalse(picks.canSend(state, batch))
            assertFalse(picks.canSend(state, null))
        }
    }

    @Test
    fun unsupportedPreparationAllowsRemovalOrSameUriRetry() {
        val composer = ComposerState(draftText = "keep")
        val picks = Picks()
        picks.pick(batch, "content://picker/one", "one", composer) { Pick.Failed(AttachmentFailureCode.UNSUPPORTED_URI.value) }
        val invalid = picks.project(composer).single()
        assertTrue(picks.canRemove(invalid))
        assertTrue(picks.canPick(composer, pickFence))
        picks.add(file("one"), composer)
        assertTrue(picks.canSend(composer, batch))
    }

    @Test
    fun uncertainDraftSurvivesRecreationWithoutReplay() {
        val draft = AttachmentDraft(batch, "submitted text", listOf(file("one")))
        val ids = draft.attachments.map { it.identity }
        val uncertain = AttachmentDeliveryResult.Uncertain(batch, ids, AttachmentFailureCode.TURN_UNCERTAIN)
        for (delivery in listOf(uncertain, null)) {
            val state = applyDraft(draft, draft.sendResult(pickFence, delivery))
            val fresh = HermesComposerAttachmentCoordinator()
            assertEquals(draft.text, state.draftText)
            assertEquals(ComposerAttachmentStatus.UNCERTAIN, fresh.project(state).single().status)
            assertEquals(batch.operationToken, state.attachmentOperations.single().operationToken)
            assertNull(fresh.retryOperation(state, pickFence))
            assertFalse(fresh.canPick(state, pickFence))
            assertFalse(fresh.canSend(state, null))
        }
    }

    @Test
    fun cachedDeliveryRejectionsCannotBeRepickedOrResent() {
        val one = file("one")
        val draft = AttachmentDraft(batch, "keep", listOf(one))
        for (code in listOf(AttachmentFailureCode.CAPABILITY_REJECTED, AttachmentFailureCode.UPLOAD_REJECTED,
            AttachmentFailureCode.TURN_REJECTED, AttachmentFailureCode.DRAFT_SAVE_FAILED)) {
            val result = draft.sendResult(pickFence, AttachmentDeliveryResult.Rejected(batch, listOf(one.identity), code))
            val state = applyDraft(draft, result)
            for (picks in listOf(Picks(), Picks().apply { add(one); finish(result, false) })) {
                assertEquals(code.value, picks.project(state).single().failureCode)
                assertNull(picks.retryOperation(state, pickFence))
                assertFalse(picks.canPick(state, pickFence))
                picks.pick(batch, "content://picker/one", "one", state) { error("cached rejection") }
                assertFalse(picks.canSend(state, batch))
                assertFalse(picks.canSend(state, null))
            }
        }
    }

    @Test
    fun rejectedBatchIgnoresExtraPicksAndConfirmedRetryStaysClearedAfterRecreation() {
        val files = listOf(file("a"), file("b"))
        val draft = AttachmentDraft(batch, "actual send text", files)
        val ids = files.map { it.identity }
        val rejection = AttachmentDeliveryResult.Rejected(batch, ids, AttachmentFailureCode.DRAFT_SAVE_FAILED,
            draftRetention = AttachmentDraftRetention.UNKNOWN)
        val failure = draft.sendResult(pickFence, rejection)
        val failed = applyDraft(draft, failure)
        assertEquals(draft.text, failed.draftText)
        assertEquals(ids.map { it.attachmentId }, failed.attachments.map { it.selectionId })
        val original = Picks().apply { editedText = draft.text; files.forEach { add(it) }; finish(failure, false) }
        for (picks in listOf(original, Picks())) {
            assertEquals(failed.attachments, picks.project(failed))
            assertEquals(batch, picks.retryOperation(failed, pickFence))
            assertTrue(picks.canPick(failed, pickFence))
            assertFalse(picks.canRemove(failed.attachments.first()))
            picks.add(file("extra"), failed)
            assertEquals(failed.attachments, picks.project(failed))
            assertFalse(picks.canSend(failed, null))
            picks.add(files.last(), failed)
            assertFalse(picks.canSend(failed, batch))
            assertTrue(picks.canPick(failed, pickFence))
            picks.pick(batch, "content://picker/a", "a", failed) { Pick.Failed("read") }
            assertTrue(picks.canPick(failed, pickFence))
            assertFalse(picks.canSend(failed, batch))
            picks.add(files.first(), failed)
            assertEquals(files.toSet(), picks.files().toSet())
            assertFalse(picks.canPick(failed, pickFence))
            assertFalse(picks.canPick(ComposerState(), pickFence))
            assertEquals(batch, picks.retryOperation(failed, pickFence))
            assertTrue(picks.canSend(failed, batch))
            val retry = draft.copy(attachments = picks.files())
            val refresh = failed.copy(attachments = failed.attachments.map { it.copy() },
                attachmentOperations = failed.attachmentOperations.map { it.copy() })
            assertTrue(picks.project(refresh).all { it.status == ComposerAttachmentStatus.READY })
            assertTrue(picks.canDispatch(refresh, retry, picks.files()))
            for (changed in listOf(
                refresh.copy(attachmentOperations = refresh.attachmentOperations.map { it.copy(operationToken = "other") }),
                refresh.copy(attachmentOperations = refresh.attachmentOperations.map { it.copy(sessionId = "other") }),
                refresh.copy(attachments = refresh.attachments.map { it.copy(filename = "changed") }),
                refresh.copy(attachments = refresh.attachments.map { it.copy(attachmentId = file("other").identity.attachmentId) }),
            )) {
                assertTrue(picks.project(changed).any { it.status == ComposerAttachmentStatus.FAILED })
                assertFalse(picks.canDispatch(changed, retry, picks.files()))
            }
            val receipts = ids.map { AttachmentUploadReceipt(batch, it, "ref-${it.attachmentId}", it.size, it.sha256) }
            val confirmation = AttachmentDeliveryResult.Confirmed(batch, ids, receipts,
                AttachmentTurnReference(batch, ids, "turn"), AttachmentDraftRetention.CLEARED)
            val success = retry.sendResult(pickFence, confirmation)
            val preserved = AttachmentDeliveryResult.Confirmed(batch, ids, receipts,
                confirmation.turnReference, AttachmentDraftRetention.PRESERVED)
            val retained = applyDraft(retry, retry.sendResult(pickFence, preserved), failed)
            assertEquals(retry.text, retained.draftText)
            assertEquals(files.size, retained.attachments.size)
            assertTrue(retained.attachments.all { it.status == ComposerAttachmentStatus.CONFIRMED })
            assertFalse(Picks().canPick(retained, pickFence))
            val cleared = applyDraft(retry, success, failed)
            picks.finish(success, success.clearsDraft(retry))
            assertNull(picks.retryOperation(refresh, pickFence))
            assertFalse(picks.canSend(refresh, batch))
            assertTrue(picks.project(refresh).isEmpty())
            assertTrue(picks.canPick(refresh, pickFence))
            assertTrue(picks.canDispatch(refresh, null, null))
            picks.pick(batch, "content://picker/alias", "a", refresh) { error("confirmed replay") }
            assertTrue(picks.canSend(cleared, null))
            val fresh = HermesComposerAttachmentCoordinator()
            assertEquals("", cleared.draftText)
            assertEquals("", picks.draftText(failed))
            assertTrue(fresh.project(cleared).isEmpty())
            assertTrue(fresh.canSend(cleared, null))
            val next = batch.copy(operationToken = "new-batch")
            val file = files.first()
            picks.add(file.copy(operation = next, identity = file.identity.copy(operation = next)), refresh)
            assertEquals(next, picks.operation)
            assertTrue(picks.canSend(refresh, next))
        }
    }

    @Test
    fun clearedRetryRejectsStaleCustodyButAllowsPlainSendAndNewPick() {
        val draft = AttachmentDraft(batch, "submitted", listOf(file("a"), file("b")))
        val ids = draft.attachments.map { it.identity }
        val failure = draft.sendResult(pickFence, AttachmentDeliveryResult.Rejected(batch, ids,
            AttachmentFailureCode.DRAFT_SAVE_FAILED, draftRetention = AttachmentDraftRetention.UNKNOWN))
        val failed = applyDraft(draft, failure)
        val session = SessionState(pickFence)
        val admitted = failed.withAttachmentDraft(draft)
        val repo = InMemoryHermesUiRepository(HermesUiState(session = session, composer = admitted))
        val receipts = ids.map { AttachmentUploadReceipt(batch, it, "ref-${it.attachmentId}", it.size, it.sha256) }
        val success = draft.sendResult(pickFence, AttachmentDeliveryResult.Confirmed(batch, ids, receipts,
            AttachmentTurnReference(batch, ids, "turn"), AttachmentDraftRetention.CLEARED))
        assertTrue(repo.begin(SendMessageIntent(pickFence, batch.operationToken, draft.text)))
        assertEquals(ApplyResult.APPLIED, repo.apply(success))
        val owner = repo.attachmentOwner.coordinator
        fun read(token: String, composer: ComposerState): ComposerState {
            assertTrue(repo.begin(ReadSessionIntent(pickFence, token)))
            val snapshot = SessionReadSnapshot(session.copy(title = token), composer = composer)
            assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(pickFence, token, snapshot)))
            assertEquals(token, repo.state.session?.title)
            return repo.state.composer
        }
        assertEquals(ComposerState(), read("stale", failed.copy()))
        owner.finish(success, success.clearsDraft(draft))
        val restoredPlain = ComposerState(draftText = "new plain draft")
        assertEquals(restoredPlain.draftText, owner.draftText(read("plain-draft", restoredPlain)))
        assertEquals(restoredPlain, read("cleared-failure", failed))
        assertTrue(owner.canDispatch(repo.state.composer, null, null))
        owner.editedText = "next"
        val actions = HermesChatActionDispatcher(repo, object : HermesFeaturePort by FailingModelPort {
            override fun send(intent: SendMessageIntent): SendResult {
                assertTrue(read("during", failed).isSending)
                return SendSucceeded(pickFence, intent.operationToken, MessageState("plain", MessageRole.USER, intent.text))
            }
        })
        assertEquals("next", owner.draftText(read("again", failed)))
        assertEquals(HermesChatActionResult.APPLIED, actions.send(SendMessageIntent(pickFence, "plain", "next")))
        assertEquals("next", repo.state.messages.single().text)
        val clean = read("after", failed)
        assertTrue(owner.canPick(clean, pickFence))
        val next = batch.copy(operationToken = "next-batch")
        owner.pick(next, "content://picker/new", "new", clean) { Pick.Failed("read") }
        assertEquals("new", owner.project(clean).single().filename)
        owner.remove(owner.project(clean).single())
        val mixed = failed.copy(attachmentOperations = listOf(failed.attachmentOperations.first(),
            failed.attachmentOperations.last().copy(operationToken = next.operationToken)))
        assertEquals(mixed, read("mixed", mixed))
        assertFalse(owner.canPick(mixed, pickFence))
        assertFalse(owner.canSend(mixed, null))
        val partial = failed.copy(attachments = failed.attachments.take(1), attachmentOperations = failed.attachmentOperations.take(1))
        assertFalse(owner.canPick(read("partial", partial), pickFence))
        val other = failed.copy(draftText = "other", attachmentOperations = failed.attachmentOperations.map {
            it.copy(operationToken = next.operationToken)
        })
        assertEquals(other, read("other", other))
        assertEquals(other, read("late", failed))
        assertEquals(next, owner.retryOperation(repo.state.composer, pickFence))
        assertEquals(other.draftText, owner.draftText(repo.state.composer))
    }

    @Test
    fun settledReadReplacesPartialRetryRowsInRepositoryOrderAfterReattachment() {
        val files = listOf(file("one"), file("two"))
        val draft = AttachmentDraft(batch, "submitted", files)
        val ids = files.map { it.identity }
        val released = applyDraft(draft, draft.sendResult(pickFence, AttachmentDeliveryResult.Rejected(
            batch, ids, AttachmentFailureCode.DRAFT_SAVE_FAILED, draftRetention = AttachmentDraftRetention.UNKNOWN)))
        val result = draft.sendResult(pickFence,
            AttachmentDeliveryResult.Uncertain(batch, ids, AttachmentFailureCode.TURN_UNCERTAIN))
        val uncertain = applyDraft(draft, result)
        val session = SessionState(pickFence)
        val repo = InMemoryHermesUiRepository(HermesUiState(session = session))
        fun read(token: String, composer: ComposerState) {
            assertTrue(repo.begin(ReadSessionIntent(pickFence, token)))
            assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(pickFence, token,
                SessionReadSnapshot(session, composer = composer))))
        }
        read("released", released)
        val before = repo.state
        val owner = repo.attachmentOwner.coordinator
        // Exercise the same selection rules with verified envelopes instead of Android Uri.
        val picks = Picks()
        picks.add(files.last(), before.composer)
        assertEquals(listOf(ComposerAttachmentStatus.FAILED, ComposerAttachmentStatus.READY),
            picks.project(before.composer).map { it.status })
        assertTrue(picks.canPick(before.composer, pickFence))
        assertFalse(picks.canSend(before.composer, batch))
        read("settled", uncertain)
        picks.rememberDisposition(repo.state.composer)
        for (action in listOf("reattach", "stale")) {
            if (action == "stale") read(action, released.copy())
            val actions = HermesChatActionDispatcher(repo, FailingModelPort)
            assertTrue(actions.attachmentsFor(pickFence) === owner)
            val current = actions.composerFor(before)
            assertEquals(uncertain, current)
            val rows = picks.project(current)
            assertEquals(uncertain.attachments, rows)
            assertEquals(ids.map { it.attachmentId }, rows.map { it.attachmentId })
            assertTrue(rows.all { it.status == ComposerAttachmentStatus.UNCERTAIN })
            assertFalse(picks.canPick(current, pickFence))
            assertFalse(picks.canSend(current, batch))
            assertFalse(picks.canDispatch(current, null, null))
            assertEquals(listOf(files.last()), picks.files())
        }
        val reordered = uncertain.copy(attachments = uncertain.attachments.reversed(),
            attachmentOperations = uncertain.attachmentOperations.reversed())
        read("reordered", reordered)
        val reattached = HermesChatActionDispatcher(repo, FailingModelPort).composerFor(before)
        assertEquals(reordered.attachments, picks.project(reattached))
        assertFalse(picks.canSend(reattached, batch))
        // A completed local delivery still takes precedence over an old released snapshot.
        val local = Picks().apply { files.forEach { add(it, released) } }
        assertTrue(local.canDispatch(released, draft, local.files()))
        local.finish(result, false)
        assertEquals(uncertain.attachments, local.project(released))
    }

    @Test
    fun reconciledReadSupersedesLocalUncertaintyWithoutClearingOrReplayingAfterReattachment() {
        val files = listOf(file("one"), file("two"))
        val draft = AttachmentDraft(batch, "retained text", files)
        val ids = files.map { it.identity }
        val released = applyDraft(draft, draft.sendResult(pickFence, AttachmentDeliveryResult.Rejected(
            batch, ids, AttachmentFailureCode.DRAFT_SAVE_FAILED, draftRetention = AttachmentDraftRetention.UNKNOWN)))
        val local = Picks().apply { files.forEach { add(it, released) } }
        val prepared = local.files()
        assertTrue(local.canDispatch(released, draft, prepared))

        // Use the admitted metadata snapshot and the same typed result for the repository and local files.
        val session = SessionState(pickFence)
        val admitted = released.withAttachmentDraft(draft)
        val repo = InMemoryHermesUiRepository(HermesUiState(session = session, composer = admitted))
        val owner = repo.attachmentOwner.coordinator
        val uncertain = draft.sendResult(pickFence,
            AttachmentDeliveryResult.Uncertain(batch, ids, AttachmentFailureCode.TURN_UNCERTAIN))
        assertTrue(repo.begin(SendMessageIntent(pickFence, batch.operationToken, draft.text)))
        assertEquals(ApplyResult.APPLIED, repo.apply(uncertain))
        local.finish(uncertain, false, draft.text)
        val before = repo.state
        local.rememberDisposition(before.composer)
        val original = before.composer.attachments
        assertEquals(2, original.size)
        assertTrue(original.all { it.status == ComposerAttachmentStatus.UNCERTAIN && it.remoteReference == null })
        assertEquals(original, local.project(ComposerState()))
        assertEquals(original, local.project(released))

        val rejection = "Send rejected by the current session state."
        val actionError = rejectedSendNotice(draft, before.composer, rejection)
        assertNull(actionError)
        val uncertainNotice = "Attachment delivery is uncertain. Draft retained."
        // The recorded uncertain turn leaves a non-empty composer error; with a null draft the
        // shell suppresses the rejection notice rather than surfacing the stale composer error.
        assertNull(rejectedSendNotice(null, before.composer, rejection))
        // With the composer error cleared and an empty draft, the rejection notice passes through verbatim.
        val errorFreeComposer = before.composer.copy(error = null)
        assertEquals(rejection, rejectedSendNotice(null, errorFreeComposer, rejection))
        assertEquals(rejection, rejectedSendNotice(draft, released, rejection))
        assertEquals(rejection, rejectedSendNotice(draft, before.composer.copy(attachments = original.take(1)), rejection))
        assertEquals(rejection, rejectedSendNotice(draft, before.composer.copy(
            attachmentOperations = before.composer.attachmentOperations.map { it.copy(operationToken = "other") }), rejection))
        val notice = composerActionNotice(actionError, local.project(before.composer), uncertainNotice)
        assertTrue(notice?.contains("uncertain") == true)
        for (error in listOf(rejection, "Stop rejected", "Send deferred", "provider unavailable")) {
            assertEquals(error, composerActionNotice(error, original, uncertainNotice))
        }

        fun read(token: String, snapshot: ComposerState): ComposerState {
            assertTrue(repo.begin(ReadSessionIntent(pickFence, token)))
            assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(pickFence, token,
                SessionReadSnapshot(session.copy(title = token), composer = snapshot))))
            assertEquals(token, repo.state.session?.title)
            val reattached = HermesChatActionDispatcher(repo, FailingModelPort)
            assertTrue(reattached.attachmentsFor(pickFence) === owner)
            return reattached.composerFor(before).also { local.rememberDisposition(it) }
        }
        assertEquals(original, local.project(read("omitted", ComposerState())))
        assertEquals(original, local.project(read("stale", released)))
        assertEquals(notice, composerActionNotice(actionError, local.project(repo.state.composer), uncertainNotice))
        for (version in listOf("initial", "updated")) {
            val receipts = ids.map { AttachmentUploadReceipt(batch, it, "$version-${it.attachmentId}", it.size, it.sha256) }
            val confirmation = draft.sendResult(pickFence, AttachmentDeliveryResult.Confirmed(batch, ids, receipts,
                AttachmentTurnReference(batch, ids, "turn"), AttachmentDraftRetention.PRESERVED))
            assertFalse(confirmation.clearsDraft(draft))
            val reconciled = admitted.afterAttachmentSend(confirmation)
            assertEquals(before.composer.attachmentOperations, reconciled.attachmentOperations)
            assertTrue(reconciled.attachmentOperations.all { it.remoteReference == null })
            val reordered = reconciled.copy(attachments = reconciled.attachments.reversed(),
                attachmentOperations = reconciled.attachmentOperations.reversed())
            val current = read(version, reordered)
            assertEquals(reordered, current)
            val rows = local.project(current)
            assertEquals(current.attachments, rows)
            assertEquals(ids.reversed().map { it.attachmentId }, rows.map { it.attachmentId })
            assertEquals(receipts.reversed().map { it.remoteReference }, rows.map { it.remoteReference })
            assertTrue(rows.all { it.status == ComposerAttachmentStatus.CONFIRMED && it.failureCode == null })
            assertNull(composerActionNotice(actionError, rows, uncertainNotice))
            assertEquals(rejection, composerActionNotice(rejection, rows, uncertainNotice))
            assertEquals(draft.text, local.draftText(current))
            assertEquals(files, local.files())
            assertNull(local.retryOperation(current, pickFence))
            assertFalse(local.canPick(current, pickFence))
            assertFalse(local.canSend(current, batch))
            assertFalse(local.canDispatch(current, draft, prepared))
            assertFalse(local.canDispatch(current, null, null))
            assertFalse(repo.begin(SendMessageIntent(pickFence, "plain", draft.text)))
            assertEquals(rows, local.project(read("missing-$version", ComposerState())))
            assertEquals(rows, local.project(read("released-$version", released)))
            for (edit in listOf("my edit", "")) {
                local.editedText = edit
                assertEquals(edit, local.draftText(current))
                assertEquals(rows, local.project(current))
            }
            local.editedText = null

            // Neither a valid subset nor a different operation owns the complete local batch.
            val subset = current.copy(attachments = rows.take(1), attachmentOperations = current.attachmentOperations.take(1))
            val other = current.copy(attachmentOperations = current.attachmentOperations.map { it.copy(operationToken = "other") })
            for (unmatched in listOf(subset, other)) {
                assertTrue(local.project(unmatched).containsAll(original))
                assertFalse(local.canDispatch(unmatched, draft, prepared))
            }
        }
    }

    @Test
    fun unacceptedPicksCannotPinThePreviousReleasedBatchAfterReattachment() {
        val files = listOf(file("one"), file("two"))
        val draft = AttachmentDraft(batch, "new text", files)
        val failure = draft.sendResult(pickFence, AttachmentDeliveryResult.Rejected(batch, files.map { it.identity },
            AttachmentFailureCode.DRAFT_SAVE_FAILED, draftRetention = AttachmentDraftRetention.UNKNOWN))
        val released = applyDraft(draft, failure)
        val old = batch.copy(operationToken = "old")
        val previous = released.copy(draftText = "old text", attachmentOperations = released.attachmentOperations.map {
            it.copy(operationToken = old.operationToken)
        })
        val wrong = file("unrelated").let { it.copy(operation = old, identity = it.identity.copy(operation = old)) }
        val session = SessionState(pickFence)
        val before = HermesUiState(session = session, composer = previous)
        val repo = InMemoryHermesUiRepository(before)
        val owner = repo.attachmentOwner.coordinator
        val picks = Picks()
        picks.add(wrong, previous)
        assertNull(picks.pickNotice)
        assertEquals(R.string.attachment_not_added, picks.pickNoticeRes)
        assertNull(picks.operation)
        assertEquals(previous.attachments, picks.project(previous))
        owner.pick(old, "content://picker/missing", "missing", previous) { Pick.Failed("read") }
        val failed = owner.project(previous).single { owner.canRemove(it) }
        assertTrue(repo.begin(ReadSessionIntent(pickFence, "restore-next")))
        assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(pickFence, "restore-next",
            SessionReadSnapshot(session, composer = released))))
        val actions = HermesChatActionDispatcher(repo, FailingModelPort)
        val live = requireNotNull(actions.attachmentsFor(pickFence))
        assertTrue(live === owner)
        val current = actions.composerFor(before)
        assertEquals(released, current)
        assertTrue(live.project(current).any { it === failed })
        live.remove(failed)
        assertNull(live.operation)
        assertEquals(batch, live.retryOperation(current, pickFence))
        assertTrue(live.canPick(current, pickFence))
        assertEquals(batch, picks.retryOperation(current, pickFence))
        assertTrue(picks.canPick(current, pickFence))
        assertFalse(picks.canDispatch(current, null, null))
        val plain = SendMessageIntent(pickFence, "plain", draft.text)
        assertFalse(repo.begin(plain))
        assertEquals(HermesChatActionResult.REJECTED, actions.send(plain))
        picks.add(files.first(), current)
        picks.add(file("unrelated"), current)
        picks.pick(batch, "content://picker/failed", "failed", current) { Pick.Failed("read") }
        picks.remove(picks.project(current).single { picks.canRemove(it) })
        assertEquals(listOf(files.first()), picks.files())
        assertEquals(batch, picks.retryOperation(ComposerState(), pickFence))
        assertEquals(draft.text, picks.draftText(ComposerState()))
        assertFalse(picks.canSend(current, batch))
        assertFalse(picks.canDispatch(current, draft, picks.files()))
        assertFalse(picks.canDispatch(current, null, null))
        picks.add(files.last(), current)
        assertTrue(picks.canDispatch(current, draft, picks.files()))
        assertFalse(picks.canDispatch(current, draft, picks.files().reversed()))
        assertFalse(picks.canDispatch(current, draft.copy(text = previous.draftText), picks.files()))
        picks.finish(failure, false)
        assertEquals(batch, picks.retryOperation(current, pickFence))
        assertEquals(draft.text, picks.draftText(ComposerState()))
    }

    @Test
    fun rejectedPickDoesNotOverrideAnotherRestoredDraftAfterReattachment() {
        val first = file("first")
        val draft = AttachmentDraft(batch, "first text", listOf(first))
        val released = applyDraft(draft, draft.sendResult(pickFence, AttachmentDeliveryResult.Rejected(
            batch, listOf(first.identity), AttachmentFailureCode.DRAFT_SAVE_FAILED,
            draftRetention = AttachmentDraftRetention.UNKNOWN)))
        val next = batch.copy(operationToken = "other")
        val second = file("second").let { it.copy(operation = next, identity = it.identity.copy(operation = next)) }
        val other = AttachmentDraft(next, "second text", listOf(second))
        val rejected = other.sendResult(pickFence, AttachmentDeliveryResult.Rejected(next,
            listOf(second.identity), AttachmentFailureCode.TURN_REJECTED))
        val terminal = ComposerState(attachmentOperations = listOf(
            AttachmentOperationBinding(next.sessionId, next.operationToken, second.identity.attachmentId),
        )).withAttachmentDraft(other).afterAttachmentSend(rejected)
        val session = SessionState(pickFence)
        for (cleared in listOf(false, true)) for (edit in listOf(null, "edited", "")) {
            val before = HermesUiState(session = session, composer = released)
            val repo = InMemoryHermesUiRepository(before)
            val owner = repo.attachmentOwner.coordinator
            val picks = Picks()
            val accepted = Picks()
            if (cleared) {
                val success = SendSucceeded(pickFence, "previous", MessageState("sent", MessageRole.USER, "sent"))
                picks.finish(success, success.clearsDraft(null))
                accepted.finish(success, success.clearsDraft(null))
                owner.finish(success, success.clearsDraft(null))
            }
            if (edit != null) {
                picks.editedText = edit
                accepted.editedText = edit
                owner.editedText = edit
            }
            assertEquals(edit ?: draft.text, picks.draftText(released))
            val priorEdit = picks.editedText
            accepted.add(first, released)
            assertEquals(batch, accepted.operation)
            assertEquals(priorEdit, accepted.editedText)
            assertEquals(edit ?: draft.text, accepted.draftText(ComposerState()))
            assertEquals(edit == null, accepted.canDispatch(released, draft, accepted.files()))
            picks.add(file("unrelated"), released)
            assertNull(picks.pickNotice)
            assertEquals(R.string.attachment_not_added, picks.pickNoticeRes)
            assertEquals(priorEdit, picks.editedText)
            assertNull(picks.operation)
            assertEquals(released.attachments, picks.project(released))
            assertTrue(picks.canPick(released, pickFence))
            owner.pick(batch, "content://picker/unavailable", "unavailable", released) { Pick.Failed("read") }
            assertTrue(repo.begin(ReadSessionIntent(pickFence, "other-draft")))
            assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(pickFence, "other-draft",
                SessionReadSnapshot(session, composer = terminal))))
            val actions = HermesChatActionDispatcher(repo, FailingModelPort)
            val live = requireNotNull(actions.attachmentsFor(pickFence))
            assertTrue(live === owner)
            val current = actions.composerFor(before)
            assertEquals(terminal, current)
            accepted.rememberDisposition(current)
            assertEquals(edit ?: other.text, accepted.draftText(current))
            assertEquals(listOf(first), accepted.files())
            assertFalse(accepted.canDispatch(current, draft, accepted.files()))
            assertFalse(accepted.canDispatch(current, null, null))
            picks.rememberDisposition(current)
            assertEquals(edit ?: other.text, picks.draftText(current))
            assertEquals(edit ?: other.text, live.draftText(current))
            assertEquals(terminal.attachments, picks.project(current))
            assertFalse(picks.canPick(current, pickFence))
            assertFalse(picks.canSend(current, next))
            assertFalse(live.canDispatch(current, null, null))
        }
    }

    @Test
    fun restoredUncertaintyFencesLaterReleasedSnapshotWithoutLocalSelections() {
        val draft = AttachmentDraft(batch, "submitted", listOf(file("one"), file("two")))
        val ids = draft.attachments.map { it.identity }
        val uncertain = applyDraft(draft, draft.sendResult(pickFence,
            AttachmentDeliveryResult.Uncertain(batch, ids, AttachmentFailureCode.TURN_UNCERTAIN)))
        val released = applyDraft(draft, draft.sendResult(pickFence, AttachmentDeliveryResult.Rejected(
            batch, ids, AttachmentFailureCode.DRAFT_SAVE_FAILED, draftRetention = AttachmentDraftRetention.UNKNOWN)))
        assertEquals(uncertain.attachmentOperations, released.attachmentOperations)
        assertTrue(uncertain.attachments.all { it.status == ComposerAttachmentStatus.UNCERTAIN })
        val session = SessionState(pickFence)
        for (initial in listOf(ComposerState(), uncertain)) {
            val repo = InMemoryHermesUiRepository(HermesUiState(session = session, composer = initial))
            fun read(token: String, composer: ComposerState) {
                assertTrue(repo.begin(ReadSessionIntent(pickFence, token)))
                val snapshot = SessionReadSnapshot(session.copy(title = token), composer = composer)
                assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(pickFence, token, snapshot)))
                assertEquals(token, repo.state.session?.title)
            }
            val owner = repo.attachmentOwner.coordinator
            if (initial.attachments.isEmpty()) read("restore", uncertain)
            assertNull(owner.operation)
            assertEquals(uncertain, repo.state.composer)
            read("stale", released.copy())
            val actions = HermesChatActionDispatcher(repo, FailingModelPort)
            val current = actions.composerFor(HermesUiState(session = session, composer = released))
            assertTrue(actions.attachmentsFor(pickFence) === owner)
            assertEquals(uncertain, current)
            assertEquals(uncertain.attachments, owner.project(current))
            for (snapshot in listOf(current, released)) {
                assertNull(owner.retryOperation(snapshot, pickFence))
                assertFalse(owner.canPick(snapshot, pickFence))
                owner.pick(batch, "content://picker/alias", "one", snapshot) { error("replayed pick") }
                assertFalse(owner.canSend(snapshot, batch))
                assertFalse(owner.canDispatch(snapshot, null, null))
            }
            assertNull(owner.request(draft.text))
            // Exercise the typed request gate with the exact live envelopes, without Android Uri.
            val picks = Picks().apply { draft.attachments.forEach { add(it, released) } }
            val (retry, prepared) = requireNotNull(picks.request(draft.text))
            assertTrue(picks.canDispatch(released, retry, prepared))
            picks.rememberDisposition(current)
            assertFalse(picks.canDispatch(current, retry, prepared))
            assertFalse(picks.canDispatch(released, retry, prepared))
            val plain = SendMessageIntent(pickFence, "plain", draft.text)
            val typed = SendMessageIntent(pickFence, batch.operationToken, draft.text, released.attachmentOperations.first())
            for (intent in listOf(plain, typed)) {
                assertFalse(repo.begin(intent))
                assertEquals(HermesChatActionResult.REJECTED, actions.send(intent))
            }
            assertTrue(repo.state.messages.isEmpty())
            val next = batch.copy(operationToken = "different")
            val other = released.copy(attachmentOperations = released.attachmentOperations.map {
                it.copy(operationToken = next.operationToken)
            })
            read("other", other)
            read("again", released)
            assertEquals(other, repo.state.composer)
            assertEquals(next, owner.retryOperation(other, pickFence))
            assertTrue(owner.canPick(other, pickFence))
        }
    }

    @Test
    fun distinctPreservedDraftIsVisibleAfterClearanceButCannotReplay() {
        val item = file("one")
        val ids = listOf(item.identity)
        val draft = AttachmentDraft(batch, "preserved text", listOf(item))
        val receipts = ids.map { AttachmentUploadReceipt(batch, it, "ref", it.size, it.sha256) }
        val session = SessionState(pickFence)
        val old = batch.copy(operationToken = "cleared")
        val previous = item.copy(operation = old, identity = item.identity.copy(operation = old))
        val sent = AttachmentDraft(old, "sent", listOf(previous))
        val oldIds = listOf(previous.identity)
        val cleared = sent.sendResult(pickFence, AttachmentDeliveryResult.Confirmed(old, oldIds,
            oldIds.map { AttachmentUploadReceipt(old, it, "old-ref", it.size, it.sha256) },
            AttachmentTurnReference(old, oldIds, "old-turn"), AttachmentDraftRetention.CLEARED))
        for (delivery in listOf(
            AttachmentDeliveryResult.Uncertain(batch, ids, AttachmentFailureCode.TURN_UNCERTAIN),
            AttachmentDeliveryResult.Unsupported(batch, ids, AttachmentFailureCode.CAPABILITY_UNSUPPORTED),
            AttachmentDeliveryResult.Rejected(batch, ids, AttachmentFailureCode.CAPABILITY_REJECTED),
            AttachmentDeliveryResult.Rejected(batch, ids, AttachmentFailureCode.UPLOAD_REJECTED),
            AttachmentDeliveryResult.Rejected(batch, ids, AttachmentFailureCode.TURN_REJECTED),
            AttachmentDeliveryResult.Confirmed(batch, ids, receipts, AttachmentTurnReference(batch, ids, "turn"),
                AttachmentDraftRetention.PRESERVED),
        )) {
            val restored = applyDraft(draft, draft.sendResult(pickFence, delivery))
            if (delivery is AttachmentDeliveryResult.Rejected) {
                assertEquals(ComposerAttachmentStatus.FAILED, restored.attachments.single().status)
            }
            val admitted = ComposerState(attachmentOperations = listOf(
                AttachmentOperationBinding(old.sessionId, old.operationToken, previous.identity.attachmentId),
            )).withAttachmentDraft(sent)
            val repo = InMemoryHermesUiRepository(HermesUiState(session = session, composer = admitted))
            assertTrue(repo.begin(SendMessageIntent(pickFence, old.operationToken, sent.text)))
            assertEquals(ApplyResult.APPLIED, repo.apply(cleared))
            val owner = repo.attachmentOwner.coordinator
            owner.finish(cleared, cleared.clearsDraft(sent))
            assertEquals("", owner.draftText(admitted))
            val stale = restored.copy(attachmentOperations = admitted.attachmentOperations)
            assertEquals("", owner.draftText(stale))
            assertTrue(repo.begin(ReadSessionIntent(pickFence, "restore")))
            assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(pickFence, "restore",
                SessionReadSnapshot(session, composer = restored))))
            assertTrue(repo.begin(ReadSessionIntent(pickFence, "old")))
            assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(pickFence, "old",
                SessionReadSnapshot(session, composer = stale))))
            for (edit in listOf(null, "edited", "")) {
                if (edit != null) owner.editedText = edit
                val actions = HermesChatActionDispatcher(repo, FailingModelPort)
                val live = requireNotNull(actions.attachmentsFor(pickFence))
                assertTrue(live === owner)
                val current = actions.composerFor(repo.state)
                assertEquals(restored, current)
                assertEquals(edit ?: draft.text, live.draftText(current))
                assertNull(live.retryOperation(current, pickFence))
                assertFalse(repo.begin(SendMessageIntent(pickFence, "plain", draft.text)))
                assertEquals(restored.attachments, live.project(current))
                assertFalse(live.canRemove(live.project(current).single()))
                assertFalse(live.canPick(current, pickFence))
                assertFalse(live.canSend(current, batch))
                assertEquals(HermesChatActionResult.REJECTED, actions.send(SendMessageIntent(pickFence, "plain", draft.text)))

                // Omitted rows can update availability, but cannot turn clearance into an explicit edit.
                for ((index, flags) in listOf(
                    ComposerState(isSending = true),
                    ComposerState(isSending = true, activeOperationToken = "busy"),
                    ComposerState(activeOperationToken = "busy"),
                    ComposerState(),
                ).withIndex()) {
                    val token = "availability-${edit?.length}-$index"
                    assertTrue(repo.begin(ReadSessionIntent(pickFence, token)))
                    assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(pickFence, token,
                        SessionReadSnapshot(session, composer = flags.copy(draftText = "echo")))))
                    val recreated = HermesChatActionDispatcher(repo, FailingModelPort)
                    val attached = requireNotNull(recreated.attachmentsFor(pickFence))
                    assertTrue(attached === owner)
                    val updated = recreated.composerFor(repo.state)
                    assertEquals(restored.copy(isSending = flags.isSending, activeOperationToken = flags.activeOperationToken), updated)
                    assertEquals(edit ?: draft.text, attached.draftText(updated))
                    assertEquals(restored.attachments, attached.project(updated))
                    assertNull(attached.retryOperation(updated, pickFence))
                    assertFalse(attached.canSend(updated, batch))
                    assertFalse(attached.canDispatch(updated, null, null))
                    if (edit == null && (flags.isSending || flags.activeOperationToken != null)) {
                        assertEquals("", attached.draftText(flags.copy(draftText = "echo")))
                        assertEquals("", attached.draftText(stale.copy(isSending = flags.isSending,
                            activeOperationToken = flags.activeOperationToken)))
                    }
                }
            }
            assertTrue(repo.state.messages.isEmpty())
        }
    }

    @Test
    fun localReadyConflictNeedsExplicitRemovalBeforeExactReleasedRetry() {
        val draft = AttachmentDraft(batch, "restored", listOf(file("one"), file("two")))
        val ids = draft.attachments.map { it.identity }
        val failed = applyDraft(draft, draft.sendResult(pickFence, AttachmentDeliveryResult.Rejected(batch, ids,
            AttachmentFailureCode.DRAFT_SAVE_FAILED, draftRetention = AttachmentDraftRetention.UNKNOWN)))
        val session = SessionState(pickFence)
        val repo = InMemoryHermesUiRepository(HermesUiState(session = session))
        assertTrue(repo.begin(ReadSessionIntent(pickFence, "delayed")))
        val local = batch.copy(operationToken = "local")
        val owner = repo.attachmentOwner.coordinator
        owner.pick(local, "content://picker/local", "local", repo.state.composer) { Pick.Failed("read") }
        // Use the actual selection rules with envelopes instead of constructing Android Uri values.
        val picks = Picks()
        val files = draft.attachments.map { it.copy(operation = local, identity = it.identity.copy(operation = local)) }
        files.forEach { picks.add(it, repo.state.composer) }
        val (stale, prepared) = requireNotNull(picks.request("local text"))
        assertTrue(picks.project(repo.state.composer).none { picks.canRemove(it) })
        assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(pickFence, "delayed",
            SessionReadSnapshot(session, composer = failed))))
        val actions = HermesChatActionDispatcher(repo, FailingModelPort)
        val current = actions.composerFor(repo.state)
        assertEquals(failed, current)
        assertTrue(actions.attachmentsFor(pickFence) === owner)
        assertNull(owner.retryOperation(current, pickFence))
        val plain = SendMessageIntent(pickFence, "plain", draft.text)
        assertFalse(repo.begin(plain))
        assertEquals(HermesChatActionResult.REJECTED, actions.send(plain))
        owner.remove(owner.project(current).single { owner.canRemove(it) })
        assertEquals(batch, owner.retryOperation(current, pickFence))
        assertEquals(files, picks.files())
        assertEquals(draft.text, picks.draftText(current))
        assertFalse(picks.canDispatch(current, stale, prepared))
        assertFalse(picks.canDispatch(current, null, null))
        assertFalse(picks.canPick(current, pickFence))
        val rows = picks.project(current)
        assertEquals(failed.attachments, rows.filterNot { picks.canRemove(it) })
        val conflicts = rows.filter { picks.canRemove(it) }
        assertEquals(files.size, conflicts.size)
        picks.remove(conflicts.first().copy())
        picks.remove(failed.attachments.first())
        assertEquals(files, picks.files())
        picks.remove(conflicts.first())
        val recreated = HermesChatActionDispatcher(repo, FailingModelPort).composerFor(repo.state)
        assertFalse(picks.canPick(recreated, pickFence))
        picks.remove(picks.project(recreated).single { picks.canRemove(it) })
        assertEquals(failed.attachments, picks.project(recreated))
        assertEquals(batch, picks.retryOperation(recreated, pickFence))
        assertFalse(picks.canDispatch(recreated, null, null))
        picks.add(draft.attachments.first(), recreated)
        assertFalse(picks.canSend(recreated, batch))
        picks.add(draft.attachments.last(), recreated)
        assertTrue(picks.project(recreated).none { picks.canRemove(it) })
        assertTrue(picks.canDispatch(recreated, draft, picks.files()))
        val success = draft.sendResult(pickFence, AttachmentDeliveryResult.Confirmed(batch, ids,
            ids.map { AttachmentUploadReceipt(batch, it, "ref-${it.attachmentId}", it.size, it.sha256) },
            AttachmentTurnReference(batch, ids, "turn"), AttachmentDraftRetention.CLEARED))
        picks.finish(success, success.clearsDraft(draft))
        assertFalse(picks.canDispatch(recreated, draft, draft.attachments))
        assertTrue(picks.project(recreated).isEmpty())
    }

    @Test
    fun clearanceAllowsAnotherReleasedDraftButNeverOverridesAnExplicitEdit() {
        val item = file("one")
        val original = AttachmentDraft(batch, "sent", listOf(item))
        val ids = listOf(item.identity)
        val rejected = original.sendResult(pickFence, AttachmentDeliveryResult.Rejected(batch, ids,
            AttachmentFailureCode.DRAFT_SAVE_FAILED, draftRetention = AttachmentDraftRetention.UNKNOWN))
        val failed = applyDraft(original, rejected)
        val receipts = ids.map { AttachmentUploadReceipt(batch, it, "ref", it.size, it.sha256) }
        val success = original.sendResult(pickFence, AttachmentDeliveryResult.Confirmed(batch, ids, receipts,
            AttachmentTurnReference(batch, ids, "turn"), AttachmentDraftRetention.CLEARED))
        val session = SessionState(pickFence)
        val repo = InMemoryHermesUiRepository(HermesUiState(session = session, composer = failed.withAttachmentDraft(original)))
        assertTrue(repo.begin(SendMessageIntent(pickFence, batch.operationToken, original.text)))
        assertEquals(ApplyResult.APPLIED, repo.apply(success))

        // Identical bytes under a different operation are not the cleared draft.
        val next = batch.copy(operationToken = "recovered")
        val replacement = item.copy(operation = next, identity = item.identity.copy(operation = next))
        val recovered = failed.copy(draftText = "restored", attachmentOperations = failed.attachmentOperations.map {
            it.copy(operationToken = next.operationToken)
        })
        assertTrue(repo.begin(ReadSessionIntent(pickFence, "restore")))
        assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(pickFence, "restore",
            SessionReadSnapshot(session, composer = recovered))))
        val current = repo.state.composer
        for (edit in listOf(null, "", "my edit")) {
            val picks = Picks()
            picks.finish(success, success.clearsDraft(original))
            assertEquals("", picks.draftText(failed))
            assertNull(picks.retryOperation(failed, pickFence))
            assertEquals("", picks.draftText(current.copy(attachmentOperations = emptyList())))
            assertEquals("restored", picks.draftText(current))
            if (edit != null) picks.editedText = edit
            val expected = edit ?: recovered.draftText
            assertEquals(expected, picks.draftText(current))
            assertFalse(picks.canSend(current, next))
            picks.add(replacement, current)
            assertEquals(expected, picks.draftText(ComposerState()))
            assertEquals(expected, picks.draftText(current))
            assertTrue(picks.canSend(current, next))
            val retry = AttachmentDraft(next, recovered.draftText, listOf(replacement))
            assertEquals(edit == null, picks.canDispatch(current, retry, picks.files()))
            if (expected.isNotBlank()) assertTrue(picks.canDispatch(current, retry.copy(text = expected), picks.files()))
        }
    }

    @Test
    fun readAdmittedDuringAttachmentRetryCannotRestoreReleasedFailureInEitherOrder() {
        val draft = AttachmentDraft(batch, "submitted", listOf(file("one"), file("two")))
        val ids = draft.attachments.map { it.identity }
        val failure = draft.sendResult(pickFence, AttachmentDeliveryResult.Rejected(batch, ids,
            AttachmentFailureCode.DRAFT_SAVE_FAILED, draftRetention = AttachmentDraftRetention.UNKNOWN))
        val failed = applyDraft(draft, failure)
        val receipts = ids.map { AttachmentUploadReceipt(batch, it, "ref-${it.attachmentId}", it.size, it.sha256) }
        val success = draft.sendResult(pickFence, AttachmentDeliveryResult.Confirmed(batch, ids, receipts,
            AttachmentTurnReference(batch, ids, "turn"), AttachmentDraftRetention.CLEARED))
        val session = SessionState(pickFence)
        for (readFirst in listOf(true, false)) {
            // Use the production admission projection without constructing Android Uri objects on the JVM.
            val picks = Picks().apply { draft.attachments.forEach { add(it, failed) } }
            assertTrue(picks.canDispatch(failed, draft, picks.files()))
            val repo = InMemoryHermesUiRepository(HermesUiState(session = session,
                composer = failed.withAttachmentDraft(draft)))
            val owner = repo.attachmentOwner.coordinator
            owner.editedText = draft.text
            assertTrue(repo.begin(SendMessageIntent(pickFence, batch.operationToken, draft.text)))
            val uploading = repo.state.composer
            assertTrue(uploading.isSending && uploading.attachments.size == ids.size)
            assertTrue(uploading.attachments.all { it.status == ComposerAttachmentStatus.UPLOADING })
            assertTrue(repo.begin(ReadSessionIntent(pickFence, "during-retry")))
            val snapshot = SessionReadSnapshot(session.copy(title = "refreshed"), composer = failed.copy())
            fun applyRead() {
                assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(pickFence, "during-retry", snapshot)))
                assertEquals("refreshed", repo.state.session?.title)
            }
            if (readFirst) {
                applyRead()
                assertEquals(uploading, repo.state.composer)
                assertFalse(owner.canPick(repo.state.composer, pickFence))
            }
            assertFalse(owner.isClearedFailure(failed))
            assertEquals(ApplyResult.APPLIED, repo.apply(success))
            assertTrue(owner.isClearedFailure(failed))
            if (!readFirst) applyRead()
            assertEquals(ComposerState(), repo.state.composer)
            owner.finish(success, success.clearsDraft(draft))
            assertTrue(owner.project(repo.state.composer).isEmpty())
            val actions = HermesChatActionDispatcher(repo, object : HermesFeaturePort by FailingModelPort {
                override fun send(intent: SendMessageIntent): SendResult = SendSucceeded(
                    pickFence, intent.operationToken, MessageState("plain", MessageRole.USER, intent.text))
            })
            assertEquals(HermesChatActionResult.APPLIED, actions.send(SendMessageIntent(pickFence, "plain", "next")))
            assertEquals("next", repo.state.messages.last().text)
            val next = batch.copy(operationToken = "new-batch")
            assertTrue(owner.canPick(repo.state.composer, pickFence))
            owner.pick(next, "content://picker/new", "new", repo.state.composer) { Pick.Failed("read") }
            assertEquals(next, owner.operation)
            assertTrue(owner.canRemove(owner.project(repo.state.composer).single()))
        }
    }

    @Test
    fun lateReadCannotRollBackAnEditedOrReorderedRetryThatFailedAgain() {
        val original = AttachmentDraft(batch, "original", listOf(file("one"), file("two")))
        fun reject(draft: AttachmentDraft) = draft.sendResult(pickFence, AttachmentDeliveryResult.Rejected(
            batch, draft.attachments.map { it.identity }, AttachmentFailureCode.DRAFT_SAVE_FAILED,
            draftRetention = AttachmentDraftRetention.UNKNOWN,
        ))
        val firstFailure = reject(original)
        val failed = applyDraft(original, firstFailure)
        val session = SessionState(pickFence)
        for (retry in listOf(original.copy(text = "edited"), original.copy(attachments = original.attachments.reversed()))) {
            val picks = Picks().apply {
                editedText = original.text
                original.attachments.forEach { add(it) }
                finish(firstFailure, false)
                editedText = retry.text
                retry.attachments.forEach { add(it, failed) }
            }
            assertTrue(picks.canDispatch(failed, retry, picks.files()))
            // Mirror begin's ordered metadata projection without Android URI fixtures.
            val admitted = failed.withAttachmentDraft(retry).copy(attachmentOperations = retry.attachments.map {
                AttachmentOperationBinding(batch.sessionId, batch.operationToken, it.identity.attachmentId)
            })
            val repo = InMemoryHermesUiRepository(HermesUiState(session = session, composer = admitted))
            assertTrue(repo.begin(SendMessageIntent(pickFence, batch.operationToken, retry.text)))
            assertTrue(repo.begin(ReadSessionIntent(pickFence, "overlap")))
            val secondFailure = reject(retry)
            assertEquals(ApplyResult.APPLIED, repo.apply(secondFailure))
            picks.finish(secondFailure, false)
            val latest = repo.state.composer
            assertEquals(retry.text, latest.draftText)
            assertEquals(retry.attachments.map { it.identity.attachmentId }, latest.attachments.map { it.attachmentId })
            val snapshot = SessionReadSnapshot(session, workspace = WorkspaceState(displayName = "updated"), composer = failed.copy())
            assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(pickFence, "overlap", snapshot)))
            assertEquals(snapshot.workspace, repo.state.workspace)
            val current = repo.state.composer
            assertEquals(latest, current)
            assertTrue(picks.rejectsRestoration(failed))
            assertFalse(picks.rejectsRestoration(latest.copy()))
            assertFalse(picks.rejectsRestoration(failed.copy(attachmentOperations = failed.attachmentOperations.map {
                it.copy(operationToken = "other")
            })))
            assertFalse(picks.canPick(failed, pickFence))
            assertTrue(picks.canPick(current, pickFence))
            picks.add(retry.attachments.first(), current)
            assertFalse(picks.canSend(current, batch))
            picks.add(retry.attachments.last(), current)
            val (draft, prepared) = requireNotNull(picks.request(picks.draftText(current)))
            assertEquals(retry, draft)
            assertFalse(picks.canDispatch(current, original, prepared))
            assertTrue(picks.canDispatch(current, draft, prepared))

            // This metadata-only repository has no local hold; its later read can invalidate the separate picks.
            val later = latest.copy(draftText = "later")
            assertTrue(repo.begin(ReadSessionIntent(pickFence, "later")))
            assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(pickFence, "later", snapshot.copy(composer = later))))
            assertEquals(later, repo.state.composer)
            assertFalse(picks.canDispatch(repo.state.composer, draft, prepared))
        }
    }

    @Test
    fun releasedReadStartedAfterSecondFailureKeepsTheLiveOrderedRetry() {
        org.junit.Assume.assumeTrue("requires Android Uri implementation", android.os.Build.VERSION.SDK_INT > 0)
        val session = SessionState(pickFence)
        val original = AttachmentDraft(batch, "first", listOf(file("one"), file("two")))
        val retry = original.copy(text = "second", attachments = original.attachments.reversed())
        val initial = HermesUiState(session = session, composer = ComposerState(draftText = original.text))
        val repo = InMemoryHermesUiRepository(initial)
        val actions = HermesChatActionDispatcher(repo, FailingModelPort)
        val owner = requireNotNull(actions.attachmentsFor(pickFence))
        val submitted = mutableListOf<AttachmentDraft>()
        val adapter = object : AttachmentCapabilityAdapter {
            override fun prepare(operation: AttachmentOperation, uri: Uri): AttachmentPreparationResult {
                val item = original.attachments.single { it.filename == uri.lastPathSegment }
                return AttachmentPreparationResult.Ready(operation, PreparedAttachment(item, uri, item.filename.toByteArray()))
            }

            override fun send(request: AttachmentSendRequest): AttachmentDeliveryResult {
                submitted.add(request.draft)
                return AttachmentDeliveryResult.Rejected(batch, request.draft.attachments.map { it.identity },
                    AttachmentFailureCode.DRAFT_SAVE_FAILED, draftRetention = AttachmentDraftRetention.UNKNOWN)
            }
        }
        fun select(item: AttachmentEnvelope) {
            assertTrue(owner.canPick(repo.state.composer, pickFence))
            owner.select(adapter, batch, "content://picker/${item.filename}", repo.state.composer)
        }
        fun send(draft: AttachmentDraft): ComposerState {
            val request = requireNotNull(owner.request(owner.draftText(repo.state.composer)))
            assertEquals(draft, request.draft)
            val intent = SendMessageIntent(pickFence, batch.operationToken, draft.text, attachmentSendRequest = request)
            assertEquals(HermesChatActionResult.REJECTED, actions.sendDraft(intent, adapter).action)
            assertEquals(draft, submitted.last())
            return repo.state.composer
        }
        original.attachments.forEach { select(it) }
        assertTrue(owner.canPick(initial.composer, pickFence))
        val first = send(original)
        owner.editedText = retry.text
        retry.attachments.forEach { select(it) }
        assertFalse(owner.canPick(first, pickFence))
        val latest = send(retry)
        assertEquals(listOf(original, retry), submitted)
        assertEquals(first.attachments.reversed(), latest.attachments)
        assertEquals(first.attachmentOperations.reversed(), latest.attachmentOperations)
        assertEquals(retry.text, latest.draftText)

        fun read(token: String, composer: ComposerState): ComposerState {
            assertTrue(repo.begin(ReadSessionIntent(pickFence, token)))
            val snapshot = SessionReadSnapshot(session.copy(title = token), composer = composer)
            assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(pickFence, token, snapshot)))
            assertEquals(token, repo.state.session?.title)
            return repo.state.composer
        }
        assertEquals(latest, read("late", first.copy()))
        val recreated = HermesChatActionDispatcher(repo, FailingModelPort)
        val live = requireNotNull(recreated.attachmentsFor(pickFence))
        assertTrue(live === owner)
        val current = recreated.composerFor(initial)
        assertEquals(latest, current)
        assertEquals(batch, live.retryOperation(current, pickFence))
        assertEquals(latest.attachments, live.project(current))
        assertFalse(live.canSend(current, batch))
        assertFalse(repo.begin(SendMessageIntent(pickFence, "plain", retry.text)))
        select(retry.attachments.first())
        assertEquals(latest, read("late-order", first.copy(draftText = retry.text)))
        assertFalse(live.canSend(current, batch))
        select(retry.attachments.last())
        assertEquals(latest, read("late-text", latest.copy(draftText = original.text)))
        assertFalse(live.canPick(current, pickFence))
        assertTrue(live.canSend(current, batch))
        val exact = requireNotNull(live.request(live.draftText(current)))
        assertEquals(retry, exact.draft)
        assertTrue(live.canDispatch(current, retry, exact.prepared))
        assertFalse(live.canDispatch(current, retry, exact.prepared.reversed()))
        assertFalse(live.canDispatch(current, retry.copy(attachments = original.attachments), exact.prepared))
        live.editedText = "new edit"
        assertEquals(latest, read("still-late", first))
        assertEquals("new edit", live.draftText(repo.state.composer))
        assertFalse(live.canDispatch(current, retry, exact.prepared))
        assertTrue(live.canDispatch(current, retry.copy(text = "new edit"), exact.prepared))

        val ids = retry.attachments.map { it.identity }
        val receipts = ids.map { AttachmentUploadReceipt(batch, it, "ref-${it.attachmentId}", it.size, it.sha256) }
        for (delivery in listOf(
            AttachmentDeliveryResult.Uncertain(batch, ids, AttachmentFailureCode.TURN_UNCERTAIN),
            AttachmentDeliveryResult.Rejected(batch, ids, AttachmentFailureCode.TURN_REJECTED),
            AttachmentDeliveryResult.Confirmed(batch, ids, receipts, AttachmentTurnReference(batch, ids, "turn"),
                AttachmentDraftRetention.PRESERVED),
        )) {
            val settled = applyDraft(retry, retry.sendResult(pickFence, delivery))
            assertEquals(settled, read("settled-${delivery.state}", settled))
            assertEquals(settled, read("old-${delivery.state}", first))
            assertEquals(settled.attachments, live.project(repo.state.composer))
            assertFalse(live.canPick(latest, pickFence))
            assertFalse(live.canDispatch(latest, retry.copy(text = "new edit"), exact.prepared))
        }
        assertEquals(2, submitted.size)
    }

    @Test
    fun latestPickerWinsInBothCallbackOrdersWithinOneBatch() {
        for (oldFirst in listOf(true, false)) {
            val picks = Picks().apply { add(file("existing")) }
            val pending = PendingAttachmentPick()
            val old = pending.begin(requireNotNull(picks.operation))
            val latest = pending.begin(requireNotNull(picks.operation))
            if (oldFirst) assertFalse(pending.consume(old))
            assertTrue(pending.consume(latest))
            picks.add(file("latest"))
            assertFalse(pending.consume(old))
            assertFalse(pending.consume(latest))
            assertEquals(listOf("existing", "latest"), picks.files().map { it.filename })
            val canceled = pending.begin(batch)
            pending.cancel()
            assertFalse(pending.consume(canceled))
        }
    }

    @Test
    fun sameSessionReadsCannotLoseReleasedBatchOrReplayUncertainRetry() {
        val files = listOf(file("one"), file("two"))
        val draft = AttachmentDraft(batch, "retained draft", files)
        val ids = files.map { it.identity }
        val failure = draft.sendResult(pickFence, AttachmentDeliveryResult.Rejected(batch, ids,
            AttachmentFailureCode.DRAFT_SAVE_FAILED, draftRetention = AttachmentDraftRetention.UNKNOWN))
        val failed = applyDraft(draft, failure)
        val session = SessionState(pickFence)
        val repo = InMemoryHermesUiRepository(HermesUiState(session = session, composer = failed))
        fun read(token: String, composer: ComposerState): ComposerState {
            assertTrue(repo.begin(ReadSessionIntent(pickFence, token)))
            val snapshot = SessionReadSnapshot(session, composer = composer)
            assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(pickFence, token, snapshot)))
            return repo.state.composer
        }
        val picks = Picks().apply {
            editedText = draft.text
            files.forEach { add(it) }
            finish(failure, false)
        }
        val empty = read("empty", ComposerState())
        assertEquals(draft.text, picks.draftText(empty))
        assertEquals(failed.attachments, picks.project(empty))
        assertEquals(batch, picks.retryOperation(empty, pickFence))
        assertTrue(picks.canPick(empty, pickFence))
        assertFalse(picks.canPick(failed.copy(draftText = "different"), pickFence))
        picks.add(file("unrelated"), empty)
        assertEquals(files, picks.files())
        picks.add(files.first(), empty)
        assertFalse(picks.canSend(empty, batch))
        assertFalse(picks.canDispatch(empty, null, null))
        picks.add(files.last(), empty)
        assertTrue(picks.canDispatch(empty, draft, picks.files()))
        assertFalse(picks.canDispatch(empty, draft.copy(text = "different"), picks.files()))
        val uncertain = draft.sendResult(pickFence,
            AttachmentDeliveryResult.Uncertain(batch, ids, AttachmentFailureCode.TURN_UNCERTAIN))
        picks.finish(uncertain, false)
        for (stale in listOf(read("old", failed.copy()), read("missing", ComposerState()))) {
            assertNull(picks.retryOperation(stale, pickFence))
            assertFalse(picks.canPick(stale, pickFence))
            picks.pick(batch, "content://picker/alias", "one", stale) { error("uncertain replay") }
            assertEquals(files.size, picks.project(stale).size)
            assertTrue(picks.project(stale).all { it.status == ComposerAttachmentStatus.UNCERTAIN })
            assertFalse(picks.canDispatch(stale, draft, picks.files()))
            assertFalse(picks.canDispatch(stale, null, null))
        }
    }

    @Test
    fun restoredBatchSurvivesOmittedComposerBeforeAnyPickOrPlainAdmission() {
        val files = listOf(file("one"), file("two"))
        val draft = AttachmentDraft(batch, "submitted", files)
        val failure = draft.sendResult(pickFence, AttachmentDeliveryResult.Rejected(batch, files.map { it.identity },
            AttachmentFailureCode.DRAFT_SAVE_FAILED, draftRetention = AttachmentDraftRetention.UNKNOWN))
        val failed = applyDraft(draft, failure)
        val session = SessionState(pickFence)
        for (edit in listOf(null, "edited", "")) {
            val repo = InMemoryHermesUiRepository(HermesUiState(session = session))
            fun read(token: String, snapshot: SessionReadSnapshot) {
                assertTrue(repo.begin(ReadSessionIntent(pickFence, token)))
                assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(pickFence, token, snapshot)))
            }
            read("restore", SessionReadSnapshot(session, composer = failed))
            val owner = repo.attachmentOwner.coordinator
            if (edit != null) owner.editedText = edit
            read("omitted", SessionReadSnapshot(session, workspace = WorkspaceState(displayName = "updated")))
            assertEquals("updated", repo.state.workspace.displayName)
            assertEquals(failed, repo.state.composer)
            read("empty", SessionReadSnapshot(session, composer = ComposerState()))
            assertEquals(failed, repo.state.composer)
            read("echo", SessionReadSnapshot(session, composer = ComposerState(draftText = edit ?: draft.text)))
            val actions = HermesChatActionDispatcher(repo, FailingModelPort)
            val current = actions.composerFor(HermesUiState(session = session))
            assertTrue(actions.attachmentsFor(pickFence) === owner)
            assertEquals(failed, current)
            assertEquals(edit ?: draft.text, owner.draftText(current))
            assertEquals(failed.attachments, owner.project(current))
            assertEquals(batch, owner.retryOperation(current, pickFence))
            assertTrue(owner.canPick(current, pickFence))
            assertFalse(owner.canDispatch(current, null, null))
            val plain = SendMessageIntent(pickFence, "plain", edit?.takeIf { it.isNotBlank() } ?: draft.text)
            assertEquals(HermesChatActionResult.REJECTED, actions.send(plain))
            assertFalse(repo.begin(plain))
            assertEquals(failed, repo.state.composer)

            // Exercise the repository owner's actual picker without Android URI fixtures.
            owner.pick(batch, "content://picker/one", "one", current) { Pick.Failed("read") }
            assertTrue(owner.project(current).any { owner.canRemove(it) })
            assertFalse(owner.canSend(current, batch))
            assertEquals(edit ?: draft.text, owner.draftText(current))
            repo.replaceSession(pickFence.sessionId)
            assertNull(actions.attachmentsFor(pickFence))
            assertEquals(ComposerState(), repo.state.composer)
        }
    }

    @Test
    fun delayedTextOnlyEchoCannotReleaseARestoredBatchAfterTwoEdits() {
        val files = listOf(file("one"), file("two"))
        val draft = AttachmentDraft(batch, "submitted", files)
        val failure = draft.sendResult(pickFence, AttachmentDeliveryResult.Rejected(batch, files.map { it.identity },
            AttachmentFailureCode.DRAFT_SAVE_FAILED, draftRetention = AttachmentDraftRetention.UNKNOWN))
        val failed = applyDraft(draft, failure)
        val session = SessionState(pickFence)
        val repo = InMemoryHermesUiRepository(HermesUiState(session = session))
        val actions = HermesChatActionDispatcher(repo, FailingModelPort)
        val owner = requireNotNull(actions.attachmentsFor(pickFence))
        fun complete(token: String, composer: ComposerState) {
            val snapshot = SessionReadSnapshot(session.copy(title = token), composer = composer)
            assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(pickFence, token, snapshot)))
            assertEquals(token, repo.state.session?.title)
        }
        assertTrue(repo.begin(ReadSessionIntent(pickFence, "restore")))
        complete("restore", failed)
        owner.editedText = "first edit"
        assertTrue(repo.begin(ReadSessionIntent(pickFence, "delayed")))
        val echo = ComposerState(draftText = owner.draftText(repo.state.composer))
        assertEquals("first edit", echo.draftText)
        owner.editedText = "latest edit"
        complete("delayed", echo)
        fun assertOwned() {
            val current = actions.composerFor(repo.state)
            assertEquals(failed, current)
            assertEquals(failed.attachments, owner.project(current))
            assertEquals("latest edit", owner.draftText(current))
            assertNull(owner.operation)
            assertEquals(batch, owner.retryOperation(current, pickFence))
            assertTrue(owner.canPick(current, pickFence))
            assertFalse(owner.canDispatch(current, null, null))
            val plain = SendMessageIntent(pickFence, "plain", owner.draftText(current))
            assertFalse(repo.begin(plain))
            assertEquals(HermesChatActionResult.REJECTED, actions.send(plain))
        }
        assertOwned()
        assertTrue(repo.begin(ReadSessionIntent(pickFence, "busy")))
        complete("busy", echo.copy(isSending = true))
        assertEquals(failed.attachments, owner.project(repo.state.composer))
        assertFalse(owner.canPick(repo.state.composer, pickFence))
        assertTrue(repo.begin(ReadSessionIntent(pickFence, "again")))
        complete("again", echo)
        assertOwned()

        // Exercise the same selection logic with envelopes, without Android URI stubs.
        val picks = Picks().apply { editedText = owner.draftText(repo.state.composer) }
        picks.add(files.first(), repo.state.composer)
        assertFalse(picks.canSend(echo, batch))
        assertEquals(batch, picks.retryOperation(echo, pickFence))
        picks.add(files.last(), echo)
        val retry = draft.copy(text = "latest edit")
        assertFalse(picks.canDispatch(echo, draft, picks.files()))
        assertTrue(picks.canDispatch(echo, retry, picks.files()))
    }

    @Test
    fun admittedTextSurvivesMissingMetadataWithoutBecomingAnEdit() {
        val item = file("one")
        val draft = AttachmentDraft(batch, "  admitted text  ", listOf(item))
        val failure = draft.sendResult(pickFence, AttachmentDeliveryResult.Rejected(batch, listOf(item.identity),
            AttachmentFailureCode.DRAFT_SAVE_FAILED, draftRetention = AttachmentDraftRetention.UNKNOWN))
        val released = applyDraft(draft, failure)
        val other = released.copy(draftText = "another draft", attachmentOperations = released.attachmentOperations.map {
            it.copy(operationToken = "other")
        })
        for (initial in listOf(ComposerState(draftText = draft.text), released)) {
            for (edit in listOf(null, "later edit", "")) {
                val picks = Picks().apply { add(item, initial) }
                val (submitted, prepared) = requireNotNull(picks.request(picks.draftText(initial)))
                assertTrue(picks.canDispatch(initial, submitted, prepared))
                assertEquals(draft, submitted)
                if (edit != null) picks.editedText = edit
                picks.finish(failure, false, submitted.text)
                assertEquals(edit, picks.editedText)
                assertEquals(batch, picks.retryOperation(released, pickFence))
                assertEquals(edit ?: submitted.text, picks.draftText(ComposerState()))
                assertEquals(edit ?: other.draftText, picks.draftText(other))
                assertFalse(picks.canDispatch(other, submitted, prepared))
                assertFalse(picks.canDispatch(other, null, null))
            }
        }
    }

    @Test
    fun attachmentDispatchDoesNotShadowAnotherBoundDraftAfterReattachment() {
        // PreparedAttachment validates a real content Uri; the Android JVM stub cannot parse one.
        org.junit.Assume.assumeTrue("requires Android Uri implementation", android.os.Build.VERSION.SDK_INT > 0)
        val item = file("one")
        val draft = AttachmentDraft(batch, "  restored text  ", listOf(item))
        val released = applyDraft(draft, draft.sendResult(pickFence, AttachmentDeliveryResult.Rejected(batch,
            listOf(item.identity), AttachmentFailureCode.DRAFT_SAVE_FAILED, draftRetention = AttachmentDraftRetention.UNKNOWN)))
        val next = batch.copy(operationToken = "other")
        val second = file("two").let { it.copy(operation = next, identity = it.identity.copy(operation = next)) }
        val other = AttachmentDraft(next, "other text", listOf(second))
        val rejection = other.sendResult(pickFence, AttachmentDeliveryResult.Rejected(next,
            listOf(second.identity), AttachmentFailureCode.TURN_REJECTED))
        val terminal = ComposerState(attachmentOperations = listOf(
            AttachmentOperationBinding(next.sessionId, next.operationToken, second.identity.attachmentId),
        )).withAttachmentDraft(other).afterAttachmentSend(rejection)
        val session = SessionState(pickFence)
        val initial = HermesUiState(session = session, composer = released)
        for (edit in listOf(null, "edited", "")) {
            val repo = InMemoryHermesUiRepository(initial)
            val actions = HermesChatActionDispatcher(repo, FailingModelPort)
            val owner = requireNotNull(actions.attachmentsFor(pickFence))
            var sends = 0
            val adapter = object : AttachmentCapabilityAdapter {
                override fun prepare(operation: AttachmentOperation, uri: Uri) =
                    AttachmentPreparationResult.Ready(operation, PreparedAttachment(item, uri, "one".toByteArray()))

                override fun send(request: AttachmentSendRequest): AttachmentDeliveryResult {
                    sends++
                    assertTrue(repo.state.composer.isSending)
                    assertEquals(request.draft.text, repo.state.composer.draftText)
                    assertEquals(edit?.takeIf { it.isNotEmpty() }, owner.editedText)
                    return AttachmentDeliveryResult.Uncertain(batch, listOf(item.identity), AttachmentFailureCode.TURN_UNCERTAIN)
                }
            }
            owner.select(adapter, batch, "content://picker/one", released)
            if (!edit.isNullOrEmpty()) owner.editedText = edit
            fun intent(text: String) = SendMessageIntent(pickFence, batch.operationToken, text,
                attachmentSendRequest = requireNotNull(owner.request(text)))
            val send = intent(owner.draftText(released))
            val prior = owner.editedText
            assertEquals(HermesChatActionResult.DEFERRED, actions.sendDraft(send, null).action)
            assertEquals(prior, owner.editedText)
            assertEquals(HermesChatActionResult.REJECTED, actions.sendDraft(intent("stale"), adapter).action)
            assertEquals(prior, owner.editedText)
            assertEquals(0, sends)
            val outcome = actions.sendDraft(send, adapter)
            assertEquals(1, sends)
            assertFalse(outcome.clearDraft)
            assertEquals(ComposerAttachmentStatus.UNCERTAIN, repo.state.composer.attachments.single().status)
            assertEquals(HermesChatActionResult.REJECTED, outcome.action)
            val error = rejectedSendNotice(send.attachmentSendRequest?.draft, actions.composerFor(initial),
                "Send rejected by the current session state.")
            assertNull(error)
            assertTrue(composerActionNotice(error, owner.project(repo.state.composer),
                "Attachment delivery is uncertain. Draft retained.")?.contains("uncertain") == true)
            assertEquals(prior, owner.editedText)
            fun read(token: String, state: ComposerState) {
                assertTrue(repo.begin(ReadSessionIntent(pickFence, token)))
                assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(pickFence, token,
                    SessionReadSnapshot(session, composer = state))))
            }
            read("omitted", ComposerState())
            val recreated = HermesChatActionDispatcher(repo, FailingModelPort)
            val held = requireNotNull(recreated.attachmentsFor(pickFence))
            assertTrue(held === owner)
            assertEquals(send.text, held.draftText(ComposerState()))
            assertEquals(send.text, held.draftText(recreated.composerFor(initial)))
            if (edit == "") held.editedText = ""
            read("next", terminal)
            val reattached = HermesChatActionDispatcher(repo, FailingModelPort)
            val live = requireNotNull(reattached.attachmentsFor(pickFence))
            val current = reattached.composerFor(initial)
            assertTrue(live === owner)
            assertEquals(terminal, current)
            assertEquals(edit ?: other.text, live.draftText(current))
            assertFalse(live.canDispatch(current, null, null))
            assertEquals(HermesChatActionResult.REJECTED, reattached.sendDraft(send, adapter).action)
            assertEquals(1, sends)
        }
    }

    @Test
    fun admittedPlainDraftAfterClearanceRespectsEditsAndClearsOnResend() {
        val session = SessionState(pickFence)
        for (edit in listOf(null, "changed", "")) {
            val repo = InMemoryHermesUiRepository(HermesUiState(session = session, composer = ComposerState(draftText = "old")))
            val actions = HermesChatActionDispatcher(repo, object : HermesFeaturePort by FailingModelPort {
                override fun send(intent: SendMessageIntent): SendResult {
                    if (intent.operationToken == "first") assertTrue(repo.begin(ReadSessionIntent(pickFence, "during")))
                    return SendSucceeded(pickFence, intent.operationToken, MessageState(intent.operationToken, MessageRole.USER, intent.text))
                }
            })
            val owner = requireNotNull(actions.attachmentsFor(pickFence))
            assertEquals(HermesChatActionResult.APPLIED, actions.send(SendMessageIntent(pickFence, "first", "old")))
            assertEquals("", owner.draftText(repo.state.composer))
            val pending = SessionReadSnapshot(session, composer = ComposerState(draftText = "old"))
            assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(pickFence, "during", pending)))
            assertEquals("", repo.state.composer.draftText)
            if (edit != null) owner.editedText = edit
            assertTrue(repo.begin(ReadSessionIntent(pickFence, "restore")))
            val snapshot = SessionReadSnapshot(session, composer = ComposerState(draftText = "new draft"))
            assertEquals(ApplyResult.APPLIED, repo.apply(SessionReadSucceeded(pickFence, "restore", snapshot)))
            val current = actions.composerFor(repo.state)
            assertEquals(snapshot.composer, current)
            val text = owner.draftText(current)
            assertEquals(edit ?: "new draft", text)
            if (edit != null) {
                val stale = SendMessageIntent(pickFence, "stale", snapshot.composer.draftText)
                assertEquals(HermesChatActionResult.REJECTED, actions.send(stale))
            }
            if (text.isNotBlank()) {
                assertTrue(owner.canDispatch(current, null, null))
                assertEquals(HermesChatActionResult.APPLIED, actions.send(SendMessageIntent(pickFence, "second", text)))
                assertEquals(text, repo.state.messages.last().text)
                assertEquals("", owner.draftText(repo.state.composer))
            }
        }
    }

    @Test
    fun consecutivePublicTextSendsRespectExplicitEditsAndPendingPicks() {
        val repo = InMemoryHermesUiRepository()
        val fence = repo.replaceSession(batch.sessionId)
        val sent = mutableListOf<String>()
        val actions = HermesChatActionDispatcher(repo, object : HermesFeaturePort by FailingModelPort {
            override fun send(intent: SendMessageIntent): SendResult {
                sent.add(intent.text)
                return SendSucceeded(fence, intent.operationToken, MessageState(intent.operationToken, MessageRole.USER, intent.text))
            }
        })
        fun send(text: String) = actions.send(SendMessageIntent(fence, text, text))
        assertEquals(HermesChatActionResult.APPLIED, send("first"))
        assertEquals(HermesChatActionResult.APPLIED, send("second"))
        val owner = repo.attachmentOwner.coordinator
        owner.editedText = ""
        assertEquals(HermesChatActionResult.REJECTED, send("stale"))
        owner.editedText = "pending"
        owner.pick(batch, "content://picker/one", "one", repo.state.composer) { Pick.Failed("read") }
        assertEquals(HermesChatActionResult.REJECTED, send("pending"))
        assertEquals(listOf("first", "second"), sent)
    }

    @Test
    fun ordinaryTextDispatchClearsTheLocalDraft() {
        val repository = InMemoryHermesUiRepository()
        val fence = repository.replaceSession("session")
        repository.attachmentOwner.coordinator.editedText = "send"
        val plain = object : HermesFeaturePort by FailingModelPort {
            override fun send(intent: SendMessageIntent): SendResult =
                SendSucceeded(intent.fence, intent.operationToken, MessageState("reply", MessageRole.ASSISTANT, "done"))
        }
        val outcome = HermesChatActionDispatcher(repository, plain).sendDraft(
            SendMessageIntent(fence, "plain", "send"), null,
        )
        assertEquals(HermesChatActionResult.APPLIED, outcome.action)
        assertTrue(outcome.clearDraft)
        assertEquals("", repository.attachmentOwner.coordinator.editedText)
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
