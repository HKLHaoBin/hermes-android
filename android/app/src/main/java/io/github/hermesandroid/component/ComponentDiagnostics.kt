package io.github.hermesandroid.component

import java.util.concurrent.CopyOnWriteArrayList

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
data class ComponentAuditEvent(
    val timestamp: Long = System.currentTimeMillis(),
    val profileId: String,
    val componentId: String,
    val action: String,
    val outcome: String,
    val reasonCodes: Set<ComponentReasonCode> = emptySet(),
) {
    init {
        require(profileId.length <= MAX_FIELD_LENGTH)
        require(componentId.length <= MAX_FIELD_LENGTH)
        require(action.length <= MAX_FIELD_LENGTH)
        require(outcome.length <= MAX_FIELD_LENGTH)
    }

    companion object {
        private const val MAX_FIELD_LENGTH = 128
    }
}

class ComponentAuditLog(private val maxEvents: Int = DEFAULT_MAX_EVENTS) {
    private val events = CopyOnWriteArrayList<ComponentAuditEvent>()

    init {
        require(maxEvents in 1..MAX_EVENTS_LIMIT) { "invalid audit bound" }
    }

    fun record(event: ComponentAuditEvent) {
        events += event
        while (events.size > maxEvents) events.removeAt(0)
    }

    fun snapshot(): List<ComponentAuditEvent> = events.toList()

    companion object {
        private const val DEFAULT_MAX_EVENTS = 128
        private const val MAX_EVENTS_LIMIT = 1024
    }
}
