package io.github.hermesandroid.component

import android.content.Context
import android.util.AtomicFile
import java.io.File
import java.io.IOException
import java.nio.charset.StandardCharsets
import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.withLock
import org.json.JSONArray
import org.json.JSONObject

/**
 * Profile-scoped metadata store. The store never downloads, extracts, launches,
 * or activates a component. A staged JSON document is atomically replaced only
 * after all records validate and the requested transition matches its revision.
 */
class ComponentStore(
    context: Context,
    private val profileId: String,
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
        require(
            (profileRoot.exists() && profileRoot.isDirectory) || profileRoot.mkdirs(),
        ) { "component metadata directory unavailable" }
    }

    fun list(): List<RegisteredComponent> = lock.withLock { readAll() }

    fun get(componentId: String): RegisteredComponent? =
        list().firstOrNull { it.manifest.id == componentId }

    /** Registering replaces only the same id/version in this profile. */
    fun register(manifest: ComponentManifest, now: Long = clock()): RegisteredComponent = lock.withLock {
        require(manifest.profileId == profileId) { "manifest belongs to another profile" }
        val existing = readAll().filterNot { it.manifest.id == manifest.id }
        val record = RegisteredComponent(
            manifest = manifest,
            metadata = ComponentMetadata(
                state = ComponentLifecycleState.DECLARED,
                generation = (readAll().maxOfOrNull { it.metadata.generation } ?: 0L) + 1,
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
    fun transition(
        componentId: String,
        expectedGeneration: Long,
        next: ComponentLifecycleState,
        reasonCode: ComponentReasonCode? = null,
        remediation: String? = null,
        now: Long = clock(),
    ): RegisteredComponent? = lock.withLock {
        val records = readAll()
        val index = records.indexOfFirst { it.manifest.id == componentId }
        if (index < 0) return null
        val current = records[index]
        if (current.metadata.generation != expectedGeneration) return null
        ComponentLifecycle.requireTransition(current.metadata.state, next)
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

    private fun readAll(): List<RegisteredComponent> {
        if (!metadataFile.baseFile.exists() && !File("${metadataFile.baseFile.path}.bak").exists()) return emptyList()
        return try {
            val root = metadataFile.openRead().use { input ->
                JSONObject(String(input.readBytes(), StandardCharsets.UTF_8))
            }
            require(root.optInt("schema_version") == METADATA_SCHEMA_VERSION) { "unsupported metadata schema" }
            require(root.optString("profile_id") == profileId) { "metadata profile mismatch" }
            val items = root.getJSONArray("components")
            buildList(items.length()) {
                for (index in 0 until items.length()) add(parseRecord(items.getJSONObject(index)))
            }
        } catch (error: Exception) {
            throw IOException("component metadata is invalid", error)
        }
    }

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
        val manifestValue = value.getJSONObject("manifest")
        val dependencies = manifestValue.optJSONArray("dependencies") ?: JSONArray()
        val scopes = manifestValue.optJSONArray("file_scopes") ?: JSONArray()
        val networkValue = manifestValue.optJSONObject("network") ?: JSONObject()
        val manifest = ComponentManifest(
            schemaVersion = manifestValue.getInt("schema_version"),
            id = manifestValue.getString("id"),
            version = manifestValue.getString("version"),
            kind = ComponentKind.fromValue(manifestValue.getString("kind")),
            profileId = manifestValue.getString("profile_id"),
            displayName = manifestValue.getString("display_name"),
            description = manifestValue.optString("description").takeIf { it.isNotEmpty() },
            dependencies = buildList {
                for (index in 0 until dependencies.length()) {
                    val dependency = dependencies.getJSONObject(index)
                    add(ComponentDependency(dependency.getString("id"), dependency.optString("version").takeIf { it.isNotEmpty() }))
                }
            },
            abi = manifestValue.stringSet("abi"),
            apiLevel = manifestValue.optInt("api_level").takeIf { manifestValue.has("api_level") },
            libc = manifestValue.stringSet("libc"),
            toolchainCapabilities = manifestValue.stringSet("toolchain_capabilities"),
            permissions = manifestValue.stringSet("permissions"),
            network = NetworkContract(
                allowedHosts = networkValue.stringSet("allowed_hosts"),
                allowedPorts = networkValue.intSet("allowed_ports"),
                tlsRequired = networkValue.optBoolean("tls_required", true),
            ),
            fileScopes = buildList {
                for (index in 0 until scopes.length()) {
                    val scope = scopes.getJSONObject(index)
                    add(FileScope(scope.getString("path"), scope.optBoolean("read"), scope.optBoolean("write")))
                }
            },
            secretReferences = manifestValue.stringSet("secret_references"),
        )
        require(manifest.profileId == profileId) { "metadata profile mismatch" }
        val metadataValue = value.getJSONObject("metadata")
        return RegisteredComponent(
            manifest = manifest,
            metadata = ComponentMetadata(
                state = ComponentLifecycleState.fromValue(metadataValue.getString("state")),
                generation = metadataValue.getLong("generation"),
                updatedAt = metadataValue.getLong("updated_at"),
                reasonCode = metadataValue.optString("reason_code").takeIf { it.isNotEmpty() },
                remediation = metadataValue.optString("remediation").takeIf { it.isNotEmpty() },
            ),
        )
    }

    companion object {
        private const val METADATA_FILE = "components.json"
        private const val METADATA_SCHEMA_VERSION = 1
        private val PROFILE_PATTERN = Regex("[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}")

        private fun JSONObject.stringSet(name: String): Set<String> {
            val values = optJSONArray(name) ?: return emptySet()
            return buildSet(values.length()) { for (index in 0 until values.length()) add(values.getString(index)) }
        }

        private fun JSONObject.intSet(name: String): Set<Int> {
            val values = optJSONArray(name) ?: return emptySet()
            return buildSet(values.length()) { for (index in 0 until values.length()) add(values.getInt(index)) }
        }
    }
}
