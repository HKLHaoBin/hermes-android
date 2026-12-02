package io.github.hermesandroid

import android.content.Context
import android.os.Build
import android.system.ErrnoException
import android.system.Os
import android.system.OsConstants
import android.system.StructStat
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.FileDescriptor
import java.io.FileInputStream
import java.io.FileOutputStream
import java.io.IOException
import java.nio.channels.FileLock
import java.nio.channels.OverlappingFileLockException
import java.security.MessageDigest

/** App-private bridge for the versioned Android toolchain catalog and facts. */
object ToolchainManager {
    private const val CATALOG_ASSET = "toolchain/catalog.json"
    private const val SCHEMA_VERSION = 1
    private const val ROOT_NAME = "tools"
    private val transactionMutex = Any()

    private data class SelectionStatus(val state: String, val reason: String = "")
    private data class ResourceAlias(val name: String, val target: File)
    private val storageGenerationSuffix = Regex("^[0-9a-f]{12}$")
    private val sha256Pattern = Regex("^[0-9a-fA-F]{64}$")
    private val resourceAliasGenerationPattern = Regex("^[a-z0-9][a-z0-9+._-]*@[0-9a-f]{4}$")
    private val resourceAliasTemporaryPattern = Regex("""^\.[a-z0-9][a-z0-9+._-]*(?:@[0-9a-f]{4})?\.[0-9a-f]{32}\.tmp$""")
    private val resourceSuffixes = mapOf(
        "gawk" to listOf("lib/gawk", "share/awk", "share/locale"),
        "ncurses" to listOf("etc/termcap", "share/misc/termcap", "share/terminfo"),
        "openssl" to listOf("etc/tls", "lib/engines-3", "lib/ossl-modules"),
    )

    private fun regularSingleLink(stat: StructStat): Boolean =
        OsConstants.S_ISREG(stat.st_mode) && stat.st_nlink == 1L

    private fun sameIdentity(left: StructStat, right: StructStat): Boolean =
        left.st_dev == right.st_dev && left.st_ino == right.st_ino

    /** Read a regular single-link file while binding the descriptor to its path. */
    private fun stableFileBytes(file: File): ByteArray? {
        val before = try {
            Os.lstat(file.absolutePath)
        } catch (error: ErrnoException) {
            if (error.errno == OsConstants.ENOENT) return null
            throw IOException("cannot inspect ${file.absolutePath}", error)
        }
        if (!regularSingleLink(before)) throw IOException("file is not a regular single-link file: ${file.name}")
        return try {
            FileInputStream(file).use { input ->
                val opened = Os.fstat(input.fd)
                if (!regularSingleLink(opened) || !sameIdentity(before, opened)) {
                    throw IOException("file changed while opening: ${file.name}")
                }
                val bytes = input.readBytes()
                val after = Os.lstat(file.absolutePath)
                if (!regularSingleLink(after) || !sameIdentity(before, after)) {
                    throw IOException("file changed while reading: ${file.name}")
                }
                bytes
            }
        } catch (error: ErrnoException) {
            throw IOException("cannot read ${file.absolutePath}", error)
        }
    }

    /** Create and write a new regular single-link file without following swaps. */
    private fun writeNewStableFile(file: File, bytes: ByteArray) {
        var descriptor: FileDescriptor? = try {
            Os.open(
                file.absolutePath,
                OsConstants.O_WRONLY or OsConstants.O_CREAT or OsConstants.O_EXCL or OsConstants.O_NOFOLLOW,
                0x180,
            )
        } catch (error: ErrnoException) {
            throw IOException("cannot create stable file ${file.name}", error)
        }
        try {
            val openedDescriptor = descriptor ?: throw IOException("stable file descriptor is missing: ${file.name}")
            val opened = Os.fstat(openedDescriptor)
            if (!regularSingleLink(opened)) throw IOException("stable file is not a regular single-link file: ${file.name}")
            val beforeWrite = Os.fstat(openedDescriptor)
            if (!regularSingleLink(beforeWrite) || !sameIdentity(beforeWrite, opened)) {
                throw IOException("stable file changed before writing: ${file.name}")
            }
            FileOutputStream(openedDescriptor).use { output ->
                descriptor = null
                output.write(bytes)
                output.flush()
                output.fd.sync()
            }
            val after = Os.lstat(file.absolutePath)
            if (!regularSingleLink(after) || !sameIdentity(after, opened)) {
                throw IOException("stable file changed while writing: ${file.name}")
            }
        } catch (error: ErrnoException) {
            throw IOException("cannot write stable file ${file.name}", error)
        } finally {
            descriptor?.let {
                try {
                    Os.close(it)
                } catch (_: ErrnoException) {
                }
            }
        }
    }

    private fun stableSha256(file: File): String? {
        val before = try {
            Os.lstat(file.absolutePath)
        } catch (_: ErrnoException) {
            return null
        }
        if (!regularSingleLink(before)) return null
        return try {
            val digest = MessageDigest.getInstance("SHA-256")
            FileInputStream(file).use { input ->
                val opened = Os.fstat(input.fd)
                if (!regularSingleLink(opened) || !sameIdentity(before, opened)) return null
                val buffer = ByteArray(64 * 1024)
                while (true) {
                    val count = input.read(buffer)
                    if (count < 0) break
                    digest.update(buffer, 0, count)
                }
            }
            val after = Os.lstat(file.absolutePath)
            if (!regularSingleLink(after) || !sameIdentity(before, after)) return null
            digest.digest().joinToString("") { byte ->
                "%02x".format(byte.toInt() and 0xff)
            }
        } catch (_: Exception) {
            null
        }
    }

    fun root(context: Context): File {
        val filesDir = context.filesDir
        val canonicalFilesDir = try {
            filesDir.canonicalFile
        } catch (error: IOException) {
            throw IllegalStateException("cannot resolve app files directory", error)
        }
        val requestedRoot = File(canonicalFilesDir, ROOT_NAME)
        if (!requestedRoot.exists() && !requestedRoot.mkdirs() && !requestedRoot.isDirectory) {
            throw IllegalStateException("cannot create app-private toolchain root")
        }
        if (!requestedRoot.isDirectory) {
            throw IllegalStateException("app-private toolchain root is not a directory")
        }
        val canonicalRoot = try {
            requestedRoot.canonicalFile
        } catch (error: IOException) {
            throw IllegalStateException("cannot resolve app-private toolchain root", error)
        }
        if (
            requestedRoot.absoluteFile != canonicalRoot ||
            canonicalRoot == canonicalFilesDir ||
            !isWithin(canonicalFilesDir, canonicalRoot)
        ) {
            throw IllegalStateException("app-private toolchain root escapes filesDir")
        }
        return canonicalRoot
    }

    private fun <T> withTransactionLock(
        context: Context,
        fallback: T,
        action: (File) -> T,
    ): T {
        val toolchainRoot = try {
            root(context)
        } catch (_: RuntimeException) {
            return fallback
        }
        val lockPath = File(toolchainRoot, ".transaction.lock")
        return synchronized(transactionMutex) {
            try {
                val before = try {
                    Os.lstat(lockPath.absolutePath)
                } catch (error: ErrnoException) {
                    if (error.errno == OsConstants.ENOENT) null
                    else throw IOException("cannot inspect transaction lock", error)
                }
                if (before != null && !regularSingleLink(before)) {
                    fallback
                } else {
                    val noFollow = OsConstants.O_NOFOLLOW
                    val descriptor = try {
                        if (before == null) {
                            Os.open(
                                lockPath.absolutePath,
                                OsConstants.O_RDWR or OsConstants.O_CREAT or OsConstants.O_EXCL or noFollow,
                                0x180,
                            )
                        } else {
                            Os.open(lockPath.absolutePath, OsConstants.O_RDWR or noFollow, 0)
                        }
                    } catch (error: ErrnoException) {
                        if (before == null && error.errno == OsConstants.EEXIST) return@synchronized fallback
                        throw IOException("cannot open transaction lock without following links", error)
                    }
                    FileOutputStream(descriptor).use { output ->
                        val opened = Os.fstat(output.fd)
                        val after = Os.lstat(lockPath.absolutePath)
                        if (
                            !regularSingleLink(opened) ||
                            !regularSingleLink(after) ||
                            (before != null && !sameIdentity(before, opened)) ||
                            !sameIdentity(after, opened)
                        ) {
                            fallback
                        } else {
                            output.channel.use { channel ->
                                val lock: FileLock? = try {
                                    // Match Python's fcntl.lockf range: the first byte of
                                    // the stable lock inode is the cross-process boundary.
                                    channel.tryLock(0L, 1L, false)
                                } catch (_: OverlappingFileLockException) {
                                    null
                                } catch (_: IOException) {
                                    null
                                }
                                if (lock == null) {
                                    fallback
                                } else {
                                    try {
                                        action(toolchainRoot)
                                    } finally {
                                        lock.release()
                                    }
                                }
                            }
                        }
                    }
                }
            } catch (_: IOException) {
                fallback
            }
        }
    }

    /** Copy the APK-verified catalog into the durable app-private tool root. */
    fun ensureCatalog(context: Context): File? =
        withTransactionLock<File?>(context, null) { toolchainRoot ->
            ensureCatalogLocked(context, toolchainRoot)
        }

    private fun ensureCatalogLocked(context: Context, toolchainRoot: File): File? {
        return try {
            val destination = File(toolchainRoot, "catalog.json")
            val canonicalDestination = destination.canonicalFile
            if (
                destination.absoluteFile != canonicalDestination ||
                !isWithin(toolchainRoot, canonicalDestination)
            ) {
                throw IOException("toolchain catalog escapes app-private root")
            }
            val bytes = context.assets.open(CATALOG_ASSET).use { it.readBytes() }
            val existing = stableFileBytes(destination)
            if (existing == null || !existing.contentEquals(bytes)) {
                val temporary = File(toolchainRoot, ".catalog-${System.nanoTime()}.tmp")
                if (stableFileBytes(temporary) != null) {
                    throw IOException("toolchain catalog temporary path already exists")
                }
                writeNewStableFile(temporary, bytes)
                val written = stableFileBytes(temporary)
                if (written == null || !written.contentEquals(bytes)) {
                    temporary.delete()
                    throw IOException("toolchain catalog temporary file changed")
                }
                if (!temporary.renameTo(destination)) {
                    temporary.delete()
                    throw IOException("cannot activate toolchain catalog")
                }
                val activated = stableFileBytes(destination)
                if (activated == null || !activated.contentEquals(bytes)) {
                    throw IOException("activated toolchain catalog changed")
                }
            }
            destination
        } catch (_: IOException) {
            null
        }
    }

    private fun lstatOrNull(file: File): StructStat? = try {
        Os.lstat(file.absolutePath)
    } catch (error: ErrnoException) {
        if (error.errno == OsConstants.ENOENT) null
        else throw IOException("cannot inspect ${file.absolutePath}", error)
    }

    private fun rejectResourceReparseDescendants(root: File, label: String) {
        val metadata = lstatOrNull(root) ?: return
        if (OsConstants.S_ISLNK(metadata.st_mode)) {
            throw IOException("$label contains a symlink: ${root.absolutePath}")
        }
        if (!OsConstants.S_ISDIR(metadata.st_mode)) return
        val children = root.listFiles() ?: throw IOException("cannot list $label: ${root.absolutePath}")
        for (child in children) rejectResourceReparseDescendants(child, label)
    }

    private fun validateResourceSubtrees(packageName: String, entry: File) {
        val canonicalEntry = entry.canonicalFile
        for (relative in resourceSuffixes[packageName].orEmpty()) {
            val candidate = File(canonicalEntry, relative)
            val canonicalCandidate = candidate.canonicalFile
            if (!isWithin(canonicalEntry, canonicalCandidate)) {
                throw IOException("resource subpath escapes selected entry: $packageName/$relative")
            }
            rejectResourceReparseDescendants(candidate, "resource subpath $packageName/$relative")
        }
    }

    private fun entryRelativeTo(entriesRoot: File, entry: File): String {
        val rootPath = entriesRoot.canonicalPath
        val entryPath = entry.canonicalPath
        val prefix = rootPath + File.separator
        if (!entryPath.startsWith(prefix)) throw IOException("resource alias target is outside entries")
        return entryPath.removePrefix(prefix).replace(File.separatorChar, '/')
    }

    private fun resourceAliasCandidate(identity: String, counter: Int): String {
        val seed = if (counter == 0) identity else "$identity\u0000$counter"
        return MessageDigest.getInstance("SHA-256")
            .digest(seed.toByteArray(Charsets.UTF_8))
            .take(2)
            .joinToString("") { byte -> "%02x".format(byte.toInt() and 0xff) }
    }

    private fun resourceAliasGeneration(
        packageName: String,
        entry: File,
        entriesRoot: File,
        aliases: List<ResourceAlias>,
        ignoreAlias: String? = null,
    ): String {
        val identity = entryRelativeTo(entriesRoot, entry)
        val used = HashSet<String>()
        for (alias in aliases) {
            if (alias.name == ignoreAlias || !resourceAliasGenerationPattern.matches(alias.name)) continue
            if (alias.name.substringBefore('@') != packageName) continue
            val generation = alias.name.substringAfter('@')
            if (alias.target.canonicalFile == entry.canonicalFile) return generation
            used.add(generation)
        }
        for (counter in 0..0xffff) {
            val candidate = resourceAliasCandidate(identity, counter)
            if (!used.contains(candidate)) return candidate
        }
        throw IOException("resource alias generation namespace exhausted: $packageName")
    }

    private fun readResourceAliases(aliasRoot: File, entriesRoot: File): MutableList<ResourceAlias> {
        val aliases = mutableListOf<ResourceAlias>()
        val children = aliasRoot.listFiles() ?: throw IOException("cannot list resource aliases")
        for (alias in children) {
            val metadata = lstatOrNull(alias) ?: continue
            if (resourceAliasTemporaryPattern.matches(alias.name)) {
                if (!OsConstants.S_ISLNK(metadata.st_mode)) {
                    throw IOException("temporary resource alias is not a symlink: ${alias.name}")
                }
                Os.unlink(alias.absolutePath)
                continue
            }
            if (!OsConstants.S_ISLNK(metadata.st_mode)) {
                throw IOException("resource alias is not a symlink: ${alias.name}")
            }
            val target = alias.canonicalFile
            val targetMetadata = lstatOrNull(target)
            if (targetMetadata == null) {
                Os.unlink(alias.absolutePath)
                continue
            }
            if (!OsConstants.S_ISDIR(targetMetadata.st_mode) || OsConstants.S_ISLNK(targetMetadata.st_mode)) {
                throw IOException("resource alias target is not a real directory: ${alias.name}")
            }
            if (!isWithin(entriesRoot, target)) {
                throw IOException("resource alias target is outside entries: ${alias.name}")
            }
            val relative = entryRelativeTo(entriesRoot, target).split('/')
            if (relative.size != 2 || !resourceSuffixes.containsKey(relative[0])) {
                throw IOException("resource alias target is not a package generation: ${alias.name}")
            }
            if (alias.name != relative[0] &&
                (!resourceAliasGenerationPattern.matches(alias.name) || alias.name.substringBefore('@') != relative[0])) {
                throw IOException("resource alias name does not match target: ${alias.name}")
            }
            validateResourceSubtrees(relative[0], target)
            aliases.add(ResourceAlias(alias.name, target))
        }
        for (alias in aliases) {
            val packageName = entryRelativeTo(entriesRoot, alias.target).substringBefore('/')
            if (alias.name == packageName) continue
            val generation = alias.name.substringAfter('@')
            val expected = resourceAliasGeneration(packageName, alias.target, entriesRoot, aliases, alias.name)
            if (generation != expected) throw IOException("resource alias generation does not match target: ${alias.name}")
        }
        return aliases
    }

    private fun replaceResourceAlias(alias: File, target: File, generationAlias: Boolean) {
        val current = lstatOrNull(alias)
        val previousTarget: File?
        if (current != null) {
            if (!OsConstants.S_ISLNK(current.st_mode)) {
                throw IOException("resource alias is not a symlink: ${alias.name}")
            }
            previousTarget = alias.canonicalFile
            if (previousTarget == target.canonicalFile) return
            if (generationAlias) throw IOException("generation resource alias target changed: ${alias.name}")
        } else {
            previousTarget = null
        }
        val aliasParent = alias.parentFile ?: throw IOException("resource alias has no parent")
        val temporary = File(aliasParent, ".${alias.name}.${java.util.UUID.randomUUID().toString().replace("-", "")}.tmp")
        var published = false
        try {
            Os.symlink(target.absolutePath, temporary.absolutePath)
            Os.rename(temporary.absolutePath, alias.absolutePath)
            published = true
            if (alias.canonicalFile != target.canonicalFile) {
                throw IOException("resource alias target changed while activating: ${alias.name}")
            }
        } catch (error: Throwable) {
            if (published) {
                try {
                    if (previousTarget == null) {
                        Os.unlink(alias.absolutePath)
                    } else {
                        val restore = File(aliasParent, ".${alias.name}.restore.${java.util.UUID.randomUUID().toString().replace("-", "")}.tmp")
                        try {
                            Os.symlink(previousTarget.absolutePath, restore.absolutePath)
                            Os.rename(restore.absolutePath, alias.absolutePath)
                        } finally {
                            if (lstatOrNull(restore) != null) Os.unlink(restore.absolutePath)
                        }
                    }
                } catch (restoreError: Throwable) {
                    throw IOException("resource alias rollback failed: ${alias.name}", restoreError)
                }
            }
            throw error
        } finally {
            if (lstatOrNull(temporary) != null) Os.unlink(temporary.absolutePath)
        }
    }

    private fun collectRetainedEntries(value: Any?, output: MutableSet<String>) {
        when (value) {
            is JSONObject -> {
                val keys = value.keys()
                while (keys.hasNext()) {
                    val key = keys.next()
                    if (key == "entry") {
                        value.optString(key).takeIf { it.isNotBlank() }?.let(output::add)
                    } else {
                        collectRetainedEntries(value.opt(key), output)
                    }
                }
            }
            is JSONArray -> for (index in 0 until value.length()) {
                collectRetainedEntries(value.opt(index), output)
            }
        }
    }

    private fun retainedResourceEntries(state: JSONObject): Set<String> {
        val retained = linkedSetOf<String>()
        for (field in listOf("active", "previous", "pending", "historical", "history", "leases")) {
            if (state.has(field)) collectRetainedEntries(state.opt(field), retained)
        }
        return retained
    }

    private fun validateDurableResourceEntry(
        entry: String,
        entriesRoot: File,
        retained: Set<String>,
        strict: Boolean,
    ): Pair<String, File>? {
        if (
            entry.startsWith("/") ||
            entry.contains("\\") ||
            entry.split('/').size != 3
        ) {
            throw IOException("persisted resource alias target is unsafe: $entry")
        }
        val parts = entry.split('/')
        val packageName = parts[1]
        val generation = parts[2]
        if (
            parts[0] != "entries" ||
            !resourceSuffixes.containsKey(packageName) ||
            entry != "entries/$packageName/$generation"
        ) {
            throw IOException("persisted resource alias target is not a package generation: $entry")
        }
        if (!retained.contains(entry)) return null
        val target = File(entriesRoot, "$packageName/$generation").canonicalFile
        if (!isWithin(entriesRoot, target)) throw IOException("persisted resource alias target escapes entries: $entry")
        val metadata = lstatOrNull(target)
        if (
            metadata == null ||
            OsConstants.S_ISLNK(metadata.st_mode) ||
            !OsConstants.S_ISDIR(metadata.st_mode)
        ) {
            if (strict) throw IOException("persisted resource alias target is not a real generation: $entry")
            return null
        }
        val manifestFile = File(target, ".hermes-package.json")
        val manifestBytes = stableFileBytes(manifestFile) ?: run {
            if (strict) throw IOException("persisted resource manifest is missing: $entry")
            return null
        }
        val manifest = JSONObject(String(manifestBytes, Charsets.UTF_8))
        if (
            manifest.optString("name") != packageName ||
            !generationMatches(manifest.optString("version"), generation)
        ) {
            if (strict) throw IOException("persisted resource alias generation does not match target: $entry")
            return null
        }
        validateResourceSubtrees(packageName, target)
        return packageName to target
    }

    private fun durableResourceAliases(
        state: JSONObject,
        entriesRoot: File,
        visible: MutableList<ResourceAlias>,
    ): MutableList<ResourceAlias> {
        val retained = retainedResourceEntries(state)
        val durable = mutableListOf<ResourceAlias>()
        if (state.has("resource_aliases") && state.opt("resource_aliases") !is JSONObject) {
            throw IOException("persisted resource aliases are malformed")
        }
        val assignments = state.optJSONObject("resource_aliases")
        if (assignments != null) {
            val keys = assignments.keys()
            while (keys.hasNext()) {
                val aliasName = keys.next()
                if (!resourceAliasGenerationPattern.matches(aliasName)) {
                    throw IOException("persisted resource alias name is malformed: $aliasName")
                }
                val entry = assignments.optString(aliasName)
                val assignment = validateDurableResourceEntry(entry, entriesRoot, retained, strict = true) ?: continue
                val (packageName, target) = assignment
                if (aliasName.substringBefore('@') != packageName) {
                    throw IOException("persisted resource alias package does not match target: $aliasName")
                }
                durable.add(ResourceAlias(aliasName, target))
            }
            for (entry in retained) {
                val parts = entry.split('/')
                if (parts.size == 3 && parts[0] == "entries" && resourceSuffixes.containsKey(parts[1]) &&
                    File(entriesRoot, "${parts[1]}/${parts[2]}").isDirectory &&
                    durable.none { it.target.canonicalFile == File(entriesRoot, "${parts[1]}/${parts[2]}").canonicalFile }) {
                    throw IOException("persisted resource alias assignment is missing: $entry")
                }
            }
            return durable
        }
        for (entry in retained) {
            val parts = entry.split('/')
            if (parts.size != 3 || parts[0] != "entries" || !resourceSuffixes.containsKey(parts[1])) continue
            val assignment = validateDurableResourceEntry(entry, entriesRoot, retained, strict = false) ?: continue
            val (packageName, target) = assignment
            val generation = resourceAliasGeneration(packageName, target, entriesRoot, visible + durable)
            durable.add(ResourceAlias("$packageName@$generation", target))
        }
        return durable
    }

    private fun reconcileResourceAliases(context: Context, catalog: JSONObject, state: JSONObject) {
        val toolchainRoot = root(context).canonicalFile
        val entriesPath = File(toolchainRoot, "entries")
        val filesDir = toolchainRoot.parentFile ?: throw IOException("toolchain root has no filesDir parent")
        val aliasRoot = File(filesDir, ".t")
        val aliasMetadata = lstatOrNull(aliasRoot)
        if (aliasMetadata != null &&
            (OsConstants.S_ISLNK(aliasMetadata.st_mode) || !OsConstants.S_ISDIR(aliasMetadata.st_mode))
        ) {
            throw IOException("resource alias directory is unsafe")
        }
        val entriesMetadata = lstatOrNull(entriesPath)
        if (entriesMetadata == null) {
            val aliasChildren = if (aliasMetadata == null) emptyArray() else
                aliasRoot.list() ?: throw IOException("cannot inspect resource alias directory")
            if (retainedResourceEntries(state).isNotEmpty() || aliasChildren.isNotEmpty()) {
                throw IOException("toolchain entries directory is missing for retained resources or aliases")
            }
            return
        }
        if (
            OsConstants.S_ISLNK(entriesMetadata.st_mode) ||
            !OsConstants.S_ISDIR(entriesMetadata.st_mode)
        ) {
            throw IOException("toolchain entries directory is unsafe")
        }
        val entriesRoot = entriesPath.canonicalFile
        if (
            entriesPath.absoluteFile != entriesRoot ||
            !isWithin(toolchainRoot, entriesRoot)
        ) {
            throw IOException("toolchain entries directory escapes toolchain root")
        }
        val aliases = if (aliasMetadata == null) mutableListOf() else readResourceAliases(aliasRoot, entriesRoot)
        val desiredCurrent = linkedMapOf<String, File>()
        val desiredGeneration = linkedMapOf<String, File>()
        val durableAssignments = durableResourceAliases(state, entriesRoot, aliases)
        for (assignment in durableAssignments) desiredGeneration[assignment.name] = assignment.target
        val active = state.optJSONObject("active") ?: throw IOException("active state is malformed")
        val records = catalog.optJSONArray("packages") ?: JSONArray()
        for (packageName in resourceSuffixes.keys) {
            val selected = active.optJSONObject(packageName) ?: continue
            val record = findPackageRecord(records, packageName) ?: continue
            if (selectionStatus(context, catalog, packageName, record, selected).state != "active") continue
            val entry = File(toolchainRoot, selected.optString("entry")).canonicalFile
            validateResourceSubtrees(packageName, entry)
            desiredCurrent[packageName] = entry
            val assigned = durableAssignments.firstOrNull { it.target.canonicalFile == entry.canonicalFile }
            if (assigned != null) {
                desiredGeneration[assigned.name] = entry
            } else {
                val generation = resourceAliasGeneration(packageName, entry, entriesRoot, aliases + durableAssignments)
                desiredGeneration["$packageName@$generation"] = entry
            }
        }
        if (aliasMetadata == null) {
            if (desiredCurrent.isEmpty() && desiredGeneration.isEmpty()) return
            if (!aliasRoot.mkdirs() && !aliasRoot.isDirectory) throw IOException("cannot create resource alias directory")
            val created = lstatOrNull(aliasRoot) ?: throw IOException("resource alias directory was not created")
            if (OsConstants.S_ISLNK(created.st_mode) || !OsConstants.S_ISDIR(created.st_mode)) {
                throw IOException("resource alias directory changed while creating")
            }
        }
        for (alias in aliases) {
            if (resourceSuffixes.containsKey(alias.name) && !desiredCurrent.containsKey(alias.name)) {
                Os.unlink(File(aliasRoot, alias.name).absolutePath)
            }
        }
        for ((name, target) in desiredCurrent) replaceResourceAlias(File(aliasRoot, name), target, generationAlias = false)
        for ((name, target) in desiredGeneration) replaceResourceAlias(File(aliasRoot, name), target, generationAlias = true)
    }

    fun inventoryJson(context: Context): JSONObject =
        withTransactionLock(
            context,
            JSONObject().apply {
                put("schema_version", SCHEMA_VERSION)
                put("state", "unavailable")
                put("reason", "toolchain transaction is busy or unavailable")
                put("packages", JSONArray())
            },
        ) { toolchainRoot ->
            inventoryJsonLocked(context, toolchainRoot)
        }

    private fun inventoryJsonLocked(context: Context, toolchainRoot: File): JSONObject {
        val catalogFile = ensureCatalogLocked(context, toolchainRoot)
        if (catalogFile == null) {
            return JSONObject().apply {
                put("schema_version", SCHEMA_VERSION)
                put("state", "unavailable")
                put("reason", "toolchain catalog is not bundled")
                put("target", hostJson(context))
                put("packages", JSONArray())
            }
        }
        return try {
            val catalogBytes = stableFileBytes(catalogFile) ?: throw IOException("catalog is missing")
            val catalog = JSONObject(String(catalogBytes, Charsets.UTF_8))
            val state = authoritativeState(toolchainRoot, catalog)
            if (!validState(state, catalog)) throw IOException("state.json schema, identity, or shape is invalid")
            reconcileResourceAliases(context, catalog, state)
            val active = state.getJSONObject("active")
            val previous = state.getJSONObject("previous")
            val packages = JSONArray()
            val records = catalog.optJSONArray("packages") ?: JSONArray()
            for (i in 0 until records.length()) {
                val record = records.optJSONObject(i) ?: continue
                val name = record.optString("name")
                val dependencies = record.optJSONArray("dependencies") ?: JSONArray()
                val conflicts = record.optJSONArray("conflicts") ?: JSONArray()
                val missing = JSONArray()
                for (j in 0 until dependencies.length()) {
                    val dependency = dependencies.optString(j)
                    if (!activeTreeValid(context, catalog, records, dependency, active, HashSet())) {
                        missing.put(dependency)
                    }
                }
                val selected = active.optJSONObject(name)
                val selectedPresent = active.has(name)
                val selectedStatus = selectionStatus(context, catalog, name, record, selected, selectedPresent)
                val stateName = if (selectedPresent) {
                    if (selectedStatus.state != "active") selectedStatus.state
                    else if (missing.length() > 0) "blocked"
                    else "active"
                } else when {
                    !hostCompatible(context, catalog, record) -> "unsupported"
                    missing.length() > 0 -> "blocked"
                    else -> "available"
                }
                packages.put(JSONObject().apply {
                    put("name", name)
                    put("version", record.optString("version"))
                    put("state", stateName)
                    put("dependencies", dependencies)
                    put("conflicts", conflicts)
                    put("sha256", record.optJSONObject("artifact")?.optString("sha256", "") ?: "")
                    if (selectedPresent && selectedStatus.reason.isNotEmpty()) put("reason", selectedStatus.reason)
                    else if (stateName == "unsupported") put("reason", "host ABI/API/libc does not match")
                    else if (missing.length() > 0) put("reason", "dependency not installed: ${joinJson(missing)}")
                })
            }
            JSONObject().apply {
                put("schema_version", SCHEMA_VERSION)
                put("catalog_schema_version", catalog.optInt("schema_version", 0))
                put("catalog_id", catalog.optString("catalog_id"))
                put("state", "ready")
                put("target", catalog.optJSONObject("target") ?: hostJson(context))
                put("host", hostJson(context))
                put("repository", catalog.optJSONObject("repository") ?: JSONObject())
                put("root", toolchainRoot.absolutePath)
                put("active", active)
                put("previous", previous)
                put("packages", packages)
            }
        } catch (error: Exception) {
            JSONObject().apply {
                put("schema_version", SCHEMA_VERSION)
                put("state", "error")
                put("reason", "cannot read toolchain state: ${error.message ?: error.javaClass.simpleName}")
                put("target", hostJson(context))
                put("packages", JSONArray())
            }
        }
    }

    data class EnvironmentSnapshot(
        val pathEntries: List<String>,
        val ldLibraryPathEntries: List<String>,
    ) {
        fun entries(field: String): List<String> = when (field) {
            "path" -> pathEntries
            "ld_library_path" -> ldLibraryPathEntries
            else -> emptyList()
        }
    }

    /**
     * Read the authoritative state once and derive both exports from that same
     * immutable JSON object. The Python store publishes state.json by atomic
     * replacement, so this object is the environment generation boundary.
     */
    fun environmentSnapshot(context: Context): EnvironmentSnapshot =
        withTransactionLock(
            context,
            EnvironmentSnapshot(emptyList(), emptyList()),
        ) { toolchainRoot ->
            environmentSnapshotLocked(context, toolchainRoot)
        }

    private fun environmentSnapshotLocked(context: Context, toolchainRoot: File): EnvironmentSnapshot {
        val catalogFile = ensureCatalogLocked(context, toolchainRoot)
        if (catalogFile == null) return EnvironmentSnapshot(emptyList(), emptyList())
        val catalog = try {
            val catalogBytes = stableFileBytes(catalogFile) ?: return EnvironmentSnapshot(emptyList(), emptyList())
            JSONObject(String(catalogBytes, Charsets.UTF_8))
        } catch (_: Exception) {
            return EnvironmentSnapshot(emptyList(), emptyList())
        }
        val state = authoritativeState(toolchainRoot, catalog)
        if (!validState(state, catalog)) return EnvironmentSnapshot(emptyList(), emptyList())
        reconcileResourceAliases(context, catalog, state)
        return EnvironmentSnapshot(
            pathEntriesFromState(context, catalog, state, "path"),
            pathEntriesFromState(context, catalog, state, "ld_library_path"),
        )
    }

    fun pathEntries(context: Context, field: String): List<String> =
        environmentSnapshot(context).entries(field)

    private fun pathEntriesFromState(
        context: Context,
        catalog: JSONObject,
        state: JSONObject,
        field: String,
    ): List<String> {
        val active = state.getJSONObject("active")
        val records = catalog.optJSONArray("packages") ?: return emptyList()
        val toolchainRoot = try {
            root(context).canonicalFile
        } catch (_: IOException) {
            return emptyList()
        }
        val output = ArrayList<String>()
        val names = active.keys()
        while (names.hasNext()) {
            val name = names.next()
            val record = findPackageRecord(records, name) ?: continue
            if (!activeTreeValid(context, catalog, records, name, active, HashSet())) continue
            val selected = active.optJSONObject(name) ?: continue
            val entry = selected.optString("entry")
            if (entry.isBlank() || entry.startsWith("/") || entry.contains("\\") || entry.split('/').contains("..")) continue
            val entryPath = File(toolchainRoot, entry)
            val packageRootPath = File(toolchainRoot, "entries/$name")
            val selectedEntry = try {
                entryPath.canonicalFile
            } catch (_: IOException) {
                continue
            }
            val packageRoot = try {
                packageRootPath.canonicalFile
            } catch (_: IOException) {
                continue
            }
            if (
                entryPath.absoluteFile != selectedEntry ||
                packageRootPath.absoluteFile != packageRoot ||
                !selectedEntry.isDirectory ||
                !packageRoot.isDirectory ||
                !isWithin(toolchainRoot, entryPath) ||
                !isWithin(packageRootPath, entryPath) ||
                !isWithin(toolchainRoot, selectedEntry) ||
                !isWithin(packageRoot, selectedEntry)
            ) continue
            val entries = record.optJSONObject("exports")?.optJSONArray(field) ?: continue
            for (i in 0 until entries.length()) {
                val relative = entries.optString(i)
                if (relative.isBlank() || relative.startsWith("/") || relative.contains("\\") || relative.split('/').contains("..")) continue
                val exported = canonicalExportPath(toolchainRoot, selectedEntry, relative) ?: continue
                output.add(exported)
            }
        }
        return output.distinct()
    }

    fun toolchainScript(manifest: JSONObject, root: File): File? =
        manifest.optString("toolchain_script")
            .takeIf { it.isNotBlank() && it != "null" }
            ?.let { File(root, it) }
            ?.takeIf { it.isFile }

    private fun findPackageRecord(records: JSONArray, name: String): JSONObject? {
        for (i in 0 until records.length()) {
            val record = records.optJSONObject(i) ?: continue
            if (record.optString("name") == name) return record
        }
        return null
    }

    private fun storageVersion(version: String): String = buildString {
        version.forEach { character ->
            if (character.isLetterOrDigit() || character in ".-_+") {
                append(character)
            } else {
                append('%')
                append(character.code.toString(16).uppercase().padStart(2, '0'))
            }
        }
    }

    private fun generationMatches(version: String, generation: String): Boolean {
        val expected = storageVersion(version)
        if (generation == expected) return true
        val prefix = "$expected-"
        return generation.startsWith(prefix) && storageGenerationSuffix.matches(generation.removePrefix(prefix))
    }

    private fun selectionPathIsExact(relative: String, name: String, version: String, generation: String): Boolean =
        relative == "entries/$name/$generation" && generationMatches(version, generation)

    private fun selectionStatus(
        context: Context,
        catalog: JSONObject,
        name: String,
        record: JSONObject?,
        selected: JSONObject?,
        selectedPresent: Boolean = selected != null,
        requireHost: Boolean = true,
    ): SelectionStatus {
        if (!selectedPresent) return SelectionStatus("available")
        if (selected == null) return SelectionStatus("corrupt", "active selection is malformed")
        if (record == null) return SelectionStatus("corrupt", "active package is absent from catalog")
        if (requireHost && !hostCompatible(context, catalog, record)) {
            return SelectionStatus("unsupported", "host ABI/API/architecture does not match")
        }
        val version = selected.optString("version")
        val catalogVersion = record.optString("version")
        if (version.isBlank()) return SelectionStatus("corrupt", "active version is missing")
        if (version != catalogVersion) {
            return SelectionStatus("outdated", "active version $version is outdated; catalog requires $catalogVersion")
        }
        val relative = selected.optString("entry")
        if (relative.isBlank() || relative.startsWith("/") || relative.contains("\\") || relative.split('/').contains("..")) {
            return SelectionStatus("corrupt", "active entry is unsafe")
        }
        val parts = relative.split('/')
        if (parts.size != 3 || parts[0] != "entries" || parts[1] != name) {
            return SelectionStatus("corrupt", "active entry is not an exact package generation path")
        }
        val generation = parts[2]
        if (!selectionPathIsExact(relative, name, version, generation)) {
            return SelectionStatus("corrupt", "active entry generation does not match selection")
        }
        val toolchainRoot = root(context).canonicalFile
        val entry = File(toolchainRoot, relative)
        val packageRoot = File(toolchainRoot, "entries/$name")
        val expectedEntry = File(packageRoot, generation)
        val canonicalEntry = try {
            entry.canonicalFile
        } catch (_: IOException) {
            return SelectionStatus("corrupt", "active entry cannot be canonicalized")
        }
        val canonicalPackageRoot = try {
            packageRoot.canonicalFile
        } catch (_: IOException) {
            return SelectionStatus("corrupt", "active package slot cannot be canonicalized")
        }
        val canonicalExpected = try {
            expectedEntry.canonicalFile
        } catch (_: IOException) {
            return SelectionStatus("corrupt", "active generation cannot be canonicalized")
        }
        if (
            relative != "entries/$name/$generation" ||
            entry.absoluteFile != expectedEntry.absoluteFile ||
            entry.absoluteFile != canonicalEntry ||
            expectedEntry.absoluteFile != canonicalExpected ||
            canonicalEntry != canonicalExpected ||
            packageRoot.absoluteFile != canonicalPackageRoot ||
            !canonicalEntry.isDirectory ||
            !canonicalPackageRoot.isDirectory ||
            !entry.isDirectory ||
            !isWithin(toolchainRoot, entry) ||
            !isWithin(packageRoot, entry) ||
            !isWithin(toolchainRoot, canonicalEntry) ||
            !isWithin(canonicalPackageRoot, canonicalEntry)
        ) {
            return SelectionStatus("corrupt", "active entry is missing or outside toolchain root/package slot")
        }
        val manifestFile = File(canonicalEntry, ".hermes-package.json")
        val manifest = try {
            val manifestBytes = stableFileBytes(manifestFile)
                ?: return SelectionStatus("corrupt", "package manifest is missing")
            JSONObject(String(manifestBytes, Charsets.UTF_8))
        } catch (_: Exception) {
            return SelectionStatus("corrupt", "package manifest is unreadable")
        }
        if (manifest.optInt("schema_version", 0) != 1 ||
            manifest.optString("name") != name ||
            manifest.optString("version") != version ||
            manifest.optString("target") != catalog.optJSONObject("target")?.optString("triple")
        ) {
            return SelectionStatus("corrupt", "package manifest does not match selection")
        }
        val expectedHash = record.optJSONObject("artifact")?.optString("sha256", "") ?: ""
        if (expectedHash.length != 64 || manifest.optString("artifact_sha256") != expectedHash) {
            return SelectionStatus("corrupt", "package manifest hash does not match catalog")
        }
        val declared = manifest.optJSONArray("entrypoints") ?: return SelectionStatus("corrupt", "package manifest entrypoints are missing")
        val catalogEntrypoints = record.optJSONArray("entrypoints") ?: JSONArray()
        if (!sameJsonArray(declared, catalogEntrypoints)) {
            return SelectionStatus("corrupt", "package manifest entrypoints do not match catalog")
        }
        val committedHashes = selected.optJSONObject("entrypoint_sha256")
            ?: return SelectionStatus("corrupt", "selection entrypoint hashes are missing")
        val expectedEntrypoints = ArrayList<String>()
        for (i in 0 until catalogEntrypoints.length()) {
            val entrypoint = catalogEntrypoints.optString(i)
            if (entrypoint.isBlank() || entrypoint.startsWith("/") || entrypoint.contains("\\") || entrypoint.split('/').contains("..")) {
                return SelectionStatus("corrupt", "selection entrypoint is unsafe")
            }
            expectedEntrypoints.add(entrypoint)
        }
        val committedKeys = committedHashes.keys()
        while (committedKeys.hasNext()) {
            if (!expectedEntrypoints.contains(committedKeys.next())) {
                return SelectionStatus("corrupt", "selection entrypoint hashes do not match catalog")
            }
        }
        for (entrypoint in expectedEntrypoints) {
            val file = File(canonicalEntry, entrypoint)
            if (!file.isFile ||
                !file.canExecute() ||
                !isWithin(toolchainRoot, file) ||
                !isWithin(entry, file) ||
                !isWithin(canonicalEntry, file)
            ) {
                return SelectionStatus("corrupt", "declared entrypoint is missing, outside toolchain root, or not executable: $entrypoint")
            }
            val expectedEntrypointHash = committedHashes.optString(entrypoint, "")
            if (!sha256Pattern.matches(expectedEntrypointHash)) {
                return SelectionStatus("corrupt", "selected entrypoint hash is invalid: $entrypoint")
            }
            val actualEntrypointHash = stableSha256(file)
            if (actualEntrypointHash == null || !actualEntrypointHash.equals(expectedEntrypointHash, ignoreCase = true)) {
                return SelectionStatus("corrupt", "declared entrypoint bytes do not match committed artifact: $entrypoint")
            }
        }
        return SelectionStatus("active")
    }

    private fun sameJsonArray(left: JSONArray, right: JSONArray): Boolean {
        if (left.length() != right.length()) return false
        for (i in 0 until left.length()) {
            if (left.optString(i) != right.optString(i)) return false
        }
        return true
    }

    private fun canonicalExportPath(toolchainRoot: File, selectedEntry: File, relative: String): String? = try {
        val exported = File(selectedEntry, relative).canonicalFile
        if (!isWithin(toolchainRoot, exported) || !isWithin(selectedEntry, exported)) null
        else exported.absolutePath
    } catch (_: IOException) {
        null
    }

    /** Canonical File paths are available on the minSdk 24 runtime. */
    private fun isWithin(parent: File, child: File): Boolean = try {
        val parentPath = parent.canonicalPath
        val childPath = child.canonicalPath
        childPath == parentPath || childPath.startsWith(parentPath + File.separator)
    } catch (_: IOException) {
        false
    }

    private fun activeTreeValid(
        context: Context,
        catalog: JSONObject,
        records: JSONArray,
        name: String,
        active: JSONObject,
        visiting: MutableSet<String>,
        requireHost: Boolean = true,
    ): Boolean {
        if (!visiting.add(name)) return false
        return try {
            val record = findPackageRecord(records, name) ?: return false
            val selectedPresent = active.has(name)
            val status = selectionStatus(context, catalog, name, record, active.optJSONObject(name), selectedPresent, requireHost)
            if (status.state != "active") return false
            val dependencies = record.optJSONArray("dependencies") ?: JSONArray()
            for (i in 0 until dependencies.length()) {
                if (!activeTreeValid(context, catalog, records, dependencies.optString(i), active, visiting, requireHost)) return false
            }
            true
        } finally {
            visiting.remove(name)
        }
    }

    private fun hostCompatible(context: Context, catalog: JSONObject, record: JSONObject): Boolean {
        val target = catalog.optJSONObject("target") ?: return false
        val abi = target.optString("abi")
        val targetMinSdk = target.optInt("min_sdk", Int.MAX_VALUE)
        val packageMinSdk = record.optInt("min_sdk", Int.MAX_VALUE)
        val architecture = record.optString("architecture")
        return (abi == Build.SUPPORTED_ABIS.firstOrNull()) &&
            Build.VERSION.SDK_INT >= maxOf(targetMinSdk, packageMinSdk) &&
            (architecture == "aarch64" || architecture == "all")
    }

    private fun stateFilePresent(file: File): Boolean {
        val metadata = lstatOrNull(file) ?: return false
        if (!regularSingleLink(metadata)) {
            throw IOException("state path is not a regular single-link file")
        }
        return true
    }

    private fun hasDurableStoreData(toolchainRoot: File): Boolean {
        val filesDir = toolchainRoot.parentFile ?: throw IOException("toolchain root has no filesDir parent")
        for (candidate in listOf(
            File(toolchainRoot, "entries"),
            File(toolchainRoot, ".staging"),
            File(toolchainRoot, "facts.json"),
            File(toolchainRoot, "active.json"),
            File(toolchainRoot, "previous.json"),
            File(filesDir, ".t"),
        )) {
            val metadata = lstatOrNull(candidate) ?: continue
            if (OsConstants.S_ISLNK(metadata.st_mode)) {
                throw IOException("toolchain recovery marker is unsafe: ${candidate.name}")
            }
            if (OsConstants.S_ISDIR(metadata.st_mode)) {
                val directoryAllowed = candidate == File(toolchainRoot, "entries") ||
                    candidate == File(toolchainRoot, ".staging") ||
                    candidate == File(filesDir, ".t")
                if (!directoryAllowed) {
                    throw IOException("toolchain recovery marker is unsafe: ${candidate.name}")
                }
                val children = candidate.list() ?: throw IOException("cannot inspect toolchain recovery marker: ${candidate.name}")
                if (children.isNotEmpty()) return true
            } else if (regularSingleLink(metadata)) {
                return true
            } else {
                throw IOException("toolchain recovery marker is unsafe: ${candidate.name}")
            }
        }
        return false
    }

    private fun authoritativeState(toolchainRoot: File, catalog: JSONObject): JSONObject {
        val stateFile = File(toolchainRoot, "state.json")
        if (!stateFilePresent(stateFile)) {
            if (hasDurableStoreData(toolchainRoot)) {
                throw IOException("authoritative toolchain state is missing")
            }
            return emptyState(catalog)
        }
        return readState(stateFile) ?: throw IOException("state.json changed while reading")
    }

    private fun hostJson(context: Context): JSONObject = JSONObject().apply {
        put("abi", Build.SUPPORTED_ABIS.firstOrNull() ?: "unknown")
        put("api", Build.VERSION.SDK_INT)
        put("libc", "bionic")
        put("root", root(context).absolutePath)
        put("freeBytes", root(context).usableSpace)
        put("writable", root(context).canWrite())
        put("executable", root(context).canExecute())
    }


    private fun readState(file: File): JSONObject? = try {
        stableFileBytes(file)?.let { JSONObject(String(it, Charsets.UTF_8)) }
    } catch (_: Exception) {
        null
    }

    private fun emptyState(catalog: JSONObject): JSONObject = JSONObject().apply {
        put("schema_version", SCHEMA_VERSION)
        put("catalog_id", catalog.optString("catalog_id"))
        put("active", JSONObject())
        put("previous", JSONObject())
    }

    private fun validSelectionMap(selection: JSONObject?): Boolean {
        if (selection == null) return false
        val keys = selection.keys()
        while (keys.hasNext()) {
            val selected = selection.optJSONObject(keys.next()) ?: return false
            val hashes = selected.optJSONObject("entrypoint_sha256") ?: return false
            val hashKeys = hashes.keys()
            while (hashKeys.hasNext()) {
                val hashKey = hashKeys.next()
                if (!ToolchainSelectionPolicy.isCanonicalText(hashKey) ||
                    !ToolchainSelectionPolicy.isSha256(hashes.opt(hashKey))) {
                    return false
                }
            }
            if (!ToolchainSelectionPolicy.isCanonicalText(selected.opt("version")) ||
                !ToolchainSelectionPolicy.isCanonicalText(selected.opt("entry"))) {
                return false
            }
        }
        return true
    }

    private fun validState(state: JSONObject, catalog: JSONObject): Boolean =
        ToolchainSelectionPolicy.isSchemaVersion(state.opt("schema_version"), SCHEMA_VERSION) &&
            ToolchainSelectionPolicy.isCanonicalText(state.opt("catalog_id")) &&
            state.opt("catalog_id") == catalog.opt("catalog_id") &&
            validSelectionMap(state.optJSONObject("active")) &&
            validSelectionMap(state.optJSONObject("previous")) &&
            (!state.has("rejected") || validSelectionMap(state.optJSONObject("rejected")))

    private fun joinJson(values: JSONArray): String = buildList {
        for (i in 0 until values.length()) add(values.optString(i))
    }.joinToString(", ")
}
