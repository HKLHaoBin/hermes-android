package io.github.hermesandroid.ui.chat

import androidx.compose.animation.core.animateFloatAsState
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicText
import androidx.compose.foundation.text.BasicTextField
import androidx.compose.foundation.gestures.awaitEachGesture
import androidx.compose.foundation.gestures.awaitFirstDown
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.input.pointer.PointerEventPass
import androidx.compose.ui.input.pointer.positionChangedIgnoreConsumed
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalFocusManager
import androidx.compose.ui.platform.LocalSoftwareKeyboardController
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.role
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.window.Dialog
import io.github.hermesandroid.R
import io.github.hermesandroid.ui.ConnectionStatus
import io.github.hermesandroid.ui.ComposerAttachmentState
import io.github.hermesandroid.ui.ComposerAttachmentStatus
import io.github.hermesandroid.ui.ComposerState
import io.github.hermesandroid.AttachmentDraft
import io.github.hermesandroid.AttachmentOperation
import io.github.hermesandroid.ui.HermesUiState
import io.github.hermesandroid.ui.MessageRole
import io.github.hermesandroid.ui.MessageState
import io.github.hermesandroid.ui.MessageStatus
import io.github.hermesandroid.ui.SendMessageIntent
import io.github.hermesandroid.ui.SessionStatus
import io.github.hermesandroid.ui.StopIntent
import io.github.hermesandroid.ui.session.HermesSessionInfoSidebarHost
import io.github.hermesandroid.ui.session.SessionInfoSidebarBreakpoint
import io.github.hermesandroid.ui.theme.HermesRadii
import io.github.hermesandroid.ui.theme.HermesSpacing
import io.github.hermesandroid.ui.theme.LocalHermesReducedTransparency
import io.github.hermesandroid.ui.theme.LocalHermesTokens
import java.util.UUID
import ui.feice.mochi.effect.glass.MochiGlassSurface
import ui.feice.mochi.effect.glass.mochiBackdropSource
import ui.feice.mochi.effect.glass.rememberMochiBackdrop

@Composable
fun HermesChatShell(
    state: HermesUiState,
    actions: HermesChatActionDispatcher,
    onOpenConsole: () -> Unit,
    modelControls: (@Composable (Color, () -> String) -> Unit)? = null,
    modifier: Modifier = Modifier,
    attachmentHost: HermesChatAttachmentHost? = null,
    sessionActions: HermesSessionActions? = null,
    onOpenSessions: () -> Unit = {},
    stopText: ((StopIntent) -> Unit)? = null,
) {
    val tokens = LocalHermesTokens.current
    val reducedTransparency = LocalHermesReducedTransparency.current
    val context = LocalContext.current
    val shellAlpha by animateFloatAsState(
        targetValue = 1f,
        animationSpec = tokens.motion.fadeIn,
        label = "hermes-chat-shell-appearance",
    )
    val attachmentCoordinator = actions.attachmentsFor(state.sessionFence)
        ?: remember(actions, state.sessionFence) { HermesComposerAttachmentCoordinator(drafts = null) }
    val composer = actions.composerFor(state)
    val draft = attachmentCoordinator.draftText(composer)
    var actionError by remember(state.sessionFence, attachmentCoordinator) { mutableStateOf<String?>(null) }
    var operationSequence by remember { mutableStateOf(0L) }
    var sessionInfoOpen by remember(state.sessionFence) { mutableStateOf(false) }
    val session = state.session
    val latestState by rememberUpdatedState(state)
    val latestActions by rememberUpdatedState(actions)
    val latestSessions by rememberUpdatedState(sessionActions)
    val latestHost by rememberUpdatedState(attachmentHost)
    // A retained callback belongs to its original editor, never to the latest selection.
    // Only hosts without session actions edit locally; a rejected native write is final.
    fun editDraft(text: String, localEdit: (String) -> Unit): Boolean {
        if (latestActions !== actions || latestState.sessionFence != state.sessionFence) return false
        val write = (latestSessions ?: sessionActions)?.editDraft
        if (write == null) localEdit(text)
        else if (!write(state.sessionFence, attachmentCoordinator, text)) return false
        actionError = null
        return true
    }

    fun withAttachmentOwner(operation: AttachmentOperation, change: AttachmentMutation) {
        val fence = state.sessionFence ?: return
        if (latestActions !== actions || latestState.sessionFence != fence || operation.sessionId != fence.sessionId) return
        val guard = latestSessions?.withAttachmentOwner ?: sessionActions?.withAttachmentOwner
        if (guard != null) {
            guard(fence, attachmentCoordinator, change)
        } else if (actions.attachmentsFor(fence) === attachmentCoordinator) {
            change(actions.composerFor(latestState))
        }
    }

    val shareAttachmentUnsupported = stringResource(R.string.share_attachment_unsupported)
    val shareContentEmpty = stringResource(R.string.share_content_empty)
    DisposableEffect(attachmentHost, actions, attachmentCoordinator, state.sessionFence) {
        val host = attachmentHost
        if (host == null) return@DisposableEffect onDispose {}
        var active = true
        host.setIncomingShareListener { share ->
            if (!active || latestHost !== host || latestActions !== actions ||
                latestState.sessionFence != state.sessionFence) return@setIncomingShareListener
            val currentState = latestState
            val currentActions = latestActions
            val currentSession = currentState.session
            val current = currentActions.composerFor(currentState)
            if (!share.text.isNullOrBlank()) {
                if (!editDraft(share.text) { attachmentCoordinator.editedText = share.text }) {
                    return@setIncomingShareListener
                }
            }
            when {
                share.uri != null && currentSession != null -> host.adapter?.let { adapter ->
                    val operation = attachmentCoordinator.operation
                        ?: AttachmentOperation(currentSession.sessionId, "compose-share-${UUID.randomUUID()}")
                    attachmentCoordinator.select(adapter, operation, share.uri, current) {
                        withAttachmentOwner(operation, it)
                    }
                } ?: attachmentCoordinator.rejectIncomingShare(shareAttachmentUnsupported)
                share.text.isNullOrBlank() -> attachmentCoordinator.rejectIncomingShare(shareContentEmpty)
            }
        }
        onDispose {
            active = false
            host.setIncomingShareListener(null)
        }
    }
    // Only the outstanding picker callback belongs to this composition, not completed picks.
    val pendingPick = remember(attachmentCoordinator) { PendingAttachmentPick() }
    DisposableEffect(attachmentCoordinator) { onDispose { pendingPick.cancel() } }
    val attachmentState = attachmentCoordinator.project(composer)

    val colors = tokens.colors
    val surface = tokens.surfaces.surfaceFor(reducedTransparency)
    val uncertainNotice = stringResource(R.string.attachment_uncertain)
    val rejectionNotice = stringResource(R.string.error_rejected_session_state)
    val errorText = attachmentCoordinator.pickNotice
        ?: attachmentCoordinator.pickNoticeRes?.let { stringResource(it) }
        ?: composerActionNotice(
            actionError,
            attachmentState,
            uncertainNotice,
        ) ?: composer.error
        ?: state.lastError?.message
        ?: state.connection.error
    val canStop = session != null && state.composer.activeOperationToken != null &&
        (state.composer.isSending || session.running || session.status == SessionStatus.STOPPING)
    val canSend = session != null && draft.isNotBlank() &&
        actions.attachmentsFor(session.fence) === attachmentCoordinator &&
        attachmentCoordinator.canSend(composer, attachmentCoordinator.operation) &&
        (attachmentState.isEmpty() || attachmentHost?.adapter != null)

    val sendDeferred = stringResource(R.string.error_send_deferred)
    val sendProviderUnavailable = stringResource(R.string.error_send_provider_unavailable)
    val sendUnsupported = stringResource(R.string.error_send_unsupported)
    val sendStaleSession = stringResource(R.string.error_send_stale_session)
    val stopDeferred = stringResource(R.string.error_stop_deferred)
    val stopProviderUnavailable = stringResource(R.string.error_stop_provider_unavailable)
    val stopUnsupported = stringResource(R.string.error_stop_unsupported)
    val stopStaleSession = stringResource(R.string.error_stop_stale_session)
    val stopRejected = stringResource(R.string.error_stop_rejected)
    val draftRetained = stringResource(R.string.error_draft_retained)

    val backdrop = rememberMochiBackdrop(colors.canvas)
    val solidBarBackground = if (reducedTransparency) surface else Color.Transparent
    val chatContent: @Composable ColumnScope.(ChatLayoutSpec) -> Unit = { layout ->
        MochiGlassSurface(
            modifier = Modifier.fillMaxWidth().background(solidBarBackground),
            backdrop = backdrop,
            cornerRadius = HermesRadii.Panel,
        ) {
            ChatHeader(
                title = session?.title?.takeIf { it.isNotBlank() } ?: stringResource(R.string.chat_title_default),
                connectionStatus = state.connection.status,
                sessionStatus = session?.status,
                surface = surface,
                onOpenSessionInfo = { sessionInfoOpen = true },
                onOpenConsole = onOpenConsole,
                sessionActions = sessionActions,
                onOpenSessions = onOpenSessions,
            )
        }

        modelControls?.invoke(surface) {
            operationSequence += 1
            nextOperationToken("model", operationSequence)
        }

        StatusBanner(
            state = state,
            surface = surface,
        )

        Transcript(
            state = state,
            surface = surface,
            modifier = if (layout.compactLandscape) {
                Modifier.height(layout.transcriptHeight).fillMaxWidth()
            } else {
                Modifier.weight(1f).fillMaxWidth()
            },
        )

        if (!errorText.isNullOrBlank()) {
            Box(
                modifier = Modifier
                    .fillMaxWidth()
                    .clip(RoundedCornerShape(HermesRadii.Medium))
                    .background(colors.errorContainer)
                    .border(HermesSpacing.Hairline, colors.error, RoundedCornerShape(HermesRadii.Medium))
                    .semantics {
                        contentDescription = context.getString(R.string.error_box_description, errorText)
                    }
                    .testTag("hermes-chat-error")
                    .padding(HermesSpacing.Medium),
            ) {
                BasicText(
                    text = errorText,
                    style = TextStyle(color = colors.onErrorContainer, fontSize = 14.sp),
                )
            }
        }

        MochiGlassSurface(
            modifier = Modifier.fillMaxWidth().background(solidBarBackground),
            backdrop = backdrop,
            cornerRadius = HermesRadii.Panel,
        ) {
            Composer(
                draft = draft,
                canSend = canSend,
                canStop = canStop,
                surface = surface,
                compactLandscape = layout.compactLandscape,
                editDraft = ::editDraft,
                onDraftChanged = {
                    attachmentCoordinator.editedText = it
                },
                onSend = send@{
                val currentSession = session ?: return@send
                val current = latestActions.composerFor(latestState)
                val text = attachmentCoordinator.draftText(current)
                if (text.isBlank() || latestState.sessionFence != currentSession.fence ||
                    latestActions.attachmentsFor(currentSession.fence) !== attachmentCoordinator ||
                    !attachmentCoordinator.canSend(current, attachmentCoordinator.operation)
                ) return@send
                operationSequence += 1
                val request = attachmentCoordinator.request(text)
                val intent = SendMessageIntent(
                    fence = currentSession.fence,
                    operationToken = request?.draft?.operation?.operationToken ?: nextOperationToken("send", operationSequence),
                    text = text,
                    attachmentSendRequest = request,
                )
                val outcome = latestActions.dispatchDraft(intent, latestHost?.adapter) ?: run {
                    actionError = null
                    return@send
                }
                when (outcome.action) {
                    HermesChatActionResult.APPLIED -> {
                        if (outcome.clearDraft) {
                            pendingPick.cancel()
                            actionError = null
                        } else {
                            actionError = draftRetained
                        }
                    }
                    HermesChatActionResult.DEFERRED -> {
                        actionError = sendDeferred
                    }
                    HermesChatActionResult.PROVIDER_UNAVAILABLE -> {
                        actionError = sendProviderUnavailable
                    }
                    HermesChatActionResult.UNSUPPORTED -> {
                        actionError = sendUnsupported
                    }
                    HermesChatActionResult.STALE_SESSION -> {
                        actionError = sendStaleSession
                    }
                    HermesChatActionResult.REJECTED -> {
                        actionError = rejectedSendNotice(request?.draft, latestActions.composerFor(latestState), rejectionNotice)
                    }
                }
            },
            onStop = stop@{
                val currentSession = session ?: return@stop
                val target = state.composer.activeOperationToken ?: return@stop
                val intent = StopIntent(
                    fence = currentSession.fence,
                    operationToken = "compose-stop-${UUID.randomUUID()}",
                    targetOperationToken = target,
                )
                if (stopText != null) {
                    actionError = null
                    stopText(intent)
                    return@stop
                }
                when (actions.stop(intent)) {
                    HermesChatActionResult.APPLIED -> Unit
                    HermesChatActionResult.DEFERRED -> {
                        actionError = stopDeferred
                    }
                    HermesChatActionResult.PROVIDER_UNAVAILABLE -> {
                        actionError = stopProviderUnavailable
                    }
                    HermesChatActionResult.UNSUPPORTED -> {
                        actionError = stopUnsupported
                    }
                    HermesChatActionResult.STALE_SESSION -> {
                        actionError = stopStaleSession
                    }
                    HermesChatActionResult.REJECTED -> {
                        actionError = stopRejected
                    }
                }
            },
            attachmentState = attachmentState,
            canRemove = { item ->
                session != null && actions.attachmentsFor(session.fence) === attachmentCoordinator &&
                    attachmentCoordinator.canRemove(item, composer)
            },
            onRemove = remove@{ item ->
                val fence = session?.fence ?: return@remove
                if (latestState.sessionFence != fence || latestActions.attachmentsFor(fence) !== attachmentCoordinator) return@remove
                attachmentCoordinator.remove(item, latestActions.composerFor(latestState))
            },
            canPick = session != null && attachmentHost?.adapter != null &&
                actions.attachmentsFor(session.fence) === attachmentCoordinator &&
                attachmentCoordinator.canPick(composer, session.fence),
            onPickAttachment = pick@{
                val currentSession = session ?: return@pick
                val host = latestHost ?: return@pick
                if (host.adapter == null || latestState.sessionFence != currentSession.fence ||
                    latestActions.attachmentsFor(currentSession.fence) !== attachmentCoordinator
                ) return@pick
                val current = latestActions.composerFor(latestState)
                if (!attachmentCoordinator.canPick(current, currentSession.fence)) return@pick
                val operation = attachmentCoordinator.retryOperation(current, currentSession.fence)
                    ?: attachmentCoordinator.operation
                    ?: AttachmentOperation(currentSession.sessionId, "compose-attachment-${UUID.randomUUID()}")
                val request = pendingPick.begin(operation)
                host.requestContentUri selected@{ uri ->
                    if (latestHost !== host || latestActions !== actions ||
                        latestState.sessionFence != currentSession.fence || !latestActions.isCurrent(currentSession.fence) ||
                        latestActions.attachmentsFor(currentSession.fence) !== attachmentCoordinator ||
                        latestActions.composerFor(latestState) != current || !pendingPick.consume(request)
                    ) return@selected
                    val adapter = host.adapter ?: return@selected
                    attachmentCoordinator.select(adapter, request.operation, uri, current) {
                        withAttachmentOwner(request.operation, it)
                    }
                }
            },
            )
        }
    }

    BoxWithConstraints(
        modifier = modifier.fillMaxSize().background(colors.canvas).alpha(shellAlpha),
    ) {
        // Recording the shell would include the glass surface that samples this layer.
        Spacer(Modifier.matchParentSize().mochiBackdropSource(backdrop).background(colors.canvas))
        val layout = chatLayoutSpec(maxWidth, maxHeight)
        // Only inset the chat: the host needs the full width to choose its own layout.
        val sidebarSpace = if (sessionInfoOpen && maxWidth >= SessionInfoSidebarBreakpoint) {
            380.dp // WideSidebarSurface's maximum panel width.
        } else {
            0.dp
        }
        Column(
            modifier = Modifier
                .fillMaxSize()
                .padding(end = sidebarSpace)
                .padding(horizontal = HermesSpacing.Large, vertical = HermesSpacing.Medium)
                .then(if (layout.compactLandscape) Modifier.verticalScroll(rememberScrollState()) else Modifier),
            verticalArrangement = Arrangement.spacedBy(
                if (layout.compactLandscape) HermesSpacing.Small else HermesSpacing.Medium,
            ),
            content = { chatContent(layout) },
        )
        HermesSessionInfoSidebarHost(
            state = state,
            isOpen = sessionInfoOpen,
            onDismissRequest = { sessionInfoOpen = false },
        )
    }
}

private fun nextOperationToken(prefix: String, sequence: Long): String = "compose-$prefix-$sequence"

// REJECTED also represents an applied SendFailed. Let the projected rows own uncertainty
// only when the repository recorded it for the entire submitted operation.
internal fun rejectedSendNotice(
    draft: AttachmentDraft?,
    composer: ComposerState,
    rejection: String,
): String? {
    if (draft == null && !composer.error.isNullOrBlank()) return null
    if (draft != null) {
        val ids = draft.attachments.map { it.identity.attachmentId }.toSet()
        val bindings = composer.attachmentOperations
        if (ids.isNotEmpty() && bindings.size == ids.size && composer.attachments.size == ids.size &&
            bindings.all { it.sessionId == draft.operation.sessionId && it.operationToken == draft.operation.operationToken } &&
            bindings.map { it.attachmentId }.toSet() == ids && composer.attachments.map { it.attachmentId }.toSet() == ids &&
            composer.attachments.all { it.status == ComposerAttachmentStatus.UNCERTAIN }
        ) return null
    }
    return rejection
}

internal fun composerActionNotice(
    actionError: String?,
    rows: List<ComposerAttachmentState>,
    uncertainNotice: String,
): String? =
    actionError ?: if (rows.any { it.status == ComposerAttachmentStatus.UNCERTAIN }) {
        uncertainNotice
    } else null

internal data class ChatLayoutSpec(
    val compactLandscape: Boolean,
    val transcriptHeight: androidx.compose.ui.unit.Dp,
)

internal fun chatLayoutSpec(
    maxWidth: androidx.compose.ui.unit.Dp,
    maxHeight: androidx.compose.ui.unit.Dp,
): ChatLayoutSpec {
    val compactLandscape = maxWidth > maxHeight && maxHeight < 600.dp
    return ChatLayoutSpec(
        compactLandscape = compactLandscape,
        // The compact stack scrolls; its nested LazyColumn needs a finite viewport.
        transcriptHeight = if (compactLandscape) 120.dp else 0.dp,
    )
}

@Composable
private fun ChatHeader(
    title: String,
    connectionStatus: ConnectionStatus,
    sessionStatus: SessionStatus?,
    surface: Color,
    onOpenSessionInfo: () -> Unit,
    onOpenConsole: () -> Unit,
    sessionActions: HermesSessionActions?,
    onOpenSessions: () -> Unit,
) {
    val tokens = LocalHermesTokens.current
    var menuOpen by remember { mutableStateOf(false) }
    Row(
        modifier = Modifier.fillMaxWidth(),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(HermesSpacing.Medium),
    ) {
        Column(modifier = Modifier.weight(1f)) {
            Row(
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(HermesSpacing.Small),
            ) {
                BasicText(
                    text = title,
                    maxLines = 2,
                    overflow = TextOverflow.Ellipsis,
                    modifier = Modifier
                        .weight(1f, fill = false)
                        .clickable(onClick = onOpenSessionInfo)
                        .semantics { role = Role.Button },
                    style = TextStyle(color = tokens.colors.onCanvas, fontSize = 24.sp),
                )
                // Compact inline readiness marker that shares the title row; it never
                // occupies its own line. The "connected" semantics node exists only when
                // the connection is CONNECTED and the session itself is not LOADING or
                // ERROR; every abnormal status is described by StatusBanner alone, so a
                // screen reader never hears "connected" alongside a loading/error banner.
                // The fixed-size placeholder keeps the title row width stable whether
                // the colored marker node is mounted or not.
                val sessionReady = sessionStatus != SessionStatus.LOADING &&
                    sessionStatus != SessionStatus.ERROR
                val connected = connectionStatus == ConnectionStatus.CONNECTED && sessionReady
                val connectedDescription = stringResource(R.string.status_label_connected)
                Box(modifier = Modifier.size(8.dp)) {
                    if (connected) {
                        Box(
                            modifier = Modifier
                                .size(8.dp)
                                .background(tokens.colors.accent, CircleShape)
                                .semantics { contentDescription = connectedDescription },
                        )
                    }
                }
            }
            if (sessionActions != null) SessionEntry(sessionActions, surface, onOpenSessions)
        }
        ActionButton(
            label = stringResource(R.string.action_more),
            description = stringResource(R.string.action_more_description),
            tag = "hermes-chat-more",
            enabled = true,
            onClick = { menuOpen = true },
            surface = surface,
        )
    }
    if (menuOpen) {
        Dialog(onDismissRequest = { menuOpen = false }) {
            Column(verticalArrangement = Arrangement.spacedBy(HermesSpacing.Small)) {
                ActionButton(
                    label = stringResource(R.string.action_info),
                    description = stringResource(R.string.action_info_description),
                    tag = "hermes-chat-session-info",
                    enabled = true,
                    onClick = {
                        menuOpen = false
                        onOpenSessionInfo()
                    },
                    surface = surface,
                )
                ActionButton(
                    label = stringResource(R.string.action_console),
                    description = stringResource(R.string.action_console_description),
                    tag = "hermes-chat-console",
                    enabled = true,
                    onClick = {
                        menuOpen = false
                        onOpenConsole()
                    },
                    surface = surface,
                )
            }
        }
    }
}

@Composable
private fun StatusBanner(
    state: HermesUiState,
    surface: Color,
) {
    val tokens = LocalHermesTokens.current
    val context = LocalContext.current
    val session = state.session
    val ready = state.connection.status == ConnectionStatus.CONNECTED &&
        session?.status != SessionStatus.LOADING && session?.status != SessionStatus.ERROR
    if (ready) return
    val text = when {
        session?.status == SessionStatus.LOADING -> stringResource(R.string.status_loading_session)
        state.connection.status == ConnectionStatus.CONNECTING -> stringResource(R.string.status_connecting)
        state.connection.status == ConnectionStatus.ERROR -> stringResource(R.string.status_connection_error)
        state.connection.status == ConnectionStatus.DEGRADED -> stringResource(R.string.status_connection_degraded)
        state.connection.status == ConnectionStatus.DISCONNECTED -> stringResource(R.string.status_disconnected)
        session?.status == SessionStatus.ERROR -> stringResource(R.string.status_session_error)
        else -> return
    }
    val isError = state.connection.status == ConnectionStatus.ERROR ||
        state.session?.status == SessionStatus.ERROR
    val bannerBackground = if (isError) tokens.colors.errorContainer else surface
    val bannerContent = if (isError) tokens.colors.onErrorContainer else tokens.colors.onSurface
    Box(
        modifier = Modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(HermesRadii.Medium))
            .background(bannerBackground)
            .border(HermesSpacing.Hairline, tokens.colors.outline, RoundedCornerShape(HermesRadii.Medium))
            .semantics { contentDescription = context.getString(R.string.banner_description, text) }
            .testTag("hermes-chat-connection-status")
            .padding(horizontal = HermesSpacing.Medium, vertical = HermesSpacing.Small),
    ) {
        BasicText(
            text = text,
            style = TextStyle(color = bannerContent, fontSize = 14.sp),
        )
    }
}

@Composable
private fun Transcript(
    state: HermesUiState,
    surface: Color,
    modifier: Modifier,
) {
    val tokens = LocalHermesTokens.current
    val focusManager = LocalFocusManager.current
    val keyboardController = LocalSoftwareKeyboardController.current
    val transcriptDescription = stringResource(R.string.transcript_description)
    LazyColumn(
        modifier = modifier
            .pointerInput(focusManager, keyboardController) {
                awaitEachGesture {
                    awaitFirstDown(requireUnconsumed = false, pass = PointerEventPass.Final)
                    var moved = false
                    do {
                        val event = awaitPointerEvent(PointerEventPass.Final)
                        moved = moved || event.changes.any { it.positionChangedIgnoreConsumed() }
                    } while (event.changes.any { it.pressed })
                    if (!moved) {
                        focusManager.clearFocus()
                        keyboardController?.hide()
                    }
                }
            }
            .semantics { contentDescription = transcriptDescription }
            .testTag("hermes-chat-messages"),
        contentPadding = PaddingValues(HermesSpacing.Medium),
        verticalArrangement = Arrangement.spacedBy(HermesSpacing.Small),
    ) {
        if (state.messages.isEmpty()) {
            item(key = "empty-transcript") {
                val emptyDescription = stringResource(R.string.transcript_empty_description)
                BasicText(
                    text = stringResource(R.string.transcript_empty),
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(vertical = HermesSpacing.ExtraLarge)
                        .semantics { contentDescription = emptyDescription },
                    style = TextStyle(color = tokens.colors.onSurfaceVariant, fontSize = 15.sp),
                )
            }
        }
        items(
            items = state.messages,
            key = { message -> message.id },
        ) { message ->
            MessageBubble(message = message)
        }
    }
}

@Composable
private fun MessageBubble(message: MessageState) {
    val tokens = LocalHermesTokens.current
    val context = LocalContext.current
    val isUser = message.role == MessageRole.USER
    val roleLabelText = message.role.roleLabel()
    val roleDescription = context.getString(R.string.message_role_description, roleLabelText)
    Row(
        modifier = Modifier.fillMaxWidth(),
        horizontalArrangement = if (isUser) Arrangement.End else Arrangement.Start,
    ) {
        Box(
            modifier = Modifier
                .widthIn(max = 560.dp)
                .semantics { contentDescription = roleDescription }
                .testTag("hermes-chat-message-${message.id}")
                .padding(HermesSpacing.Medium),
        ) {
            Column(verticalArrangement = Arrangement.spacedBy(HermesSpacing.XSmall)) {
                BasicText(
                    text = roleLabelText,
                    style = TextStyle(color = tokens.colors.onSurfaceVariant, fontSize = 12.sp),
                )
                BasicText(
                    text = message.text,
                    style = TextStyle(color = tokens.colors.onSurface, fontSize = 16.sp),
                )
                if (message.status != MessageStatus.COMPLETE) {
                    BasicText(
                        text = message.status.statusLabel(),
                        style = TextStyle(color = tokens.colors.onSurfaceVariant, fontSize = 12.sp),
                    )
                }
            }
        }
    }
}

@Composable
private fun Composer(
    draft: String,
    canSend: Boolean,
    canStop: Boolean,
    surface: Color,
    compactLandscape: Boolean,
    editDraft: (String, (String) -> Unit) -> Boolean,
    onDraftChanged: (String) -> Unit,
    onSend: () -> Unit,
    onStop: () -> Unit,
    attachmentState: List<ComposerAttachmentState>,
    canRemove: (ComposerAttachmentState) -> Boolean,
    onRemove: (ComposerAttachmentState) -> Unit,
    canPick: Boolean,
    onPickAttachment: () -> Unit,
) {
    val tokens = LocalHermesTokens.current
    val context = LocalContext.current
    Column(verticalArrangement = Arrangement.spacedBy(HermesSpacing.Small)) {
        if (attachmentState.isNotEmpty()) {
            BoxWithConstraints {
                val listLimit = minOf(120.dp, maxHeight / 4)
                LazyColumn(
                    modifier = Modifier.fillMaxWidth().heightIn(max = listLimit)
                        .testTag("hermes-chat-attachments"),
                    verticalArrangement = Arrangement.spacedBy(HermesSpacing.Small),
                ) {
                    items(attachmentState) { attachment ->
                        val name = attachment.filename.take(96).dropLastWhile { it.isHighSurrogate() }
                        val reason = attachment.failureCode?.let {
                            context.getString(R.string.attachment_failure_format, it.take(64))
                        }.orEmpty()
                        val size = if (attachment.status == ComposerAttachmentStatus.READY) {
                            attachment.sizeBytes?.let {
                                context.getString(R.string.attachment_size_format, it)
                            }.orEmpty()
                        } else ""
                        BasicText(
                            text = context.getString(
                                R.string.attachment_row_format,
                                attachment.status.attachmentStatusLabel(),
                                reason,
                                size,
                                name,
                            ),
                            maxLines = 2,
                            overflow = TextOverflow.Ellipsis,
                            modifier = Modifier.testTag("hermes-chat-attachment-${attachment.selectionId}"),
                            style = TextStyle(color = tokens.colors.onSurfaceVariant, fontSize = 13.sp),
                        )
                        if (canRemove(attachment)) {
                            ActionButton(
                                label = stringResource(R.string.composer_attachment_remove),
                                description = context.getString(
                                    R.string.composer_attachment_remove_description,
                                    name,
                                ),
                                tag = "hermes-chat-remove-${attachment.selectionId}",
                                enabled = true,
                                onClick = { onRemove(attachment) },
                                surface = surface,
                            )
                        }
                    }
                }
            }
        }
        val inputRowModifier = if (compactLandscape) {
            // The scrolling shell measures children with unbounded height; a
            // ColumnScope weight there collapses this row, hiding its controls.
            Modifier.fillMaxWidth()
        } else {
            Modifier.weight(1f, fill = false).fillMaxWidth()
        }
        Row(
            modifier = inputRowModifier
                .clip(RoundedCornerShape(HermesRadii.Panel))
                .background(surface)
                .border(HermesSpacing.Hairline, tokens.colors.outline, RoundedCornerShape(HermesRadii.Panel))
                .padding(HermesSpacing.Small),
            verticalAlignment = Alignment.Bottom,
            horizontalArrangement = Arrangement.spacedBy(HermesSpacing.Small),
        ) {
            ActionButton(
                label = "📎",
                description = stringResource(R.string.composer_attachment_description),
                tag = "hermes-chat-attachment",
                enabled = canPick,
                onClick = onPickAttachment,
                surface = surface,
            )
            Box(
                modifier = Modifier
                    .weight(1f)
                    // The field fills its cap even for one line. Keep 48dp plus padding
                    // in compact mode so the transcript can share the view with the controls.
                    .heightIn(min = 56.dp, max = if (compactLandscape) 72.dp else 160.dp)
                    .padding(horizontal = HermesSpacing.Small, vertical = HermesSpacing.Medium),
            ) {
                if (draft.isEmpty()) {
                    BasicText(
                        text = stringResource(R.string.composer_hint),
                        style = TextStyle(color = tokens.colors.onSurfaceVariant, fontSize = 16.sp),
                    )
                }
                BasicTextField(
                    value = draft,
                    onValueChange = { text -> editDraft(text, onDraftChanged) },
                    modifier = Modifier.fillMaxSize(),
                    textStyle = TextStyle(color = tokens.colors.onSurface, fontSize = 16.sp),
                    maxLines = 8,
                )
            }
            if (canStop) {
                ActionButton(
                    label = stringResource(R.string.action_stop),
                    description = stringResource(R.string.action_stop_description),
                    tag = "hermes-chat-stop",
                    enabled = canStop,
                    onClick = onStop,
                    surface = surface,
                )
            } else {
                ActionButton(
                    label = stringResource(R.string.action_send),
                    description = stringResource(R.string.action_send_description),
                    tag = "hermes-chat-send",
                    enabled = canSend,
                    onClick = onSend,
                    surface = surface,
                )
            }
        }
    }
}

@Composable
internal fun ActionButton(
    label: String,
    description: String,
    tag: String,
    enabled: Boolean,
    onClick: () -> Unit,
    surface: Color,
    modifier: Modifier = Modifier,
) {
    val tokens = LocalHermesTokens.current
    val buttonColor = if (enabled) tokens.colors.accent else surface
    val contentColor = if (enabled) tokens.colors.onAccent else tokens.colors.onSurfaceVariant
    Box(
        modifier = modifier
            // Keep the full interactive surface at Material's minimum touch target,
            // including compact labels such as the attachment icon.
            .widthIn(min = 48.dp)
            .heightIn(min = 48.dp)
            .clip(RoundedCornerShape(HermesRadii.Capsule))
            .background(buttonColor)
            .border(HermesSpacing.Hairline, tokens.colors.outline, RoundedCornerShape(HermesRadii.Capsule))
            .semantics {
                contentDescription = description
                role = Role.Button
            }
            .testTag(tag)
            .clickable(enabled = enabled, role = Role.Button, onClick = onClick)
            .padding(horizontal = HermesSpacing.Medium, vertical = HermesSpacing.Small),
        contentAlignment = Alignment.Center,
    ) {
        BasicText(
            text = label,
            style = TextStyle(color = contentColor, fontSize = 14.sp),
        )
    }
}

@Composable
private fun ConnectionStatus.connectionLabel(): String = when (this) {
    ConnectionStatus.CONNECTING -> stringResource(R.string.status_label_connecting)
    ConnectionStatus.CONNECTED -> stringResource(R.string.status_label_connected)
    ConnectionStatus.DEGRADED -> stringResource(R.string.status_label_degraded)
    ConnectionStatus.ERROR -> stringResource(R.string.status_label_error)
    ConnectionStatus.DISCONNECTED -> stringResource(R.string.status_label_disconnected)
}

@Composable
private fun MessageRole.roleLabel(): String = when (this) {
    MessageRole.USER -> stringResource(R.string.role_user)
    MessageRole.ASSISTANT -> stringResource(R.string.role_assistant)
    MessageRole.SYSTEM -> stringResource(R.string.role_system)
    MessageRole.TOOL -> stringResource(R.string.role_tool)
}

@Composable
private fun MessageStatus.statusLabel(): String = when (this) {
    MessageStatus.PENDING -> stringResource(R.string.message_status_pending)
    MessageStatus.STREAMING -> stringResource(R.string.message_status_streaming)
    MessageStatus.COMPLETE -> ""
    MessageStatus.FAILED -> stringResource(R.string.message_status_failed)
    MessageStatus.STOPPED -> stringResource(R.string.message_status_stopped)
}

@Composable
private fun ComposerAttachmentStatus.attachmentStatusLabel(): String = when (this) {
    ComposerAttachmentStatus.PREPARING -> stringResource(R.string.attachment_status_preparing)
    ComposerAttachmentStatus.READY -> stringResource(R.string.attachment_status_ready)
    ComposerAttachmentStatus.UPLOADING -> stringResource(R.string.attachment_status_uploading)
    ComposerAttachmentStatus.CONFIRMED -> stringResource(R.string.attachment_status_confirmed)
    ComposerAttachmentStatus.FAILED -> stringResource(R.string.attachment_status_failed)
    ComposerAttachmentStatus.UNCERTAIN -> stringResource(R.string.attachment_status_uncertain)
    ComposerAttachmentStatus.UNSUPPORTED -> stringResource(R.string.attachment_status_unsupported)
}
