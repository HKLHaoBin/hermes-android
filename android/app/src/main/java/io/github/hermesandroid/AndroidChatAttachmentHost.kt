package io.github.hermesandroid

import android.app.Activity
import android.content.ActivityNotFoundException
import android.content.ContentResolver
import android.content.Intent
import android.net.Uri
import android.widget.Toast
import io.github.hermesandroid.ui.chat.HermesChatAttachmentAdapter
import io.github.hermesandroid.ui.chat.HermesChatAttachmentHost
import io.github.hermesandroid.ui.chat.IncomingShare

/**
 * Picker-side adapter for the native Compose composer. Selection preparation
 * uses the same bounded content-URI source as the attachment contract; the
 * deferred upload/provider transport is never fabricated here.
 */
internal class AndroidChatAttachmentAdapter(resolver: ContentResolver) : HermesChatAttachmentAdapter {
    private val source = ContentUriAttachmentSource(AndroidContentUriReader(resolver))

    override fun prepare(operation: AttachmentOperation, uri: Uri): AttachmentPreparationResult =
        when (val result = source.prepare(operation, uri)) {
            is AttachmentPreparationResult.Ready -> if (result.attachment.envelope.mime.startsWith("text/") ||
                result.attachment.envelope.mime.startsWith("image/")) result else
                AttachmentPreparationResult.Unsupported(operation, AttachmentFailureCode.CAPABILITY_UNSUPPORTED)
            else -> result
        }

    override fun send(request: AttachmentSendRequest): AttachmentDeliveryResult =
        AttachmentDeliveryResult.Unsupported(
            operation = request.draft.operation,
            identities = request.draft.attachments.map { it.identity },
            code = AttachmentFailureCode.CAPABILITY_UNSUPPORTED,
            draftRetention = AttachmentDraftRetention.PRESERVED,
        )
}

/** Explicit Android picker action, filter and result contract for the paperclip. */
internal object ChatAttachmentPickerContract {
    const val REQUEST_CODE = 7003
    private val SUPPORTED_MIME_TYPES = arrayOf("text/*", "image/*")

    fun createIntent(): Intent = Intent(Intent.ACTION_OPEN_DOCUMENT).apply {
        addCategory(Intent.CATEGORY_OPENABLE)
        type = "*/*"
        putExtra(Intent.EXTRA_MIME_TYPES, SUPPORTED_MIME_TYPES.copyOf())
        addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
    }

    fun selectedUri(resultCode: Int, data: Intent?): String? {
        if (resultCode != Activity.RESULT_OK || data == null) return null
        data.data?.let { return it.toString().takeIf { value -> value.isNotBlank() } }
        val clip = data.clipData ?: return null
        if (clip.itemCount != 1) return null
        return clip.getItemAt(0).uri?.toString()?.takeIf { value -> value.isNotBlank() }
    }
}

/** Production host binding the one Compose paperclip to Android's document picker. */
class AndroidChatAttachmentHost(
    private val activity: Activity,
) : HermesChatAttachmentHost {
    override val adapter: HermesChatAttachmentAdapter = AndroidChatAttachmentAdapter(activity.contentResolver)

    private var pending: ((String) -> Unit)? = null
    private var incomingShareListener: ((IncomingShare) -> Unit)? = null
    private var pendingIncomingShare: IncomingShare? = null

    override fun setIncomingShareListener(listener: ((IncomingShare) -> Unit)?) {
        incomingShareListener = listener
        if (listener != null) pendingIncomingShare?.also {
            pendingIncomingShare = null
            listener(it)
        }
    }

    fun deliverIncomingShare(share: IncomingShare) {
        val listener = incomingShareListener
        if (listener != null) listener(share) else pendingIncomingShare = share
    }

    override fun requestContentUri(onSelected: (String) -> Unit) {
        if (activity.isFinishing || activity.isDestroyed) return
        if (pending != null) {
            notify("请先完成当前文件选择")
            return
        }
        pending = onSelected
        val intent = ChatAttachmentPickerContract.createIntent()
        try {
            try {
                activity.startActivityForResult(intent, ChatAttachmentPickerContract.REQUEST_CODE)
            } catch (missing: ActivityNotFoundException) {
                if (intent.action != Intent.ACTION_OPEN_DOCUMENT) throw missing
                // Some vendor ROMs omit DocumentsUI but still provide GET_CONTENT.
                intent.action = Intent.ACTION_GET_CONTENT
                activity.startActivityForResult(intent, ChatAttachmentPickerContract.REQUEST_CODE)
            }
        } catch (_: RuntimeException) {
            pending = null
            notify("无法打开系统文件选择器，请检查是否已启用“文件”应用")
        }
    }

    /** Returns true only for this host's picker request; cancellation preserves the draft. */
    fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?): Boolean {
        if (requestCode != ChatAttachmentPickerContract.REQUEST_CODE) return false
        val callback = pending ?: return true
        pending = null
        if (resultCode != Activity.RESULT_OK) return true
        val uri = ChatAttachmentPickerContract.selectedUri(resultCode, data)
        if (uri == null) {
            notify("未收到有效文件，请重新选择")
            return true
        }
        try {
            callback(uri)
        } catch (_: RuntimeException) {
            notify("无法读取所选文件，请重新选择")
        }
        return true
    }

    /** Drops an outstanding UI callback when the Activity is destroyed. */
    fun cancel() {
        pending = null
    }

    private fun notify(message: String) {
        if (!activity.isFinishing && !activity.isDestroyed) {
            Toast.makeText(activity, message, Toast.LENGTH_LONG).show()
        }
    }
}
