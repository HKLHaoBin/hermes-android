package io.github.hermesandroid.component

import java.util.concurrent.CopyOnWriteArrayList
import java.util.Collections

private val SENSITIVE_UNICODE_ESCAPE = Regex("""\\u([0-9a-fA-F]{4})""")
private val DIRECT_SENSITIVE_TOKENS = setOf("password", "passwd", "secret", "authorization", "bearer")
private val COMPOUND_SENSITIVE_TOKENS = setOf(
    "apikey", "accesstoken", "refreshtoken", "privatekey", "clientsecret", "signingkey",
)
private val AUDIT_ACTIONS = setOf("register", "preflight", "metadata_transition")
private val AUDIT_OUTCOMES = setOf(
    "declared", "ready", "blocked", "stale_revision",
    "preflighting", "failed", "disabled", "removed",
)

internal fun validateRemediation(value: String?) {
    if (value == null) return
    require(value.isNotBlank()) { "remediation must not be blank" }
    require(value.length <= 256) { "remediation must be bounded" }
    require(!value.contains('\n') && !value.contains('\r')) { "remediation must be single-line" }
    require(!value.contains('/') && !value.contains('\\')) { "remediation must not contain paths" }
    require(!containsSensitiveText(value)) { "remediation must not contain secret material" }
}

internal fun containsSensitiveText(value: String): Boolean {
    if (SENSITIVE_UNICODE_ESCAPE.containsMatchIn(value)) return true
    val decoded = SENSITIVE_UNICODE_ESCAPE.replace(value) { match ->
        match.groupValues[1].toInt(16).toChar().toString()
    }.lowercase()
    if (DIRECT_SENSITIVE_TOKENS.any(decoded::contains)) return true
    val compact = decoded.filterNot { it.isWhitespace() || it == '_' || it == '-' }
    return COMPOUND_SENSITIVE_TOKENS.any(compact::contains)
}

internal fun requireNonSensitiveManifestText(value: String, label: String) {
    require(!containsSensitiveText(value)) { "$label must not contain secret material" }
}

private fun validateAuditIdentifier(value: String, label: String) {
    require(value.isNotBlank() && value.length <= 128) { "$label must be bounded" }
    require(!value.contains('\n') && !value.contains('\r')) { "$label must be single-line" }
    require(!value.contains('/') && !value.contains('\\')) { "$label must not contain paths" }
}

private fun validateAuditValue(value: String, label: String) {
    validateAuditIdentifier(value, label)
    require(!containsSensitiveText(value)) { "$label must not contain secret material" }
}

/** Bounded, redacted diagnostics view for a registered component. */
data class ComponentDiagnostics(
    val componentId: String,
    val profileId: String,
    val kind: ComponentKind,
    val version: String,
    val state: ComponentLifecycleState,
    val generation: Long,
    val reasonCode: String?,
    val remediation: String?,
) {
    init {
        require(reasonCode == null || ComponentReasonCode.fromValue(reasonCode).value == reasonCode) {
            "reasonCode is not allow-listed"
        }
        validateRemediation(remediation)
    }

    companion object {
        fun from(record: RegisteredComponent): ComponentDiagnostics = ComponentDiagnostics(
            componentId = record.manifest.id,
            profileId = record.manifest.profileId,
            kind = record.manifest.kind,
            version = record.manifest.version,
            state = record.metadata.state,
            generation = record.metadata.generation,
            reasonCode = record.metadata.reasonCode,
            remediation = record.metadata.remediation,
        )
    }
}

/**
 * Audit data is intentionally a small allow-listed value object. It excludes
 * manifest descriptions, file paths, URLs, secret values, exception text, and
 * request payloads. The in-memory log is bounded for this foundation slice.
 */
class ComponentAuditEvent(
    val timestamp: Long = System.currentTimeMillis(),
    val profileId: String,
    val componentId: String,
    val action: String,
    val outcome: String,
    reasonCodes: Set<ComponentReasonCode> = emptySet(),
) {
    private val reasonCodeSnapshot = Collections.unmodifiableSet(reasonCodes.toSet())

    val reasonCodes: Set<ComponentReasonCode> get() = reasonCodeSnapshot

    init {
        validateAuditIdentifier(profileId, "profileId")
        validateAuditIdentifier(componentId, "componentId")
        validateAuditValue(action, "action")
        validateAuditValue(outcome, "outcome")
        require(action in AUDIT_ACTIONS) { "action is not allow-listed" }
        require(outcome in AUDIT_OUTCOMES) { "outcome is not allow-listed" }
    }
}

class ComponentAuditLog(private val maxEvents: Int = DEFAULT_MAX_EVENTS) {
    private val events = CopyOnWriteArrayList<ComponentAuditEvent>()
    private val lock = Any()

    init {
        require(maxEvents in 1..MAX_EVENTS_LIMIT) { "invalid audit bound" }
    }

    fun record(event: ComponentAuditEvent) {
        synchronized(lock) {
            events += event
            while (events.size > maxEvents) events.removeAt(0)
        }
    }

    fun snapshot(): List<ComponentAuditEvent> = synchronized(lock) { events.toList() }

    companion object {
        private const val DEFAULT_MAX_EVENTS = 128
        private const val MAX_EVENTS_LIMIT = 1024
    }
}
