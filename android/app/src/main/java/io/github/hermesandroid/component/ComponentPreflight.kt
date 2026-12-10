package io.github.hermesandroid.component

import android.system.ErrnoException
import android.system.Os
import android.system.OsConstants
import java.util.Collections

internal const val MAX_COMPONENT_DIAGNOSTICS = 64

/**
 * Stable, machine-readable reasons. These values are part of the diagnostics
 * contract and must not contain user input, paths, credentials, or exceptions.
 */
enum class ComponentReasonCode(val value: String) {
    INVALID_MANIFEST("invalid_manifest"),
    PROFILE_MISMATCH("profile_mismatch"),
    MISSING_DEPENDENCY("missing_dependency"),
    VERSION_CONFLICT("version_conflict"),
    DEPENDENCY_CYCLE("dependency_cycle"),
    ABI_UNSUPPORTED("abi_unsupported"),
    API_LEVEL_UNSUPPORTED("api_level_unsupported"),
    LIBC_UNSUPPORTED("libc_unsupported"),
    TOOLCHAIN_CAPABILITY_MISSING("toolchain_capability_missing"),
    PERMISSION_UNAVAILABLE("permission_unavailable"),
    NETWORK_HOST_UNALLOWED("network_host_unallowed"),
    NETWORK_PORT_UNALLOWED("network_port_unallowed"),
    TLS_REQUIRED("tls_required"),
    FILE_SCOPE_INVALID("file_scope_invalid"),
    SECRET_MUST_BE_REFERENCE("secret_must_be_reference"),
    PATH_OUTSIDE_APP_PRIVATE("path_outside_app_private"),
    PATH_TRAVERSAL("path_traversal"),
    SYMLINK_REJECTED("symlink_rejected"),
    STALE_REVISION("stale_revision"),
    METADATA_WRITE_FAILED("metadata_write_failed"),
    UNKNOWN("unknown"),
    ;

    companion object {
        fun fromValue(value: String): ComponentReasonCode =
            entries.firstOrNull { it.value == value } ?: UNKNOWN
    }
}

data class ComponentDiagnostic(
    val code: ComponentReasonCode,
    val componentId: String? = null,
    val dependencyId: String? = null,
    val remediation: String,
) {
    init {
        validateRemediation(remediation)
    }
}

class ComponentPreflightResult(
    val supported: Boolean,
    diagnostics: List<ComponentDiagnostic>,
    val componentId: String? = null,
    val profileId: String? = null,
    val registryFingerprint: String? = null,
    val manifestFingerprint: String? = null,
) {
    private val diagnosticsSnapshot = Collections.unmodifiableList(diagnostics.toList())

    val diagnostics: List<ComponentDiagnostic> get() = diagnosticsSnapshot

    init {
        require(diagnostics.size <= MAX_COMPONENT_DIAGNOSTICS) {
            "diagnostics must be bounded"
        }
        require(supported == diagnosticsSnapshot.isEmpty()) {
            "supported must be equivalent to an empty diagnostics list"
        }
    }

    val reasonCodes: Set<ComponentReasonCode> get() = diagnostics.map { it.code }.toSet()

    fun copy(
        supported: Boolean = this.supported,
        diagnostics: List<ComponentDiagnostic> = this.diagnostics,
        componentId: String? = this.componentId,
        profileId: String? = this.profileId,
        registryFingerprint: String? = this.registryFingerprint,
        manifestFingerprint: String? = this.manifestFingerprint,
    ): ComponentPreflightResult = ComponentPreflightResult(
        supported,
        diagnostics,
        componentId,
        profileId,
        registryFingerprint,
        manifestFingerprint,
    )

    companion object {
        fun pass(): ComponentPreflightResult = ComponentPreflightResult(true, emptyList())
    }
}

/**
 * Capability snapshot supplied by the Issue #5 boundary. This class is only a
 * value contract; it performs no probing or toolchain changes.
 */
class CapabilitySnapshot(
    val profileId: String,
    abi: Set<String>,
    val apiLevel: Int,
    libc: Set<String>,
    toolchainCapabilities: Set<String>,
    permissions: Set<String>,
    networkHosts: Set<String>,
    networkPorts: Set<Int>,
    val tlsAvailable: Boolean,
    val appPrivateRoot: String,
) {
    private val abiSnapshot = Collections.unmodifiableSet(abi.toSet())
    private val libcSnapshot = Collections.unmodifiableSet(libc.toSet())
    private val toolchainCapabilitySnapshot = Collections.unmodifiableSet(toolchainCapabilities.toSet())
    private val permissionSnapshot = Collections.unmodifiableSet(permissions.toSet())
    private val networkHostSnapshot = Collections.unmodifiableSet(networkHosts.toSet())
    private val networkPortSnapshot = Collections.unmodifiableSet(networkPorts.toSet())

    val abi: Set<String> get() = abiSnapshot
    val libc: Set<String> get() = libcSnapshot
    val toolchainCapabilities: Set<String> get() = toolchainCapabilitySnapshot
    val permissions: Set<String> get() = permissionSnapshot
    val networkHosts: Set<String> get() = networkHostSnapshot
    val networkPorts: Set<Int> get() = networkPortSnapshot

    init {
        require(profileId.isNotBlank()) { "profileId must not be blank" }
        require(apiLevel >= 1) { "apiLevel must be positive" }
        require(appPrivateRoot.isNotBlank()) { "appPrivateRoot must not be blank" }
        require(java.io.File(appPrivateRoot).isAbsolute) { "appPrivateRoot must be absolute" }
    }
}

class ComponentPreflight {
    fun check(
        manifest: ComponentManifest,
        snapshot: CapabilitySnapshot,
        registered: Collection<ComponentManifest> = emptyList(),
    ): ComponentPreflightResult {
        val diagnostics = mutableListOf<ComponentDiagnostic>()
        if (manifest.profileId != snapshot.profileId) {
            diagnostics += ComponentDiagnostic(
                code = ComponentReasonCode.PROFILE_MISMATCH,
                componentId = manifest.id,
                remediation = "Use a capability snapshot belonging to the component profile.",
            )
        }
        if (manifest.abi.isNotEmpty() && manifest.abi.intersect(snapshot.abi).isEmpty()) {
            diagnostics += ComponentDiagnostic(
                code = ComponentReasonCode.ABI_UNSUPPORTED,
                componentId = manifest.id,
                remediation = "Use a component build matching one of the available ABIs.",
            )
        }
        if (manifest.apiLevel != null && snapshot.apiLevel < manifest.apiLevel) {
            diagnostics += ComponentDiagnostic(
                code = ComponentReasonCode.API_LEVEL_UNSUPPORTED,
                componentId = manifest.id,
                remediation = "Use a device/API level meeting the manifest minimum.",
            )
        }
        if (manifest.libc.isNotEmpty() && !manifest.libc.all { it in snapshot.libc }) {
            diagnostics += ComponentDiagnostic(
                code = ComponentReasonCode.LIBC_UNSUPPORTED,
                componentId = manifest.id,
                remediation = "Use a component compatible with the available libc contract.",
            )
        }
        val missingCapabilities = manifest.toolchainCapabilities - snapshot.toolchainCapabilities
        if (missingCapabilities.isNotEmpty()) {
            diagnostics += ComponentDiagnostic(
                code = ComponentReasonCode.TOOLCHAIN_CAPABILITY_MISSING,
                componentId = manifest.id,
                remediation = "Provide the declared toolchain capabilities required by this component.",
            )
        }
        val missingPermissions = manifest.permissions - snapshot.permissions
        if (missingPermissions.isNotEmpty()) {
            diagnostics += ComponentDiagnostic(
                code = ComponentReasonCode.PERMISSION_UNAVAILABLE,
                componentId = manifest.id,
                remediation = "Use a component requiring only available permissions.",
            )
        }
        val missingHosts = manifest.network.allowedHosts - snapshot.networkHosts
        if (missingHosts.isNotEmpty()) {
            diagnostics += ComponentDiagnostic(
                code = ComponentReasonCode.NETWORK_HOST_UNALLOWED,
                componentId = manifest.id,
                remediation = "Allow the declared hosts through the Issue #5 capability boundary.",
            )
        }
        val missingPorts = manifest.network.allowedPorts - snapshot.networkPorts
        if (missingPorts.isNotEmpty()) {
            diagnostics += ComponentDiagnostic(
                code = ComponentReasonCode.NETWORK_PORT_UNALLOWED,
                componentId = manifest.id,
                remediation = "Allow the declared ports through the Issue #5 capability boundary.",
            )
        }
        if (manifest.network.tlsRequired &&
            (manifest.network.allowedHosts.isNotEmpty() || manifest.network.allowedPorts.isNotEmpty()) &&
            !snapshot.tlsAvailable
        ) {
            diagnostics += ComponentDiagnostic(
                code = ComponentReasonCode.TLS_REQUIRED,
                componentId = manifest.id,
                remediation = "Use a TLS-capable network boundary or declare a TLS-compatible component.",
            )
        }
        for (scope in manifest.fileScopes) {
            val scopePath = java.io.File(snapshot.appPrivateRoot, scope.relativePath).path
            val pathDiagnostic = ComponentPathPolicy.rejectTraversalOrSymlink(
                snapshot.appPrivateRoot,
                scopePath,
            )
            if (!scope.isSafe() || pathDiagnostic != null) {
                diagnostics += pathDiagnostic ?: ComponentDiagnostic(
                    code = ComponentReasonCode.FILE_SCOPE_INVALID,
                    componentId = manifest.id,
                    remediation = "Declare relative file scopes only; traversal and absolute paths are rejected.",
                )
            }
        }
        val registeredForProfile = registered.filter { it.profileId == manifest.profileId }
        val relevantIds = mutableSetOf<String>()
        val traversedComponents = mutableSetOf<Pair<String, String>>()
        fun collectDependencies(component: ComponentManifest) {
            if (!traversedComponents.add(component.id to component.version)) return
            relevantIds += component.id
            component.dependencies.forEach { dependency ->
                val candidates = registeredForProfile
                    .filter { it.id == dependency.id }
                    .sortedBy { it.version }
                val matchingCandidates = if (dependency.versionConstraint == null) {
                    candidates
                } else {
                    candidates.filter {
                        VersionConstraint.matches(dependency.versionConstraint, it.version)
                    }
                }
                // Traverse every matching version, or every candidate when the
                // constraint is unsatisfied, solely to report full diagnostics.
                // ComponentDependencyChecks remains authoritative for resolution.
                (matchingCandidates.ifEmpty { candidates }).forEach(::collectDependencies)
            }
        }
        collectDependencies(manifest)
        val dependencyReasonCodes = setOf(
            ComponentReasonCode.MISSING_DEPENDENCY,
            ComponentReasonCode.VERSION_CONFLICT,
            ComponentReasonCode.DEPENDENCY_CYCLE,
        )
        for (dependency in registeredForProfile.filter { it.id in relevantIds && it.id != manifest.id }) {
            diagnostics += check(dependency, snapshot)
                .diagnostics
                .filterNot { it.code in dependencyReasonCodes }
        }
        diagnostics += ComponentDependencyChecks.validate(
            registeredForProfile.filterNot {
                it.id == manifest.id && it.version == manifest.version
            } + manifest,
        ).filter { diagnostic ->
            diagnostic.componentId in relevantIds
        }
        val distinctDiagnostics = diagnostics.distinct()
        val boundedDiagnostics = if (distinctDiagnostics.size <= MAX_COMPONENT_DIAGNOSTICS) {
            distinctDiagnostics
        } else {
            distinctDiagnostics.take(MAX_COMPONENT_DIAGNOSTICS - 1) + ComponentDiagnostic(
                code = ComponentReasonCode.UNKNOWN,
                componentId = manifest.id,
                remediation = "Additional preflight diagnostics were omitted due to the contract limit.",
            )
        }
        return ComponentPreflightResult(
            supported = boundedDiagnostics.isEmpty(),
            diagnostics = boundedDiagnostics,
            componentId = manifest.id,
            profileId = manifest.profileId,
            manifestFingerprint = manifest.toJson().toString(),
        )
    }
}

/** Canonical app-private path contract; no filesystem mutation is performed. */
object ComponentPathPolicy {
    fun canonicalAppPrivatePath(appPrivateRoot: String, candidate: String): String? {
        val root = java.io.File(appPrivateRoot).canonicalFile
        val path = java.io.File(candidate).canonicalFile
        val rootPath = root.path.trimEnd(java.io.File.separatorChar) + java.io.File.separator
        return if (path.path == root.path || path.path.startsWith(rootPath)) path.path else null
    }

    fun rejectTraversalOrSymlink(appPrivateRoot: String, candidate: String): ComponentDiagnostic? {
        val raw = candidate.replace('\\', '/')
        if (raw.split('/').any { it == ".." }) {
            return ComponentDiagnostic(
                code = ComponentReasonCode.PATH_TRAVERSAL,
                remediation = "Use a relative path without traversal segments.",
            )
        }
        val root = java.io.File(appPrivateRoot).absoluteFile
        val absolute = java.io.File(candidate).absoluteFile
        val rootPath = root.path.trimEnd(java.io.File.separatorChar)
        val candidatePath = absolute.path
        val prefix = "$rootPath${java.io.File.separator}"
        if (candidatePath != rootPath && !candidatePath.startsWith(prefix)) {
            return ComponentDiagnostic(
                code = ComponentReasonCode.PATH_OUTSIDE_APP_PRIVATE,
                remediation = "Use a canonical path below the profile app-private root.",
            )
        }
        if (isSymlink(root)) {
            return ComponentDiagnostic(
                code = ComponentReasonCode.SYMLINK_REJECTED,
                remediation = "Use a regular app-private path; symlinks are not accepted.",
            )
        }
        val relative = candidatePath.removePrefix(rootPath).trimStart(java.io.File.separatorChar)
        var current = root
        for (segment in relative.split(java.io.File.separatorChar).filter { it.isNotEmpty() }) {
            current = java.io.File(current, segment)
            if (isSymlink(current)) {
                return ComponentDiagnostic(
                    code = ComponentReasonCode.SYMLINK_REJECTED,
                    remediation = "Use a regular app-private path; symlinks are not accepted.",
                )
            }
        }
        val canonical = canonicalAppPrivatePath(appPrivateRoot, candidate)
            ?: return ComponentDiagnostic(
                code = ComponentReasonCode.PATH_OUTSIDE_APP_PRIVATE,
                remediation = "Use a canonical path below the profile app-private root.",
            )
        return null
    }

    private fun isSymlink(file: java.io.File): Boolean = try {
        OsConstants.S_ISLNK(Os.lstat(file.absolutePath).st_mode)
    } catch (error: ErrnoException) {
        error.errno != OsConstants.ENOENT
    }
}
