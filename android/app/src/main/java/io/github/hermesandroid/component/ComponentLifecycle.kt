package io.github.hermesandroid.component

/**
 * Metadata-only lifecycle for a registered component.
 *
 * READY means that the manifest and supplied capability snapshot passed the
 * foundation preflight. It does not start, enable, download, or extract code.
 */
enum class ComponentLifecycleState(
    val value: String,
    val terminal: Boolean = false,
) {
    DECLARED("declared"),
    PREFLIGHTING("preflighting"),
    READY("ready"),
    BLOCKED("blocked"),
    FAILED("failed"),
    DISABLED("disabled"),
    REMOVED("removed", terminal = true),
    ;

    companion object {
        fun fromValue(value: String): ComponentLifecycleState =
            entries.firstOrNull { it.value == value }
                ?: error("unknown component lifecycle state: $value")
    }
}

/**
 * State transitions are deliberately explicit. A caller must also provide the
 * record generation to ComponentStore so a stale worker cannot overwrite a
 * newer metadata transition.
 */
object ComponentLifecycle {
    private val transitions: Map<ComponentLifecycleState, Set<ComponentLifecycleState>> = mapOf(
        ComponentLifecycleState.DECLARED to setOf(
            ComponentLifecycleState.PREFLIGHTING,
            ComponentLifecycleState.READY,
            ComponentLifecycleState.BLOCKED,
            ComponentLifecycleState.FAILED,
            ComponentLifecycleState.DISABLED,
            ComponentLifecycleState.REMOVED,
        ),
        ComponentLifecycleState.PREFLIGHTING to setOf(
            ComponentLifecycleState.READY,
            ComponentLifecycleState.BLOCKED,
            ComponentLifecycleState.FAILED,
        ),
        ComponentLifecycleState.READY to setOf(
            ComponentLifecycleState.READY,
            ComponentLifecycleState.PREFLIGHTING,
            ComponentLifecycleState.BLOCKED,
            ComponentLifecycleState.FAILED,
            ComponentLifecycleState.DISABLED,
            ComponentLifecycleState.REMOVED,
        ),
        ComponentLifecycleState.BLOCKED to setOf(
            ComponentLifecycleState.BLOCKED,
            ComponentLifecycleState.PREFLIGHTING,
            ComponentLifecycleState.READY,
            ComponentLifecycleState.FAILED,
            ComponentLifecycleState.DISABLED,
            ComponentLifecycleState.REMOVED,
        ),
        ComponentLifecycleState.FAILED to setOf(
            ComponentLifecycleState.PREFLIGHTING,
            ComponentLifecycleState.BLOCKED,
            ComponentLifecycleState.DISABLED,
            ComponentLifecycleState.REMOVED,
        ),
        ComponentLifecycleState.DISABLED to setOf(
            ComponentLifecycleState.PREFLIGHTING,
            ComponentLifecycleState.READY,
            ComponentLifecycleState.BLOCKED,
            ComponentLifecycleState.FAILED,
            ComponentLifecycleState.REMOVED,
        ),
        ComponentLifecycleState.REMOVED to emptySet(),
    )

    fun canTransition(
        old: ComponentLifecycleState,
        next: ComponentLifecycleState,
    ): Boolean = next in (transitions[old] ?: emptySet())

    fun requireTransition(
        old: ComponentLifecycleState,
        next: ComponentLifecycleState,
    ) {
        require(canTransition(old, next)) {
            "illegal component transition: ${old.value} -> ${next.value}"
        }
    }
}

data class ComponentMetadata(
    val state: ComponentLifecycleState,
    val generation: Long,
    val updatedAt: Long,
    val reasonCode: String? = null,
    val remediation: String? = null,
) {
    init {
        require(generation >= 0) { "generation must be non-negative" }
        require(reasonCode == null || ComponentReasonCode.fromValue(reasonCode).value == reasonCode) {
            "reasonCode is not allow-listed"
        }
        validateRemediation(remediation)
    }
}
