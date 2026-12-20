package io.github.hermesandroid.ui.chat

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.itemsIndexed
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.BasicText
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.LiveRegionMode
import androidx.compose.ui.semantics.liveRegion
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.window.Dialog
import io.github.hermesandroid.R
import io.github.hermesandroid.ui.SessionFence
import io.github.hermesandroid.ui.chat.HermesSessionActions.Creation
import io.github.hermesandroid.ui.chat.HermesSessionActions.Intent
import io.github.hermesandroid.ui.chat.HermesSessionActions.Phase
import io.github.hermesandroid.ui.theme.HermesRadii
import io.github.hermesandroid.ui.theme.HermesSpacing
import io.github.hermesandroid.ui.theme.LocalHermesTokens
import java.util.Collections

/** One observed header input. Only a completed, matching history admits a selection. */
class HermesSessionActions internal constructor(
    val catalog: Catalog,
    val selected: SessionFence?,
    val listing: Phase,
    val history: Phase,
    val creation: Creation,
    val stopped: Boolean,
    val busy: Boolean,
    internal val canCreate: Boolean,
    internal val draftRecovery: Boolean = false,
    internal val withAttachmentOwner: ((SessionFence, HermesComposerAttachmentCoordinator, AttachmentMutation) -> Unit)? = null,
    internal val editDraft: ((SessionFence?, HermesComposerAttachmentCoordinator, String) -> Boolean)? = null,
    val dispatch: (Intent) -> Unit,
) {
    internal val canSelect: Boolean get() = !stopped && !busy && listing == Phase.Ready

    class Row internal constructor(val id: String, val title: String)
    class Catalog internal constructor(rows: List<Row>) {
        val rows: List<Row> = Collections.unmodifiableList(ArrayList(rows))
    }

    enum class Phase { Idle, Loading, Empty, Ready, Failed }
    enum class Creation { Idle, Creating, CheckingList, CreatedNotListed, CreatedUnverified, NotDispatched, Uncertain }

    sealed interface Intent {
        object RetryList : Intent
        object RetryHistory : Intent
        class Select(val id: String) : Intent
        object New : Intent
    }
}

@Composable
internal fun SessionEntry(input: HermesSessionActions, surface: Color, onOpenSessions: () -> Unit) {
    var open by remember(input.stopped) { mutableStateOf(false) }
    ActionButton(
        label = stringResource(R.string.sessions_button),
        description = stringResource(R.string.sessions_button_description),
        tag = "hermes-sessions",
        enabled = !input.stopped, onClick = {
            onOpenSessions()
            open = true
        }, surface = surface,
        modifier = Modifier.heightIn(min = 48.dp),
    )
    if (!open || input.stopped) return

    Dialog(onDismissRequest = { open = false }) {
        val enabled = !input.busy
        val reading = input.listing == Phase.Loading
        val creating = input.creation == Creation.Creating
        val colors = LocalHermesTokens.current.colors
        LazyColumn(
            modifier = Modifier.fillMaxWidth().background(colors.canvas, RoundedCornerShape(HermesRadii.Medium))
                .padding(HermesSpacing.Large).testTag("hermes-session-list"),
            verticalArrangement = Arrangement.spacedBy(HermesSpacing.Small),
        ) {
            item {
                SessionButton(stringResource(R.string.sessions_close), "close", true, surface) { open = false }
            }
            item {
                BasicText(
                    text = sessionNotice(input), style = TextStyle(color = colors.onCanvas, fontSize = 14.sp),
                    modifier = Modifier.semantics { liveRegion = LiveRegionMode.Polite },
                )
            }
            item {
                SessionButton(stringResource(R.string.sessions_refresh), "refresh", enabled && !reading && !creating, surface) {
                    input.dispatch(Intent.RetryList)
                }
            }
            if (input.history == Phase.Failed) {
                item {
                    SessionButton(stringResource(R.string.sessions_retry_history), "history", enabled, surface) {
                        input.dispatch(Intent.RetryHistory)
                    }
                }
            }
            item {
                SessionButton(stringResource(R.string.sessions_new), "new", input.canCreate, surface) {
                    input.dispatch(Intent.New)
                }
            }
            itemsIndexed(input.catalog.rows, key = { _, row -> row.id }) { index, row ->
                val title = row.title.ifBlank { stringResource(R.string.session_untitled) }
                val label = if (input.selected?.sessionId == row.id) {
                    stringResource(R.string.session_current_prefix, "${index + 1}. $title")
                } else {
                    "${index + 1}. $title"
                }
                SessionButton(label, "row-$index", input.canSelect, surface) {
                    input.dispatch(Intent.Select(row.id))
                }
            }
        }
    }
}

@Composable
private fun SessionButton(label: String, tag: String, enabled: Boolean, surface: Color, onClick: () -> Unit) {
    ActionButton(
        label = label, description = label, tag = "hermes-session-$tag", enabled = enabled,
        onClick = onClick, surface = surface, modifier = Modifier.fillMaxWidth().heightIn(min = 48.dp),
    )
}

@Composable
private fun sessionNotice(input: HermesSessionActions): String = buildList {
    if (input.busy) add(stringResource(R.string.session_notice_busy))
    if (input.draftRecovery) {
        add(stringResource(R.string.session_notice_draft_recovery))
    }
    when (input.creation) {
        Creation.Creating -> add(stringResource(R.string.session_notice_creating))
        Creation.CheckingList -> add(stringResource(R.string.session_notice_created_checking))
        Creation.CreatedNotListed -> add(stringResource(R.string.session_notice_created_not_listed))
        Creation.CreatedUnverified -> add(stringResource(R.string.session_notice_created_unverified))
        Creation.NotDispatched -> add(stringResource(R.string.session_notice_not_dispatched))
        Creation.Uncertain -> add(stringResource(R.string.session_notice_uncertain))
        Creation.Idle -> Unit
    }
    when (input.listing) {
        Phase.Loading -> add(stringResource(R.string.session_notice_loading_list))
        Phase.Empty -> add(stringResource(R.string.session_notice_empty))
        Phase.Failed -> add(stringResource(R.string.session_notice_load_failed))
        Phase.Idle, Phase.Ready -> Unit
    }
    when (input.history) {
        Phase.Loading -> add(stringResource(R.string.session_notice_loading_history))
        Phase.Failed -> add(stringResource(R.string.session_notice_history_failed))
        Phase.Empty -> add(stringResource(R.string.session_notice_history_empty))
        Phase.Idle, Phase.Ready -> Unit
    }
}.joinToString("\n")
