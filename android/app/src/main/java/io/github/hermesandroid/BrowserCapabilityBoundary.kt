package io.github.hermesandroid

import org.json.JSONArray
import org.json.JSONObject
import java.util.Collections
import java.util.concurrent.CopyOnWriteArrayList

/** The three browser capability classes are intentionally not interchangeable. */
enum class BrowserCapabilityKind {
    WEBVIEW,
    BROWSER_AUTOMATION,
    COMPUTER_USE,
}

enum class BrowserCapabilityState {
    SUPPORTED,
    UNAVAILABLE,
    UNSUPPORTED,
}

/** Stable reason values for browser preflight and diagnostic results. */
enum class BrowserCapabilityReasonCode(val value: String) {
    EMBEDDED_WEBVIEW_ONLY("embedded_webview_only"),
    BACKEND_REGISTRY_EMPTY("backend_registry_empty"),
    BACKEND_UNVERIFIED("backend_unverified"),
    CAPABILITY_UNSUPPORTED("capability_unsupported"),
    CONSENT_REQUIRED("consent_required"),
    CONSENT_EXPIRED("consent_expired"),
    SESSION_LEASE_EXPIRED("session_lease_expired"),
    NETWORK_CONSTRAINT("network_constraint"),
    STORAGE_CONSTRAINT("storage_constraint"),
    ACCESSIBILITY_CONSTRAINT("accessibility_constraint"),
    OEM_CONSTRAINT("oem_constraint"),
    CLEANUP_REQUIRED("cleanup_required"),
    INVALID_REQUEST("invalid_request"),
    BACKEND_EXECUTION_NOT_IMPLEMENTED("backend_execution_not_implemented"),
    ;

    companion object {
        fun fromValue(value: String): BrowserCapabilityReasonCode =
            entries.firstOrNull { it.value == value } ?: INVALID_REQUEST
    }
}

private const val MAX_BROWSER_DIAGNOSTICS = 16
private const val MAX_DIAGNOSTIC_TEXT = 256
private const val DEFAULT_MAX_AUDIT_EVENTS = 128

private val FORBIDDEN_DIAGNOSTIC_TOKENS = setOf(
    "authorization",
    "backend handle",
    "credential",
    "exception",
    "password",
    "prompt",
    "secret",
    "token",
    "url",
)

private fun validateDiagnosticText(value: String, label: String) {
    require(value.isNotBlank()) { "$label must not be blank" }
    require(value.length <= MAX_DIAGNOSTIC_TEXT) { "$label must be bounded" }
    require(!value.contains('\n') && !value.contains('\r')) { "$label must be single-line" }
    require(!value.contains('/') && !value.contains('\\')) { "$label must not contain paths" }
    require(!value.contains("://")) { "$label must not contain URLs" }
    require(FORBIDDEN_DIAGNOSTIC_TOKENS.none { value.contains(it, ignoreCase = true) }) {
        "$label must not contain sensitive material"
    }
}

/** A bounded, allow-listed diagnostic safe for status output. */
data class BrowserCapabilityDiagnostic(
    val kind: BrowserCapabilityKind,
    val state: BrowserCapabilityState,
    val reasonCode: BrowserCapabilityReasonCode,
    val message: String,
) {
    init {
        require(BrowserCapabilityReasonCode.fromValue(reasonCode.value) == reasonCode) {
            "reasonCode must be allow-listed"
        }
        validateDiagnosticText(message, "message")
    }
}

/** A pre-execution result; this type never contains a backend or execution handle. */
class BrowserCapabilityPreflightResult(
    val kind: BrowserCapabilityKind,
    val supported: Boolean,
    val state: BrowserCapabilityState,
    diagnostics: List<BrowserCapabilityDiagnostic>,
) {
    private val diagnosticsSnapshot = Collections.unmodifiableList(diagnostics.toList())

    val diagnostics: List<BrowserCapabilityDiagnostic> get() = diagnosticsSnapshot
    val reasonCodes: Set<BrowserCapabilityReasonCode>
        get() = Collections.unmodifiableSet(diagnosticsSnapshot.map { it.reasonCode }.toSet())

    init {
        require(diagnosticsSnapshot.size <= MAX_BROWSER_DIAGNOSTICS) {
            "browser diagnostics must be bounded"
        }
        require(supported == (state == BrowserCapabilityState.SUPPORTED)) {
            "supported must match state"
        }
        require(supported || diagnosticsSnapshot.isNotEmpty()) {
            "unavailable results must include diagnostics"
        }
    }
}

/**
 * A registry entry is only a declarative future-backend record. It is not a
 * process, client, callback, or other executable backend handle.
 */
class BrowserBackendRegistration(
    val backendId: String,
    capabilities: Set<BrowserCapabilityKind>,
    val verified: Boolean = false,
) {
    private val capabilitySnapshot = Collections.unmodifiableSet(capabilities.toSet())

    val capabilities: Set<BrowserCapabilityKind> get() = capabilitySnapshot

    init {
        require(backendId.isNotBlank() && backendId.length <= 128) {
            "backendId must be bounded"
        }
        require(!backendId.contains('\n') && !backendId.contains('\r')) {
            "backendId must be single-line"
        }
        require(!backendId.contains('/') && !backendId.contains('\\')) {
            "backendId must not contain paths"
        }
    }
}

/** Empty by default; registry contents are immutable after construction. */
class BrowserBackendRegistry(
    registrations: Collection<BrowserBackendRegistration> = emptyList(),
) {
    private val registrationSnapshot = Collections.unmodifiableList(registrations.toList())

    val registrations: List<BrowserBackendRegistration> get() = registrationSnapshot
    val registeredCount: Int get() = registrationSnapshot.size
    val verifiedCount: Int get() = registrationSnapshot.count { it.verified }
    val verifiedCapabilities: Set<BrowserCapabilityKind>
        get() = Collections.unmodifiableSet(
            registrationSnapshot
                .asSequence()
                .filter { it.verified }
                .flatMap { it.capabilities.asSequence() }
                .toSet(),
        )

    fun hasVerifiedBackend(kind: BrowserCapabilityKind): Boolean =
        registrationSnapshot.any { it.verified && kind in it.capabilities }
}

/** Sanitized registry information used by the status snapshot. */
class BrowserBackendRegistrySnapshot(
    val registeredCount: Int,
    val verifiedCount: Int,
    verifiedCapabilities: Set<BrowserCapabilityKind>,
) {
    private val verifiedCapabilitySnapshot = Collections.unmodifiableSet(verifiedCapabilities.toSet())

    val verifiedCapabilities: Set<BrowserCapabilityKind> get() = verifiedCapabilitySnapshot

    init {
        require(registeredCount >= 0) { "registeredCount must not be negative" }
        require(verifiedCount in 0..registeredCount) { "verifiedCount must be bounded" }
    }
}

/**
 * Browser capability status intentionally contains only enums, counts and
 * stable reason text. It has no consent material, network targets, prompts,
 * credentials, backend identifiers or exception text.
 */
class BrowserCapabilitySnapshot(
    val embeddedWebViewOnly: Boolean,
    val backendRegistry: BrowserBackendRegistrySnapshot,
    capabilities: List<BrowserCapabilityDiagnostic>,
) {
    private val capabilitySnapshot = Collections.unmodifiableList(capabilities.toList())

    val capabilities: List<BrowserCapabilityDiagnostic> get() = capabilitySnapshot

    init {
        require(capabilitySnapshot.size <= MAX_BROWSER_DIAGNOSTICS) {
            "browser snapshot capabilities must be bounded"
        }
    }

    fun toJson(): JSONObject = JSONObject().apply {
        put("embeddedWebViewOnly", embeddedWebViewOnly)
        put("backendRegistry", JSONObject().apply {
            put("registeredCount", backendRegistry.registeredCount)
            put("verifiedCount", backendRegistry.verifiedCount)
            put("verifiedCapabilities", JSONArray().apply {
                backendRegistry.verifiedCapabilities
                    .sortedBy { it.name }
                    .forEach { put(it.name.lowercase()) }
            })
        })
        put("capabilities", JSONArray().apply {
            capabilitySnapshot.forEach { diagnostic ->
                put(JSONObject().apply {
                    put("kind", diagnostic.kind.name.lowercase())
                    put("state", diagnostic.state.name.lowercase())
                    put("supported", diagnostic.state == BrowserCapabilityState.SUPPORTED)
                    put("reasonCode", diagnostic.reasonCode.value)
                    put("message", diagnostic.message)
                })
            }
        })
    }
}

/** Consent is a scope record, not a token; it is never serialized by this boundary. */
class BrowserConsentScope(
    val scopeId: String,
    capabilities: Set<BrowserCapabilityKind>,
    val grantedAtMillis: Long,
    val expiresAtMillis: Long,
) {
    private val capabilitySnapshot = Collections.unmodifiableSet(capabilities.toSet())

    val capabilities: Set<BrowserCapabilityKind> get() = capabilitySnapshot

    init {
        require(scopeId.isNotBlank() && scopeId.length <= 128) { "scopeId must be bounded" }
        require(!scopeId.contains('\n') && !scopeId.contains('\r')) {
            "scopeId must be single-line"
        }
        require(grantedAtMillis >= 0L) { "grantedAtMillis must not be negative" }
        require(expiresAtMillis > grantedAtMillis) { "consent scope must expire after grant" }
    }

    fun allows(kind: BrowserCapabilityKind, nowMillis: Long): Boolean =
        kind in capabilitySnapshot && nowMillis >= grantedAtMillis && nowMillis < expiresAtMillis
}

/** A bounded lease for a future backend session; no backend handle is retained. */
class BrowserSessionLease(
    val kind: BrowserCapabilityKind,
    val consentScopeId: String,
    val issuedAtMillis: Long,
    val expiresAtMillis: Long,
    val consentExpiresAtMillis: Long,
    var closed: Boolean = false,
) {
    init {
        require(consentScopeId.isNotBlank()) { "consentScopeId must not be blank" }
        require(issuedAtMillis >= 0L) { "issuedAtMillis must not be negative" }
        require(expiresAtMillis > issuedAtMillis) { "lease must expire after issue" }
        require(consentExpiresAtMillis > issuedAtMillis) {
            "consent must remain active at lease issue"
        }
        require(expiresAtMillis <= issuedAtMillis + BrowserCapabilityBoundary.MAX_LEASE_DURATION_MILLIS) {
            "lease duration must be bounded"
        }
    }

    fun isActive(nowMillis: Long): Boolean =
        !closed && nowMillis < expiresAtMillis && nowMillis < consentExpiresAtMillis
}

class BrowserCapabilityAdmission(
    val preflight: BrowserCapabilityPreflightResult,
    val admitted: Boolean,
    val lease: BrowserSessionLease? = null,
) {
    init {
        require(!admitted || preflight.supported) { "admission requires supported preflight" }
        require(!admitted || preflight.kind == BrowserCapabilityKind.WEBVIEW || lease != null) {
            "future backend admission requires a session lease"
        }
    }
}

data class BrowserCleanupResult(
    val cleaned: Boolean,
    val reasonCode: BrowserCapabilityReasonCode? = null,
)

/** Redacted audit value: only stable enums and time are retained. */
data class BrowserAuditEvent(
    val timestampMillis: Long,
    val kind: BrowserCapabilityKind,
    val state: BrowserCapabilityState,
    val reasonCode: BrowserCapabilityReasonCode,
)

/** Bounded in-memory audit interface for future supported backend admissions. */
class BrowserAuditLog(
    private val maxEvents: Int = DEFAULT_MAX_AUDIT_EVENTS,
) {
    private val events = CopyOnWriteArrayList<BrowserAuditEvent>()
    private val lock = Any()

    init {
        require(maxEvents in 1..MAX_AUDIT_EVENTS) { "invalid audit bound" }
    }

    fun record(event: BrowserAuditEvent) {
        synchronized(lock) {
            events += event
            while (events.size > maxEvents) events.removeAt(0)
        }
    }

    fun snapshot(): List<BrowserAuditEvent> =
        synchronized(lock) { Collections.unmodifiableList(events.toList()) }

    companion object {
        const val MAX_AUDIT_EVENTS: Int = DEFAULT_MAX_AUDIT_EVENTS
    }
}

/**
 * Narrow capability/admission contract. It performs preflight only; it does
 * not launch, connect to, or execute any browser backend.
 */
class BrowserCapabilityBoundary(
    private val backendRegistry: BrowserBackendRegistry = BrowserBackendRegistry(),
) {
    fun preflight(kind: BrowserCapabilityKind): BrowserCapabilityPreflightResult {
        if (kind == BrowserCapabilityKind.WEBVIEW) {
            return BrowserCapabilityPreflightResult(
                kind = kind,
                supported = true,
                state = BrowserCapabilityState.SUPPORTED,
                diagnostics = emptyList(),
            )
        }

        val diagnostics = mutableListOf<BrowserCapabilityDiagnostic>()
        if (backendRegistry.registeredCount == 0) {
            diagnostics += diagnostic(
                kind,
                BrowserCapabilityReasonCode.BACKEND_REGISTRY_EMPTY,
                "No browser backend is registered.",
            )
        }
        val registrationsForKind = backendRegistry.registrations.filter { kind in it.capabilities }
        if (backendRegistry.registeredCount == 0 ||
            (registrationsForKind.isNotEmpty() && registrationsForKind.any { !it.verified })
        ) {
            diagnostics += diagnostic(
                kind,
                BrowserCapabilityReasonCode.BACKEND_UNVERIFIED,
                "No verified backend is available for this capability.",
            )
        }
        if (registrationsForKind.isEmpty()) {
            diagnostics += diagnostic(
                kind,
                BrowserCapabilityReasonCode.CAPABILITY_UNSUPPORTED,
                "This capability is unavailable on the current Android boundary.",
            )
        }
        if (diagnostics.isEmpty()) {
            return BrowserCapabilityPreflightResult(
                kind = kind,
                supported = true,
                state = BrowserCapabilityState.SUPPORTED,
                diagnostics = emptyList(),
            )
        }
        return BrowserCapabilityPreflightResult(
            kind = kind,
            supported = false,
            state = if (backendRegistry.registeredCount > 0 && registrationsForKind.isEmpty()) {
                BrowserCapabilityState.UNSUPPORTED
            } else {
                BrowserCapabilityState.UNAVAILABLE
            },
            diagnostics = diagnostics,
        )
    }

    /** Admission never crosses into backend execution. */
    fun admit(
        kind: BrowserCapabilityKind,
        consent: BrowserConsentScope? = null,
        nowMillis: Long = System.currentTimeMillis(),
    ): BrowserCapabilityAdmission {
        val result = preflight(kind)
        if (!result.supported) return BrowserCapabilityAdmission(result, admitted = false)
        if (kind == BrowserCapabilityKind.WEBVIEW) {
            return BrowserCapabilityAdmission(result, admitted = true)
        }
        if (consent == null) {
            return BrowserCapabilityAdmission(
                preflight = unavailable(
                    kind,
                    BrowserCapabilityReasonCode.CONSENT_REQUIRED,
                    "Explicit consent scope is required before backend admission.",
                ),
                admitted = false,
            )
        }
        if (!consent.allows(kind, nowMillis)) {
            val code = if (nowMillis >= consent.expiresAtMillis) {
                BrowserCapabilityReasonCode.CONSENT_EXPIRED
            } else {
                BrowserCapabilityReasonCode.CONSENT_REQUIRED
            }
            return BrowserCapabilityAdmission(
                preflight = unavailable(kind, code, "Consent scope is not active for this capability."),
                admitted = false,
            )
        }
        val leaseDuration = DEFAULT_LEASE_DURATION_MILLIS.coerceAtMost(MAX_LEASE_DURATION_MILLIS)
        val lease = BrowserSessionLease(
            kind = kind,
            consentScopeId = consent.scopeId,
            issuedAtMillis = nowMillis,
            expiresAtMillis = nowMillis + leaseDuration,
            consentExpiresAtMillis = consent.expiresAtMillis,
        )
        return BrowserCapabilityAdmission(result, admitted = true, lease = lease)
    }

    /** Cleanup is idempotent and only closes the contract lease. */
    fun cleanup(
        lease: BrowserSessionLease,
        nowMillis: Long = System.currentTimeMillis(),
    ): BrowserCleanupResult {
        if (lease.closed) return BrowserCleanupResult(cleaned = true)
        if (!lease.isActive(nowMillis)) {
            lease.closed = true
            return BrowserCleanupResult(
                cleaned = true,
                reasonCode = BrowserCapabilityReasonCode.SESSION_LEASE_EXPIRED,
            )
        }
        lease.closed = true
        return BrowserCleanupResult(cleaned = true)
    }

    fun snapshot(): BrowserCapabilitySnapshot {
        val statuses = BrowserCapabilityKind.entries.map { kind ->
            val result = preflight(kind)
            if (kind == BrowserCapabilityKind.WEBVIEW) {
                supportedDiagnostic(
                    kind,
                    BrowserCapabilityReasonCode.EMBEDDED_WEBVIEW_ONLY,
                    "Embedded WebView is the only supported browser surface.",
                )
            } else {
                result.diagnostics.firstOrNull() ?: diagnostic(
                    kind,
                    BrowserCapabilityReasonCode.BACKEND_EXECUTION_NOT_IMPLEMENTED,
                    "Backend execution is not implemented by this foundation boundary.",
                )
            }
        }
        return BrowserCapabilitySnapshot(
            embeddedWebViewOnly = true,
            backendRegistry = BrowserBackendRegistrySnapshot(
                registeredCount = backendRegistry.registeredCount,
                verifiedCount = backendRegistry.verifiedCount,
                verifiedCapabilities = backendRegistry.verifiedCapabilities,
            ),
            capabilities = statuses,
        )
    }

    private fun diagnostic(
        kind: BrowserCapabilityKind,
        reasonCode: BrowserCapabilityReasonCode,
        message: String,
    ): BrowserCapabilityDiagnostic = BrowserCapabilityDiagnostic(
        kind = kind,
        state = BrowserCapabilityState.UNAVAILABLE,
        reasonCode = reasonCode,
        message = message,
    )

    private fun supportedDiagnostic(
        kind: BrowserCapabilityKind,
        reasonCode: BrowserCapabilityReasonCode,
        message: String,
    ): BrowserCapabilityDiagnostic = BrowserCapabilityDiagnostic(
        kind = kind,
        state = BrowserCapabilityState.SUPPORTED,
        reasonCode = reasonCode,
        message = message,
    )

    private fun unavailable(
        kind: BrowserCapabilityKind,
        reasonCode: BrowserCapabilityReasonCode,
        message: String,
    ): BrowserCapabilityPreflightResult = BrowserCapabilityPreflightResult(
        kind = kind,
        supported = false,
        state = BrowserCapabilityState.UNAVAILABLE,
        diagnostics = listOf(diagnostic(kind, reasonCode, message)),
    )

    companion object {
        const val DEFAULT_LEASE_DURATION_MILLIS: Long = 15L * 60L * 1000L
        const val MAX_LEASE_DURATION_MILLIS: Long = 60L * 60L * 1000L
    }
}
