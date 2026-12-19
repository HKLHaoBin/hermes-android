package io.github.hermesandroid.ui

import io.github.hermesandroid.AttachmentDeliveryResult
import io.github.hermesandroid.AttachmentDraft
import io.github.hermesandroid.AttachmentDraftRetention
import io.github.hermesandroid.AttachmentFailureCode

/** Connection state owned by the presentation layer, independent of any screen. */
enum class ConnectionStatus {
    DISCONNECTED,
    CONNECTING,
    CONNECTED,
    DEGRADED,
    ERROR,
}

data class ConnectionState(
    val status: ConnectionStatus = ConnectionStatus.DISCONNECTED,
    val endpoint: String? = null,
    val error: String? = null,
    val lastChangedAtMillis: Long? = null,
)

/** Identity used to fence every session-bound read or command result. */
data class SessionFence(
    val sessionId: String,
    val generation: Long,
) {
    init {
        require(sessionId.isNotBlank()) { "sessionId must not be blank" }
        require(generation >= 0L) { "generation must not be negative" }
    }
}

enum class SessionStatus {
    UNKNOWN,
    LOADING,
    READY,
    RUNNING,
    STOPPING,
    ERROR,
}

data class SessionState(
    val fence: SessionFence,
    val title: String = "",
    val profileId: String? = null,
    val status: SessionStatus = SessionStatus.UNKNOWN,
    val running: Boolean = false,
) {
    val sessionId: String get() = fence.sessionId
    val generation: Long get() = fence.generation
}

enum class MessageRole {
    USER,
    ASSISTANT,
    SYSTEM,
    TOOL,
}

enum class MessageStatus {
    PENDING,
    STREAMING,
    COMPLETE,
    FAILED,
    STOPPED,
}

/** A confirmed attachment reference published only after the send boundary. */
data class AttachmentOperationBinding(
    val sessionId: String,
    val operationToken: String,
    val attachmentId: String? = null,
    val remoteReference: String? = null,
) {
    init {
        require(sessionId.isNotBlank()) { "attachment sessionId must not be blank" }
        require(operationToken.isNotBlank()) { "attachment operationToken must not be blank" }
        require(attachmentId == null || attachmentId.isNotBlank()) {
            "attachmentId must not be blank when present"
        }
        require(remoteReference == null || remoteReference.isNotBlank()) {
            "remoteReference must not be blank when present"
        }
        require(remoteReference == null || attachmentId != null) {
            "remoteReference requires attachmentId"
        }
    }
}

enum class ComposerAttachmentStatus { PREPARING, READY, UPLOADING, CONFIRMED, FAILED, UNCERTAIN, UNSUPPORTED }

data class ComposerAttachmentState(
    val selectionId: String,
    val filename: String,
    val status: ComposerAttachmentStatus,
    val attachmentId: String? = null,
    val remoteReference: String? = null,
    val failureCode: String? = null,
    val sizeBytes: Long? = null,
) {
    init {
        require(selectionId.isNotBlank()) { "attachment selectionId must not be blank" }
        require(filename.isNotBlank()) { "attachment filename must not be blank" }
        if (status == ComposerAttachmentStatus.CONFIRMED) {
            require(!attachmentId.isNullOrBlank()) { "confirmed attachment needs an id" }
            require(!remoteReference.isNullOrBlank()) { "confirmed attachment needs a reference" }
        }
        if (status == ComposerAttachmentStatus.FAILED || status == ComposerAttachmentStatus.UNCERTAIN ||
            status == ComposerAttachmentStatus.UNSUPPORTED
        ) {
            require(!failureCode.isNullOrBlank()) { "failed attachment needs a failure code" }
        }
    }
}

data class MessageState(
    val id: String,
    val role: MessageRole,
    val text: String,
    val status: MessageStatus = MessageStatus.COMPLETE,
    val createdAtMillis: Long? = null,
    val attachmentBindings: List<AttachmentOperationBinding> = emptyList(),
) {
    init {
        require(id.isNotBlank()) { "message id must not be blank" }
    }
}

data class ModelRef(
    val modelId: String,
    val providerId: String? = null,
) {
    init {
        require(modelId.isNotBlank()) { "modelId must not be blank" }
        require(providerId == null || providerId.isNotBlank()) {
            "providerId must not be blank when present"
        }
    }
}

data class ModelOption(
    val ref: ModelRef,
    val displayName: String = ref.modelId,
    /** Empty means that this model does not expose a thinking-length control. */
    val supportedThinkingLengths: Set<ThinkingLength> = emptySet(),
) {
    init {
        require(displayName.isNotBlank()) { "displayName must not be blank" }
        require(supportedThinkingLengths.all { it in ThinkingLength.entries }) {
            "supported thinking lengths must be known values"
        }
    }
}

enum class ThinkingLength {
    AUTO,
    SHORT,
    MEDIUM,
    LONG,
}

/** Inventory and preferences are separate fields so a UI cannot conflate them. */
data class ModelInventoryState(
    val availableModels: List<ModelOption> = emptyList(),
    val currentModel: ModelRef? = null,
    val defaultModel: ModelRef? = null,
    val thinkingLength: ThinkingLength = ThinkingLength.AUTO,
    val isLoading: Boolean = false,
    val error: String? = null,
)

data class ContextUsageState(
    val usedTokens: Long = 0L,
    val maximumTokens: Long? = null,
) {
    init {
        require(usedTokens >= 0L) { "usedTokens must not be negative" }
        require(maximumTokens == null || maximumTokens > 0L) {
            "maximumTokens must be positive when present"
        }
    }

    val remainingTokens: Long?
        get() = maximumTokens?.minus(usedTokens)?.coerceAtLeast(0L)
}

data class WorkspaceState(
    val path: String? = null,
    val displayName: String? = null,
    val isReadOnly: Boolean = false,
    val isLoading: Boolean = false,
    val error: String? = null,
)

enum class TerminalStatus {
    UNAVAILABLE,
    IDLE,
    RUNNING,
    EXITED,
    ERROR,
}

enum class TerminalStream {
    STDOUT,
    STDERR,
    SYSTEM,
}

data class TerminalLine(
    val text: String,
    val stream: TerminalStream = TerminalStream.STDOUT,
)

data class TerminalState(
    val status: TerminalStatus = TerminalStatus.UNAVAILABLE,
    val activeCommand: String? = null,
    val lines: List<TerminalLine> = emptyList(),
    val exitCode: Int? = null,
    val error: String? = null,
)

/** Composer state retains the current send operation and every prepared attachment. */
data class ComposerState(
    val draftText: String = "",
    val isSending: Boolean = false,
    val activeOperationToken: String? = null,
    val attachmentOperation: AttachmentOperationBinding? = null,
    val attachmentOperations: List<AttachmentOperationBinding> = emptyList(),
    val attachments: List<ComposerAttachmentState> = emptyList(),
    val error: String? = null,
) {
    init {
        attachmentOperations.forEach { binding ->
            require(binding.sessionId.isNotBlank()) {
                "composer attachment sessionId must not be blank"
            }
            require(binding.operationToken.isNotBlank()) {
                "composer attachment operationToken must not be blank"
            }
        }
        attachmentOperation?.let { primary ->
            require(attachmentOperations.isEmpty() || attachmentOperations.contains(primary)) {
                "primary composer attachment must belong to attachmentOperations"
            }
        }
    }
}

/** Only the submitted text and display metadata cross the lifetime of a picker. */
internal fun ComposerState.withAttachmentDraft(draft: AttachmentDraft?): ComposerState {
    if (draft == null) return this
    return copy(draftText = draft.text, attachments = draft.attachments.map { envelope ->
        val id = envelope.identity.attachmentId
        ComposerAttachmentState(id, envelope.filename, ComposerAttachmentStatus.UPLOADING, attachmentId = id)
    })
}

internal fun ComposerAttachmentState.afterDelivery(delivery: AttachmentDeliveryResult?): ComposerAttachmentState =
    when (delivery) {
        is AttachmentDeliveryResult.Confirmed -> copy(
            status = ComposerAttachmentStatus.CONFIRMED,
            remoteReference = delivery.uploadReceipts.single { it.identity.attachmentId == attachmentId }.remoteReference,
        )
        is AttachmentDeliveryResult.Rejected -> {
            // A recorded transport rejection can carry the same code, but is not a released claim.
            val unverifiedRelease = delivery.code == AttachmentFailureCode.DRAFT_SAVE_FAILED &&
                (delivery.draftRetention != AttachmentDraftRetention.UNKNOWN || delivery.uploadReceipts.isNotEmpty())
            copy(status = if (unverifiedRelease) ComposerAttachmentStatus.UNCERTAIN else ComposerAttachmentStatus.FAILED,
                failureCode = delivery.code.value)
        }
        is AttachmentDeliveryResult.Unsupported -> copy(status = ComposerAttachmentStatus.UNSUPPORTED, failureCode = delivery.code.value)
        is AttachmentDeliveryResult.Uncertain -> copy(status = ComposerAttachmentStatus.UNCERTAIN, failureCode = delivery.code.value)
        null -> copy(status = ComposerAttachmentStatus.UNCERTAIN, failureCode = "delivery_unverified")
    }

/** Called only for an owned result. A plain or unrelated send cannot retire this snapshot. */
internal fun ComposerState.afterAttachmentSend(result: SendResult, cleared: Boolean = false): ComposerState {
    if (attachments.isEmpty() || attachments.size != attachmentOperations.size ||
        attachmentOperations.any { it.sessionId != result.fence.sessionId || it.operationToken != result.operationToken } ||
        attachments.any { it.status != ComposerAttachmentStatus.UPLOADING } ||
        attachments.map { it.attachmentId } != attachmentOperations.map { it.attachmentId }
    ) return this
    val delivery = when (result) {
        is SendSucceeded -> result.attachmentDelivery
        is SendFailed -> result.attachmentDelivery
    }?.takeIf { value ->
        value.identities.size == attachments.size &&
            value.identities.map { it.attachmentId }.toSet() == attachments.map { it.attachmentId }.toSet()
    }
    if (cleared && result is SendSucceeded && delivery is AttachmentDeliveryResult.Confirmed &&
        result.message.text == draftText
    ) return copy(draftText = "", attachments = emptyList())
    return copy(attachments = attachments.map { it.afterDelivery(delivery) })
}

/** Immutable presentation snapshot consumed by a future Compose/ViewModel layer. */
data class HermesUiState(
    val connection: ConnectionState = ConnectionState(),
    val session: SessionState? = null,
    val messages: List<MessageState> = emptyList(),
    val models: ModelInventoryState = ModelInventoryState(),
    val contextUsage: ContextUsageState = ContextUsageState(),
    val workspace: WorkspaceState = WorkspaceState(),
    val terminal: TerminalState = TerminalState(),
    val composer: ComposerState = ComposerState(),
    val lastError: HermesFeatureError? = null,
) {
    val sessionFence: SessionFence? get() = session?.fence
}
