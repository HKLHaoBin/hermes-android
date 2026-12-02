package io.github.hermesandroid

import android.content.Context
import android.system.ErrnoException
import android.system.Os
import android.system.OsConstants
import android.system.StructStat
import org.json.JSONException
import org.json.JSONObject
import java.io.BufferedInputStream
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.FileOutputStream
import java.io.IOException
import java.security.MessageDigest
import java.util.UUID
import java.util.zip.ZipInputStream

/**
 * Unpacks the relocatable Hermes runtime shipped in assets/payload/ into the app's
 * private files dir and fixes up what a zip cannot carry (symlinks, exec bits, and
 * the absolute install path baked into text files). See scripts/relocate_payload.py.
 */
class PayloadInstaller(private val context: Context) {

    /** The active slot only; user data lives elsewhere under filesDir/home. */
    val root: File
        get() = activeSlotId()?.let(::slotDir) ?: legacyRoot

    data class Recovery(
        val hadPendingActivation: Boolean,
        val restoredPayloadId: String?,
        val committed: Boolean = true,
    )

    enum class LegacyMigrationResult { NONE, MIGRATED, NO_TRUSTED_MANIFEST }

    private class StateCorruptionException(message: String, cause: Throwable? = null) : IOException(message, cause)

    private val filesDir: File get() = context.filesDir
    private val slotsDir: File get() = File(filesDir, "hermes-agent-slots")
    private val stateFile: File get() = File(filesDir, "hermes-agent.active.json")
    private val stateBackup: File get() = File(filesDir, "hermes-agent.active.json.bak")
    private val legacyRoot: File get() = File(filesDir, "hermes-agent")
    private val legacyMarker: File get() = File(filesDir, "hermes-agent.legacy-migration.json")
    private val activationStateLock = Any()

    fun hasPayload(): Boolean = try {
        context.assets.open(MANIFEST_ASSET).close()
        true
    } catch (_: IOException) {
        false
    }

    fun manifest(): JSONObject =
        context.assets.open(MANIFEST_ASSET).use { JSONObject(String(it.readBytes(), Charsets.UTF_8)) }

    fun installedId(): String? =
        readNoFollowText(root, ID_FILE)?.trim()

    fun installedManifest(): JSONObject? = try {
        readNoFollowText(root, MANIFEST_FILE)?.let { JSONObject(it) }
    } catch (_: Throwable) {
        null
    }

    fun activeSlotId(): String? = readState().optStringOrNull("active")

    fun previousGoodSlotId(): String? = readState().optStringOrNull("previous_good")

    fun rejectedPayloadId(): String? = readState().optStringOrNull("rejected")

    fun activationPending(): Boolean = readState().optBoolean("pending", false)

    fun activationState(): JSONObject = readState()

    fun legacyMigrationStatus(): String = try {
        readNoFollowText(filesDir, LEGACY_STATUS_FILE)?.let { JSONObject(it).optString("status") }.orEmpty()
    } catch (_: Throwable) {
        "unknown"
    }

    fun pruneStaleSlots(beforeDiscard: ((String) -> Unit)? = null) = pruneSlots(beforeDiscard)

    fun needsInstall(manifest: JSONObject): Boolean {
        val id = manifest.getString("payload_id")
        return installedId() != id || !validateSlot(root, manifest)
    }

    fun canReuseSlot(manifest: JSONObject): Boolean {
        val id = manifest.getString("payload_id")
        val current = activeSlotId()
        val candidate = slotDir(id)
        return current != id && previousGoodSlotId() == id && validateSlot(candidate, manifest)
    }

    /** A rejected APK keeps using its installed fallback, never its bundled ZIP. */
    fun selectedManifest(included: JSONObject): JSONObject {
        if (rejectedPayloadId() != included.getString("payload_id")) return included
        val restored = installedManifest() ?: throw IOException("没有可用的 previous-good manifest")
        if (restored.optString("payload_id") != activeSlotId() || needsInstall(restored)) {
            throw IOException("previous-good 运行环境不完整，拒绝用新 APK 的 ZIP 修补旧 slot")
        }
        return restored
    }

    private data class ContentEntry(
        val relative: String,
        val kind: Char,
        val file: File,
        val target: String? = null,
        val mode: Int = 0,
    )

    private fun validateSlot(slot: File, expectedManifest: JSONObject?): Boolean {
        return try {
            val slotMode = FileTools.lstat(slot)?.st_mode ?: return false
            if (!OsConstants.S_ISDIR(slotMode)) false
            else {
                val id = readNoFollowText(slot, ID_FILE)?.trim() ?: return false
                val installed = readNoFollowText(slot, MANIFEST_FILE)?.let(::JSONObject) ?: return false
                if (installed.optString("payload_id") != id) return false
                if (expectedManifest != null && manifestDigest(installed) != manifestDigest(expectedManifest)) return false
                val integrity = readNoFollowText(slot, INTEGRITY_FILE)?.let(::JSONObject) ?: return false
                if (integrity.optInt("format", -1) != 1 || integrity.optString("payload_id") != id) return false
                if (integrity.optString("manifest_sha256") != manifestDigest(installed)) return false
                if (integrity.optString("content_sha256") != slotContentDigest(slot)) return false
                validateManifestEntries(slot, installed)
            }
        } catch (error: IOException) {
            // Unreadable content is unknown, not a corrupt slot. Only an
            // explicitly missing path or an integrity mismatch is invalid.
            // Let callers fail closed without rewriting state or deleting it.
            throw error
        } catch (error: ErrnoException) {
            throw IOException("无法读取 payload slot", error)
        } catch (error: SecurityException) {
            throw IOException("无法读取 payload slot", error)
        } catch (_: Throwable) {
            false
        }
    }

    private fun validateManifestEntries(slot: File, manifest: JSONObject): Boolean {
        val symlinkPaths = mutableSetOf<String>()
        manifest.optJSONArray("symlinks")?.let { links ->
            for (i in 0 until links.length()) symlinkPaths += links.getJSONArray(i).getString(0)
        }
        val actualSymlinkPaths = actualSymlinkPaths(slot)
        if (actualSymlinkPaths != symlinkPaths) return false
        val launcherObject = manifest.getJSONObject("launcher")
        val launcher = launcherObject.getString("python")
        val placeholders = manifest.getJSONObject("placeholders")
        if (placeholders.optString("root") != ROOT_PLACEHOLDER ||
            placeholders.optString("prefix") != PREFIX_PLACEHOLDER ||
            !validateDeclaredPath(slot, placeholders.getString("prefix_dir"), symlinkPaths)) return false
        for (key in arrayOf("python", "repo", "site")) {
            if (!validateDeclaredPath(slot, launcherObject.getString(key), symlinkPaths)) return false
        }
        for (key in arrayOf("ld_library_path", "path")) {
            val paths = manifest.optJSONArray(key) ?: continue
            for (i in 0 until paths.length()) {
                if (!validateDeclaredPath(slot, paths.getString(i), symlinkPaths)) return false
            }
        }
        for (key in arrayOf("node", "web_dist", "cert_file")) {
            val value = manifest.optString(key).takeIf { it.isNotBlank() && it != "null" } ?: continue
            if (!validateDeclaredPath(slot, value, symlinkPaths)) return false
        }
        for (key in arrayOf("rewrite", "executables")) {
            val paths = manifest.optJSONArray(key) ?: continue
            for (i in 0 until paths.length()) {
                val relative = paths.getString(i)
                val file = safeChild(slot, relative)
                if (!isRegularNonSymlinkFile(file)) return false
                if (key == "executables" && !hasExecuteBit(file)) return false
            }
        }
        if (launcher in symlinkPaths) return false
        val launcherFile = safeChild(slot, launcher)
        if (!isRegularNonSymlinkFile(launcherFile) || !hasExecuteBit(launcherFile)) return false
        val links = manifest.optJSONArray("symlinks") ?: return true
        for (i in 0 until links.length()) {
            val pair = links.getJSONArray(i)
            val link = safeLink(slot, pair.getString(0))
            if (!FileTools.isSymlink(link)) return false
            val expected = resolveInstalled(pair.getString(1), slot, manifest)
            if (!validateSymlinkTarget(slot, pair.getString(0), expected)) return false
            if (Os.readlink(link.absolutePath) != expected) return false
        }
        return true
    }

    private fun actualSymlinkPaths(root: File): Set<String> {
        val links = mutableSetOf<String>()
        collectSymlinkPaths(root, "", links)
        return links
    }

    private fun collectSymlinkPaths(current: File, relative: String, out: MutableSet<String>) {
        val mode = Os.lstat(current.absolutePath).st_mode
        if (OsConstants.S_ISLNK(mode)) {
            out += relative
            return
        }
        if (OsConstants.S_ISDIR(mode)) {
            val children = current.listFiles() ?: throw IOException("无法读取 payload slot")
            for (child in children.sortedBy { it.name }) {
                if (relative.isEmpty() && child.name in METADATA_FILES) continue
                val childRelative = if (relative.isEmpty()) child.name else "$relative/${child.name}"
                collectSymlinkPaths(child, childRelative, out)
            }
            return
        }
        if (!OsConstants.S_ISREG(mode)) throw IOException("payload slot 包含不支持的文件类型")
    }

    private fun validateDeclaredPath(root: File, relative: String, symlinkPaths: Set<String>): Boolean {
        if (relative.isBlank() || relative.startsWith('/') || relative.contains('\\') ||
            relative.split('/').any { it == ".." }) return false
        if (relative in symlinkPaths) {
            val link = safeLink(root, relative)
            if (!FileTools.isSymlink(link)) return false
            return validateSymlinkTarget(root, relative, Os.readlink(link.absolutePath))
        }
        return FileTools.exists(safeChild(root, relative))
    }

    private fun hasExecuteBit(file: File): Boolean {
        val mode = FileTools.lstat(file)?.st_mode ?: return false
        return !OsConstants.S_ISLNK(mode) && (mode and EXECUTE_BITS) != 0
    }

    private fun isRegularNonSymlinkFile(file: File): Boolean {
        val mode = FileTools.lstat(file)?.st_mode ?: return false
        return OsConstants.S_ISREG(mode) && !OsConstants.S_ISLNK(mode)
    }

    private fun validateSymlinkTarget(
        root: File,
        linkRelative: String,
        target: String,
        logicalRoot: File = root,
    ): Boolean {
        safeLink(root, linkRelative)
        val logicalLink = safeLink(logicalRoot, linkRelative)
        val logicalParent = logicalLink.parentFile ?: return false
        val logicalTarget = if (target.startsWith('/')) File(target) else File(logicalParent, target)
        val logicalRootCanonical = logicalRoot.canonicalFile
        val logicalTargetCanonical = logicalTarget.canonicalFile
        val logicalRootPath = logicalRootCanonical.path.trimEnd(File.separatorChar) + File.separator
        val inside = logicalTargetCanonical.path == logicalRootCanonical.path ||
            logicalTargetCanonical.path.startsWith(logicalRootPath)
        val targetFile = if (target in ALLOWED_SYSTEM_SYMLINK_TARGETS || !inside) {
            logicalTarget
        } else {
            val relative = logicalTargetCanonical.path.removePrefix(logicalRootPath)
            if (relative.isEmpty()) root else safeLink(root, relative)
        }
        if (FileTools.stat(targetFile) == null) return false
        val targetMode = FileTools.lstat(targetFile)?.st_mode ?: return false
        if (!OsConstants.S_ISREG(targetMode) && !OsConstants.S_ISDIR(targetMode) &&
            !OsConstants.S_ISLNK(targetMode)) return false
        if (target in ALLOWED_SYSTEM_SYMLINK_TARGETS) return true
        return inside
    }

    private fun slotContentDigest(root: File): String {
        val entries = ArrayList<ContentEntry>()
        collectContentEntries(root, root, "", entries)
        val digest = MessageDigest.getInstance("SHA-256")
        for (entry in entries.sortedBy { it.relative }) {
            when (entry.kind) {
                'D' -> digest.update("D\u0000${entry.mode.toString(8)}\u0000${entry.relative}\n".toByteArray(Charsets.UTF_8))
                'L' -> digest.update("L\u0000${entry.relative}\u0000${entry.target}\n".toByteArray(Charsets.UTF_8))
                'F' -> {
                    digest.update("F\u0000${entry.mode.toString(8)}\u0000${entry.relative}\u0000${entry.file.length()}\u0000".toByteArray(Charsets.UTF_8))
                    entry.file.inputStream().use { input ->
                        val buffer = ByteArray(256 * 1024)
                        while (true) {
                            val n = input.read(buffer)
                            if (n < 0) break
                            digest.update(buffer, 0, n)
                        }
                    }
                    digest.update('\n'.code.toByte())
                }
            }
        }
        return digest.digest().joinToString("") { "%02x".format(it.toInt() and 0xff) }
    }

    private fun collectContentEntries(root: File, current: File, relative: String, out: MutableList<ContentEntry>) {
        if (FileTools.isSymlink(current)) {
            out += ContentEntry(relative, 'L', current, Os.readlink(current.absolutePath))
            return
        }
        val mode = Os.lstat(current.absolutePath).st_mode and MODE_MASK
        if (current.isDirectory) {
            out += ContentEntry(relative, 'D', current, mode = mode)
            val children = current.listFiles() ?: throw IOException("无法读取 payload slot")
            for (child in children.sortedBy { it.name }) {
                if (relative.isEmpty() && child.name == INTEGRITY_FILE) continue
                val childRelative = if (relative.isEmpty()) child.name else "$relative/${child.name}"
                collectContentEntries(root, child, childRelative, out)
            }
            return
        }
        if (!current.isFile) throw IOException("payload slot 包含不支持的文件类型")
        out += ContentEntry(relative, 'F', current, mode = mode)
    }

    private fun manifestDigest(manifest: JSONObject): String =
        sha256(canonicalJson(manifest).toByteArray(Charsets.UTF_8))

    private fun canonicalJson(value: Any?): String = when (value) {
        JSONObject.NULL, null -> "null"
        is JSONObject -> value.keys().asSequence().toList().sorted().joinToString("{", "}") { key ->
            JSONObject.quote(key) + ":" + canonicalJson(value.get(key))
        }
        is org.json.JSONArray -> (0 until value.length()).joinToString("[", "]") { canonicalJson(value.get(it)) }
        is String -> JSONObject.quote(value)
        is Number, is Boolean -> value.toString()
        else -> JSONObject.quote(value.toString())
    }

    private fun sha256(bytes: ByteArray): String =
        MessageDigest.getInstance("SHA-256").digest(bytes).joinToString("") { "%02x".format(it.toInt() and 0xff) }

    private fun resolveInstalled(value: String, root: File, manifest: JSONObject): String {
        val placeholders = manifest.getJSONObject("placeholders")
        val prefix = "${root.absolutePath}/" + placeholders.optString("prefix_dir", "prefix")
        return value.replace(placeholders.getString("root"), root.absolutePath)
            .replace(placeholders.getString("prefix"), prefix)
    }

    private fun safeChild(root: File, relative: String): File {
        if (relative.isBlank() || relative.startsWith('/') || relative.contains('\\') ||
            relative.split('/').any { it == ".." }) throw IOException("unsafe payload path")
        val child = File(root, relative)
        ensureNoSymlinkAncestors(root, child.parentFile ?: root)
        val rootCanonical = root.canonicalFile
        val childCanonical = child.canonicalFile
        val rootPath = rootCanonical.path.trimEnd(File.separatorChar) + File.separator
        if (childCanonical.path != rootCanonical.path && !childCanonical.path.startsWith(rootPath)) {
            throw IOException("payload path escapes slot")
        }
        if (FileTools.isSymlink(child)) throw IOException("payload metadata path is symlink")
        if (FileTools.exists(child)) {
            val mode = Os.lstat(child.absolutePath).st_mode
            if (!OsConstants.S_ISREG(mode) && !OsConstants.S_ISDIR(mode)) {
                throw IOException("payload path is a special file")
            }
        }
        return child
    }

    private fun safeLink(root: File, relative: String): File {
        if (relative.isBlank() || relative.startsWith('/') || relative.contains('\\') ||
            relative.split('/').any { it == ".." }) throw IOException("unsafe payload symlink")
        val link = File(root, relative)
        val parent = link.parentFile ?: throw IOException("payload symlink has no parent")
        ensureNoSymlinkAncestors(root, parent)
        ensureCanonicalInside(root, parent)
        return link
    }

    private fun ensureNoSymlinkAncestors(root: File, start: File) {
        val rootAbsolute = root.absoluteFile
        var cursor: File? = start.absoluteFile
        while (cursor != null) {
            if (FileTools.exists(cursor!!)) {
                val mode = Os.lstat(cursor.absolutePath).st_mode
                if (OsConstants.S_ISLNK(mode)) throw IOException("payload path traverses symlink")
                if (!OsConstants.S_ISDIR(mode)) throw IOException("payload path traverses special file")
            }
            if (cursor == rootAbsolute) return
            cursor = cursor.parentFile
        }
        throw IOException("payload path is outside root")
    }

    private fun ensureCanonicalInside(root: File, child: File) {
        if (FileTools.isSymlink(root)) throw IOException("payload root is symlink")
        val rootPath = root.canonicalFile.path.trimEnd(File.separatorChar) + File.separator
        val childPath = child.canonicalFile.path
        if (childPath != root.canonicalFile.path && !childPath.startsWith(rootPath)) {
            throw IOException("path escapes application data root")
        }
    }

    private fun readNoFollowText(root: File, relative: String): String? {
        val file = safeChild(root, relative)
        if (!FileTools.exists(file)) return null
        if (!isRegularNonSymlinkFile(file)) throw IOException("payload metadata is not a regular file")
        return file.readText(Charsets.UTF_8)
    }

    private fun readNoFollowBytes(root: File, relative: String): ByteArray? {
        val file = safeChild(root, relative)
        if (!FileTools.exists(file)) return null
        if (!isRegularNonSymlinkFile(file)) throw IOException("payload metadata is not a regular file")
        return file.readBytes()
    }

    private fun writeAtomicNoFollow(root: File, relative: String, content: String) {
        writeAtomicNoFollowBytes(root, relative, content.toByteArray(Charsets.UTF_8))
    }

    private fun writeAtomicNoFollowBytes(root: File, relative: String, content: ByteArray) {
        val file = safeChild(root, relative)
        if (FileTools.isSymlink(file)) throw IOException("refusing to replace symlink metadata")
        if (FileTools.exists(file) && !isRegularNonSymlinkFile(file)) {
            throw IOException("refusing to replace special metadata")
        }
        val parent = file.parentFile ?: throw IOException("metadata path has no parent")
        parent.mkdirs()
        val existingMode = if (FileTools.exists(file)) Os.lstat(file.absolutePath).st_mode and MODE_MASK else null
        val temp = File(parent, ".${file.name}.tmp-${UUID.randomUUID()}")
        if (FileTools.exists(temp)) throw IOException("metadata temp path already exists")
        FileOutputStream(temp).use { output ->
            output.write(content)
            output.fd.sync()
        }
        existingMode?.let {
            try {
                Os.chmod(temp.absolutePath, it)
            } catch (error: ErrnoException) {
                throw IOException("无法保留 payload metadata mode", error)
            }
        }
        if (FileTools.isSymlink(temp)) throw IOException("metadata temp path became symlink")
        if (FileTools.isSymlink(file)) throw IOException("metadata path became symlink")
        if (!temp.renameTo(file)) throw IOException("无法原子写入 payload metadata")
    }

    private fun replaceByteSequence(source: ByteArray, old: ByteArray, replacement: ByteArray): ByteArray {
        if (old.isEmpty()) return source
        val output = ByteArrayOutputStream(source.size)
        var index = 0
        while (index < source.size) {
            val matches = index + old.size <= source.size && old.indices.all { source[index + it] == old[it] }
            if (matches) {
                output.write(replacement)
                index += old.size
            } else {
                output.write(source[index].toInt())
                index += 1
            }
        }
        return output.toByteArray()
    }

    private fun rewriteBytes(source: ByteArray, replacements: List<Pair<String, String>>): ByteArray {
        var result = source
        for ((old, replacement) in replacements) {
            if (old.isNotEmpty()) {
                result = replaceByteSequence(
                    result,
                    old.toByteArray(Charsets.UTF_8),
                    replacement.toByteArray(Charsets.UTF_8),
                )
            }
        }
        return result
    }

    /** Convert only a legacy install carrying its own real manifest. */
    fun migrateLegacy(
        cancelled: () -> Boolean = { false },
        beforeMigrate: ((String) -> Unit)? = null,
    ): LegacyMigrationResult {
        checkCancelled(cancelled)
        retryPendingLegacyStatusCleanup()
        if (FileTools.exists(legacyMarker)) {
            finishLegacyMigration(cancelled, beforeMigrate)
            return LegacyMigrationResult.MIGRATED
        }
        if (activeSlotId() != null) {
            return LegacyMigrationResult.NONE
        }
        val legacyRootStat = FileTools.lstat(legacyRoot) ?: return LegacyMigrationResult.NONE
        if (OsConstants.S_ISLNK(legacyRootStat.st_mode) || !OsConstants.S_ISDIR(legacyRootStat.st_mode)) {
            throw IOException("legacy root is not a directory")
        }
        val legacyManifest = legacyManifestOrNull()
        if (legacyManifest == null) {
            quiesceLegacyRoot(beforeMigrate)
            checkCancelled(cancelled)
            recordLegacyNoFallback()
            return LegacyMigrationResult.NO_TRUSTED_MANIFEST
        }
        val id = legacyManifest.optString("payload_id").takeIf { isSafeSlotId(it) }
        if (id == null) {
            quiesceLegacyRoot(beforeMigrate)
            checkCancelled(cancelled)
            recordLegacyNoFallback()
            return LegacyMigrationResult.NO_TRUSTED_MANIFEST
        }
        validateSlotId(id)
        if (FileTools.isSymlink(slotsDir)) throw IOException("payload slots root is symlink")
        slotsDir.mkdirs()
        if (!slotsDir.isDirectory) throw IOException("无法创建 payload slots root")
        val destination = slotDir(id)
        if (FileTools.exists(destination)) throw IOException("旧运行环境 slot 已存在，拒绝覆盖")
        writeLegacyMarker(id, legacyManifest)
        checkCancelled(cancelled)
        finishLegacyMigration(cancelled, beforeMigrate)
        return LegacyMigrationResult.MIGRATED
    }

    private fun quiesceLegacyRoot(beforeMigrate: ((String) -> Unit)?) {
        val quiesce = beforeMigrate ?: throw IOException("quiescence callback required before legacy migration")
        quiesce(legacyRoot.absolutePath)
    }

    private fun recordLegacyNoFallback() {
        writeAtomicNoFollow(
            filesDir,
            LEGACY_STATUS_FILE,
            JSONObject()
                .put("format", 1)
                .put("status", "no-trusted-manifest")
                .put("source", "files/hermes-agent")
                .put("reason", "legacy install has no verifiable manifest or sidecar; current APK manifest is not used"),
        )
    }

    private fun retryPendingLegacyStatusCleanup() {
        val status = File(filesDir, LEGACY_STATUS_FILE)
        if (!FileTools.exists(status)) return
        if (FileTools.isSymlink(status) || !status.isFile) {
            throw IOException("迁移状态文件不是普通文件")
        }
        val value = JSONObject(readNoFollowText(filesDir, status.name) ?: return)
        if (value.optString("status") !in setOf(
                "migration-marker-pending-delete",
                "migration-status-pending-clear",
            )) return
        if (FileTools.exists(legacyMarker)) return
        clearLegacyStatus()
    }

    private fun legacyManifestOrNull(): JSONObject? {
        val installedId = readNoFollowText(legacyRoot, ID_FILE)?.trim()
            ?.takeIf { isSafeSlotId(it) } ?: return null
        val sidecars = listOf(MANIFEST_FILE, "app/payload-manifest.json", "app/payload_manifest.json")
        val candidates = ArrayList<JSONObject>()
        fun parseOrNull(text: String): JSONObject? = try {
            JSONObject(text)
        } catch (_: JSONException) {
            null
        }
        for (relative in sidecars) {
            readNoFollowText(legacyRoot, relative)?.let { text ->
                parseOrNull(text)?.let(candidates::add)
            }
        }
        readNoFollowText(legacyRoot, "app/install-stamp.json")?.let { stampText ->
            parseOrNull(stampText)?.let { stamp ->
                stamp.optJSONObject("payload_manifest")?.let(candidates::add)
                stamp.optJSONObject("manifest")?.let(candidates::add)
            }
        }
        return candidates.firstOrNull { manifest ->
            try {
                manifest.optString("payload_id") == installedId &&
                    manifest.has("placeholders") && manifest.has("launcher") &&
                    manifest.has("rewrite") && manifest.has("symlinks") &&
                    manifest.has("executables") && validateManifestEntries(legacyRoot, manifest)
            } catch (_: JSONException) {
                false
            }
        }
    }

    private fun writeLegacyMarker(id: String, legacyManifest: JSONObject) {
        writeAtomicNoFollow(
            filesDir,
            legacyMarker.name,
            JSONObject().put("format", 2).put("slot", id).put("manifest", legacyManifest).toString(),
        )
    }

    private fun finishLegacyMigration(cancelled: () -> Boolean, beforeMigrate: ((String) -> Unit)?) {
        checkCancelled(cancelled)
        val marker = try {
            JSONObject(readNoFollowText(filesDir, legacyMarker.name) ?: throw IOException("迁移标记不存在"))
        } catch (t: Throwable) {
            throw IOException("旧运行环境迁移标记损坏", t)
        }
        if (marker.optInt("format", -1) != 2) throw IOException("旧运行环境迁移标记版本无效")
        val id = marker.optString("slot")
        validateSlotId(id)
        val legacyManifest = marker.optJSONObject("manifest")
            ?: throw IOException("迁移标记缺少 manifest")
        val migratedManifest = JSONObject(legacyManifest.toString()).put("legacy_migrated", true)
        val stateActive = activeSlotId()
        val destination = slotDir(id)
        if (stateActive != null) {
            if (stateActive == id && validateSlot(destination, migratedManifest)) {
                deleteLegacyMarkerOrRecord(id)
                return
            }
            if (stateActive != id && validateSlot(destination, migratedManifest)) {
                // The migration was durably materialized, but a later payload
                // became active before the marker deletion was retried.
                deleteLegacyMarkerOrRecord(id)
                return
            }
            throw IOException("旧运行环境迁移与现有 active slot 冲突")
        }
        ensureCanonicalInside(filesDir, legacyRoot)
        ensureCanonicalInside(filesDir, destination)
        val legacyPath = legacyRoot.absolutePath
        if (FileTools.exists(legacyRoot) && FileTools.exists(destination)) {
            throw IOException("旧运行环境迁移同时存在两个源目录")
        }
        // The callback belongs to the mutation seam, including marker retries
        // after the rename. Neither direct install nor retry may bypass it.
        val quiesce = beforeMigrate ?: throw IOException("quiescence callback required before legacy migration")
        quiesce(legacyPath)
        quiesce(destination.absolutePath)
        checkCancelled(cancelled)
        if (!FileTools.exists(destination) && !legacyRoot.renameTo(destination)) {
            throw IOException("无法迁移旧运行环境到 slot")
        }
        val priorState = readState()
        try {
            rewriteLegacyPaths(destination, legacyPath, legacyManifest)
            writeAtomicNoFollow(destination, ID_FILE, id)
            writeAtomicNoFollow(destination, MANIFEST_FILE, migratedManifest.toString())
            writeAtomicNoFollow(
                destination,
                INTEGRITY_FILE,
                JSONObject().put("format", 1)
                    .put("payload_id", id)
                    .put("manifest_sha256", manifestDigest(migratedManifest))
                    .put("content_sha256", slotContentDigest(destination))
                    .toString(),
            )
            if (!validateSlot(destination, migratedManifest)) throw IOException("legacy slot integrity validation failed")
        } catch (t: Throwable) {
            // Keep the migrated tree and marker together. The next startup must
            // retry this exact candidate instead of deleting the only fallback.
            throw t
        }
        checkCancelled(cancelled)
        writeState(id, null, pending = false, generation = priorState.optLong("generation", 0L) + 1L)
        deleteLegacyMarkerOrRecord(id)
    }

    private fun deleteLegacyMarkerOrRecord(id: String) {
        if (FileTools.isSymlink(legacyMarker)) throw IOException("迁移标记是 symlink")
        // Persist the cleanup intent before unlinking the marker. If the
        // status unlink fails after the marker is gone, the next startup can
        // retry it even though the marker no longer exists.
        writeAtomicNoFollow(
            filesDir,
            LEGACY_STATUS_FILE,
            JSONObject()
                .put("format", 1)
                .put("status", "migration-status-pending-clear")
                .put("slot", id)
                .put("reason", "migration committed; marker and status cleanup are pending"),
        )
        if (FileTools.exists(legacyMarker) && !legacyMarker.delete() && FileTools.exists(legacyMarker)) {
            writeAtomicNoFollow(
                filesDir,
                LEGACY_STATUS_FILE,
                JSONObject()
                    .put("format", 1)
                    .put("status", "migration-marker-pending-delete")
                    .put("slot", id)
                    .put("reason", "migration committed; marker deletion will be retried idempotently"),
            )
            return
        }
        // unlink is atomic and idempotent; only clear the status after the marker is gone.
        clearLegacyStatus()
    }

    private fun clearLegacyStatus() {
        val status = File(filesDir, LEGACY_STATUS_FILE)
        if (!FileTools.exists(status)) return
        if (FileTools.isSymlink(status) || !status.isFile) {
            throw IOException("迁移状态文件不是普通文件")
        }
        if (!status.delete() && FileTools.exists(status)) {
            throw IOException("无法清理迁移状态")
        }
    }

    private fun rewriteLegacyPaths(destination: File, legacyPath: String, manifest: JSONObject) {
        ensureCanonicalInside(filesDir, destination)
        val placeholders = manifest.getJSONObject("placeholders")
        val rootPh = placeholders.optString("root")
        val prefixPh = placeholders.optString("prefix")
        val prefixDir = "$destination/" + placeholders.optString("prefix_dir", "prefix")
        fun resolve(value: String): String {
            var result = value.replace(legacyPath, destination.absolutePath)
            if (rootPh.isNotEmpty()) result = result.replace(rootPh, destination.absolutePath)
            if (prefixPh.isNotEmpty()) result = result.replace(prefixPh, prefixDir)
            return result
        }
        val rewrite = manifest.optJSONArray("rewrite")
        if (rewrite != null) {
            for (i in 0 until rewrite.length()) {
                val relative = rewrite.getString(i)
                val oldBytes = readNoFollowBytes(destination, relative) ?: continue
                val fixedBytes = rewriteBytes(
                    oldBytes,
                    listOf(
                        legacyPath to destination.absolutePath,
                        rootPh to destination.absolutePath,
                        prefixPh to prefixDir,
                    ),
                )
                if (!fixedBytes.contentEquals(oldBytes)) {
                    writeAtomicNoFollowBytes(destination, relative, fixedBytes)
                }
            }
        }
        val links = manifest.optJSONArray("symlinks")
        if (links != null) {
            for (i in 0 until links.length()) {
                val pair = links.getJSONArray(i)
                val link = safeLink(destination, pair.getString(0))
                val expected = resolve(pair.getString(1))
                val current = try {
                    Os.readlink(link.absolutePath)
                } catch (error: ErrnoException) {
                    if (error.errno == OsConstants.ENOENT) null
                    else throw IOException("无法读取旧运行环境 symlink", error)
                } catch (error: SecurityException) {
                    throw IOException("无法读取旧运行环境 symlink", error)
                }
                if (current != expected) {
                    if (!validateSymlinkTarget(destination, pair.getString(0), expected)) {
                        throw IOException("legacy symlink target escapes payload destination")
                    }
                    if (FileTools.exists(link)) FileTools.deleteTree(link)
                    link.parentFile?.mkdirs()
                    ensureCanonicalInside(filesDir, link.parentFile ?: destination)
                    Os.symlink(expected, link.absolutePath)
                }
            }
        }
    }

    /** Recover an activation interrupted before the candidate became healthy. */
    fun recoverPending(beforeDiscard: (String) -> Unit): Recovery {
        val state = readState()
        if (!state.optBoolean("pending", false)) return Recovery(false, null)
        val expectedGeneration = state.optLong("generation", -1L)
        if (expectedGeneration < 0L) throw IOException("pending payload state has no generation")
        val cancelledByTeardown = state.optBoolean("activation_cancelled", false)
        val rollback = rollbackWithCommit(
            beforeDiscard,
            rejectFailed = !cancelledByTeardown,
            expectedPendingGeneration = expectedGeneration,
        )
        return Recovery(true, rollback.slotId.takeIf { rollback.committed }, rollback.committed)
    }

    /** Persist user cancellation without rejecting the candidate on next startup. */
    fun markPendingActivationCancelled(
        expectedGeneration: Long,
        expectedPayloadId: String? = null,
        activationLock: Any? = null,
    ): Boolean = withActivationFence(activationLock) {
        synchronized(activationStateLock) {
            val state = readState()
            if (!state.optBoolean("pending", false) ||
                state.optLong("generation", -1L) != expectedGeneration ||
                (expectedPayloadId != null && state.optStringOrNull("active") != expectedPayloadId)) {
                return@synchronized false
            }
            writeState(
                state.optStringOrNull("active"),
                state.optStringOrNull("previous_good"),
                pending = true,
                generation = expectedGeneration,
                rejected = state.optStringOrNull("rejected"),
                reusedPreviousGood = state.optBoolean("reused_previous_good", false),
                activationCancelled = true,
                expectedGeneration = expectedGeneration,
            )
        }
    }

    /** Quiescence must succeed before state changes or failed-slot deletion. */
    data class RollbackResult(val slotId: String?, val wasPending: Boolean, val committed: Boolean)

    fun rollback(
        beforeDiscard: (String) -> Unit,
        rejectFailed: Boolean = true,
        expectedPendingGeneration: Long? = null,
    ): String? = rollbackWithCommit(beforeDiscard, rejectFailed, expectedPendingGeneration).slotId

    fun rollbackWithCommit(
        beforeDiscard: (String) -> Unit,
        rejectFailed: Boolean = true,
        expectedPendingGeneration: Long? = null,
    ): RollbackResult = synchronized(activationStateLock) {
        val state = readState()
        if (!state.optBoolean("pending", false)) {
            return@synchronized RollbackResult(activeSlotId(), wasPending = false, committed = false)
        }
        if (expectedPendingGeneration != null &&
            state.optLong("generation", -1L) != expectedPendingGeneration) {
            return@synchronized RollbackResult(state.optStringOrNull("active"), wasPending = true, committed = false)
        }
        val admittedState = readState()
        if (!admittedState.optBoolean("pending", false) ||
            admittedState.optLong("generation", -1L) != state.optLong("generation", -1L) ||
            admittedState.optStringOrNull("active") != state.optStringOrNull("active") ||
            admittedState.optStringOrNull("previous_good") != state.optStringOrNull("previous_good") ||
            admittedState.optStringOrNull("rejected") != state.optStringOrNull("rejected") ||
            admittedState.optBoolean("reused_previous_good", false) !=
                state.optBoolean("reused_previous_good", false)) {
            return@synchronized RollbackResult(admittedState.optStringOrNull("active"), wasPending = true, committed = false)
        }
        val previous = state.optStringOrNull("previous_good")
        val failed = state.optStringOrNull("active")
        val restored = previous?.takeIf { it != failed && validateSlot(slotDir(it), null) }
        val retained = failed?.takeIf {
            state.optBoolean("reused_previous_good", false) && it != restored && validateSlot(slotDir(it), null)
        }
        failed?.let { beforeDiscard(slotDir(it).absolutePath) }
        val postQuiesceState = readState()
        if (!postQuiesceState.optBoolean("pending", false) ||
            postQuiesceState.optLong("generation", -1L) != state.optLong("generation", -1L) ||
            postQuiesceState.optStringOrNull("active") != state.optStringOrNull("active") ||
            postQuiesceState.optStringOrNull("previous_good") != state.optStringOrNull("previous_good") ||
            postQuiesceState.optStringOrNull("rejected") != state.optStringOrNull("rejected") ||
            postQuiesceState.optBoolean("reused_previous_good", false) !=
                state.optBoolean("reused_previous_good", false)) {
            return@synchronized RollbackResult(postQuiesceState.optStringOrNull("active"), wasPending = true, committed = false)
        }
        val committed = writeState(
            restored,
            retained,
            pending = false,
            generation = state.optLong("generation", 0L) + 1L,
            rejected = failed.takeIf { rejectFailed },
            reusedPreviousGood = false,
            backupCurrent = state.optBoolean("activation_cancelled", false),
            expectedGeneration = state.optLong("generation", 0L),
        )
        if (!committed) {
            return@synchronized RollbackResult(readState().optStringOrNull("active"), wasPending = true, committed = false)
        }
        failed?.takeIf { it != restored && it != retained }?.let { FileTools.deleteTree(slotDir(it)) }
        pruneSlots(beforeDiscard)
        RollbackResult(restored, wasPending = true, committed = true)
    }

    /** Mark the active candidate healthy while retaining previous-good for rollback. */
    fun markHealthy(
        expectedPendingGeneration: Long? = null,
        beforeDiscard: ((String) -> Unit)? = null,
        activationLock: Any? = null,
    ): Boolean = withActivationFence(activationLock) {
        synchronized(activationStateLock) {
        val state = readState()
        if (!state.optBoolean("pending", false)) {
            pruneSlots(beforeDiscard)
            return@synchronized true
        }
        if (expectedPendingGeneration == null ||
            state.optLong("generation", -1L) != expectedPendingGeneration) {
            return@synchronized false
        }
        val committed = writeState(
            state.optStringOrNull("active"),
            state.optStringOrNull("previous_good"),
            pending = false,
            generation = state.optLong("generation", 0L),
            rejected = null,
            reusedPreviousGood = false,
            expectedGeneration = state.optLong("generation", 0L),
        )
        if (!committed) return@synchronized false
        pruneSlots(beforeDiscard)
        true
    }

    /** Blocking; call from a worker thread. [progress] gets 0..1 and a short label. */
    class InstallCancelledException(
        val expectedPendingGeneration: Long? = null,
        val expectedPendingPayloadId: String? = null,
    ) : IOException("payload installation cancelled")

    fun install(
        manifest: JSONObject,
        progress: (Float, String) -> Unit,
        cancelled: () -> Boolean = { false },
        beforeDiscard: ((String) -> Unit)? = null,
        activationLock: Any? = null,
    ): Long? {
        val payloadId = manifest.getString("payload_id")
        validateSlotId(payloadId)
        if (payloadId == rejectedPayloadId()) throw IOException("refusing rejected payload: $payloadId")
        checkCancelled(cancelled)
        withActivationFence(activationLock) {
            migrateLegacy(cancelled, beforeDiscard)
        }
        verifyAssetDigest(manifest, cancelled)
        if (FileTools.isSymlink(slotsDir)) throw IOException("payload slots root is symlink")
        slotsDir.mkdirs()
        if (!slotsDir.isDirectory) throw IOException("无法创建 payload slots root")
        withActivationFence(activationLock) {
            pruneSlots(beforeDiscard)
        }
        val candidate = slotDir(payloadId)
        var current = activeSlotId()
        var previous = previousGoodSlotId()
        val activeId = current
        if (activeId != null) {
            val expectedActiveManifest = activeId.takeIf { it == payloadId }?.let { manifest }
            if (!validateSlot(slotDir(activeId), expectedActiveManifest)) {
                withActivationFence(activationLock) {
                    quarantineInvalidActive(activeId, beforeDiscard, rejected = activeId.takeIf { it == payloadId })
                }
            }
            current = activeSlotId()
            previous = previousGoodSlotId()
        }
        if (previous == payloadId && !validateSlot(candidate, manifest)) {
            withActivationFence(activationLock) {
                quarantineInvalidPreviousGood(payloadId, beforeDiscard)
            }
            current = activeSlotId()
            previous = previousGoodSlotId()
        }
        if (current == payloadId && validateSlot(candidate, manifest)) {
            progress(1f, "运行环境已就绪")
            return null
        }
        if (FileTools.exists(candidate) && previous == payloadId && current != payloadId) {
            checkCancelled(cancelled)
            val pendingGeneration = activateExisting(
                payloadId,
                current,
                manifest,
                cancelled,
                reusedPreviousGood = true,
                activationLock = activationLock,
            )
            progress(1f, "运行环境已就绪")
            return pendingGeneration
        }
        if (FileTools.exists(candidate) && current != payloadId) {
            withActivationFence(activationLock) {
                checkCancelled(cancelled)
                val state = readState()
                if (state.optStringOrNull("active") == payloadId) {
                    throw IOException("candidate became active during install admission")
                }
                val quiesce = beforeDiscard ?: throw IOException("quiescence callback required before candidate discard")
                quiesce(candidate.absolutePath)
                val afterQuiesce = readState()
                if (afterQuiesce.optStringOrNull("active") == payloadId) {
                    throw IOException("candidate became active during candidate cleanup")
                }
                FileTools.deleteTree(candidate)
                if (FileTools.exists(candidate)) throw IOException("无法清理旧运行环境 candidate")
            }
        }
        val staging = File(slotsDir, ".staging-$payloadId-${UUID.randomUUID()}")
        FileTools.deleteTree(staging)
        staging.mkdirs()
        if (!staging.isDirectory || FileTools.isSymlink(staging)) throw IOException("无法创建 payload staging")

        val total = manifest.optLong("total_bytes", 1L).coerceAtLeast(1L)
        var written = 0L
        var lastReport = 0L
        val buffer = ByteArray(256 * 1024)
        progress(0f, "解压运行环境")

        try {
            ZipInputStream(BufferedInputStream(context.assets.open(ZIP_ASSET), 1 shl 20)).use { zip ->
                while (true) {
                    checkCancelled(cancelled)
                    val entry = zip.nextEntry ?: break
                    val name = entry.name
                    checkEntryName(name)
                    val out = safeChild(staging, name)
                    if (entry.isDirectory) {
                        out.mkdirs()
                        continue
                    }
                    out.parentFile?.mkdirs()
                    FileOutputStream(out).use { fos ->
                        while (true) {
                            val n = zip.read(buffer)
                            if (n < 0) break
                            fos.write(buffer, 0, n)
                            written += n
                            checkCancelled(cancelled)
                        }
                    }
                    if (written - lastReport > 4L * 1024 * 1024) {
                        lastReport = written
                        progress((written.toFloat() / total).coerceAtMost(0.97f), "解压运行环境")
                    }
                }
            }

            // Paths inside the payload must point at the candidate's FINAL slot path.
            val finalRoot = candidate.absolutePath
            val placeholders = manifest.getJSONObject("placeholders")
            val rootPh = placeholders.getString("root")
            val prefixPh = placeholders.getString("prefix")
            val prefixDir = "$finalRoot/" + placeholders.optString("prefix_dir", "prefix")
            fun resolve(value: String, root: File): String {
                val rootPath = root.absolutePath
                val prefixPath = "$rootPath/" + placeholders.optString("prefix_dir", "prefix")
                return value.replace(rootPh, rootPath).replace(prefixPh, prefixPath)
            }

            progress(0.97f, "配置运行环境")
            val rewrite = manifest.getJSONArray("rewrite")
            for (i in 0 until rewrite.length()) {
                checkCancelled(cancelled)
                val relative = rewrite.getString(i)
                val bytes = readNoFollowBytes(staging, relative) ?: continue
                val fixed = rewriteBytes(
                    bytes,
                    listOf(rootPh to finalRoot, prefixPh to prefixDir),
                )
                if (!fixed.contentEquals(bytes)) writeAtomicNoFollowBytes(staging, relative, fixed)
            }

            val links = manifest.getJSONArray("symlinks")
            for (i in 0 until links.length()) {
                checkCancelled(cancelled)
                val pair = links.getJSONArray(i)
                val link = safeLink(staging, pair.getString(0))
                val target = resolve(pair.getString(1), candidate)
                val stagedTarget = resolve(pair.getString(1), staging)
                if (!validateSymlinkTarget(staging, pair.getString(0), stagedTarget)) {
                    throw IOException("symlink target escapes payload destination")
                }
                link.parentFile?.mkdirs()
                if (FileTools.exists(link)) FileTools.deleteTree(link)
                try {
                    Os.symlink(target, link.absolutePath)
                } catch (e: ErrnoException) {
                    throw IOException("symlink ${pair.getString(0)} -> $target failed: ${e.message}", e)
                }
            }

            val executables = manifest.getJSONArray("executables")
            for (i in 0 until executables.length()) {
                checkCancelled(cancelled)
                val file = safeChild(staging, executables.getString(i))
                if (FileTools.exists(file) && !FileTools.isSymlink(file)) {
                    try {
                        Os.chmod(file.absolutePath, "755".toInt(8))
                    } catch (_: ErrnoException) {
                        file.setExecutable(true, false)
                    }
                }
            }

            val launcher = safeChild(staging, manifest.getJSONObject("launcher").getString("python"))
            if (!isRegularNonSymlinkFile(launcher) || !hasExecuteBit(launcher)) throw IOException("candidate launcher missing or invalid")
            writeAtomicNoFollow(staging, ID_FILE, payloadId)
            writeAtomicNoFollow(staging, MANIFEST_FILE, manifest.toString())
            writeAtomicNoFollow(
                staging,
                INTEGRITY_FILE,
                JSONObject().put("format", 1)
                    .put("payload_id", payloadId)
                    .put("manifest_sha256", manifestDigest(manifest))
                    .put("content_sha256", slotContentDigest(staging))
                    .toString(),
            )
            val pendingGeneration = withActivationFence(activationLock) {
                checkCancelled(cancelled)
                if (!staging.renameTo(candidate)) throw IOException("无法保存新的运行环境 slot")
                if (cancelled()) {
                    val state = readState()
                    if (state.optStringOrNull("active") == payloadId) {
                        throw IOException("cancelled candidate is already active")
                    }
                    FileTools.deleteTree(candidate)
                    throw InstallCancelledException()
                }
                if (!validateSlot(candidate, manifest)) {
                    FileTools.deleteTree(candidate)
                    throw IOException("candidate slot integrity validation failed")
                }
                activateExisting(
                    payloadId,
                    current,
                    manifest,
                    cancelled,
                    activationLock = activationLock,
                )
            }
            progress(1f, "运行环境已就绪")
            return pendingGeneration
        } catch (t: Throwable) {
            FileTools.deleteTree(staging)
            throw t
        }
    }

    private fun quarantineInvalidActive(
        payloadId: String,
        beforeDiscard: ((String) -> Unit)?,
        rejected: String? = null,
    ) {
        val state = readState()
        if (state.optStringOrNull("active") != payloadId) return
        val previous = state.optStringOrNull("previous_good")
            ?.takeIf { validateSlot(slotDir(it), null) }
        val quiesce = beforeDiscard ?: throw IOException("quiescence callback required before slot discard")
        quiesce(slotDir(payloadId).absolutePath)
        writeState(
            previous,
            null,
            pending = false,
            generation = state.optLong("generation", 0L) + 1L,
            rejected = rejected,
        )
        FileTools.deleteTree(slotDir(payloadId))
        pruneSlots(quiesce)
    }

    private fun quarantineInvalidPreviousGood(payloadId: String, beforeDiscard: ((String) -> Unit)?) {
        val state = readState()
        if (state.optStringOrNull("previous_good") != payloadId) return
        val quiesce = beforeDiscard ?: throw IOException("quiescence callback required before slot discard")
        quiesce(slotDir(payloadId).absolutePath)
        writeState(
            state.optStringOrNull("active"),
            null,
            pending = false,
            generation = state.optLong("generation", 0L) + 1L,
            rejected = state.optStringOrNull("rejected"),
        )
        FileTools.deleteTree(slotDir(payloadId))
        pruneSlots(quiesce)
    }

    private fun activateExisting(
        payloadId: String,
        current: String?,
        manifest: JSONObject,
        cancelled: () -> Boolean = { false },
        reusedPreviousGood: Boolean = false,
        activationLock: Any? = null,
    ): Long {
        checkCancelled(cancelled)
        if (!validateSlot(slotDir(payloadId), manifest)) throw IOException("refusing to activate unverified candidate")
        var pendingGeneration = -1L
        withActivationFence(activationLock) {
            synchronized(activationStateLock) {
            checkCancelled(cancelled)
            val state = readState()
            val stateActive = state.optStringOrNull("active")
            if (stateActive != current) throw IOException("active slot changed during activation")
            if (stateActive != null && !validateSlot(slotDir(stateActive), null)) {
                throw IOException("refusing to retain unverified active slot")
            }
            val retained = state.optStringOrNull("previous_good")?.takeIf {
                it != payloadId && validateSlot(slotDir(it), null)
            }
            val previous = stateActive?.takeIf { it != payloadId } ?: retained
            val baseGeneration = state.optLong("generation", 0L)
            pendingGeneration = baseGeneration + 1L
            checkCancelled(cancelled)
            val committed = writeState(
                payloadId,
                previous,
                pending = true,
                generation = pendingGeneration,
                rejected = null,
                reusedPreviousGood = reusedPreviousGood,
                expectedGeneration = baseGeneration,
            )
            if (!committed) throw IOException("active slot changed during activation")
            }
        }
        checkCancelled(cancelled, pendingGeneration, payloadId)
        return pendingGeneration
    }

    private inline fun <T> withActivationFence(lock: Any?, block: () -> T): T =
        if (lock == null) block() else synchronized(lock) { block() }

    private fun checkCancelled(
        cancelled: () -> Boolean,
        expectedPendingGeneration: Long? = null,
        expectedPendingPayloadId: String? = null,
    ) {
        if (cancelled()) throw InstallCancelledException(expectedPendingGeneration, expectedPendingPayloadId)
    }

    private fun ensureSlotsRoot() {
        if (FileTools.isSymlink(slotsDir)) throw IOException("payload slots root is symlink")
        ensureCanonicalInside(filesDir, slotsDir)
        if (!FileTools.exists(slotsDir) && !slotsDir.mkdirs() && !FileTools.exists(slotsDir)) {
            throw IOException("无法创建 payload slots root")
        }
        if (FileTools.isSymlink(slotsDir) || !slotsDir.isDirectory) {
            throw IOException("无法创建 payload slots root")
        }
        ensureCanonicalInside(filesDir, slotsDir)
    }

    private fun slotDir(id: String): File {
        ensureSlotsRoot()
        return File(slotsDir, id)
    }

    private fun validateSlotId(id: String) {
        if (!isSafeSlotId(id)) throw IOException("unsafe payload slot id")
    }

    private fun isSafeSlotId(id: String): Boolean =
        id.isNotBlank() && id != "." && id != ".." && !id.contains('/') && !id.contains('\\')

    private fun readState(): JSONObject {
        val candidates = listOf(stateFile, stateBackup)
        var primary: JSONObject? = null
        var backup: JSONObject? = null
        for (file in candidates) {
            if (FileTools.isSymlink(file)) throw IOException("运行环境状态文件是 symlink")
            if (!FileTools.exists(file)) continue
            try {
                val parsed = parseState(file)
                if (file == stateFile) primary = parsed else backup = parsed
            } catch (_: StateCorruptionException) {
                // Try the backup state before declaring no active slot.
            } catch (error: IOException) {
                throw error
            }
        }
        val markedBackupMatchesPrimary = primary != null && backup != null &&
            backup!!.optBoolean("activation_cancelled", false) &&
            backup!!.optBoolean("pending", false) &&
            primary!!.optBoolean("pending", false) &&
            backup!!.optLong("generation", -1L) == primary!!.optLong("generation", -1L) &&
            backup!!.optStringOrNull("active") == primary!!.optStringOrNull("active") &&
            backup!!.optStringOrNull("previous_good") == primary!!.optStringOrNull("previous_good") &&
            backup!!.optStringOrNull("rejected") == primary!!.optStringOrNull("rejected") &&
            backup!!.optBoolean("reused_previous_good", false) ==
                primary!!.optBoolean("reused_previous_good", false)
        if (markedBackupMatchesPrimary) return backup!!
        primary?.let { return it }
        backup?.let { return it }
        if (candidates.any { FileTools.exists(it) }) throw IOException("无法读取运行环境状态，拒绝删除或覆盖已有 slot")
        if (FileTools.exists(slotsDir)) {
            if (FileTools.isSymlink(slotsDir) || !slotsDir.isDirectory) {
                throw IOException("运行环境状态丢失且 slots root 无法验证")
            }
            val retainedSlots = slotsDir.listFiles()
                ?: throw IOException("运行环境状态丢失且无法读取 payload slots")
            if (retainedSlots.isNotEmpty()) {
                throw IOException("运行环境状态丢失但 payload slots 仍存在，拒绝合成空状态")
            }
        }
        return JSONObject().put("format", 1).put("generation", 0).put("pending", false)
            .put("reused_previous_good", false)
    }

    private fun parseState(file: File): JSONObject {
        val raw = readNoFollowText(filesDir, file.name)
            ?: throw StateCorruptionException("state file missing")
        return try {
            val value = JSONObject(raw)
            if (value.getInt("format") != 1 || value.getLong("generation") < 0L ||
                value.get("pending") !is Boolean || !value.has("active") || !value.has("previous_good") ||
                (value.has("reused_previous_good") && value.get("reused_previous_good") !is Boolean) ||
                (value.has("activation_cancelled") && value.get("activation_cancelled") !is Boolean)) {
                throw StateCorruptionException("invalid payload state")
            }
            strictStateStringOrNull(value, "active")?.let {
                if (!isSafeSlotId(it)) throw StateCorruptionException("invalid payload state")
            }
            strictStateStringOrNull(value, "previous_good")?.let {
                if (!isSafeSlotId(it)) throw StateCorruptionException("invalid payload state")
            }
            strictStateStringOrNull(value, "rejected")?.let {
                if (!isSafeSlotId(it)) throw StateCorruptionException("invalid payload state")
            }
            value
        } catch (error: StateCorruptionException) {
            throw error
        } catch (error: JSONException) {
            throw StateCorruptionException("invalid payload state", error)
        }
    }

    private fun strictStateStringOrNull(value: JSONObject, name: String): String? {
        if (!value.has(name) || value.isNull(name)) return null
        val raw = value.get(name)
        if (raw !is String) throw StateCorruptionException("state field $name is not a string")
        if (raw.isBlank()) throw StateCorruptionException("state field $name is blank")
        return raw
    }

    private fun writeState(
        active: String?,
        previousGood: String?,
        pending: Boolean,
        generation: Long,
        rejected: String? = null,
        reusedPreviousGood: Boolean = false,
        activationCancelled: Boolean = false,
        backupCurrent: Boolean = false,
        expectedGeneration: Long? = null,
    ): Boolean = synchronized(activationStateLock) {
        if (expectedGeneration != null && readState().optLong("generation", -1L) != expectedGeneration) {
            return@synchronized false
        }
        active?.let(::validateSlotId)
        previousGood?.let(::validateSlotId)
        rejected?.let(::validateSlotId)
        filesDir.mkdirs()
        val value = JSONObject().apply {
            put("format", 1)
            put("generation", generation)
            put("active", active ?: JSONObject.NULL)
            put("previous_good", previousGood ?: JSONObject.NULL)
            put("pending", pending)
            put("rejected", rejected ?: JSONObject.NULL)
            put("reused_previous_good", reusedPreviousGood)
            put("activation_cancelled", activationCancelled)
        }
        val temp = File(filesDir, "hermes-agent.active.json.tmp")
        for (file in listOf(stateFile, stateBackup, temp)) {
            if (FileTools.exists(file) && !isRegularNonSymlinkFile(file)) {
                throw IOException("拒绝写入特殊 state metadata")
            }
        }
        FileOutputStream(temp).use { output ->
            output.write(value.toString().toByteArray(Charsets.UTF_8))
            output.fd.sync()
        }
        var prior: JSONObject? = null
        for (file in listOf(stateFile, stateBackup)) {
            if (FileTools.isSymlink(file) || !FileTools.exists(file)) continue
            try {
                prior = parseState(file)
                break
            } catch (_: StateCorruptionException) {
            }
        }
        if (activationCancelled || backupCurrent) {
            // Cancellation provenance must survive loss or corruption of the
            // new primary state; keep the backup on the same marked snapshot.
            writeAtomicNoFollow(filesDir, stateBackup.name, value.toString())
        } else {
            prior?.let { writeAtomicNoFollow(filesDir, stateBackup.name, it.toString()) }
        }
        if (FileTools.exists(stateFile) && !isRegularNonSymlinkFile(stateFile)) {
            throw IOException("state path became special file")
        }
        if (!temp.renameTo(stateFile)) throw IOException("无法原子写入运行环境状态")
        true
    }

    /** Keep only verified active/previous-good slots; remove failed/stale candidates. */
    private fun pruneSlots(beforeDiscard: ((String) -> Unit)? = null) {
        val state = readState()
        ensureSlotsRoot()
        val active = state.optStringOrNull("active")
        val previous = state.optStringOrNull("previous_good")
        val rejected = state.optStringOrNull("rejected")
        val validActive = active?.takeIf { it != rejected && validateSlot(slotDir(it), null) }
        val validPrevious = previous?.takeIf {
            it != validActive && it != rejected && validateSlot(slotDir(it), null)
        }
        val invalidActive = active != null && validActive == null
        val invalidPrevious = previous != null && validPrevious == null
        val newActive = validActive ?: validPrevious
        val newPrevious = if (validActive == null) null else validPrevious
        val children = slotsDir.listFiles()?.toList()
            ?: throw IOException("无法读取 payload slots")
        val discardedChildren = children.filter { it.name !in setOfNotNull(newActive, newPrevious) }
        val discardedRoots = LinkedHashSet<String>()
        if (invalidActive) discardedRoots += slotDir(active!!).absolutePath
        if (invalidPrevious) discardedRoots += slotDir(previous!!).absolutePath
        discardedChildren.forEach { discardedRoots += it.absolutePath }
        if (discardedRoots.isNotEmpty() && beforeDiscard == null) {
            throw IOException("quiescence callback required before slot discard")
        }
        discardedRoots.forEach { beforeDiscard?.invoke(it) }
        if (invalidActive || invalidPrevious) {
            writeState(
                newActive,
                newPrevious,
                pending = false,
                generation = state.optLong("generation", 0L) + 1L,
                rejected = state.optStringOrNull("rejected"),
                reusedPreviousGood = false,
            )
        }
        discardedChildren.forEach { child ->
            FileTools.deleteTree(child)
            if (FileTools.exists(child)) throw IOException("无法清理旧运行环境 slot：${child.name}")
        }
    }

    private fun verifyAssetDigest(manifest: JSONObject, cancelled: () -> Boolean = { false }) {
        val expected = manifest.optJSONObject("payload")?.optString("zip_sha256").orEmpty()
        if (expected.isBlank()) return // format 1 APKs remain readable during upgrade.
        val digest = MessageDigest.getInstance("SHA-256")
        context.assets.open(ZIP_ASSET).use { input ->
            val buffer = ByteArray(256 * 1024)
            while (true) {
                checkCancelled(cancelled)
                val n = input.read(buffer)
                if (n < 0) break
                digest.update(buffer, 0, n)
            }
        }
        val actual = digest.digest().joinToString("") { "%02x".format(it.toInt() and 0xff) }
        if (!actual.equals(expected, ignoreCase = true)) throw IOException("payload zip SHA-256 校验失败")
    }

    private fun checkEntryName(name: String) {
        if (name.startsWith("/") || name.contains('\\') || name.split('/').any { it == ".." }) {
            throw IOException("unsafe payload entry: $name")
        }
    }

    companion object {
        const val MANIFEST_ASSET = "payload/payload.json"
        const val ZIP_ASSET = "payload/payload.zip"
        private const val ID_FILE = ".payload_id"
        private const val MANIFEST_FILE = ".payload_manifest.json"
        private const val INTEGRITY_FILE = ".payload_integrity.json"
        private const val LEGACY_STATUS_FILE = "hermes-agent.legacy-status.json"
        private const val ROOT_PLACEHOLDER = "@@HERMES_ROOT@@"
        private const val PREFIX_PLACEHOLDER = "@@TERMUX_PREFIX@@"
        private const val MODE_MASK = 0x0fff
        private const val EXECUTE_BITS = 0x49
        private val ALLOWED_SYSTEM_SYMLINK_TARGETS = setOf("/system/bin/sh", "/system/bin/env")
        private val METADATA_FILES = setOf(ID_FILE, MANIFEST_FILE, INTEGRITY_FILE)
    }
}

private fun JSONObject.optStringOrNull(name: String): String? =
    if (!has(name) || isNull(name)) null else optString(name).takeIf { it.isNotBlank() }


object FileTools {
    /** Only ENOENT proves absence; denied/failed observations must fail closed. */
    fun lstat(file: File): StructStat? {
        return try {
            Os.lstat(file.absolutePath)
        } catch (error: ErrnoException) {
            if (error.errno == OsConstants.ENOENT) null
            else throw IOException("无法读取文件状态", error)
        } catch (error: SecurityException) {
            throw IOException("无法读取文件状态", error)
        }
    }

    /** Follow the final link, without collapsing unknown errors into absence. */
    fun stat(file: File): StructStat? {
        return try {
            Os.stat(file.absolutePath)
        } catch (error: ErrnoException) {
            if (error.errno == OsConstants.ENOENT) null
            else throw IOException("无法读取文件状态", error)
        } catch (error: SecurityException) {
            throw IOException("无法读取文件状态", error)
        }
    }

    /** lstat-based existence check that also sees dangling symlinks. */
    fun exists(file: File): Boolean {
        return lstat(file) != null
    }

    fun isSymlink(file: File): Boolean {
        val mode = lstat(file)?.st_mode ?: return false
        return OsConstants.S_ISLNK(mode)
    }

    /** Recursive delete that never follows symlinks (File.deleteRecursively would). */
    fun deleteTree(file: File) {
        if (!exists(file)) return
        if (!isSymlink(file) && file.isDirectory) {
            file.listFiles()?.forEach { deleteTree(it) }
        }
        file.delete()
    }
}
