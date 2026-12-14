package io.github.hermesandroid.ui.chat

import android.net.Uri
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import io.github.hermesandroid.AttachmentCapabilityAdapter
import io.github.hermesandroid.AttachmentDeliveryResult
import io.github.hermesandroid.AttachmentDraft
import io.github.hermesandroid.AttachmentDraftRetention
import io.github.hermesandroid.AttachmentOperation
import io.github.hermesandroid.AttachmentPreparationResult
import io.github.hermesandroid.AttachmentSendRequest
import io.github.hermesandroid.PreparedAttachment
import io.github.hermesandroid.ui.AttachmentOperationBinding
import io.github.hermesandroid.ui.ComposerAttachmentState
import io.github.hermesandroid.ui.ComposerAttachmentStatus
import io.github.hermesandroid.ui.ComposerState
import io.github.hermesandroid.ui.HermesErrorCode
import io.github.hermesandroid.ui.HermesFeatureError
import io.github.hermesandroid.ui.HermesFeaturePort
import io.github.hermesandroid.ui.MessageRole
import io.github.hermesandroid.ui.MessageState
import io.github.hermesandroid.ui.SendFailed
import io.github.hermesandroid.ui.SendMessageIntent
import io.github.hermesandroid.ui.SendResult
import io.github.hermesandroid.ui.SendSucceeded
import io.github.hermesandroid.ui.SessionFence

typealias HermesChatAttachmentAdapter = AttachmentCapabilityAdapter

/** One session's local bytes. Replacing the host adapter must not replace this state. */
internal class HermesComposerAttachmentCoordinator {
    private data class Selection(
        val operation: AttachmentOperation,
        val item: ComposerAttachmentState,
        val prepared: PreparedAttachment? = null,
    )

    private var selections by mutableStateOf(emptyList<Selection>())
    private val retried = mutableMapOf<String, ComposerAttachmentState>()

    // Only an explicit successful re-pick supersedes the exact failed snapshot.
    private fun unresolved(retained: List<ComposerAttachmentState>) =
        retained.filterNot { retried[it.selectionId] === it }

    fun project(retained: List<ComposerAttachmentState>): List<ComposerAttachmentState> =
        (unresolved(retained) + selections.map { it.item }).distinct()

    fun retryOperation(composer: ComposerState, fence: SessionFence): AttachmentOperation? {
        if (composer.attachments.none { it.status == ComposerAttachmentStatus.FAILED }) return null
        val bindings = composer.attachmentOperations.ifEmpty { listOfNotNull(composer.attachmentOperation) }
        if (bindings.any { it.sessionId != fence.sessionId || it.remoteReference != null }) return null
        val token = bindings.map { it.operationToken }.distinct().singleOrNull() ?: return null
        return AttachmentOperation(fence.sessionId, token)
    }

    fun select(
        adapter: HermesChatAttachmentAdapter,
        operation: AttachmentOperation,
        uri: String,
        retained: List<ComposerAttachmentState>,
    ) {
        if (uri.isBlank() || selections.any { it.operation != operation }) return
        val previous = selections.singleOrNull { it.item.selectionId == uri }
        val snapshot = unresolved(retained).singleOrNull { it.selectionId == uri }
        if (previous != null && previous.item.status != ComposerAttachmentStatus.FAILED) return
        if (snapshot != null && snapshot.status != ComposerAttachmentStatus.FAILED) return
        val contentUri = Uri.parse(uri)
        val pending = ComposerAttachmentState(
            uri, contentUri.lastPathSegment?.ifBlank { null } ?: "Attachment", ComposerAttachmentStatus.PREPARING,
        )
        fun update(item: ComposerAttachmentState, bytes: PreparedAttachment? = previous?.prepared) {
            val next = Selection(operation, item, bytes)
            selections = if (selections.none { it.item.selectionId == uri }) selections + next
            else selections.map { if (it.item.selectionId == uri) next else it }
        }
        fun fail(code: String) = update(pending.copy(status = ComposerAttachmentStatus.FAILED, failureCode = code))
        update(pending)
        val prepared = try {
            adapter.prepare(operation, contentUri)
        } catch (_: Exception) {
            return fail("attachment_preparation_failed")
        }
        when (prepared) {
            is AttachmentPreparationResult.Unsupported -> fail(prepared.code.value)
            is AttachmentPreparationResult.Rejected -> fail(prepared.code.value)
            is AttachmentPreparationResult.Ready -> {
                val attachment = prepared.attachment
                val envelope = attachment.envelope
                if (prepared.operation != operation || envelope.operation != operation || attachment.sourceUri != contentUri) {
                    return fail("attachment_selection_mismatch")
                }
                val retainedId = snapshot?.attachmentId ?: previous?.prepared?.envelope?.identity?.attachmentId
                if (retainedId != null && retainedId != envelope.identity.attachmentId) return fail("attachment_identity_changed")
                if (snapshot != null) retried[uri] = snapshot
                update(ComposerAttachmentState(uri, envelope.filename, ComposerAttachmentStatus.READY,
                    attachmentId = envelope.identity.attachmentId), attachment)
            }
        }
    }

    /** Never fall back to plain text when any visible or repository-owned item is missing. */
    fun canSend(composer: ComposerState, operation: AttachmentOperation?): Boolean {
        if (unresolved(composer.attachments).isNotEmpty() || composer.isSending) return false
        val ids = selections.map {
            if (it.operation != operation || it.item.status != ComposerAttachmentStatus.READY) return false
            it.prepared?.envelope?.identity?.attachmentId ?: return false
        }
        if (ids.distinct().size != ids.size) return false
        val retained = composer.attachmentOperations.ifEmpty { listOfNotNull(composer.attachmentOperation) }
        if (retained.isEmpty()) return true
        if (operation == null || retained.size != ids.size) return false
        return retained.all {
            it.sessionId == operation.sessionId && it.operationToken == operation.operationToken && it.remoteReference == null
        } && retained.map { it.attachmentId }.toSet() == ids.toSet()
    }

    fun request(operation: AttachmentOperation, text: String): AttachmentSendRequest? {
        if (selections.isEmpty()) return null
        val prepared = selections.map { requireNotNull(it.prepared) }
        return AttachmentSendRequest(AttachmentDraft(operation, text, prepared.map { it.envelope }), prepared)
    }

    fun finish(result: SendResult, clearDraft: Boolean) {
        if (clearDraft) {
            selections = emptyList()
            return
        }
        val delivery = when (result) {
            is SendSucceeded -> result.attachmentDelivery
            is SendFailed -> result.attachmentDelivery
        }
        selections = selections.map {
            val item = it.item
            val updated = when (delivery) {
                is AttachmentDeliveryResult.Confirmed -> item.copy(
                    status = ComposerAttachmentStatus.CONFIRMED,
                    remoteReference = delivery.uploadReceipts.single { receipt -> receipt.identity.attachmentId == item.attachmentId }.remoteReference,
                )
                is AttachmentDeliveryResult.Rejected, is AttachmentDeliveryResult.Unsupported ->
                    item.copy(status = ComposerAttachmentStatus.FAILED, failureCode = result.error?.message ?: "delivery_failed")
                is AttachmentDeliveryResult.Uncertain, null -> item.copy(
                    status = ComposerAttachmentStatus.UNCERTAIN, failureCode = result.error?.message ?: "delivery_unverified",
                )
            }
            it.copy(item = updated)
        }
    }
}

/** Called only after repository admission and application of this exact send. */
internal fun SendResult.clearsDraft(draft: AttachmentDraft?): Boolean {
    if (this !is SendSucceeded) return false
    if (draft == null) return attachmentDelivery == null && message.attachmentBindings.isEmpty()
    val confirmed = attachmentDelivery as? AttachmentDeliveryResult.Confirmed ?: return false
    return confirmed.draftRetention == AttachmentDraftRetention.CLEARED &&
        confirmed.operation == draft.operation && message.text == draft.text &&
        confirmed.identities.size == draft.attachments.size &&
        confirmed.identities.toSet() == draft.attachments.map { it.identity }.toSet()
}

/** Attachment sends replace, rather than precede, the ordinary feature-port send. */
internal class AttachmentFeaturePort(
    private val delegate: HermesFeaturePort,
    private val adapter: HermesChatAttachmentAdapter,
) : HermesFeaturePort by delegate {
    override fun send(intent: SendMessageIntent): SendResult {
        val request = intent.attachmentSendRequest ?: return delegate.send(intent)
        val delivery = try {
            adapter.send(request)
        } catch (_: Exception) {
            null
        }
        return request.draft.sendResult(intent.fence, delivery)
    }
}

internal fun AttachmentDraft.sendResult(fence: SessionFence, delivery: AttachmentDeliveryResult?): SendResult {
    val expected = attachments.map { it.identity }.toSet()
    fun unverified() = SendFailed(fence, operation.operationToken, HermesFeatureError(HermesErrorCode.FAILED, "delivery_unverified"))
    if (fence.sessionId != operation.sessionId || delivery == null || delivery.operation != operation ||
        delivery.identities.size != expected.size || delivery.identities.toSet() != expected
    ) return unverified()
    val failure = when (delivery) {
        is AttachmentDeliveryResult.Unsupported -> delivery.code
        is AttachmentDeliveryResult.Rejected -> delivery.code
        is AttachmentDeliveryResult.Uncertain -> delivery.code
        is AttachmentDeliveryResult.Confirmed -> {
            val receipts = delivery.uploadReceipts
            if (receipts.size != expected.size || receipts.map { it.identity }.toSet() != expected ||
                delivery.turnReference.identities.toSet() != expected
            ) return unverified()
            val bindings = receipts.map {
                AttachmentOperationBinding(operation.sessionId, operation.operationToken, it.identity.attachmentId, it.remoteReference)
            }
            return SendSucceeded(
                fence, operation.operationToken,
                MessageState(delivery.turnReference.turnId, MessageRole.USER, text, attachmentBindings = bindings),
                attachmentDelivery = delivery,
            )
        }
    }
    return SendFailed(fence, operation.operationToken, HermesFeatureError(HermesErrorCode.FAILED, failure.value), delivery)
}
