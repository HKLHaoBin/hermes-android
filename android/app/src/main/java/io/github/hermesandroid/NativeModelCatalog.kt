package io.github.hermesandroid

import io.github.hermesandroid.ui.ModelInventoryState
import io.github.hermesandroid.ui.ModelOption
import io.github.hermesandroid.ui.ModelRef
import java.util.Collections

/** Projects decoded /api/models objects and arrays (Map/List), not session or access state. */
internal object NativeModelCatalog {
    // Admission limits, not truncation: shortening a wire ID could select another model.
    private const val MAX_GROUPS = 128
    private const val MAX_OPTIONS = 4096
    private const val MAX_PROVIDER = 256
    private const val MAX_MODEL = 512
    private const val MAX_LABEL = 512

    private val malformed = ModelInventoryState(error = "Invalid model catalog.")
    private val oversized = ModelInventoryState(error = "Model catalog exceeds inventory limits.")
    private val duplicate = ModelInventoryState(error = "Duplicate model identity.")

    /** A null default on a valid inventory means no exact provider/model pair was proven. */
    fun project(decoded: Any?): ModelInventoryState {
        val catalog = decoded as? Map<*, *> ?: return malformed
        val groups = catalog["groups"] as? List<*> ?: return malformed
        if (groups.size > MAX_GROUPS) return oversized

        val active = catalog["active_provider"]
        val default = catalog["default_model"]
        if (!validHint(active, MAX_PROVIDER) || !validHint(default, MAX_MODEL)) return malformed

        val options = ArrayList<ModelOption>()
        val identities = HashSet<ModelRef>()
        var defaultRef: ModelRef? = null
        for (group in groups) {
            if (group !is Map<*, *>) return malformed
            val provider = text(group["provider_id"], MAX_PROVIDER) ?: return malformed
            val models = group["models"] as? List<*> ?: return malformed
            if (models.size > MAX_OPTIONS - options.size) return oversized

            for (model in models) {
                if (model !is Map<*, *>) return malformed
                val id = text(model["id"], MAX_MODEL) ?: return malformed
                val label = text(model["label"], MAX_LABEL) ?: return malformed
                val ref = ModelRef(modelId = id, providerId = provider)
                if (!identities.add(ref)) return duplicate
                options.add(ModelOption(ref = ref, displayName = label))
                // Wire IDs are opaque, even when prefixed. Never match a suffix or a label.
                if (provider == active && id == default) defaultRef = ref
            }
        }
        return ModelInventoryState(
            availableModels = Collections.unmodifiableList(options),
            defaultModel = defaultRef,
        )
    }

    private fun validHint(value: Any?, limit: Int): Boolean =
        value == null || (value is String && (value.isEmpty() || text(value, limit) != null))

    private fun text(value: Any?, limit: Int): String? {
        if (value !is String || value.length !in 1..limit) return null
        if (value.isBlank()) return null
        var index = 0
        while (index < value.length) {
            val char = value[index++]
            if (char.isISOControl() || char.isLowSurrogate()) return null
            if (char.isHighSurrogate()) {
                if (index == value.length || !value[index].isLowSurrogate()) return null
                index++
            }
        }
        return value
    }
}
