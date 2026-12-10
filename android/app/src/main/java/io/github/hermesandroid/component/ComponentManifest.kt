package io.github.hermesandroid.component

import org.json.JSONArray
import org.json.JSONObject
import java.util.Collections

/** Supported metadata-only component kinds for the Issue #8 foundation. */
enum class ComponentKind(val value: String) {
    SKILL("skill"),
    PLUGIN("plugin"),
    MCP("mcp"),
    PROVIDER("provider"),
    ;

    companion object {
        fun fromValue(value: String): ComponentKind =
            entries.firstOrNull { it.value == value }
                ?: error("unknown component kind: $value")
    }
}

data class ComponentDependency(
    val id: String,
    val versionConstraint: String? = null,
) {
    init {
        require(versionConstraint == null || versionConstraint.isNotBlank()) {
            "dependency version constraint must not be blank"
        }
        require(versionConstraint == null || versionConstraint.length <= 64) {
            "dependency version constraint is too long"
        }
        versionConstraint?.let { requireNonSensitiveManifestText(it, "dependency version constraint") }
    }
}

class ComponentManifest(
    val schemaVersion: Int,
    val id: String,
    val version: String,
    val kind: ComponentKind,
    val profileId: String,
    val displayName: String,
    val description: String? = null,
    dependencies: List<ComponentDependency> = emptyList(),
    abi: Set<String> = emptySet(),
    val apiLevel: Int? = null,
    libc: Set<String> = emptySet(),
    toolchainCapabilities: Set<String> = emptySet(),
    permissions: Set<String> = emptySet(),
    network: NetworkContract = NetworkContract(),
    fileScopes: List<FileScope> = emptyList(),
    secretReferences: Set<String> = emptySet(),
) {
    private val dependencySnapshot = Collections.unmodifiableList(dependencies.toList())
    private val abiSnapshot = Collections.unmodifiableSet(abi.toSet())
    private val libcSnapshot = Collections.unmodifiableSet(libc.toSet())
    private val toolchainCapabilitySnapshot = Collections.unmodifiableSet(toolchainCapabilities.toSet())
    private val permissionSnapshot = Collections.unmodifiableSet(permissions.toSet())
    private val fileScopeSnapshot = Collections.unmodifiableList(fileScopes.toList())
    private val secretReferenceSnapshot = Collections.unmodifiableSet(secretReferences.toSet())

    val dependencies: List<ComponentDependency> get() = dependencySnapshot
    val abi: Set<String> get() = abiSnapshot
    val libc: Set<String> get() = libcSnapshot
    val toolchainCapabilities: Set<String> get() = toolchainCapabilitySnapshot
    val permissions: Set<String> get() = permissionSnapshot
    val network: NetworkContract = network
    val fileScopes: List<FileScope> get() = fileScopeSnapshot
    val secretReferences: Set<String> get() = secretReferenceSnapshot

    init {
        require(schemaVersion == CURRENT_SCHEMA_VERSION) { "unsupported component schema version: $schemaVersion" }
        require(ID_PATTERN.matches(id)) { "invalid component id" }
        require(version.length <= MAX_VERSION_LENGTH && VERSION_PATTERN.matches(version)) {
            "invalid or unbounded component version"
        }
        require(profileId.isNotBlank() && PROFILE_PATTERN.matches(profileId)) { "invalid profile id" }
        require(displayName.isNotBlank() && displayName.length <= MAX_DISPLAY_NAME) {
            "displayName must be non-blank and bounded"
        }
        require(!displayName.contains('\n') && !displayName.contains('\r')) {
            "displayName must be single-line"
        }
        require(!containsSensitiveText(displayName)) {
            "displayName must not contain secret material"
        }
        require(description == null || description.length <= MAX_DESCRIPTION) { "description is too long" }
        require(description == null || !containsSensitiveText(description)) {
            "description must not contain secret material"
        }
        require(apiLevel == null || apiLevel >= 1) { "apiLevel must be positive" }
        require(dependencies.all { ID_PATTERN.matches(it.id) }) { "invalid dependency id" }

        require(abi.all { it.length in 1..MAX_CAPABILITY_LENGTH && !containsSensitiveText(it) }) {
            "ABI name is invalid"
        }
        require(libc.all { it.length in 1..MAX_CAPABILITY_LENGTH && !containsSensitiveText(it) }) {
            "libc name is invalid"
        }
        require(toolchainCapabilities.all { it.length in 1..MAX_CAPABILITY_LENGTH }) {
            "toolchain capability is too long"
        }
        require(toolchainCapabilities.none(::containsSensitiveText)) {
            "toolchain capability contains secret material"
        }
        require(permissions.all { it.length in 1..MAX_CAPABILITY_LENGTH && !containsSensitiveText(it) }) {
            "permission name is invalid"
        }
        require(secretReferences.all { SECRET_REFERENCE_PATTERN.matches(it) }) {
            "secret references must use the secret-ref: namespace"
        }
        require(fileScopes.all { it.isSafe() }) { "file scope is outside the app-private contract" }
    }

    fun toJson(): JSONObject = JSONObject().apply {
        put("schema_version", schemaVersion)
        put("id", id)
        put("version", version)
        put("kind", kind.value)
        put("profile_id", profileId)
        put("display_name", displayName)
        description?.let { put("description", it) }
        put("dependencies", JSONArray().apply {
            dependencies.forEach { dependency ->
                put(JSONObject().apply {
                    put("id", dependency.id)
                    dependency.versionConstraint?.let { put("version", it) }
                })
            }
        })
        put("abi", JSONArray(abi.sorted()))
        apiLevel?.let { put("api_level", it) }
        put("libc", JSONArray(libc.sorted()))
        put("toolchain_capabilities", JSONArray(toolchainCapabilities.sorted()))
        put("permissions", JSONArray(permissions.sorted()))
        put("network", network.toJson())
        put("file_scopes", JSONArray().apply { fileScopes.forEach { put(it.toJson()) } })
        put("secret_references", JSONArray(secretReferences.sorted()))
    }

    companion object {
        const val CURRENT_SCHEMA_VERSION = 1
        private const val MAX_DISPLAY_NAME = 120
        private const val MAX_DESCRIPTION = 2000
        private const val MAX_CAPABILITY_LENGTH = 128
        private const val MAX_VERSION_LENGTH = 64
        private val ID_PATTERN = Regex("[a-z0-9][a-z0-9._-]{0,63}")
        private val PROFILE_PATTERN = Regex("[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}")
        private val VERSION_PATTERN = Regex("[0-9]+\\.[0-9]+\\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?")
        private val SECRET_REFERENCE_PATTERN = Regex("secret-ref:[a-zA-Z0-9][a-zA-Z0-9._/-]{0,127}")
    }
}

class NetworkContract(
    allowedHosts: Set<String> = emptySet(),
    allowedPorts: Set<Int> = emptySet(),
    val tlsRequired: Boolean = true,
) {
    private val allowedHostSnapshot = Collections.unmodifiableSet(allowedHosts.toSet())
    private val allowedPortSnapshot = Collections.unmodifiableSet(allowedPorts.toSet())

    val allowedHosts: Set<String> get() = allowedHostSnapshot
    val allowedPorts: Set<Int> get() = allowedPortSnapshot

    init {
        require(
            allowedHosts.all {
                it.isNotBlank() && it.length <= 253 && !it.contains('/') && !it.contains('\\') &&
                    !containsSensitiveText(it)
            },
        ) {
            "network hosts must be host names, not paths"
        }
        require(allowedPorts.all { it in 1..65535 }) { "network port out of range" }
    }

    fun toJson(): JSONObject = JSONObject().apply {
        put("allowed_hosts", JSONArray(allowedHosts.sorted()))
        put("allowed_ports", JSONArray(allowedPorts.sorted()))
        put("tls_required", tlsRequired)
    }
}

data class FileScope(
    val relativePath: String,
    val read: Boolean = false,
    val write: Boolean = false,
) {
    fun isSafe(): Boolean {
        if (relativePath.isBlank() || relativePath.startsWith('/') || relativePath.startsWith('\\')) return false
        if (relativePath.contains(':') || relativePath.contains('\\')) return false
        if (containsSensitiveText(relativePath)) return false
        val segments = relativePath.replace('\\', '/').split('/')
        return segments.none { it.isEmpty() || it == "." || it == ".." } && (read || write)
    }

    fun toJson(): JSONObject = JSONObject().apply {
        put("path", relativePath)
        put("read", read)
        put("write", write)
    }
}

/** A manifest plus its current metadata, retained separately from executable content. */
data class RegisteredComponent(
    val manifest: ComponentManifest,
    val metadata: ComponentMetadata,
)

/** Dependency graph checks intentionally do not fetch or install anything. */
object ComponentDependencyChecks {
    fun validate(components: Collection<ComponentManifest>): List<ComponentDiagnostic> {
        val result = mutableListOf<ComponentDiagnostic>()
        val byId = components.groupBy { it.id }
        components.groupBy { it.id }.filterValues { it.size > 1 }.keys.forEach { id ->
            result += ComponentDiagnostic(
                code = ComponentReasonCode.VERSION_CONFLICT,
                componentId = id,
                remediation = "Keep exactly one version of the component in this profile.",
            )
        }
        for (component in components.distinctBy { it.id to it.version }) {
            component.dependencies.groupBy { it.id }.filterValues { it.size > 1 }.keys.forEach { dependencyId ->
                result += ComponentDiagnostic(
                    code = ComponentReasonCode.VERSION_CONFLICT,
                    componentId = component.id,
                    dependencyId = dependencyId,
                    remediation = "Declare each dependency ID once in this component profile.",
                )
            }
            for (dependency in component.dependencies) {
                val candidates = byId[dependency.id].orEmpty().sortedBy { it.version }
                val target = if (dependency.versionConstraint == null) {
                    candidates.firstOrNull()
                } else {
                    candidates.firstOrNull {
                        VersionConstraint.matches(dependency.versionConstraint, it.version)
                    }
                }
                if (target == null) {
                    result += ComponentDiagnostic(
                        code = if (candidates.isEmpty()) {
                            ComponentReasonCode.MISSING_DEPENDENCY
                        } else {
                            ComponentReasonCode.VERSION_CONFLICT
                        },
                        componentId = component.id,
                        dependencyId = dependency.id,
                        remediation = if (candidates.isEmpty()) {
                            "Register the dependency in the same profile before preflight."
                        } else {
                            "Select a dependency version satisfying the declared constraint."
                        },
                    )
                }
            }
        }
        val visiting = mutableSetOf<String>()
        val visited = mutableSetOf<String>()
        fun visit(id: String) {
            if (id in visiting) {
                result += ComponentDiagnostic(
                    code = ComponentReasonCode.DEPENDENCY_CYCLE,
                    componentId = id,
                    remediation = "Remove the dependency cycle before preflight.",
                )
                return
            }
            if (id in visited) return
            val component = byId[id].orEmpty().sortedBy { it.version }.firstOrNull() ?: return
            visited += id
            visiting += id
            component.dependencies.forEach { visit(it.id) }
            visiting -= id
        }
        components.forEach { visit(it.id) }
        return result.distinct()
    }
}

internal object VersionConstraint {
    fun matches(constraint: String, version: String): Boolean {
        val clean = constraint.trim()
        if (clean == "*" || clean == version) return true
        val prefix = clean.removeSuffix(".*")
        return clean.endsWith(".*") && (version == prefix || version.startsWith("$prefix."))
    }
}
