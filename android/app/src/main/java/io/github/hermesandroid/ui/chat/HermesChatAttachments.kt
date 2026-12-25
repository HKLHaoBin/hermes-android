package io.github.hermesandroid.ui.chat

import android.net.Uri
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import io.github.hermesandroid.AttachmentCapabilityAdapter
import io.github.hermesandroid.AttachmentDeliveryResult
import io.github.hermesandroid.AttachmentDraft
import io.github.hermesandroid.AttachmentDraftRetention
import io.github.hermesandroid.AttachmentEnvelope
import io.github.hermesandroid.AttachmentFailureCode
import io.github.hermesandroid.AttachmentOperation
import io.github.hermesandroid.AttachmentPreparationResult
import io.github.hermesandroid.AttachmentSendRequest
import io.github.hermesandroid.ComposerDraftCustody
import io.github.hermesandroid.ComposerDraftSession
import io.github.hermesandroid.R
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
import io.github.hermesandroid.ui.afterDelivery
import java.util.UUID

typealias HermesChatAttachmentAdapter = AttachmentCapabilityAdapter

/** A synchronous custody change, never a provider read. */
internal typealias AttachmentMutation = (ComposerState) -> Unit

/** One session's local bytes. Replacing the host adapter must not replace this state. */
internal class HermesComposerAttachmentCoordinator(
    drafts: ComposerDraftSession? = ComposerDraftCustody.current(),
) : ComposerAttachmentSelections<PreparedAttachment>({ it.envelope }, drafts) {
    fun select(
        adapter: HermesChatAttachmentAdapter,
        operation: AttachmentOperation,
        uri: String,
        composer: ComposerState,
        withOwner: (AttachmentMutation) -> Unit = { it(composer) },
    ) {
        val contentUri = Uri.parse(uri)
        pick(operation, uri, contentUri.lastPathSegment, composer, withOwner) {
            val prepared = try {
                adapter.prepare(operation, contentUri)
            } catch (_: Exception) {
                return@pick Pick.Failed("attachment_preparation_failed")
            }
            when (prepared) {
                is AttachmentPreparationResult.Unsupported -> Pick.Failed(prepared.code.value)
                is AttachmentPreparationResult.Rejected -> Pick.Failed(prepared.code.value)
                is AttachmentPreparationResult.Ready -> {
                    val attachment = prepared.attachment
                    if (prepared.operation != operation || attachment.sourceUri != contentUri) {
                        Pick.Failed("attachment_selection_mismatch")
                    } else Pick.Ready(attachment)
                }
            }
        }
    }

    fun request(text: String): AttachmentSendRequest? = readyBatch(text, ::AttachmentSendRequest)
}

/** Each launch has its own identity even when it extends the same batch. */
internal class PendingAttachmentPick {
    class Request(val operation: AttachmentOperation)
    private var pending: Request? = null

    fun begin(operation: AttachmentOperation) = Request(operation).also { pending = it }

    fun consume(request: Request): Boolean {
        if (pending !== request) return false
        pending = null
        return true
    }

    fun cancel() { pending = null }
}

internal sealed interface Pick<out T> {
    class Ready<T>(val attachment: T) : Pick<T>
    class Failed(val code: String) : Pick<Nothing>
}

/** Selection and retry rules use verified envelopes, not the provider's URI as byte identity. */
internal open class ComposerAttachmentSelections<T : Any>(
    private val envelopeOf: (T) -> AttachmentEnvelope,
    private val drafts: ComposerDraftSession? = null,
) {
    private data class Selection<T>(
        val operation: AttachmentOperation,
        val item: ComposerAttachmentState,
        val source: String,
        val prepared: T? = null,
        val retryOf: ComposerAttachmentState? = null,
    ) {
        // Stable removal handle for a local file only. Keep the prepared file until explicit removal.
        val conflict = if (retryOf == null && prepared != null && item.status == ComposerAttachmentStatus.READY) {
            item.copy(selectionId = "local-${item.selectionId}", status = ComposerAttachmentStatus.FAILED,
                failureCode = "remove to retry restored draft")
        } else null
    }

    private var selections by mutableStateOf(emptyList<Selection<T>>())
    private var retained by mutableStateOf<ComposerState?>(null)
    // Operation tombstones live only as long as this session owner, never retaining bytes.
    private val clearedOperations = mutableMapOf<AttachmentOperation, Set<String>>()
    private val nonReplayable = mutableSetOf<AttachmentOperation>()
    private var localText by mutableStateOf<String?>(null)
    // An explicit empty edit changes this flag even when localText is already empty.
    private var justCleared by mutableStateOf(false)
    private var custodyRevisionValue = 0L
    private var restoredDraftLoaded = false
    private var persistedDraft: ComposerDraftSession.Snapshot? = null

    private fun restoredDraftText(): String? {
        if (!restoredDraftLoaded) restoreDraft(drafts?.snapshot())
        return persistedDraft?.text?.takeIf { it.isNotEmpty() }
    }

    // Pin the exact edit at adoption; never lazily pull another session's subsequent write.
    internal fun restoreDraft(snapshot: ComposerDraftSession.Snapshot?) {
        restoredDraftLoaded = true
        persistedDraft = snapshot
    }

    internal fun restoredOrigin(): ComposerDraftSession.Origin? {
        val restored = persistedDraft ?: return null
        return restored.origin?.takeIf { drafts?.snapshot() === restored }
    }

    internal val custodyRevision: Long
        get() = synchronized(this) { custodyRevisionValue }

    private fun advanceCustodyRevision() = synchronized(this) {
        check(custodyRevisionValue != Long.MAX_VALUE) { "attachment custody revision exhausted" }
        custodyRevisionValue += 1L
    }

    /** Repository-owned composer updates invalidate an admission even across equal-value ABA. */
    internal fun markRepositoryMutation() {
        advanceCustodyRevision()
    }

    internal fun markSendAdmission() {
        advanceCustodyRevision()
    }

    internal var editedText: String?
        get() = localText ?: restoredDraftText()
        set(value) {
            advanceCustodyRevision()
            updateText(value, null)
        }

    internal fun editBoundText(value: String, origin: ComposerDraftSession.Origin) {
        advanceCustodyRevision()
        updateText(value, origin)
    }

    private fun updateText(value: String?, origin: ComposerDraftSession.Origin?) {
        justCleared = false
        restoreDraft(null)
        localText = value
        if (value.isNullOrEmpty()) drafts?.clear() else drafts?.acceptEdit(value, origin)
    }

    fun acceptsText(text: String) = justCleared || editedText == null || editedText == text

    // Missing metadata falls back to the held batch. A different bound draft supplies its own text.
    fun draftText(composer: ComposerState): String = displayedText(effective(composer))

    private fun displayedText(composer: ComposerState): String {
        if (justCleared) {
            // An availability refresh cannot hide the submitted text of a different retained batch.
            if (settled(composer) && boundBatch(composer)?.let { it !in clearedOperations } == true) return composer.draftText
            if (!composer.isSending && composer.activeOperationToken == null) {
                if (fresh(composer) && composer.draftText.isNotBlank()) return composer.draftText
            }
        }
        return editedText ?: composer.draftText
    }

    var pickNotice by mutableStateOf<String?>(null)
        private set

    var pickNoticeRes by mutableStateOf<Int?>(null)
        private set

    fun rejectIncomingShare(message: String) {
        pickNotice = message
        pickNoticeRes = null
    }

    protected fun readyAttachments() = selections.map { requireNotNull(it.prepared) }

    // pick rejects mixed operations; derive the token from the same custody as the bytes.
    val operation: AttachmentOperation? get() = selections.map { it.operation }.distinct().singleOrNull()

    protected fun <R> readyBatch(text: String, build: (AttachmentDraft, List<T>) -> R): R? {
        val batch = operation ?: return null
        val prepared = readyAttachments()
        return build(AttachmentDraft(batch, text, prepared.map(envelopeOf)), prepared)
    }

    // Called only for an applied clearance. Store identity, not draft text, URIs or prepared files.
    fun recordClearance(result: SendSucceeded) {
        val delivery = result.attachmentDelivery as? AttachmentDeliveryResult.Confirmed ?: return
        if (delivery.draftRetention == AttachmentDraftRetention.CLEARED) {
            advanceCustodyRevision()
            clearedOperations[delivery.operation] = delivery.identities.map { it.attachmentId }.toSet()
        }
    }

    fun isClearedFailure(read: ComposerState): Boolean {
        if (clearedOperations.isEmpty() || read.isSending || read.activeOperationToken != null) return false
        val batch = releasedBatch(read) ?: return false
        return clearedOperations[batch] == read.attachments.mapNotNull { it.attachmentId }.toSet()
    }

    private fun settled(composer: ComposerState) = composer.attachments.none {
        it.status == ComposerAttachmentStatus.PREPARING || it.status == ComposerAttachmentStatus.READY ||
            it.status == ComposerAttachmentStatus.UPLOADING
    }

    // A restored outcome has no local selections. Remember its operation, not the files or text.
    fun rememberDisposition(composer: ComposerState) {
        if (!settled(composer)) return
        val batch = boundBatch(composer) ?: return
        if (releasedBatch(composer) == null) {
            nonReplayable.add(batch) // if (releasedBatch(composer) == null) nonReplayable.add(batch)
            advanceCustodyRevision()
        }
    }

    fun rejectsRestoration(read: ComposerState): Boolean {
        val batch = boundBatch(read) ?: return false
        if (releasedBatch(read) != null) {
            if (batch in nonReplayable) return true
            // A later read can echo an earlier attempt with the same files and operation.
            // Compare membership only to reject rollback, never to admit an unordered retry.
            val held = retained
            if (held != null && releasedBatch(held) == batch &&
                held.attachments.toSet() == read.attachments.toSet() && retryBatch(read) == null
            ) return true
        }
        return settled(read) && clearedOperations[batch] == read.attachments.mapNotNull { it.attachmentId }.toSet()
    }

    fun blocksReplay(composer: ComposerState, operation: AttachmentOperation?): Boolean =
        (operation != null && (operation in nonReplayable || operation in clearedOperations)) ||
            boundBatch(composer)?.let { it in nonReplayable } == true

    // Text alone cannot retire retained files. Never fill in a partial or conflicting batch.
    private fun effective(read: ComposerState): ComposerState {
        if (isClearedFailure(read)) return retained ?: ComposerState()
        val held = retained ?: return read
        if (read.attachments.isEmpty() && read.attachmentOperations.isEmpty() && read.attachmentOperation == null) {
            return held.copy(isSending = read.isSending)
        }
        return read
    }

    // Local preparation failures live in selections. Only a released draft save can retry delivery.
    private fun retryBatch(composer: ComposerState): AttachmentOperation? {
        val held = retained
        if (held != null && (held.attachments != composer.attachments || held.draftText != composer.draftText ||
                held.attachmentOperations != composer.attachmentOperations || held.attachmentOperation != composer.attachmentOperation)
        ) return null
        return releasedBatch(composer)?.takeUnless { it in clearedOperations }?.takeUnless { it in nonReplayable }
    }

    private fun releasedBatch(composer: ComposerState): AttachmentOperation? {
        if (composer.attachments.isEmpty() || composer.attachments.any {
                it.status != ComposerAttachmentStatus.FAILED || it.remoteReference != null ||
                    it.failureCode != AttachmentFailureCode.DRAFT_SAVE_FAILED.value
            }) return null
        return boundBatch(composer, requireUnuploaded = true)
    }

    private fun boundBatch(composer: ComposerState, requireUnuploaded: Boolean = false): AttachmentOperation? {
        val bindings = composer.attachmentOperations.ifEmpty { listOfNotNull(composer.attachmentOperation) }
        val ids = composer.attachments.mapNotNull { it.attachmentId }.toSet()
        if (ids.size != composer.attachments.size || bindings.size != ids.size ||
            (requireUnuploaded && bindings.any { it.remoteReference != null }) || bindings.map { it.attachmentId }.toSet() != ids) return null
        return bindings.map { AttachmentOperation(it.sessionId, it.operationToken) }.distinct().singleOrNull()
    }

    private fun unresolved(composer: ComposerState): List<ComposerAttachmentState> {
        val retry = retryBatch(composer) ?: return composer.attachments
        return composer.attachments.filterNot { item -> selections.any { it.operation == retry && it.retryOf == item } }
    }

    fun project(read: ComposerState): List<ComposerAttachmentState> {
        val composer = effective(read)
        val held = retained
        // Reconciliation can update row status, references and order without changing the batch.
        val heldBatch = if (held == null) null else boundBatch(held)
        if (held != null && heldBatch != null && settled(composer) && releasedBatch(composer) == null &&
            boundBatch(composer) == heldBatch &&
            composer.attachments.map { it.attachmentId }.toSet() == held.attachments.map { it.attachmentId }.toSet()
        ) return composer.attachments
        if (held != null && retryBatch(held) == null && held.attachmentOperations.toSet() == composer.attachmentOperations.toSet()) {
            return selections.map { it.item }
        }
        val local = operation
        if (held == null && local != null && !composer.isSending && composer.activeOperationToken == null &&
            retryBatch(composer)?.let { it.sessionId == local.sessionId && it != local } == true
        ) return composer.attachments + selections.map { it.conflict ?: it.item }
        return (unresolved(composer) + selections.map { it.item }).distinct()
    }

    fun retryOperation(composer: ComposerState, fence: SessionFence): AttachmentOperation? =
        retryBatch(effective(composer))?.takeIf { it.sessionId == fence.sessionId && (operation == null || operation == it) }

    private fun fresh(composer: ComposerState) = retained == null && composer.attachments.isEmpty() &&
        composer.attachmentOperations.isEmpty() && composer.attachmentOperation == null &&
        selections.all { it.retryOf == null && (it.prepared == null || it.item.status == ComposerAttachmentStatus.READY) }

    fun canPick(composer: ComposerState, fence: SessionFence): Boolean {
        if (composer.isSending) return false
        val current = effective(composer)
        return fresh(current) || (retryOperation(current, fence) != null && unresolved(current).isNotEmpty())
    }

    fun canRemove(item: ComposerAttachmentState, composer: ComposerState? = null): Boolean {
        if (composer != null && (composer.isSending || composer.activeOperationToken != null)) return false
        return when (item.status) {
            ComposerAttachmentStatus.FAILED -> selections.any {
                (it.item === item && it.prepared == null) || (retained == null && it.conflict === item)
            }
            ComposerAttachmentStatus.READY -> composer != null && fresh(composer) &&
                !blocksReplay(composer, operation) && selections.none { it.item.status == ComposerAttachmentStatus.PREPARING } &&
                selections.any { it.item === item && it.prepared != null }
            else -> false
        }
    }

    fun remove(item: ComposerAttachmentState, composer: ComposerState? = null) {
        if (canRemove(item, composer)) {
            advanceCustodyRevision()
            selections = selections.filterNot { it.item === item || it.conflict === item }
        }
    }

    fun pick(
        operation: AttachmentOperation,
        uri: String,
        filename: String?,
        read: ComposerState,
        withOwner: (AttachmentMutation) -> Unit = { it(read) },
        prepare: () -> Pick<T>,
    ) {
        // Reserve the visible slot while the owner is pinned. Provider I/O runs between
        // the two short mutations, never inside the repository's admission monitor.
        var reserved: Selection<T>? = null
        withOwner { current ->
            if (current == read) reserved = reservePick(operation, uri, filename, current)
        }
        val pending = reserved ?: return
        val result = prepare()
        withOwner { current -> finishPick(pending, current, result) }
    }

    private fun reservePick(
        operation: AttachmentOperation,
        uri: String,
        filename: String?,
        read: ComposerState,
    ): Selection<T>? {
        val composer = effective(read)
        if (uri.isBlank() || composer.isSending || operation in clearedOperations || operation in nonReplayable ||
            selections.any { it.operation != operation } ||
            (!fresh(composer) && retryBatch(composer) != operation)
        ) return null
        if (selections.any { it.source == uri && it.item.status != ComposerAttachmentStatus.FAILED }) return null
        // Fence the preparation window before any adapter/external work begins.
        advanceCustodyRevision()
        pickNotice = null
        pickNoticeRes = null
        val pending = ComposerAttachmentState(
            UUID.randomUUID().toString(), filename?.ifBlank { null } ?: "Attachment", ComposerAttachmentStatus.PREPARING,
        )
        val reserved = Selection<T>(operation, pending, uri)
        selections = selections.filterNot { it.source == uri && it.prepared == null } + reserved
        return reserved
    }

    private fun finishPick(reserved: Selection<T>, read: ComposerState, pick: Pick<T>) {
        // A release or replacement retires this exact slot. Don't restore the pre-I/O list
        // over any other selections that were added or removed during preparation.
        if (selections.none { it === reserved }) return
        val operation = reserved.operation
        val pending = reserved.item
        val uri = reserved.source
        val composer = effective(read)
        val bindings = composer.attachmentOperations.ifEmpty { listOfNotNull(composer.attachmentOperation) }
        val base = selections.filterNot { it === reserved }
        fun fail(code: String) {
            selections = base + Selection<T>(operation, pending.copy(status = ComposerAttachmentStatus.FAILED, failureCode = code), uri)
        }
        val attachment = when (pick) {
            is Pick.Failed -> return fail(pick.code)
            is Pick.Ready -> pick.attachment
        }
        advanceCustodyRevision()
        val envelope = envelopeOf(attachment)
        if (envelope.operation != operation) return fail("attachment_selection_mismatch")
        val id = envelope.identity.attachmentId
        val existing = base.singleOrNull { it.item.attachmentId == id }
        val snapshot = composer.attachments.singleOrNull { it.attachmentId == id }
        if (existing?.item?.status == ComposerAttachmentStatus.READY ||
            (bindings.isNotEmpty() && bindings.none { it.attachmentId == id }) ||
            (composer.attachments.isNotEmpty() && snapshot == null) ||
            (snapshot != null && snapshot.filename != envelope.filename)
        ) {
            pickNotice = null
            pickNoticeRes = if (existing?.item?.status == ComposerAttachmentStatus.READY) {
                R.string.attachment_already_selected
            } else {
                R.string.attachment_not_added
            }
            selections = base
            return
        }
        val ready = ComposerAttachmentState(
            id, envelope.filename, ComposerAttachmentStatus.READY, attachmentId = id,
            sizeBytes = envelope.identity.size,
        )
        // Only the first verified re-pick acquires custody. The picker never edits text.
        if (retained == null && snapshot != null) {
            retained = composer.copy(attachments = composer.attachments.toList(), attachmentOperations = composer.attachmentOperations.toList())
        }
        selections = base.filterNot { it === existing } + Selection(operation, ready, uri, attachment, snapshot)
    }

    /** Never fall back to plain text when any visible or repository-owned item is missing. */
    fun canSend(read: ComposerState, operation: AttachmentOperation?): Boolean {
        if (blocksReplay(read, operation)) return false
        val composer = effective(read)
        if (this.retained != null && retryBatch(composer) == null) return false
        if (unresolved(composer).isNotEmpty() || composer.isSending) return false
        if (selections.any { it.retryOf != null && it.retryOf !in composer.attachments }) return false
        val ids = selections.map {
            if (it.operation != operation || it.item.status != ComposerAttachmentStatus.READY) return false
            it.prepared?.let(envelopeOf)?.identity?.attachmentId ?: return false
        }
        if (ids.distinct().size != ids.size) return false
        val retained = composer.attachmentOperations.ifEmpty { listOfNotNull(composer.attachmentOperation) }
        if (retained.isEmpty()) return true
        if (operation == null || retained.size != ids.size) return false
        return retained.all {
            it.sessionId == operation.sessionId && it.operationToken == operation.operationToken && it.remoteReference == null
        } && retained.map { it.attachmentId }.toSet() == ids.toSet()
    }

    // A picker can extend the same operation after the shell captured its request.
    fun canDispatch(composer: ComposerState, draft: AttachmentDraft?, prepared: List<T>?): Boolean {
        if (!canSend(composer, draft?.operation)) return false
        if (draft == null) return prepared == null && selections.isEmpty()
        if (draft.text != draftText(composer)) return false
        if (prepared == null || selections.isEmpty() || prepared.size != selections.size) return false
        val live = readyAttachments()
        return live.indices.all { live[it] === prepared[it] } && draft.attachments == live.map(envelopeOf)
    }

    /** Detach without erasing process-level draft custody during owner replacement. */
    fun release(clearPersistedDraft: Boolean = false) {
        advanceCustodyRevision()
        retained = null
        if (clearPersistedDraft) {
            editedText = null
        } else {
            localText = null
            restoredDraftLoaded = false
            persistedDraft = null
        }
        selections = emptyList()
        pickNotice = null
        pickNoticeRes = null
    }

    fun finish(result: SendResult, clearDraft: Boolean) = finish(result, clearDraft, null)

    internal fun finish(result: SendResult, clearDraft: Boolean, admittedText: String?) {
        advanceCustodyRevision()
        if (clearDraft) {
            if (result is SendSucceeded) recordClearance(result)
            release()
            editedText = ""
            justCleared = true
            return
        }
        pickNotice = null
        pickNoticeRes = null
        val delivery = when (result) {
            is SendSucceeded -> result.attachmentDelivery
            is SendFailed -> result.attachmentDelivery
        }
        selections = selections.map { it.copy(item = it.item.afterDelivery(delivery), retryOf = null) }
        // The submitted text belongs to this batch, not to the user's live edit slot.
        retained = ComposerState(
            draftText = admittedText ?: retained?.let { displayedText(it) } ?: editedText.orEmpty(),
            attachments = selections.map { it.item },
            attachmentOperations = selections.map {
                AttachmentOperationBinding(it.operation.sessionId, it.operation.operationToken, it.item.attachmentId)
            },
        )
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
