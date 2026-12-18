package io.github.hermesandroid

import android.content.Context
import android.system.Os
import android.system.OsConstants
import java.io.File
import java.io.FileOutputStream

/** Typed durable seam for the single unsent native composer draft. Never sends or replays it. */
interface ComposerDraftPersistence {
    fun read(): String
    fun write(text: String)
}

/** Process-wide store installed by the Android host before the Compose chat tree is created. */
object ComposerDraftCustody {
    @Volatile private var store: ComposerDraftPersistence? = null

    @Synchronized
    fun install(value: ComposerDraftPersistence) {
        if (store == null) store = value
    }

    fun current(): ComposerDraftPersistence? = store
}

/**
 * App-private, non-backed-up custody for the composer's unsent plain-text draft.
 * Writes are synchronous and atomic so an abrupt force-stop cannot drop the accepted edit.
 */
class NativeComposerDraftStore(context: Context) : ComposerDraftPersistence {
    private val root = File(context.applicationContext.noBackupFilesDir, "composer-draft")
    private val state = File(root, "draft")
    private val stage = File(root, "draft.next")

    override fun read(): String = synchronized(processLock) {
        try {
            if (!state.isFile) {
                ""
            } else {
                val bytes = state.readBytes()
                if (bytes.size > MAX_DRAFT_BYTES) "" else bytes.decodeToString(throwOnInvalidSequence = true)
            }
        } catch (_: Exception) {
            ""
        }
    }

    override fun write(text: String) {
        synchronized(processLock) {
            try {
                val bytes = if (text.isEmpty()) ByteArray(0) else text.toByteArray(Charsets.UTF_8)
                if (bytes.size > MAX_DRAFT_BYTES) {
                    // Never leave an older accepted draft behind as a stale restoration.
                    publish(ByteArray(0))
                    return
                }
                publish(bytes)
            } catch (_: Exception) {
                // A persistence failure must not break typing or send behavior.
            }
        }
    }

    private fun publish(bytes: ByteArray) {
        check(root.isDirectory || root.mkdirs()) { "composer draft directory unavailable" }
        FileOutputStream(stage).use { output ->
            output.write(bytes)
            output.fd.sync()
        }
        Os.rename(stage.path, state.path)
        syncDirectory(root)
    }

    companion object {
        private const val MAX_DRAFT_BYTES = 1024 * 1024
        private val processLock = Any()

        @Synchronized
        fun install(context: Context) {
            if (ComposerDraftCustody.current() == null) {
                ComposerDraftCustody.install(NativeComposerDraftStore(context.applicationContext))
            }
        }

        private fun syncDirectory(directory: File) {
            val fd = Os.open(directory.path, OsConstants.O_RDONLY, 0)
            try {
                Os.fsync(fd)
            } finally {
                Os.close(fd)
            }
        }
    }
}
