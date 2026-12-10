package io.github.hermesandroid.component

import java.util.ArrayDeque
import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.withLock

private const val MAX_PENDING_PREFLIGHTS = 128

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
    private val pendingPreflights = mutableMapOf<String, MutableList<ComponentPreflightResult>>()
    private val pendingPreflightOrder = ArrayDeque<ComponentPreflightResult>()

    private fun removePendingFromOrder(result: ComponentPreflightResult) {
        val iterator = pendingPreflightOrder.iterator()
        while (iterator.hasNext()) {
            if (iterator.next() === result) iterator.remove()
        }
    }

    private fun enqueuePendingPreflight(result: ComponentPreflightResult) {
        while (pendingPreflightOrder.size >= MAX_PENDING_PREFLIGHTS) {
            val evicted = pendingPreflightOrder.removeFirst()
            val fingerprint = evicted.manifestFingerprint ?: continue
            val pending = pendingPreflights[fingerprint] ?: continue
            pending.removeAll { it === evicted }
            if (pending.isEmpty()) pendingPreflights.remove(fingerprint)
        }
        val fingerprint = result.manifestFingerprint ?: return
        pendingPreflights.getOrPut(fingerprint) { mutableListOf() }.add(result)
        pendingPreflightOrder.addLast(result)
    }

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
        val registryFingerprint = store.registryFingerprint()
        val baseResult = preflight.check(manifest, snapshot, store.list().map { it.manifest })
        val result = if (manifest.profileId == store.profileId && snapshot.profileId == store.profileId) {
            baseResult.copy(
                registryFingerprint = registryFingerprint,
                manifestFingerprint = manifest.toJson().toString(),
            )
        } else {
            val profileMismatch = ComponentDiagnostic(
                code = ComponentReasonCode.PROFILE_MISMATCH,
                componentId = manifest.id,
                remediation = "Use a manifest and capability snapshot belonging to this component store profile.",
            )
            val combinedDiagnostics = (baseResult.diagnostics + profileMismatch).distinct()
            val boundedDiagnostics = if (combinedDiagnostics.size <= MAX_COMPONENT_DIAGNOSTICS) {
                combinedDiagnostics
            } else {
                combinedDiagnostics
                    .filterNot { it.code == ComponentReasonCode.PROFILE_MISMATCH }
                    .take(MAX_COMPONENT_DIAGNOSTICS - 1) + profileMismatch
            }
            baseResult.copy(
                supported = false,
                diagnostics = boundedDiagnostics,
                componentId = manifest.id,
                profileId = manifest.profileId,
                registryFingerprint = registryFingerprint,
                manifestFingerprint = manifest.toJson().toString(),
            )
        }
        auditLog.record(
            ComponentAuditEvent(
                profileId = manifest.profileId,
                componentId = manifest.id,
                action = "preflight",
                outcome = if (result.supported) "ready" else "blocked",
                reasonCodes = result.reasonCodes,
            ),
        )
        enqueuePendingPreflight(result)
        result
    }

    fun applyPreflight(
        componentId: String,
        expectedGeneration: Long,
        result: ComponentPreflightResult,
        now: Long,
    ): RegisteredComponent? = lock.withLock {
        val fingerprint = result.manifestFingerprint ?: return null
        val pending = pendingPreflights[fingerprint] ?: return null
        val pendingIndex = pending.indexOfFirst { it === result }
        if (pendingIndex < 0) return null
        pending.removeAt(pendingIndex)
        if (pending.isEmpty()) pendingPreflights.remove(fingerprint)
        removePendingFromOrder(result)
        if (result.supported != result.diagnostics.isEmpty()) return null
        val record = store.get(componentId, fingerprint) ?: return null
        if (result.componentId != componentId ||
            result.profileId != record.manifest.profileId ||
            result.registryFingerprint == null ||
            fingerprint != record.manifest.toJson().toString()
        ) return null
        val next = if (result.supported) ComponentLifecycleState.READY else ComponentLifecycleState.BLOCKED
        val first = result.diagnostics.firstOrNull()
        val updated = store.applyPreflight(
            componentId = componentId,
            expectedGeneration = expectedGeneration,
            next = next,
            reasonCode = first?.code,
            remediation = first?.remediation,
            preflightFingerprint = result.registryFingerprint,
            manifestFingerprint = result.manifestFingerprint,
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
