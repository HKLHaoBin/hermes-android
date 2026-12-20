package io.github.hermesandroid.ui.chat

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.BasicText
import androidx.compose.foundation.verticalScroll
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.unit.sp
import io.github.hermesandroid.R
import io.github.hermesandroid.ui.ApplyResult
import io.github.hermesandroid.ui.ConnectionStatus
import io.github.hermesandroid.ui.HermesFeatureIntent
import io.github.hermesandroid.ui.HermesFeatureResult
import io.github.hermesandroid.ui.HermesFeaturePort
import io.github.hermesandroid.ui.HermesUiRepository
import io.github.hermesandroid.ui.HermesUiState
import io.github.hermesandroid.ui.ModelInventoryRepository
import io.github.hermesandroid.ui.ModelRef
import io.github.hermesandroid.ui.SendMessageIntent
import io.github.hermesandroid.ui.SessionFence
import io.github.hermesandroid.ui.SessionStatus
import io.github.hermesandroid.ui.SetDefaultModelIntent
import io.github.hermesandroid.ui.SelectModelIntent
import io.github.hermesandroid.ui.SetThinkingLengthIntent
import io.github.hermesandroid.ui.StopIntent
import io.github.hermesandroid.ui.theme.HermesSpacing
import io.github.hermesandroid.ui.theme.LocalHermesTokens
import kotlinx.coroutines.delay

/** Typed host seam for the platform content picker and attachment preparation. */
interface HermesChatAttachmentHost {
    val adapter: HermesChatAttachmentAdapter?

    fun requestContentUri(onSelected: (String) -> Unit)

    fun setIncomingShareListener(listener: ((IncomingShare) -> Unit)?) {}
}

data class IncomingShare(
    val text: String? = null,
    val uri: String? = null,
    val mimeType: String? = null,
)


enum class ModelChange { IDLE, PENDING, REFUSED, ERROR, CONFIRMED, CLOSED }

/** Presentation diagnostics only. Inventory always comes from the holder's repository. */
data class ModelControlStatus(
    val fence: SessionFence? = null,
    val change: ModelChange = ModelChange.IDLE,
    val message: String? = null,
    val refreshing: Boolean = false,
    val refreshError: String? = null,
    val effortKnown: Boolean = false,
    val delivered: Boolean = false,
) {
    val pending get() = refreshing || change == ModelChange.PENDING
}

interface HermesModelControlPort {
    val repository: ModelInventoryRepository
    val status: ModelControlStatus
    fun nextToken(): String
    fun submit(intent: HermesFeatureIntent, selected: ModelRef?)
    fun refresh(fence: SessionFence, selected: ModelRef?)
    fun synchronize()
    fun busy(): Boolean
}

internal fun HermesUiState.modelReady() = connection.status == ConnectionStatus.CONNECTED &&
    session?.status == SessionStatus.READY && !session.running &&
    !composer.isSending && composer.activeOperationToken == null

/** Injectable presentation input; it exposes only the typed UI contracts to the Compose shell. */
interface HermesChatStateHolder {
    val state: HermesUiState
    val repository: HermesUiRepository?
    val featurePort: HermesFeaturePort?
    val submitText: ((SendMessageIntent) -> Boolean)? get() = null
    val stopText: ((StopIntent) -> Unit)? get() = null
    val attachments: HermesChatAttachmentHost?
    val modelBinding: HermesModelControlPort? get() = null
    /** Latest typed session-selection snapshot; null until a live session owner publishes one. */
    val sessionActions: HermesSessionActions? get() = null
}

/** Display-only feedback. Installation progress is not chat or session readiness.
 *  A null [message] means "resolve the default localized prompt"; a non-blank
 *  caller-supplied message is preserved verbatim as dynamic business text. */
data class ChatStartupStatus(
    val message: String? = null,
    val installPercent: Int? = null,
)

/** Typed connection attach/detach seam wired by the production launcher (#111); no runtime handles. */
interface HermesChatConnectionHost {
    val stateHolder: HermesChatStateHolder?
    val startupStatus: ChatStartupStatus
    fun attach(observer: (HermesChatStateHolder?) -> Unit): AutoCloseable
}

/** Explicit host used until a reviewed live feature adapter is available. */
class DeferredHermesChatHost : HermesChatStateHolder {
    override val state: HermesUiState = HermesUiState(
        connection = io.github.hermesandroid.ui.ConnectionState(
            status = io.github.hermesandroid.ui.ConnectionStatus.DISCONNECTED,
            error = "The local chat service is not available yet.",
        ),
        lastError = io.github.hermesandroid.ui.HermesFeatureError(
            code = io.github.hermesandroid.ui.HermesErrorCode.UNSUPPORTED,
            message = "The local chat service is not available yet.",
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
    internal val modelBinding: HermesModelControlPort? = null,
    private val submitText: ((SendMessageIntent) -> Boolean)? = null,
) {
    internal val sameRepository get() = modelBinding == null || modelBinding.repository === repository
    internal fun isCurrent(fence: SessionFence): Boolean = repository?.state?.sessionFence == fence

    internal fun composerFor(state: HermesUiState) =
        repository?.state?.takeIf { it.sessionFence == state.sessionFence }?.composer ?: state.composer

    // Before a selection, the visible draft must advance the very revision admission checks.
    internal fun attachmentsFor(fence: SessionFence?) = repository?.let { live ->
        synchronized(live) {
            live.takeIf { it.state.sessionFence == fence }?.attachmentOwner?.coordinator
        }
    }

    fun send(intent: SendMessageIntent): HermesChatActionResult = sendDraft(intent, null).action

    // A queued turn has no synchronous result. Only terminal projection may clear its draft.
    internal fun dispatchDraft(intent: SendMessageIntent, adapter: HermesChatAttachmentAdapter?): ChatSendOutcome? {
        if (submitText == null || intent.attachmentSendRequest != null) return sendDraft(intent, adapter)
        val coordinator = attachmentsFor(intent.fence) ?: return ChatSendOutcome(HermesChatActionResult.STALE_SESSION)
        if (intent.attachmentOperation != null || !coordinator.acceptsText(intent.text) ||
            !coordinator.canDispatch(requireNotNull(repository).state.composer, null, null) ||
            !sameRepository || modelBinding?.busy() == true || !submitText(intent)
        ) return ChatSendOutcome(HermesChatActionResult.REJECTED)
        return null
    }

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
            !sameRepository || modelBinding?.busy() == true ||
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
        if (modelBinding != null) return HermesChatActionResult.REJECTED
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
    onOpenSessions: () -> Unit = {},
) {
    val supplied = stateHolder.state
    val binding = stateHolder.modelBinding
    val actions = remember(stateHolder.repository, stateHolder.repository?.attachmentOwner, stateHolder.featurePort, binding) {
        HermesChatActionDispatcher(stateHolder.repository, stateHolder.featurePort, binding, stateHolder.submitText)
    }
    val status = binding?.status
    // Observe delivery here, above both consumers. Never keep a second picker inventory.
    val latest = binding?.repository?.state?.takeIf { actions.sameRepository && it.sessionFence == supplied.sessionFence }
    val state = if (latest == null) supplied else supplied.copy(models = latest.models)
    if (binding != null && latest != null) {
        LaunchedEffect(binding, state, status) {
            binding.synchronize()
            // Normal delivery changes status. A silently retired queue ticket has no callback.
            while (binding.status.pending) {
                delay(250)
                binding.synchronize()
            }
        }
    }
    HermesChatShell(
        state = state,
        actions = actions,
        stopText = stateHolder.stopText,
        onOpenConsole = onOpenConsole,
        modelControls = { surface, nextOperationToken ->
            HermesModelControls(
                state = state,
                actions = actions,
                surface = surface,
                nextOperationToken = if (binding == null) nextOperationToken else binding::nextToken,
            )
        },
        attachmentHost = attachmentHost,
        sessionActions = sessionActions,
        onOpenSessions = onOpenSessions,
    )
}

/** Typed attach/detach wiring used by MainActivity for the admitted production connection (#111). */
@Composable
fun HermesConnectedChatHost(
    connectionHost: HermesChatConnectionHost,
    onOpenConsole: () -> Unit,
    attachmentHost: HermesChatAttachmentHost? = null,
    onOpenSessions: () -> Unit = {},
) {
    var holder by remember(connectionHost) { mutableStateOf(connectionHost.stateHolder) }
    DisposableEffect(connectionHost) {
        val attachment = connectionHost.attach { holder = it }
        onDispose { attachment.close() }
    }
    val current = holder
    if (current != null) {
        HermesChatHost(
            stateHolder = current,
            onOpenConsole = onOpenConsole,
            attachmentHost = attachmentHost ?: current.attachments,
            sessionActions = current.sessionActions,
            onOpenSessions = onOpenSessions,
        )
    } else {
        ChatStartupNotice(connectionHost.startupStatus)
    }
}

@Composable
private fun ChatStartupNotice(status: ChatStartupStatus) {
    val colors = LocalHermesTokens.current.colors
    Column(
        modifier = Modifier.fillMaxSize().background(colors.canvas)
            .verticalScroll(rememberScrollState()).padding(HermesSpacing.ExtraLarge),
        verticalArrangement = Arrangement.Center,
        horizontalAlignment = Alignment.CenterHorizontally,
    ) {
        BasicText(
            text = status.message?.takeIf { it.isNotBlank() } ?: stringResource(R.string.startup_checking_runtime),
            style = TextStyle(color = colors.onCanvas, fontSize = 16.sp),
            modifier = Modifier.testTag("hermes-chat-startup").semantics { liveRegion = LiveRegionMode.Polite },
        )
        // Keep frequent percentage changes readable without announcing every update.
        status.installPercent?.let { percent ->
            BasicText(
                text = "$percent%",
                style = TextStyle(color = colors.onCanvas, fontSize = 16.sp),
                modifier = Modifier.padding(top = HermesSpacing.Small),
            )
        }
    }
}
