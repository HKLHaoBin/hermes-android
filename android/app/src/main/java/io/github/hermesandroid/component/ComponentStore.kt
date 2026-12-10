package io.github.hermesandroid.component

import android.content.Context
import android.util.AtomicFile
import java.io.File
import java.io.IOException
import java.nio.ByteBuffer
import java.nio.charset.CodingErrorAction
import java.nio.charset.StandardCharsets
import java.security.MessageDigest
import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.withLock
import org.json.JSONArray
import org.json.JSONObject

private fun requireNoDuplicateJsonKeys(value: String) {
    JsonKeyScanner(value).verify()
}

private val JSON_NUMBER = Regex("-?(?:0|[1-9][0-9]*)(?:\\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")

private class JsonKeyScanner(private val value: String) {
    private var index = 0

    fun verify() {
        skipWhitespace()
        parseValue()
        skipWhitespace()
        require(index == value.length) { "metadata JSON has trailing content" }
    }

    private fun parseValue() {
        when (peek()) {
            '{' -> parseObject()
            '[' -> parseArray()
            '"' -> parseString()
            't' -> parseLiteral("true")
            'f' -> parseLiteral("false")
            'n' -> parseLiteral("null")
            else -> parseNumber()
        }
    }

    private fun parseObject() {
        consume('{')
        skipWhitespace()
        if (peek() == '}') {
            index++
            return
        }
        val keys = mutableSetOf<String>()
        while (true) {
            skipWhitespace()
            require(peek() == '"') { "metadata JSON object key must be a string" }
            val key = parseString()
            require(keys.add(key)) { "metadata JSON contains duplicate object key: $key" }
            skipWhitespace()
            consume(':')
            skipWhitespace()
            parseValue()
            skipWhitespace()
            when (peek()) {
                ',' -> index++
                '}' -> {
                    index++
                    return
                }
                else -> error("metadata JSON object is malformed")
            }
        }
    }

    private fun parseArray() {
        consume('[')
        skipWhitespace()
        if (peek() == ']') {
            index++
            return
        }
        while (true) {
            skipWhitespace()
            parseValue()
            skipWhitespace()
            when (peek()) {
                ',' -> index++
                ']' -> {
                    index++
                    return
                }
                else -> error("metadata JSON array is malformed")
            }
        }
    }

    private fun parseLiteral(expected: String) {
        require(value.regionMatches(index, expected, 0, expected.length)) {
            "metadata JSON literal is malformed"
        }
        index += expected.length
    }

    private fun parseNumber() {
        val start = index
        while (index < value.length && value[index] !in ",]}\t\r\n ") index++
        require(index > start && JSON_NUMBER.matches(value.substring(start, index))) {
            "metadata JSON number is malformed"
        }
    }

    private fun parseString(): String {
        consume('"')
        val result = StringBuilder()
        while (index < value.length) {
            when (val character = value[index++]) {
                '"' -> return result.toString()
                '\\' -> {
                    require(index < value.length) { "metadata JSON escape is truncated" }
                    when (val escape = value[index++]) {
                        '"', '\\', '/' -> result.append(escape)
                        'b' -> result.append('\b')
                        'f' -> result.append('\u000c')
                        'n' -> result.append('\n')
                        'r' -> result.append('\r')
                        't' -> result.append('\t')
                        'u' -> {
                            require(index + 4 <= value.length) { "metadata JSON unicode escape is truncated" }
                            val code = value.substring(index, index + 4).toIntOrNull(16)
                            require(code != null) { "metadata JSON unicode escape is malformed" }
                            result.append(code.toChar())
                            index += 4
                        }
                        else -> error("metadata JSON escape is malformed")
                    }
                }
                else -> {
                    require(character.code >= 0x20) { "metadata JSON string contains a control character" }
                    result.append(character)
                }
            }
        }
        error("metadata JSON string is unterminated")
    }

    private fun skipWhitespace() {
        while (index < value.length && value[index] in "\t\r\n ") index++
    }

    private fun peek(): Char = if (index < value.length) value[index] else '\u0000'

    private fun consume(expected: Char) {
        require(peek() == expected) { "metadata JSON expected '$expected'" }
        index++
    }
}

/**
 * Profile-scoped metadata store. The store never downloads, extracts, launches,
 * or activates a component. A staged JSON document is atomically replaced only
 * after all records validate and the requested transition matches its revision.
 */
class ComponentStore(
    context: Context,
    val profileId: String,
    private val clock: () -> Long = { System.currentTimeMillis() },
) {
    private val lock = ReentrantLock()
    private val profileRoot = File(context.applicationContext.filesDir, "profiles/$profileId/components")
    private val metadataFile = AtomicFile(File(profileRoot, METADATA_FILE))

    init {
        require(profileId.isNotBlank() && PROFILE_PATTERN.matches(profileId)) { "invalid profile id" }
        require(ComponentPathPolicy.canonicalAppPrivatePath(context.filesDir.path, profileRoot.path) != null) {
            "component metadata must remain app-private"
        }
        require(ComponentPathPolicy.rejectTraversalOrSymlink(context.filesDir.path, profileRoot.path) == null) {
            "component metadata path must not contain symlinks"
        }
        require(ComponentPathPolicy.rejectTraversalOrSymlink(context.filesDir.path, metadataFile.baseFile.path) == null) {
            "component metadata file must not be a symlink"
        }
        for (sidecar in listOf(
            File("${metadataFile.baseFile.path}.bak"),
            File("${metadataFile.baseFile.path}.new"),
        )) {
            require(ComponentPathPolicy.rejectTraversalOrSymlink(context.filesDir.path, sidecar.path) == null) {
                "component metadata sidecar must not be a symlink"
            }
        }
        require(
            (profileRoot.exists() && profileRoot.isDirectory) || profileRoot.mkdirs(),
        ) { "component metadata directory unavailable" }
    }

    fun list(): List<RegisteredComponent> = lock.withLock { readAll() }

    fun registryFingerprint(): String = lock.withLock { registryFingerprint(readAll()) }

    fun get(componentId: String, manifestFingerprint: String? = null): RegisteredComponent? =
        list().filter {
            it.manifest.id == componentId &&
                (manifestFingerprint == null || it.manifest.toJson().toString() == manifestFingerprint)
        }.singleOrNull()

    /** Registering replaces only the same id/version in this profile. */
    fun register(manifest: ComponentManifest, now: Long = clock()): RegisteredComponent = lock.withLock {
        require(manifest.profileId == profileId) { "manifest belongs to another profile" }
        val records = readAll()
        val maxGeneration = records.maxOfOrNull { it.metadata.generation } ?: 0L
        require(maxGeneration < Long.MAX_VALUE) { "component generation exhausted" }
        val existing = records.filterNot {
            it.manifest.id == manifest.id && it.manifest.version == manifest.version
        }
        val record = RegisteredComponent(
            manifest = manifest,
            metadata = ComponentMetadata(
                state = ComponentLifecycleState.DECLARED,
                generation = maxGeneration + 1,
                updatedAt = now,
            ),
        )
        writeAll(existing + record)
        record
    }

    /**
     * Atomic compare-and-set transition. On any serialization or filesystem
     * error the old metadata file remains authoritative and the exception is
     * propagated; no partial record is exposed.
     */
    internal fun transition(
        componentId: String,
        expectedGeneration: Long,
        next: ComponentLifecycleState,
        reasonCode: ComponentReasonCode? = null,
        remediation: String? = null,
        preflightFingerprint: String? = null,
        manifestFingerprint: String? = null,
        now: Long = clock(),
    ): RegisteredComponent? = lock.withLock {
        val records = readAll()
        val matches = records.withIndex().filter {
            it.value.manifest.id == componentId &&
                (manifestFingerprint == null || it.value.manifest.toJson().toString() == manifestFingerprint)
        }
        if (matches.size != 1) return null
        val index = matches.single().index
        val current = records[index]
        if (current.metadata.generation != expectedGeneration) return null
        ComponentLifecycle.requireTransition(current.metadata.state, next)
        validateRemediation(remediation)
        require(expectedGeneration < Long.MAX_VALUE) { "component generation exhausted" }
        if (next == ComponentLifecycleState.READY || next == ComponentLifecycleState.BLOCKED) {
            require(preflightFingerprint != null) { "preflight evidence is required" }
            require(manifestFingerprint != null) { "manifest preflight evidence is required" }
            require(preflightFingerprint == registryFingerprint(records)) {
                "preflight evidence is stale"
            }
            require(manifestFingerprint == current.manifest.toJson().toString()) {
                "manifest preflight evidence is stale"
            }
        }
        val updated = current.copy(
            metadata = current.metadata.copy(
                state = next,
                generation = expectedGeneration + 1,
                updatedAt = now,
                reasonCode = reasonCode?.value,
                remediation = remediation,
            ),
        )
        val nextRecords = records.toMutableList().also { it[index] = updated }
        writeAll(nextRecords)
        return updated
    }

    /**
     * Atomically applies a preflight result. The lifecycle path is validated as
     * DECLARED/FAILED/etc -> PREFLIGHTING -> READY/BLOCKED, but the two logical
     * transitions are persisted as one compare-and-set write so registry
     * changes cannot strand the record in PREFLIGHTING.
     */
    internal fun applyPreflight(
        componentId: String,
        expectedGeneration: Long,
        next: ComponentLifecycleState,
        reasonCode: ComponentReasonCode? = null,
        remediation: String? = null,
        preflightFingerprint: String,
        manifestFingerprint: String,
        now: Long = clock(),
    ): RegisteredComponent? = lock.withLock {
        require(next == ComponentLifecycleState.READY || next == ComponentLifecycleState.BLOCKED) {
            "preflight must resolve to ready or blocked"
        }
        val records = readAll()
        val matches = records.withIndex().filter {
            it.value.manifest.id == componentId &&
                it.value.manifest.toJson().toString() == manifestFingerprint
        }
        if (matches.size != 1) return null
        val index = matches.single().index
        val current = records[index]
        if (current.metadata.generation != expectedGeneration) return null
        if (preflightFingerprint != registryFingerprint(records)) return null
        if (manifestFingerprint != current.manifest.toJson().toString()) return null
        validateRemediation(remediation)

        val generation = if (current.metadata.state == ComponentLifecycleState.PREFLIGHTING) {
            ComponentLifecycle.requireTransition(current.metadata.state, next)
            require(expectedGeneration < Long.MAX_VALUE) { "component generation exhausted" }
            expectedGeneration + 1
        } else {
            ComponentLifecycle.requireTransition(current.metadata.state, ComponentLifecycleState.PREFLIGHTING)
            ComponentLifecycle.requireTransition(ComponentLifecycleState.PREFLIGHTING, next)
            require(expectedGeneration <= Long.MAX_VALUE - 2) { "component generation exhausted" }
            expectedGeneration + 2
        }
        val updated = current.copy(
            metadata = current.metadata.copy(
                state = next,
                generation = generation,
                updatedAt = now,
                reasonCode = reasonCode?.value,
                remediation = remediation,
            ),
        )
        val nextRecords = records.toMutableList().also { it[index] = updated }
        writeAll(nextRecords)
        updated
    }

    private fun readAll(): List<RegisteredComponent> {
        val baseFile = metadataFile.baseFile
        val backupFile = File("${baseFile.path}.bak")
        val stagedFile = File("${baseFile.path}.new")
        if (!baseFile.exists() && !backupFile.exists() && !stagedFile.exists()) return emptyList()
        var lastFailure: Exception? = null
        for (candidate in listOf(baseFile, backupFile, stagedFile).filter { it.exists() }) {
            try {
                val payload = candidate.inputStream().use { input -> decodeUtf8Strict(input.readBytes()) }
                requireNoDuplicateJsonKeys(payload)
                val root = JSONObject(payload)
                require(root.keys().asSequence().toSet() == setOf("schema_version", "profile_id", "components")) {
                    "metadata fields are invalid"
                }
                require(root.strictInt("schema_version") == METADATA_SCHEMA_VERSION) { "unsupported metadata schema" }
                require(root.getString("profile_id") == profileId) { "metadata profile mismatch" }
                val items = root.getJSONArray("components")
                return buildList(items.length()) {
                    for (index in 0 until items.length()) add(parseRecord(items.getJSONObject(index)))
                }
            } catch (error: Exception) {
                lastFailure = error
            }
        }
        throw IOException("component metadata is invalid", lastFailure)
    }

    private fun decodeUtf8Strict(bytes: ByteArray): String =
        StandardCharsets.UTF_8.newDecoder()
            .onMalformedInput(CodingErrorAction.REPORT)
            .onUnmappableCharacter(CodingErrorAction.REPORT)
            .decode(ByteBuffer.wrap(bytes))
            .toString()

    private fun writeAll(records: List<RegisteredComponent>) {
        val payload = JSONObject().apply {
            put("schema_version", METADATA_SCHEMA_VERSION)
            put("profile_id", profileId)
            put("components", JSONArray().apply { records.forEach { put(encodeRecord(it)) } })
        }.toString()
        val output = try {
            metadataFile.startWrite()
        } catch (error: Exception) {
            throw IOException("component metadata write failed", error)
        }
        try {
            output.write(payload.toByteArray(StandardCharsets.UTF_8))
            metadataFile.finishWrite(output)
        } catch (error: Exception) {
            metadataFile.failWrite(output)
            throw IOException("component metadata write failed", error)
        }
    }

    private fun encodeRecord(record: RegisteredComponent): JSONObject = JSONObject().apply {
        put("manifest", record.manifest.toJson())
        put("metadata", JSONObject().apply {
            put("state", record.metadata.state.value)
            put("generation", record.metadata.generation)
            put("updated_at", record.metadata.updatedAt)
            record.metadata.reasonCode?.let { put("reason_code", it) }
            record.metadata.remediation?.let { put("remediation", it) }
        })
    }

    private fun parseRecord(value: JSONObject): RegisteredComponent {
        require(value.keys().asSequence().toSet() == setOf("manifest", "metadata")) {
            "component record fields are invalid"
        }
        val manifestValue = value.getJSONObject("manifest")
        val allowedManifestKeys = setOf(
            "schema_version", "id", "version", "kind", "profile_id", "display_name",
            "description", "dependencies", "abi", "api_level", "libc",
            "toolchain_capabilities", "permissions", "network", "file_scopes",
            "secret_references",
        )
        require(manifestValue.keys().asSequence().all { it in allowedManifestKeys }) {
            "manifest contains unknown fields"
        }
        val requiredManifestKeys = setOf(
            "schema_version", "id", "version", "kind", "profile_id", "display_name",
        )
        require(requiredManifestKeys.all { key -> manifestValue.has(key) }) {
            "manifest required fields are missing"
        }
        val dependencies = if (manifestValue.has("dependencies")) {
            manifestValue.getJSONArray("dependencies")
        } else {
            JSONArray()
        }
        val scopes = if (manifestValue.has("file_scopes")) {
            manifestValue.getJSONArray("file_scopes")
        } else {
            JSONArray()
        }
        val networkValue = if (manifestValue.has("network")) {
            manifestValue.getJSONObject("network")
        } else {
            JSONObject()
        }
        require(networkValue.keys().asSequence().all { it in setOf("allowed_hosts", "allowed_ports", "tls_required") }) {
            "network contains unknown fields"
        }
        val manifest = ComponentManifest(
            schemaVersion = manifestValue.strictInt("schema_version"),
            id = manifestValue.getString("id"),
            version = manifestValue.getString("version"),
            kind = ComponentKind.fromValue(manifestValue.getString("kind")),
            profileId = manifestValue.getString("profile_id"),
            displayName = manifestValue.getString("display_name"),
            description = if (manifestValue.has("description")) manifestValue.getString("description") else null,
            dependencies = buildList {
                for (index in 0 until dependencies.length()) {
                    val dependency = dependencies.getJSONObject(index)
                    require(
                        dependency.keys().asSequence().toSet() == setOf("id") ||
                            dependency.keys().asSequence().toSet() == setOf("id", "version")
                    ) { "dependency fields are invalid" }
                    add(
                        ComponentDependency(
                            dependency.getString("id"),
                            if (dependency.has("version")) dependency.getString("version") else null,
                        ),
                    )
                }
            },
            abi = manifestValue.stringSet("abi"),
            apiLevel = if (manifestValue.has("api_level")) manifestValue.strictInt("api_level") else null,
            libc = manifestValue.stringSet("libc"),
            toolchainCapabilities = manifestValue.stringSet("toolchain_capabilities"),
            permissions = manifestValue.stringSet("permissions"),
            network = NetworkContract(
                allowedHosts = networkValue.stringSet("allowed_hosts"),
                allowedPorts = networkValue.intSet("allowed_ports"),
                tlsRequired = if (networkValue.has("tls_required")) networkValue.strictBoolean("tls_required") else true,
            ),
            fileScopes = buildList {
                for (index in 0 until scopes.length()) {
                    val scope = scopes.getJSONObject(index)
                    require(scope.keys().asSequence().toSet() == setOf("path", "read", "write")) {
                        "file scope fields are invalid"
                    }
                    add(
                        FileScope(
                            scope.getString("path"),
                            scope.strictBoolean("read"),
                            scope.strictBoolean("write"),
                        )
                    )
                }
            },
            secretReferences = manifestValue.stringSet("secret_references"),
        )
        require(manifest.profileId == profileId) { "metadata profile mismatch" }
        val metadataValue = value.getJSONObject("metadata")
        require(
            metadataValue.keys().asSequence().all {
                it in setOf("state", "generation", "updated_at", "reason_code", "remediation")
            }
        ) { "metadata contains unknown fields" }
        val reasonCode = if (metadataValue.has("reason_code")) {
            val value = metadataValue.getString("reason_code")
            require(
                value == ComponentReasonCode.UNKNOWN.value ||
                    ComponentReasonCode.fromValue(value) != ComponentReasonCode.UNKNOWN
            ) { "metadata reason code is invalid" }
            value
        } else {
            null
        }
        val remediation = if (metadataValue.has("remediation")) metadataValue.getString("remediation") else null
        validateRemediation(remediation)
        return RegisteredComponent(
            manifest = manifest,
            metadata = ComponentMetadata(
                state = ComponentLifecycleState.fromValue(metadataValue.getString("state")),
                generation = metadataValue.strictLong("generation"),
                updatedAt = metadataValue.strictLong("updated_at"),
                reasonCode = reasonCode,
                remediation = remediation,
            ),
        )
    }

    companion object {
        private const val METADATA_FILE = "components.json"
        private const val METADATA_SCHEMA_VERSION = 1
        private val PROFILE_PATTERN = Regex("[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}")

        private fun registryFingerprint(records: List<RegisteredComponent>): String {
            val canonical = records
                .sortedWith(compareBy({ it.manifest.id }, { it.manifest.version }))
                .joinToString("\u0000") { it.manifest.toJson().toString() }
            return MessageDigest.getInstance("SHA-256")
                .digest(canonical.toByteArray(StandardCharsets.UTF_8))
                .joinToString("") { "%02x".format(it) }
        }

        private fun JSONObject.strictBoolean(name: String): Boolean =
            get(name).let { value ->
                require(value is Boolean) { "$name must be a boolean" }
                value
            }

        private fun JSONObject.strictInt(name: String): Int = strictInt(get(name), name)

        private fun JSONObject.strictLong(name: String): Long =
            get(name).let { value ->
                when (value) {
                    is Int -> value.toLong()
                    is Long -> value
                    else -> error("$name must be an integer")
                }
            }

        private fun JSONArray.strictInt(index: Int): Int = strictInt(get(index), "[$index]")

        private fun strictInt(value: Any?, label: String): Int = when (value) {
            is Int -> value
            is Long -> {
                require(value in Int.MIN_VALUE.toLong()..Int.MAX_VALUE.toLong()) {
                    "$label is out of range"
                }
                value.toInt()
            }
            else -> error("$label must be an integer")
        }

        private fun JSONObject.stringSet(name: String): Set<String> {
            val values = if (has(name)) getJSONArray(name) else return emptySet()
            val result = buildList(values.length()) { for (index in 0 until values.length()) add(values.getString(index)) }
            require(result.size == result.toSet().size) { "$name contains duplicate values" }
            return result.toSet()
        }

        private fun JSONObject.intSet(name: String): Set<Int> {
            val values = if (has(name)) getJSONArray(name) else return emptySet()
            val result = buildList(values.length()) { for (index in 0 until values.length()) add(values.strictInt(index)) }
            require(result.size == result.toSet().size) { "$name contains duplicate values" }
            return result.toSet()
        }
    }
}
