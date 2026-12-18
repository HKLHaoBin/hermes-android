package io.github.hermesandroid

import android.content.Context
import android.system.Os
import android.system.OsConstants
import java.io.File
import java.io.FileOutputStream

enum class ComposerDraftWriteResult { STORED, REJECTED, FAILED }

/** Typed durable seam for the single unsent native composer draft. Never sends or replays it. */
interface ComposerDraftPersistence {
    fun read(): String
    /**
     * STORED: text is durable.
     * REJECTED: value is outside the custody bound and stale persisted text was cleared.
     * FAILED: the durable update was not confirmed.
     */
    fun write(text: String): ComposerDraftWriteResult
}

/** Process-wide authority for the unsent draft shared by every composer owner. */
class ComposerDraftSession(
    private val persistence: ComposerDraftPersistence?,
) {
    private var loaded = false
    private var latestText = ""
    // A clear whose durable write failed still refuses every older persisted value in this process.
    private var clearedTombstone = false

    @Synchronized
    fun read(): String {
        if (!loaded) {
            loaded = true
            latestText = try {
                persistence?.read().orEmpty()
            } catch (_: Exception) {
                ""
            }
            clearedTombstone = false
        }
        return if (clearedTombstone) "" else latestText
    }

    @Synchronized
    fun acceptEdit(value: String): ComposerDraftWriteResult {
        loaded = true
        val result = try {
            persistence?.write(value) ?: ComposerDraftWriteResult.STORED
        } catch (_: Exception) {
            ComposerDraftWriteResult.FAILED
        }
        if (result == ComposerDraftWriteResult.REJECTED) {
            latestText = ""
            clearedTombstone = false
        } else {
            // Keep the newest accepted edit for owner handoff even when persistence failed.
            latestText = value
            clearedTombstone = false
        }
        return result
    }

    @Synchronized
    fun clear(): ComposerDraftWriteResult {
        loaded = true
        latestText = ""
        val result = try {
            persistence?.write("") ?: ComposerDraftWriteResult.STORED
        } catch (_: Exception) {
            ComposerDraftWriteResult.FAILED
        }
        // Do not let a successor restore older persisted text after an unconfirmed clear.
        clearedTombstone = result != ComposerDraftWriteResult.STORED
        return result
    }
}

/** Process-wide store installed by the Android host before the Compose chat tree is created. */
object ComposerDraftCustody {
    @Volatile private var session: ComposerDraftSession? = null

    @Synchronized
    fun install(value: ComposerDraftPersistence) {
        if (session == null) session = ComposerDraftSession(value)
    }

    fun current(): ComposerDraftSession? = session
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

    override fun write(text: String): ComposerDraftWriteResult {
        synchronized(processLock) {
            val bytes = try {
                if (text.isEmpty()) ByteArray(0) else text.toByteArray(Charsets.UTF_8)
            } catch (_: Exception) {
                return ComposerDraftWriteResult.FAILED
            }
            if (bytes.size > MAX_DRAFT_BYTES) {
                // Never retain an oversized draft or leave an older accepted draft behind.
                eraseStaleDurable()
                return ComposerDraftWriteResult.REJECTED
            }
            return try {
                publish(bytes)
                ComposerDraftWriteResult.STORED
            } catch (_: Exception) {
                // An unconfirmed write must not leave older bytes as a stale restoration.
                eraseStaleDurable()
                ComposerDraftWriteResult.FAILED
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

    /** Prefer a verified empty publication; fall back to unlinking stale state. */
    private fun eraseStaleDurable(): Boolean {
        try {
            publish(ByteArray(0))
            if (state.isFile && state.length() == 0L) return true
        } catch (_: Exception) {
            // Fall through to removing the stale file directly.
        }
        try { if (state.exists()) state.delete() } catch (_: Exception) { }
        try { if (stage.exists()) stage.delete() } catch (_: Exception) { }
        try { syncDirectory(root) } catch (_: Exception) { }
        return !state.exists() || (state.isFile && state.length() == 0L)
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
