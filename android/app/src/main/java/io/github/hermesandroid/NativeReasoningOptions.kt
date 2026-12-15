package io.github.hermesandroid

import io.github.hermesandroid.ui.ModelInventoryState
import io.github.hermesandroid.ui.ModelRef
import io.github.hermesandroid.ui.ThinkingLength
import java.util.Collections

/** Pure projection of a decoded reasoning status. The adapter owns request freshness. */
internal object NativeReasoningOptions {
    private val lengths = mapOf(
        "low" to ThinkingLength.SHORT,
        "medium" to ThinkingLength.MEDIUM,
        "high" to ThinkingLength.LONG,
    )

    sealed interface Current {
        data class Known(val length: ThinkingLength) : Current
        object Unknown : Current
        object Unavailable : Current
    }

    /** Only [current] is evidence of readback; the inventory may retain a prior preference. */
    class Projection(
        val inventory: ModelInventoryState,
        val current: Current,
        val choices: Set<ThinkingLength>,
    ) {
        val canClear: Boolean get() = choices.isNotEmpty()
    }

    class Request(val target: ModelRef, val length: ThinkingLength) {
        // AUTO clears the override. It is not a rung, nor the toggle value "none".
        val effort: String = if (length == ThinkingLength.AUTO) "" else lengths.entries.single { it.value == length }.key
    }

    enum class Confirmation { MATCH, WRONG_MODEL, UNAVAILABLE, MISMATCH }

    // Mark just this projection's enrichment so a selection-only inventory copy can drop it
    // without stripping independently supplied capabilities from unrelated options.
    private class ProjectedChoices(values: Set<ThinkingLength>) : AbstractSet<ThinkingLength>() {
        private val snapshot = Collections.unmodifiableSet(values.toSet())
        override val size: Int get() = snapshot.size
        override fun iterator(): Iterator<ThinkingLength> = snapshot.iterator()
    }

    // Only our own immutable snapshot carries provenance. Other read-only sets can be live views.
    internal fun snapshotChoices(values: Set<ThinkingLength>): Set<ThinkingLength> =
        if (values is ProjectedChoices) values else Collections.unmodifiableSet(values.toSet())

    /** [requested] is the exact pair used for this read, not inferred from the reply or default. */
    fun project(inventory: ModelInventoryState, requested: ModelRef, decoded: Any?): Projection {
        val selected = inventory.currentModel
        val eligible = !inventory.isLoading && inventory.error == null &&
            requested.providerId != null && requested == selected &&
            inventory.availableModels.count { it.ref == requested } == 1
        val status = if (eligible) decoded as? Map<*, *> else null
        val effort = status?.get("reasoning_effort") as? String
        val choices = if (status != null && effort != null && (effort.isEmpty() || validToken(effort))) {
            advertised(status)
        } else {
            emptySet()
        }
        val current = when {
            effort == null || choices.isEmpty() -> Current.Unavailable
            effort == "" -> Current.Known(ThinkingLength.AUTO)
            else -> lengths[effort]?.takeIf { it in choices }?.let { Current.Known(it) } ?: Current.Unknown
        }
        val options = inventory.availableModels.map { option ->
            val prior = option.supportedThinkingLengths
            val next = when {
                // Only a reply for the selection can replace its independent capabilities.
                requested == selected && option.ref == selected -> choices
                prior is ProjectedChoices -> emptySet()
                else -> Collections.unmodifiableSet(prior.toSet())
            }
            option.copy(supportedThinkingLengths = next)
        }
        return Projection(
            inventory.copy(
                availableModels = Collections.unmodifiableList(options),
                thinkingLength = (current as? Current.Known)?.length ?: inventory.thinkingLength,
            ),
            current,
            choices,
        )
    }

    private fun validToken(value: String): Boolean =
        value.length in 1..64 && value.all { it in 'a'..'z' || it in '0'..'9' || it == '_' || it == '-' }

    private fun advertised(status: Map<*, *>): Set<ThinkingLength> {
        val supported = status["supports_reasoning_effort"]
        if (supported !is Boolean || !supported) return emptySet()
        val levels = status["supported_efforts"] as? List<*> ?: return emptySet()
        if (levels.size !in 1..64) return emptySet()
        val seen = HashSet<String>()
        val choices = linkedSetOf<ThinkingLength>()
        for (level in levels) {
            if (level !is String || !validToken(level) || !seen.add(level)) return emptySet()
            lengths[level]?.let { choices.add(it) }
        }
        return if (choices.isEmpty()) emptySet() else ProjectedChoices(choices)
    }

    /** Null rejects an unsupported choice or a request for a different selection. */
    fun resolve(target: ModelRef, projection: Projection, choice: ThinkingLength): Request? {
        if (target != projection.inventory.currentModel || !projection.canClear) return null
        if (choice != ThinkingLength.AUTO && choice !in projection.choices) return null
        return Request(target, choice)
    }

    /** Compare against a newly admitted read, never the optimistic selection or a write acknowledgement. */
    fun confirm(request: Request, readback: Projection): Confirmation = when {
        request.target != readback.inventory.currentModel -> Confirmation.WRONG_MODEL
        resolve(request.target, readback, request.length) == null -> Confirmation.UNAVAILABLE
        readback.current != Current.Known(request.length) -> Confirmation.MISMATCH
        else -> Confirmation.MATCH
    }
}
