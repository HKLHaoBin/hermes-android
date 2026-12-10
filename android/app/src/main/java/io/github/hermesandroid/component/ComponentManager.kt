package io.github.hermesandroid.component

import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.withLock

/**
 * Foundation manager facade. It coordinates validation and metadata only;
 * activation, downloads, extraction, and process launch are intentionally not
 * represented by this API.
 */
class ComponentManager(
    private val store: ComponentStore,
    private val preflight: ComponentPreflight = ComponentPreflight(),
    private val auditLog: ComponentAuditLog = ComponentAuditLog(),
) {
    private val lock = ReentrantLock()

    fun register(manifest: ComponentManifest): RegisteredComponent = lock.withLock {
        val record = store.register(manifest)
        auditLog.record(
            ComponentAuditEvent(
                profileId = manifest.profileId,
                componentId = manifest.id,
                action = "register",
                outcome = "declared",
            ),
        )
        record
    }

    fun preflight(
        manifest: ComponentManifest,
        snapshot: CapabilitySnapshot,
    ): ComponentPreflightResult = lock.withLock {
        val result = preflight.check(manifest, snapshot, store.list().map { it.manifest })
        auditLog.record(
            ComponentAuditEvent(
                profileId = manifest.profileId,
                componentId = manifest.id,
                action = "preflight",
                outcome = if (result.supported) "ready" else "blocked",
                reasonCodes = result.reasonCodes,
            ),
        )
        result
    }

    fun applyPreflight(
        componentId: String,
        expectedGeneration: Long,
        result: ComponentPreflightResult,
        now: Long,
    ): RegisteredComponent? = lock.withLock {
        val record = store.get(componentId) ?: return null
        val next = if (result.supported) ComponentLifecycleState.READY else ComponentLifecycleState.BLOCKED
        val first = result.diagnostics.firstOrNull()
        val updated = store.transition(
            componentId = componentId,
            expectedGeneration = expectedGeneration,
            next = next,
            reasonCode = first?.code,
            remediation = first?.remediation,
            now = now,
        )
        auditLog.record(
            ComponentAuditEvent(
                profileId = record.manifest.profileId,
                componentId = componentId,
                action = "metadata_transition",
                outcome = if (updated == null) "stale_revision" else next.value,
                reasonCodes = result.reasonCodes,
            ),
        )
        updated
    }

    fun diagnostics(componentId: String): ComponentDiagnostics? = lock.withLock {
        store.get(componentId)?.let { ComponentDiagnostics.from(it) }
    }

    fun auditEvents(): List<ComponentAuditEvent> = auditLog.snapshot()
}
