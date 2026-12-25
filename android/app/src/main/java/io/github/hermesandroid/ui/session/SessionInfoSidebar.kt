package io.github.hermesandroid.ui.session

import androidx.activity.compose.BackHandler
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.text.BasicText
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.heading
import androidx.compose.ui.semantics.role
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.window.DialogProperties
import io.github.hermesandroid.R
import io.github.hermesandroid.ui.ConnectionStatus
import io.github.hermesandroid.ui.ContextUsageState
import io.github.hermesandroid.ui.HermesUiState
import io.github.hermesandroid.ui.ModelInventoryState
import io.github.hermesandroid.ui.ModelRef
import io.github.hermesandroid.ui.SessionStatus
import io.github.hermesandroid.ui.TerminalStatus
import io.github.hermesandroid.ui.ThinkingLength
import io.github.hermesandroid.ui.theme.HermesRadii
import io.github.hermesandroid.ui.theme.HermesSpacing
import io.github.hermesandroid.ui.theme.LocalHermesReducedTransparency
import io.github.hermesandroid.ui.theme.LocalHermesTokens
import kotlin.math.roundToInt

/**
 * Issue #38 integration hook. The future Compose chat root owns [isOpen] and
 * passes its canonical HermesUiState unchanged; this host performs no reads or
 * writes outside the supplied snapshot.
 *
 * Compact widths use a modal right sheet. Wide layouts use an in-place right
 * panel so the chat root can reserve its width when it composes this host.
 */
@Composable
fun HermesSessionInfoSidebarHost(
    state: HermesUiState,
    isOpen: Boolean,
    onDismissRequest: () -> Unit,
    modifier: Modifier = Modifier,
) {
    if (!isOpen) return

    BoxWithConstraints(modifier = modifier.fillMaxSize()) {
        if (maxWidth < SessionInfoSidebarBreakpoint) {
            Dialog(
                onDismissRequest = onDismissRequest,
                properties = DialogProperties(
                    dismissOnBackPress = true,
                    dismissOnClickOutside = true,
                    usePlatformDefaultWidth = false,
                ),
            ) {
                CompactSidebarSurface(
                    projection = projectSessionInfoSidebar(state),
                    onDismissRequest = onDismissRequest,
                )
            }
        } else {
            WideSidebarSurface(
                projection = projectSessionInfoSidebar(state),
                onDismissRequest = onDismissRequest,
            )
        }
    }
}

internal val SessionInfoSidebarBreakpoint = 600.dp

internal enum class SidebarValueState {
    LOADING,
    UNKNOWN,
    AVAILABLE,
    UNAVAILABLE,
    DEGRADED,
    ERROR,
    CONNECTING,
    DISCONNECTED,
}

/**
 * One sidebar metadata row. [rowKey] is an English, locale-stable identifier used
 * for the test tag; [labelRes] resolves the localized fixed label in the
 * composable layer. [value] keeps dynamic data verbatim (model ids, paths,
 * filenames, raw provider errors); only the fixed label and status wording are
 * localized. [label] is the already-localized label attached by the composable
 * host; it defaults to an empty string in the pure projection so the generated
 * [copy] can replace it with the resolved display text.
 */
internal data class SessionInfoSidebarRow(
    val rowKey: String,
    val labelRes: Int,
    val value: String,
    val state: SidebarValueState,
    val label: String = "",
) {
    /**
     * Localized accessibility label for the row. The label itself is resolved by
     * the composable host; this plain holder stores the stable key and the
     * already-localized label so semantics lambda bodies never call resource APIs.
     */
    val semanticsLabel: String get() = "$label: $value"

    val testTag: String get() = "hermes-session-info-row-$rowKey"
}

internal data class SessionInfoSidebarProjection(
    val rows: List<SessionInfoSidebarRow>,
    val sessionId: String?,
    val generation: Long?,
    val sessionMissing: Boolean,
)

/** Pure read-only projection from the canonical #35 state contract. */
internal fun projectSessionInfoSidebar(state: HermesUiState): SessionInfoSidebarProjection {
    val session = state.session
    val sessionLoading = session?.status == SessionStatus.LOADING
    val sessionError = session?.status == SessionStatus.ERROR
    val sessionState = when {
        sessionLoading -> SidebarValueState.LOADING
        sessionError -> SidebarValueState.ERROR
        session == null -> SidebarValueState.UNAVAILABLE
        session.status == SessionStatus.UNKNOWN -> SidebarValueState.UNKNOWN
        else -> SidebarValueState.AVAILABLE
    }
    val sessionRowValue = when (sessionState) {
        SidebarValueState.LOADING -> SidebarRowValue.StateOnly
        SidebarValueState.ERROR -> SidebarRowValue.StateOnly
        SidebarValueState.UNAVAILABLE -> SidebarRowValue.NoSession
        SidebarValueState.UNKNOWN -> SidebarRowValue.StateOnly
        SidebarValueState.DEGRADED -> SidebarRowValue.StateOnly
        SidebarValueState.CONNECTING, SidebarValueState.DISCONNECTED -> SidebarRowValue.StateOnly
        SidebarValueState.AVAILABLE -> SidebarRowValue.SessionTitle(session?.title?.takeIf { it.isNotBlank() })
    }
    val connectionRow = connectionRow(state.connection.status, state.connection.error)
    val contextRow = contextRow(state.contextUsage, sessionLoading, session == null)
    val currentModelRow = modelRow("current-model", R.string.sidebar_row_current_model,
        state.models, sessionLoading, session == null) { it.currentModel?.let(::modelIdentity) }
    val defaultModelRow = modelRow("default-model", R.string.sidebar_row_default_model,
        state.models, sessionLoading, session == null) { it.defaultModel?.let(::modelIdentity) }
    val availableModelsRow = availableModelsRow(state.models, sessionLoading, session == null)
    val thinkingRow = thinkingRow(state.models, sessionLoading, session == null)
    val workspaceRow = workspaceRow(state, sessionLoading, session == null)
    val terminalRow = terminalRow(state, sessionLoading, session == null)

    return SessionInfoSidebarProjection(
        rows = listOf(
            SessionInfoSidebarRow("session", R.string.sidebar_row_session, sessionRowValue.rawValue, sessionState),
            connectionRow,
            contextRow,
            currentModelRow,
            defaultModelRow,
            availableModelsRow,
            thinkingRow,
            workspaceRow,
            terminalRow,
        ),
        sessionId = session?.sessionId,
        generation = session?.generation,
        sessionMissing = session == null,
    )
}

/** Value shape for a row; localized wording is attached by the composable host. */
private sealed class SidebarRowValue {
    data object StateOnly : SidebarRowValue()
    data object NoSession : SidebarRowValue()
    data class SessionTitle(val title: String?) : SidebarRowValue()

    val rawValue: String get() = when (this) {
        is StateOnly -> ""
        is NoSession -> ""
        is SessionTitle -> title ?: ""
    }
}

private fun connectionRow(status: ConnectionStatus, error: String?): SessionInfoSidebarRow {
    val state = when (status) {
        ConnectionStatus.CONNECTING -> SidebarValueState.CONNECTING
        ConnectionStatus.CONNECTED -> SidebarValueState.AVAILABLE
        ConnectionStatus.DEGRADED -> SidebarValueState.DEGRADED
        ConnectionStatus.ERROR -> SidebarValueState.ERROR
        ConnectionStatus.DISCONNECTED -> SidebarValueState.DISCONNECTED
    }
    val errorRaw = error?.takeIf { it.isNotBlank() }
    return SessionInfoSidebarRow(
        rowKey = "connection",
        labelRes = R.string.sidebar_row_connection,
        value = errorRaw ?: "",
        state = state,
    )
}

private fun modelIdentity(model: ModelRef): String =
    model.providerId?.let { provider -> "$provider/${model.modelId}" } ?: model.modelId

private fun contextRow(
    context: ContextUsageState,
    sessionLoading: Boolean,
    noSession: Boolean,
): SessionInfoSidebarRow {
    if (sessionLoading) return SessionInfoSidebarRow("context-usage", R.string.sidebar_row_context_usage,
        "", SidebarValueState.LOADING)
    if (noSession) return SessionInfoSidebarRow("context-usage", R.string.sidebar_row_context_usage,
        "", SidebarValueState.UNAVAILABLE)

    val maximum = context.maximumTokens
    if (maximum == null || maximum <= 0L) {
        return SessionInfoSidebarRow("context-usage", R.string.sidebar_row_context_usage,
            "", SidebarValueState.UNKNOWN)
    }
    val used = context.usedTokens.coerceAtLeast(0L)
    val percentage = (used.toDouble() / maximum.toDouble()).coerceIn(0.0, 1.0)
    return SessionInfoSidebarRow(
        rowKey = "context-usage",
        labelRes = R.string.sidebar_row_context_usage,
        value = "$used / $maximum tokens (${(percentage * 100).roundToInt()}%)",
        state = SidebarValueState.AVAILABLE,
    )
}

private fun modelRow(
    rowKey: String,
    labelRes: Int,
    models: ModelInventoryState,
    sessionLoading: Boolean,
    noSession: Boolean,
    value: (ModelInventoryState) -> String?,
): SessionInfoSidebarRow {
    if (sessionLoading || models.isLoading) return SessionInfoSidebarRow(rowKey, labelRes, "", SidebarValueState.LOADING)
    if (models.error != null) return SessionInfoSidebarRow(rowKey, labelRes, models.error, SidebarValueState.ERROR)
    if (noSession) return SessionInfoSidebarRow(rowKey, labelRes, "", SidebarValueState.UNAVAILABLE)
    return value(models)?.let { SessionInfoSidebarRow(rowKey, labelRes, it, SidebarValueState.AVAILABLE) }
        ?: SessionInfoSidebarRow(rowKey, labelRes, "", SidebarValueState.UNKNOWN)
}

private fun availableModelsRow(
    models: ModelInventoryState,
    sessionLoading: Boolean,
    noSession: Boolean,
): SessionInfoSidebarRow {
    if (sessionLoading || models.isLoading) return SessionInfoSidebarRow("available-models",
        R.string.sidebar_row_available_models, "", SidebarValueState.LOADING)
    if (models.error != null) return SessionInfoSidebarRow("available-models",
        R.string.sidebar_row_available_models, models.error, SidebarValueState.ERROR)
    if (noSession) return SessionInfoSidebarRow("available-models",
        R.string.sidebar_row_available_models, "", SidebarValueState.UNAVAILABLE)
    if (models.availableModels.isEmpty()) return SessionInfoSidebarRow("available-models",
        R.string.sidebar_row_available_models, "", SidebarValueState.UNKNOWN)
    return SessionInfoSidebarRow(
        rowKey = "available-models",
        labelRes = R.string.sidebar_row_available_models,
        value = models.availableModels.joinToString { it.displayName },
        state = SidebarValueState.AVAILABLE,
    )
}

private fun thinkingRow(
    models: ModelInventoryState,
    sessionLoading: Boolean,
    noSession: Boolean,
): SessionInfoSidebarRow {
    if (sessionLoading || models.isLoading) return SessionInfoSidebarRow("thinking-length",
        R.string.sidebar_row_thinking_length, "", SidebarValueState.LOADING)
    if (models.error != null) return SessionInfoSidebarRow("thinking-length",
        R.string.sidebar_row_thinking_length, models.error, SidebarValueState.ERROR)
    if (noSession) return SessionInfoSidebarRow("thinking-length",
        R.string.sidebar_row_thinking_length, "", SidebarValueState.UNAVAILABLE)
    return SessionInfoSidebarRow(
        rowKey = "thinking-length",
        labelRes = R.string.sidebar_row_thinking_length,
        value = thinkingLengthValueKey(models.thinkingLength),
        state = SidebarValueState.AVAILABLE,
    )
}

/** Stable key for the thinking-length enum; unknown values fall back to a default key. */
private fun thinkingLengthValueKey(length: ThinkingLength): String = when (length) {
    ThinkingLength.AUTO -> "auto"
    ThinkingLength.SHORT -> "short"
    ThinkingLength.MEDIUM -> "medium"
    ThinkingLength.LONG -> "long"
}

private fun workspaceRow(
    state: HermesUiState,
    sessionLoading: Boolean,
    noSession: Boolean,
): SessionInfoSidebarRow {
    if (sessionLoading || state.workspace.isLoading) return SessionInfoSidebarRow("workspace",
        R.string.sidebar_row_workspace, "", SidebarValueState.LOADING)
    if (state.workspace.error != null) return SessionInfoSidebarRow("workspace",
        R.string.sidebar_row_workspace, state.workspace.error, SidebarValueState.ERROR)
    if (noSession) return SessionInfoSidebarRow("workspace",
        R.string.sidebar_row_workspace, "", SidebarValueState.UNAVAILABLE)
    val path = state.workspace.path?.takeIf { it.isNotBlank() }
    return path?.let { SessionInfoSidebarRow("workspace", R.string.sidebar_row_workspace,
        it, SidebarValueState.AVAILABLE) }
        ?: SessionInfoSidebarRow("workspace", R.string.sidebar_row_workspace, "", SidebarValueState.UNKNOWN)
}

private fun terminalRow(
    state: HermesUiState,
    sessionLoading: Boolean,
    noSession: Boolean,
): SessionInfoSidebarRow {
    if (sessionLoading) return SessionInfoSidebarRow("terminal", R.string.sidebar_row_terminal,
        "", SidebarValueState.LOADING)
    if (state.terminal.error != null) return SessionInfoSidebarRow("terminal",
        R.string.sidebar_row_terminal, state.terminal.error, SidebarValueState.ERROR)
    if (noSession) return SessionInfoSidebarRow("terminal", R.string.sidebar_row_terminal,
        "", SidebarValueState.UNAVAILABLE)
    return when (state.terminal.status) {
        TerminalStatus.UNAVAILABLE -> SessionInfoSidebarRow("terminal", R.string.sidebar_row_terminal,
            "", SidebarValueState.UNAVAILABLE)
        TerminalStatus.IDLE -> SessionInfoSidebarRow("terminal", R.string.sidebar_row_terminal,
            "idle", SidebarValueState.AVAILABLE)
        TerminalStatus.RUNNING -> SessionInfoSidebarRow("terminal", R.string.sidebar_row_terminal,
            "running", SidebarValueState.AVAILABLE)
        TerminalStatus.EXITED -> SessionInfoSidebarRow("terminal", R.string.sidebar_row_terminal,
            "exited", SidebarValueState.AVAILABLE)
        TerminalStatus.ERROR -> SessionInfoSidebarRow("terminal", R.string.sidebar_row_terminal,
            "", SidebarValueState.ERROR)
    }
}

@Composable
private fun CompactSidebarSurface(
    projection: SessionInfoSidebarProjection,
    onDismissRequest: () -> Unit,
) {
    val tokens = LocalHermesTokens.current
    val scrim = Color.Black.copy(alpha = 0.38f)
    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(scrim)
            .clickable(onClick = onDismissRequest),
        contentAlignment = Alignment.CenterEnd,
    ) {
        SidebarPanel(
            projection = projection,
            onDismissRequest = onDismissRequest,
            modifier = Modifier
                .fillMaxHeight()
                .fillMaxWidth(0.92f)
                .widthIn(max = 420.dp)
                .background(tokens.surfaces.surfaceFor(LocalHermesReducedTransparency.current))
                .clickable(onClick = {})
                .testTag("hermes-session-info-sidebar-compact"),
        )
    }
}

@Composable
private fun WideSidebarSurface(
    projection: SessionInfoSidebarProjection,
    onDismissRequest: () -> Unit,
) {
    val tokens = LocalHermesTokens.current
    BackHandler(enabled = true, onBack = onDismissRequest)
    Row(
        modifier = Modifier
            .fillMaxSize()
            .background(Color.Transparent),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Spacer(modifier = Modifier.weight(1f))
        SidebarPanel(
            projection = projection,
            onDismissRequest = onDismissRequest,
            modifier = Modifier
                .fillMaxHeight()
                .widthIn(min = 280.dp, max = 380.dp)
                .background(tokens.surfaces.surfaceFor(LocalHermesReducedTransparency.current))
                .testTag("hermes-session-info-sidebar-wide"),
        )
    }
}

@Composable
private fun SidebarPanel(
    projection: SessionInfoSidebarProjection,
    onDismissRequest: () -> Unit,
    modifier: Modifier,
) {
    val tokens = LocalHermesTokens.current
    val heading = stringResource(R.string.sidebar_heading)
    val identityDescription = if (projection.sessionMissing) {
        stringResource(R.string.sidebar_identity_no_session)
    } else {
        stringResource(
            R.string.sidebar_identity_description,
            projection.sessionId ?: "",
            projection.generation ?: 0L,
        )
    }
    val rows = projection.rows.map { row ->
        val localizedLabel = stringResource(row.labelRes)
        val localizedValue = localizedRowValue(row, row.value)
        row.copy(label = localizedLabel, value = localizedValue)
    }
    Column(
        modifier = modifier
            .border(HermesSpacing.Hairline, tokens.colors.outline)
            .padding(HermesSpacing.Large)
            .verticalScroll(rememberScrollState())
            .semantics { contentDescription = heading },
        verticalArrangement = Arrangement.spacedBy(HermesSpacing.Medium),
    ) {
        Row(
            modifier = Modifier.fillMaxWidth(),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.spacedBy(HermesSpacing.Small),
        ) {
            BasicText(
                text = heading,
                modifier = Modifier
                    .weight(1f)
                    .semantics { heading() },
                style = androidx.compose.ui.text.TextStyle(color = tokens.colors.onSurface, fontSize = 22.sp),
            )
            SidebarActionButton(
                label = stringResource(R.string.sidebar_close),
                description = stringResource(R.string.sidebar_close_description),
                tag = "hermes-session-info-sidebar-close",
                onClick = onDismissRequest,
            )
        }
        BasicText(
            text = identityDescription,
            modifier = Modifier
                .fillMaxWidth()
                .semantics { contentDescription = identityDescription },
            style = androidx.compose.ui.text.TextStyle(color = tokens.colors.onSurfaceVariant, fontSize = 13.sp),
        )
        rows.forEach { row ->
            SidebarMetadataRow(row)
        }
        Spacer(modifier = Modifier.heightIn(min = HermesSpacing.Small))
    }
}

/** Map a row's stable value key or dynamic payload to its localized display text. */
@Composable
private fun localizedRowValue(row: SessionInfoSidebarRow, rawValue: String): String = when (row.state) {
    SidebarValueState.LOADING -> stringResource(R.string.sidebar_state_loading)
    SidebarValueState.UNKNOWN -> stringResource(R.string.sidebar_state_unknown)
    SidebarValueState.UNAVAILABLE -> stringResource(R.string.sidebar_state_unavailable)
    SidebarValueState.ERROR -> rawValue.ifBlank { stringResource(R.string.sidebar_state_error) }
    SidebarValueState.DEGRADED -> stringResource(R.string.sidebar_state_degraded)
    SidebarValueState.CONNECTING -> stringResource(R.string.status_label_connecting)
    SidebarValueState.DISCONNECTED -> stringResource(R.string.status_label_disconnected)
    SidebarValueState.AVAILABLE -> when (row.rowKey) {
        "session" -> rawValue.ifBlank { stringResource(R.string.sidebar_session_untitled) }
        "connection" -> localizedConnectionValue(rawValue)
        "thinking-length" -> thinkingLengthLabel(rawValue)
        "terminal" -> terminalStatusLabel(rawValue)
        else -> rawValue
    }
}

@Composable
private fun localizedConnectionValue(rawError: String): String = when {
    rawError.isNotBlank() -> rawError
    else -> stringResource(R.string.status_label_connected)
}

@Composable
private fun thinkingLengthLabel(key: String): String = when (key) {
    "auto" -> stringResource(R.string.thinking_length_auto)
    "short" -> stringResource(R.string.thinking_length_short)
    "medium" -> stringResource(R.string.thinking_length_medium)
    "long" -> stringResource(R.string.thinking_length_long)
    else -> stringResource(R.string.thinking_length_auto)
}

@Composable
private fun terminalStatusLabel(key: String): String = when (key) {
    "idle" -> stringResource(R.string.sidebar_terminal_idle)
    "running" -> stringResource(R.string.sidebar_terminal_running)
    "exited" -> stringResource(R.string.sidebar_terminal_exited)
    else -> stringResource(R.string.sidebar_state_unavailable)
}

@Composable
private fun SidebarMetadataRow(row: SessionInfoSidebarRow) {
    val tokens = LocalHermesTokens.current
    val surface = tokens.surfaces.surfaceFor(LocalHermesReducedTransparency.current)
    Column(
        modifier = Modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(HermesRadii.Medium))
            .background(surface)
            .border(HermesSpacing.Hairline, tokens.colors.outline, RoundedCornerShape(HermesRadii.Medium))
            .semantics { contentDescription = row.semanticsLabel }
            .testTag(row.testTag)
            .padding(HermesSpacing.Medium),
        verticalArrangement = Arrangement.spacedBy(HermesSpacing.XSmall),
    ) {
        BasicText(
            text = row.label,
            style = androidx.compose.ui.text.TextStyle(color = tokens.colors.onSurfaceVariant, fontSize = 12.sp),
        )
        BasicText(
            text = row.value,
            style = androidx.compose.ui.text.TextStyle(color = tokens.colors.onSurface, fontSize = 15.sp),
        )
    }
}

@Composable
private fun SidebarActionButton(
    label: String,
    description: String,
    tag: String,
    onClick: () -> Unit,
) {
    val tokens = LocalHermesTokens.current
    Box(
        modifier = Modifier
            .clip(RoundedCornerShape(HermesRadii.Capsule))
            .background(tokens.colors.accent)
            .semantics {
                contentDescription = description
                role = Role.Button
            }
            .testTag(tag)
            .clickable(role = Role.Button, onClick = onClick)
            .padding(horizontal = HermesSpacing.Medium, vertical = HermesSpacing.Small),
        contentAlignment = Alignment.Center,
    ) {
        BasicText(
            text = label,
            style = androidx.compose.ui.text.TextStyle(color = tokens.colors.onAccent, fontSize = 14.sp),
        )
    }
}
