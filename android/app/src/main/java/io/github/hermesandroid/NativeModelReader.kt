package io.github.hermesandroid

import androidx.annotation.WorkerThread
import io.github.hermesandroid.ui.HermesFeatureError
import io.github.hermesandroid.ui.ModelInventoryState
import io.github.hermesandroid.ui.ModelRef
import io.github.hermesandroid.ui.ReadSessionIntent
import io.github.hermesandroid.ui.SessionFence

/** A model read is not a history snapshot. The caller still owns selection-generation admission. */
internal sealed interface NativeModelReadResult {
    val fence: SessionFence
    val operationToken: String

    data class Loaded(
        override val fence: SessionFence,
        override val operationToken: String,
        val models: ModelInventoryState,
    ) : NativeModelReadResult

    data class Failed(
        override val fence: SessionFence,
        override val operationToken: String,
        val error: HermesFeatureError,
    ) : NativeModelReadResult
}

/** Bind to the same admitted runtime as history. The two GETs do not imply an atomic server revision. */
internal class NativeModelReader(private val sessions: NativeSessionReader) {
    @WorkerThread
    fun readModels(intent: ReadSessionIntent): NativeModelReadResult = sessions.readModelInventory(intent)

    internal companion object {
        // Match NativeModelCatalog's identity limits. A reported selection may be absent from the catalog.
        fun selection(model: String?, modelProvider: String?, provider: String?): ModelRef? {
            val id = identity(model, 512)
            val primary = identity(modelProvider, 256)
            val alias = identity(provider, 256)
            require(primary == null || alias == null || primary == alias)
            return id?.let { ModelRef(modelId = it, providerId = primary ?: alias) }
        }

        private fun identity(value: String?, limit: Int): String? {
            if (value.isNullOrEmpty()) return null
            require(value.length <= limit && value.none { it.isISOControl() })
            return value.takeUnless { it.isBlank() }
        }
    }
}