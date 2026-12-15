package io.github.hermesandroid.ui.chat

import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import io.github.hermesandroid.ui.ApplyResult
import io.github.hermesandroid.ui.HermesFeatureIntent
import io.github.hermesandroid.ui.HermesFeatureResult
import io.github.hermesandroid.ui.HermesFeaturePort
import io.github.hermesandroid.ui.HermesUiRepository
import io.github.hermesandroid.ui.HermesUiState
import io.github.hermesandroid.ui.SendMessageIntent
import io.github.hermesandroid.ui.SessionFence
import io.github.hermesandroid.ui.SetDefaultModelIntent
import io.github.hermesandroid.ui.SelectModelIntent
import io.github.hermesandroid.ui.SetThinkingLengthIntent
import io.github.hermesandroid.ui.StopIntent

/** Typed host seam for the platform content picker and attachment preparation. */
interface HermesChatAttachmentHost {
    val adapter: HermesChatAttachmentAdapter?

    fun requestContentUri(onSelected: (String) -> Unit)
}


/** Injectable presentation input; it exposes only the typed UI contracts to the Compose shell. */
interface HermesChatStateHolder {
    val state: HermesUiState
    val repository: HermesUiRepository?
    val featurePort: HermesFeaturePort?
    val attachments: HermesChatAttachmentHost?
}

/** Explicit host used until a reviewed live HermesFeaturePort adapter is available. */
class DeferredHermesChatHost : HermesChatStateHolder {
    override val state: HermesUiState = HermesUiState(
        connection = io.github.hermesandroid.ui.ConnectionState(
            status = io.github.hermesandroid.ui.ConnectionStatus.DISCONNECTED,
            error = "Native chat is deferred until a live HermesFeaturePort is wired.",
        ),
        lastError = io.github.hermesandroid.ui.HermesFeatureError(
            code = io.github.hermesandroid.ui.HermesErrorCode.UNSUPPORTED,
            message = "Native chat is deferred until a live HermesFeaturePort is wired.",
        ),
    )

    override val repository: HermesUiRepository? = null
    override val featurePort: HermesFeaturePort? = null
    override val attachments: HermesChatAttachmentHost? = null
}

enum class HermesChatActionResult {
    APPLIED,
    DEFERRED,
    STALE_SESSION,
    REJECTED,
    PROVIDER_UNAVAILABLE,
    UNSUPPORTED,
}

internal data class ChatSendOutcome(val action: HermesChatActionResult, val clearDraft: Boolean = false)

/** Dispatches only typed intents; it has no transport, platform, or runtime behavior. */
class HermesChatActionDispatcher(
    private val repository: HermesUiRepository?,
    private val featurePort: HermesFeaturePort?,
) {
    internal fun isCurrent(fence: SessionFence): Boolean = repository?.state?.sessionFence == fence

    internal fun composerFor(state: HermesUiState) =
        repository?.state?.takeIf { it.sessionFence == state.sessionFence }?.composer ?: state.composer

    internal fun attachmentsFor(fence: SessionFence?) =
        repository?.takeIf { fence != null && it.state.sessionFence == fence }?.attachmentOwner?.coordinator

    fun send(intent: SendMessageIntent): HermesChatActionResult = sendDraft(intent, null).action

    internal fun sendDraft(
        intent: SendMessageIntent,
        adapter: HermesChatAttachmentAdapter?,
    ): ChatSendOutcome {
        if (repository == null || featurePort == null) return ChatSendOutcome(HermesChatActionResult.DEFERRED)
        val coordinator = attachmentsFor(intent.fence) ?: return ChatSendOutcome(HermesChatActionResult.STALE_SESSION)
        val request = intent.attachmentSendRequest
        val port = if (request == null) featurePort else {
            if (adapter == null) return ChatSendOutcome(HermesChatActionResult.DEFERRED)
            AttachmentFeaturePort(featurePort, adapter)
        }
        if (intent.attachmentOperation != null || !coordinator.acceptsText(intent.text) ||
            !coordinator.canDispatch(repository.state.composer, request?.draft, request?.prepared) ||
            !repository.begin(intent)
        ) return ChatSendOutcome(HermesChatActionResult.REJECTED)
        val result = port.send(intent)
        val action = repository.apply(result).toChatResult(result.error)
        val composer = repository.state.composer
        val clearDraft = action == HermesChatActionResult.APPLIED && isCurrent(intent.fence) &&
            result.fence == intent.fence && result.operationToken == intent.operationToken &&
            composer.attachmentOperation == null && composer.attachmentOperations.isEmpty() && composer.attachments.isEmpty() &&
            result.clearsDraft(request?.draft)
        if (request != null || clearDraft) coordinator.finish(result, clearDraft, request?.draft?.text)
        return ChatSendOutcome(action, clearDraft)
    }

    fun stop(intent: StopIntent): HermesChatActionResult {
        if (repository == null || featurePort == null) return HermesChatActionResult.DEFERRED
        if (!repository.begin(intent)) return HermesChatActionResult.REJECTED
        val result = featurePort.stop(intent)
        return repository.apply(result).toChatResult(result.error)
    }

    fun selectModel(intent: SelectModelIntent): HermesChatActionResult =
        dispatch(intent) { featurePort -> featurePort.selectModel(intent) }

    fun setDefaultModel(intent: SetDefaultModelIntent): HermesChatActionResult =
        dispatch(intent) { featurePort -> featurePort.setDefaultModel(intent) }

    fun setThinkingLength(intent: SetThinkingLengthIntent): HermesChatActionResult =
        dispatch(intent) { featurePort -> featurePort.setThinkingLength(intent) }

    private fun dispatch(
        intent: HermesFeatureIntent,
        call: (HermesFeaturePort) -> HermesFeatureResult,
    ): HermesChatActionResult {
        if (repository == null || featurePort == null) return HermesChatActionResult.DEFERRED
        if (repository.state.sessionFence != intent.fence) return HermesChatActionResult.STALE_SESSION
        if (!repository.begin(intent)) return HermesChatActionResult.REJECTED
        val result = call(featurePort)
        return repository.apply(result).toChatResult(result.error)
    }

    private fun ApplyResult.toChatResult(
        error: io.github.hermesandroid.ui.HermesFeatureError?,
    ): HermesChatActionResult = when {
        this == ApplyResult.UNSUPPORTED -> HermesChatActionResult.UNSUPPORTED
        this == ApplyResult.STALE_SESSION -> HermesChatActionResult.STALE_SESSION
        this == ApplyResult.REJECTED -> HermesChatActionResult.REJECTED
        error?.code == io.github.hermesandroid.ui.HermesErrorCode.PROVIDER_UNAVAILABLE ->
            HermesChatActionResult.PROVIDER_UNAVAILABLE
        error != null -> HermesChatActionResult.REJECTED
        this == ApplyResult.APPLIED -> HermesChatActionResult.APPLIED
        else -> HermesChatActionResult.REJECTED
    }
}

@Composable
fun HermesChatHost(
    stateHolder: HermesChatStateHolder,
    onOpenConsole: () -> Unit,
    attachmentHost: HermesChatAttachmentHost? = stateHolder.attachments,
    sessionActions: HermesSessionActions? = null,
) {
    val state = stateHolder.state
    val actions = remember(stateHolder.repository, stateHolder.repository?.attachmentOwner, stateHolder.featurePort) {
        HermesChatActionDispatcher(stateHolder.repository, stateHolder.featurePort)
    }
    HermesChatShell(
        state = state,
        actions = actions,
        onOpenConsole = onOpenConsole,
        modelControls = { surface, nextOperationToken ->
            HermesModelControls(
                state = state,
                actions = actions,
                surface = surface,
                nextOperationToken = nextOperationToken,
            )
        },
        attachmentHost = attachmentHost,
        sessionActions = sessionActions,
    )
}
