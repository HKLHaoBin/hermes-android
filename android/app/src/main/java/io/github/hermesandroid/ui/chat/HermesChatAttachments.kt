package io.github.hermesandroid.ui.chat

import android.net.Uri
import io.github.hermesandroid.AttachmentPreparationResult
import io.github.hermesandroid.ui.AttachmentOperationBinding
import io.github.hermesandroid.ui.ComposerAttachmentState
import io.github.hermesandroid.ui.ComposerAttachmentStatus

/** Typed preparation boundary; platform picker ownership remains in the host. */
interface HermesChatAttachmentAdapter {
    fun prepare(
        operation: io.github.hermesandroid.AttachmentOperation,
        uri: Uri,
    ): AttachmentPreparationResult
}

/**
 * Compose-facing coordinator. It owns no hashing, identity, capability, or
 * custody policy; those remain in AttachmentCapabilityAdapter.
 */
class HermesComposerAttachmentCoordinator(
    private val adapter: HermesChatAttachmentAdapter,
    private val onStateChanged: (List<ComposerAttachmentState>) -> Unit = {},
) {
    private var selections = emptyList<ComposerAttachmentState>()
    private val operations = mutableMapOf<String, io.github.hermesandroid.AttachmentOperation>()

    val state: List<ComposerAttachmentState> get() = selections

    fun clear() {
        selections = emptyList()
        operations.clear()
        onStateChanged(selections)
    }

    fun select(
        operation: io.github.hermesandroid.AttachmentOperation,
        uri: String,
        text: String,
    ): List<ComposerAttachmentState> {
        val selectionId = uri.toString()
        if (operations[selectionId] == operation) return selections
        if (selections.any { it.selectionId == selectionId }) return selections
        operations[selectionId] = operation
        val contentUri = Uri.parse(uri)
        val displayName = contentUri.lastPathSegment?.substringAfterLast('/')?.ifBlank { null } ?: "Attachment"
        selections = selections + ComposerAttachmentState(
            selectionId = selectionId,
            filename = displayName,
            status = ComposerAttachmentStatus.PREPARING,
        )
        onStateChanged(selections)
        return try {
            when (val prepared = adapter.prepare(operation, contentUri)) {
                is AttachmentPreparationResult.Unsupported -> failure(selectionId, prepared.code.value)
                is AttachmentPreparationResult.Rejected -> failure(selectionId, prepared.code.value)
                is AttachmentPreparationResult.Ready -> {
                    // Preparation is picker-side only. Delivery remains owned by
                    // the typed send boundary and is not triggered here.
                    failure(selectionId, "delivery_requires_send_turn_boundary")
                }
            }
        } catch (_: Exception) {
            failure(selectionId, "attachment_preparation_failed")
        }
    }

    fun confirmedBindings(operation: io.github.hermesandroid.AttachmentOperation): List<AttachmentOperationBinding> =
        selections.filter { it.status == ComposerAttachmentStatus.CONFIRMED }
            .mapNotNull { item ->
                if (operations[item.selectionId] != operation) return@mapNotNull null
                val id = item.attachmentId ?: return@mapNotNull null
                val remote = item.remoteReference ?: return@mapNotNull null
                AttachmentOperationBinding(operation.sessionId, operation.operationToken, id, remote)
            }

    private fun failure(selectionId: String, code: String): List<ComposerAttachmentState> {
        selections = selections.map {
            if (it.selectionId == selectionId) it.copy(status = ComposerAttachmentStatus.FAILED, failureCode = code) else it
        }
        onStateChanged(selections)
        return selections
    }
}
