package io.github.hermesandroid

import android.os.Looper
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import io.github.hermesandroid.ui.HermesFeaturePort
import io.github.hermesandroid.ui.HermesUiRepository
import io.github.hermesandroid.ui.HermesUiState
import io.github.hermesandroid.ui.SendMessageIntent
import io.github.hermesandroid.ui.StopIntent
import io.github.hermesandroid.ui.chat.HermesChatAttachmentHost
import io.github.hermesandroid.ui.chat.HermesChatStateHolder
import io.github.hermesandroid.ui.chat.HermesModelControlPort
import io.github.hermesandroid.ui.chat.HermesSessionActions

/**
 * Observable immutable state for one admitted runtime generation.
 * Compose observes snapshot state; bind, refresh and retirement run on the main thread only.
 * The synchronous HermesFeaturePort stays null (deferred); model controls use the async binding.
 */
class NativeChatStateHolder internal constructor(
    private val onMain: () -> Boolean,
) : HermesChatStateHolder {
    constructor() : this({ Looper.myLooper() === Looper.getMainLooper() })

    override var state: HermesUiState by mutableStateOf(HermesUiState())
        private set

    override var repository: HermesUiRepository? = null
        private set

    override val featurePort: HermesFeaturePort? = null

    internal var textSender: NativeTextSender? = null
    override val submitText: ((SendMessageIntent) -> Boolean)? get() = textSender?.let { it::submit }
    override val stopText: ((StopIntent) -> Unit)? get() = textSender?.stopAction()

    override val attachments: HermesChatAttachmentHost? = null

    override var modelBinding: HermesModelControlPort? = null
        private set

    override var sessionActions: HermesSessionActions? by mutableStateOf(null)
        private set

    var closed: Boolean = false
        private set

    internal fun bind(repository: HermesUiRepository, modelBinding: HermesModelControlPort) {
        require(onMain()) { "NativeChatStateHolder.bind must run on the main thread" }
        check(!closed) { "NativeChatStateHolder is closed" }
        check(this.repository == null) { "NativeChatStateHolder is already bound" }
        require(modelBinding.repository === repository) { "Model binding must share the generation repository" }
        this.repository = repository
        this.modelBinding = modelBinding
        state = repository.state
    }

    internal fun refresh() {
        if (closed) return
        require(onMain()) { "NativeChatStateHolder.refresh must run on the main thread" }
        val live = repository ?: return
        textSender?.synchronize()
        state = live.state
    }

    /** Publishes only the typed session-selection snapshot; no session owner or runtime handle. */
    internal fun publishSessionActions(actions: HermesSessionActions) {
        if (closed) return
        check(onMain()) { "NativeChatStateHolder.publishSessionActions must run on the main thread" }
        if (repository == null) return
        sessionActions = actions
    }

    internal fun retire() {
        require(onMain()) { "NativeChatStateHolder.retire must run on the main thread" }
        if (closed) return
        closed = true
        textSender?.close()
        textSender = null
        repository = null
        modelBinding = null
        sessionActions = null
        state = HermesUiState()
    }
}
