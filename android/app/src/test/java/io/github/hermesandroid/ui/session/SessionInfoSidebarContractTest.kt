package io.github.hermesandroid.ui.session

import io.github.hermesandroid.ui.ConnectionState
import io.github.hermesandroid.ui.ConnectionStatus
import io.github.hermesandroid.ui.ContextUsageState
import io.github.hermesandroid.ui.HermesUiState
import io.github.hermesandroid.ui.ModelInventoryState
import io.github.hermesandroid.ui.ModelOption
import io.github.hermesandroid.ui.ModelRef
import io.github.hermesandroid.ui.SessionFence
import io.github.hermesandroid.ui.SessionState
import io.github.hermesandroid.ui.SessionStatus
import io.github.hermesandroid.ui.TerminalState
import io.github.hermesandroid.ui.TerminalStatus
import io.github.hermesandroid.ui.WorkspaceState
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import androidx.compose.ui.unit.dp

class SessionInfoSidebarContractTest {
    @Test
    fun emptyStateUsesExplicitUnavailableOrUnknownValues() {
        val projection = projectSessionInfoSidebar(HermesUiState())

        // The projection keeps the state enum and a stable value key; localized
        // wording is attached by the composable host. Assertions target the row
        // key, state, and dynamic payload rather than the English display label.
        assertEquals(SidebarValueState.UNAVAILABLE, row(projection, "session").state)
        assertEquals(SidebarValueState.DISCONNECTED, row(projection, "connection").state)
        assertEquals(SidebarValueState.UNAVAILABLE, row(projection, "context-usage").state)
        assertEquals(SidebarValueState.UNAVAILABLE, row(projection, "workspace").state)
        assertEquals(SidebarValueState.UNAVAILABLE, row(projection, "terminal").state)
        assertTrue(projection.rows.all { it.label.isEmpty() })
        assertTrue(projection.rows.all { it.semanticsLabel.contains(": ") })
    }

    @Test
    fun providerQualifiedModelIdentityAndConnectionErrorRemainCanonical() {
        val projection = projectSessionInfoSidebar(
            HermesUiState(
                connection = ConnectionState(ConnectionStatus.ERROR),
                session = SessionState(SessionFence("identity", 0), status = SessionStatus.READY),
                models = ModelInventoryState(
                    currentModel = ModelRef("same-name", "provider-a"),
                    defaultModel = ModelRef("same-name", "provider-b"),
                ),
            ),
        )

        assertEquals(SidebarValueState.ERROR, row(projection, "connection").state)
        assertEquals("provider-a/same-name", row(projection, "current-model").value)
        assertEquals("provider-b/same-name", row(projection, "default-model").value)
        // Stable row key drives the test tag; the label field is filled by the host.
        assertEquals("current-model", row(projection, "current-model").rowKey)
        assertEquals("hermes-session-info-row-current-model", row(projection, "current-model").testTag)
    }

    @Test
    fun copiedLocalizedRowCarriesLabelValueSemanticsLabelAndStableTestTag() {
        val projection = projectSessionInfoSidebar(
            HermesUiState(
                session = SessionState(SessionFence("copy", 1), title = "Work", status = SessionStatus.READY),
                models = ModelInventoryState(
                    currentModel = ModelRef("alpha", "provider-a"),
                ),
            ),
        )
        val source = row(projection, "current-model")

        val localized = source.copy(label = "Current model", value = "provider-a/alpha")

        // The pure projection row keeps its empty label; copy does not mutate the source.
        assertTrue(source.label.isEmpty())
        assertEquals("provider-a/alpha", source.value)

        // Copy preserves the stable key, resource id, state, and derived test tag.
        assertEquals(source.rowKey, localized.rowKey)
        assertEquals(source.labelRes, localized.labelRes)
        assertEquals(source.state, localized.state)
        assertEquals(source.testTag, localized.testTag)
        assertEquals("hermes-session-info-row-current-model", localized.testTag)

        // Non-empty localized label and value combine into the semantics description.
        assertEquals("Current model", localized.label)
        assertEquals("provider-a/alpha", localized.value)
        assertEquals("Current model: provider-a/alpha", localized.semanticsLabel)
    }

    @Test
    fun degradedConnectionRemainsDistinctFromError() {
        val projection = projectSessionInfoSidebar(
            HermesUiState(
                connection = ConnectionState(ConnectionStatus.DEGRADED),
                session = SessionState(SessionFence("degraded", 0), status = SessionStatus.READY),
            ),
        )

        assertEquals(SidebarValueState.DEGRADED, row(projection, "connection").state)
    }

    @Test
    fun connectingAndDisconnectedKeepDistinctConnectionStates() {
        val connecting = projectSessionInfoSidebar(
            HermesUiState(
                connection = ConnectionState(ConnectionStatus.CONNECTING),
                session = SessionState(SessionFence("connecting", 0), status = SessionStatus.READY),
            ),
        )
        assertEquals(SidebarValueState.CONNECTING, row(connecting, "connection").state)

        val disconnected = projectSessionInfoSidebar(
            HermesUiState(
                connection = ConnectionState(ConnectionStatus.DISCONNECTED),
                session = SessionState(SessionFence("disconnected", 0), status = SessionStatus.READY),
            ),
        )
        assertEquals(SidebarValueState.DISCONNECTED, row(disconnected, "connection").state)

        // The error row keeps the provider error verbatim instead of a generic state label.
        val errored = projectSessionInfoSidebar(
            HermesUiState(
                connection = ConnectionState(ConnectionStatus.ERROR, error = "connection refused detail"),
                session = SessionState(SessionFence("errored", 0), status = SessionStatus.READY),
            ),
        )
        assertEquals(SidebarValueState.ERROR, row(errored, "connection").state)
        assertEquals("connection refused detail", row(errored, "connection").value)
    }

    @Test
    fun loadingStateNeverReportsZeroContext() {
        val fence = SessionFence("loading", 0)
        val state = HermesUiState(
            session = SessionState(fence, status = SessionStatus.LOADING),
            contextUsage = ContextUsageState(usedTokens = 0, maximumTokens = null),
            models = ModelInventoryState(isLoading = true),
            workspace = WorkspaceState(isLoading = true),
            terminal = TerminalState(status = TerminalStatus.IDLE),
        )

        val projection = projectSessionInfoSidebar(state)

        assertEquals(SidebarValueState.LOADING, row(projection, "context-usage").state)
        assertEquals(SidebarValueState.LOADING, row(projection, "current-model").state)
        assertEquals(SidebarValueState.LOADING, row(projection, "workspace").state)
        assertTrue(projection.rows.none { it.value.contains("0%") })
    }

    @Test
    fun missingContextDenominatorIsUnknownNotZero() {
        val projection = projectSessionInfoSidebar(
            HermesUiState(
                session = SessionState(SessionFence("ready", 1), status = SessionStatus.READY),
                contextUsage = ContextUsageState(usedTokens = 0, maximumTokens = null),
            ),
        )

        assertEquals(SidebarValueState.UNKNOWN, row(projection, "context-usage").state)
    }

    @Test
    fun populatedStateKeepsCanonicalRowsDistinctAndAccessible() {
        val projection = projectSessionInfoSidebar(
            HermesUiState(
                connection = ConnectionState(ConnectionStatus.CONNECTED),
                session = SessionState(SessionFence("populated", 2), title = "Work", status = SessionStatus.READY),
                contextUsage = ContextUsageState(usedTokens = 250, maximumTokens = 1000),
                models = ModelInventoryState(
                    availableModels = listOf(ModelOption(ModelRef("alpha"), "Alpha")),
                    currentModel = ModelRef("alpha", "provider-a"),
                    defaultModel = ModelRef("beta", "provider-b"),
                ),
                workspace = WorkspaceState(path = "/workspace/project"),
                terminal = TerminalState(status = TerminalStatus.RUNNING),
            ),
        )

        assertEquals(SidebarValueState.AVAILABLE, row(projection, "connection").state)
        assertEquals("250 / 1000 tokens (25%)", row(projection, "context-usage").value)
        assertEquals("Alpha", row(projection, "available-models").value)
        assertEquals("provider-a/alpha", row(projection, "current-model").value)
        assertEquals("provider-b/beta", row(projection, "default-model").value)
        assertEquals("auto", row(projection, "thinking-length").value)
        assertEquals("/workspace/project", row(projection, "workspace").value)
        assertEquals("running", row(projection, "terminal").value)
        // The title and session identity dynamic data stay verbatim in the projection.
        assertEquals("Work", row(projection, "session").value)
        assertEquals("populated", projection.sessionId)
        assertEquals(2L, projection.generation)
        assertFalse(projection.sessionMissing)
        assertTrue(projection.rows.all { it.semanticsLabel.startsWith("${it.label}: ") })
    }

    @Test
    fun projectionIsSessionFenceBoundAndDoesNotAcceptASeparateStalePayload() {
        val old = HermesUiState(
            session = SessionState(SessionFence("old", 0), title = "Old", status = SessionStatus.READY),
            workspace = WorkspaceState(path = "/old"),
        )
        val current = old.copy(
            session = SessionState(SessionFence("new", 1), title = "New", status = SessionStatus.LOADING),
            workspace = WorkspaceState(),
        )

        val projection = projectSessionInfoSidebar(current)

        // The switched fence keeps the new session id and generation; a LOADING
        // session projects to StateOnly, so its raw row value stays empty rather
        // than the pending title. The loading workspace row remains LOADING.
        assertEquals("new", projection.sessionId)
        assertEquals(1L, projection.generation)
        assertEquals(SidebarValueState.LOADING, row(projection, "session").state)
        assertEquals("", row(projection, "session").value)
        assertEquals(SidebarValueState.LOADING, row(projection, "workspace").state)
        assertTrue(projection.rows.none { it.value == "/old" || it.value == "Old" })
    }

    @Test
    fun readySessionTitleIsExposedWhereLoadingTitleIsHeldBack() {
        val loading = projectSessionInfoSidebar(
            HermesUiState(
                session = SessionState(SessionFence("fenced", 2), title = "New", status = SessionStatus.LOADING),
            ),
        )
        assertEquals(SidebarValueState.LOADING, row(loading, "session").state)
        assertEquals("", row(loading, "session").value)

        val ready = projectSessionInfoSidebar(
            HermesUiState(
                session = SessionState(SessionFence("fenced", 2), title = "New", status = SessionStatus.READY),
            ),
        )
        assertEquals(SidebarValueState.AVAILABLE, row(ready, "session").state)
        assertEquals("New", row(ready, "session").value)
    }

    @Test
    fun layoutBreakpointSelectsCompactBelowAndWideAtBreakpoint() {
        assertTrue(599.dp < SessionInfoSidebarBreakpoint)
        assertTrue(SessionInfoSidebarBreakpoint <= 600.dp)
    }

    private fun row(
        projection: SessionInfoSidebarProjection,
        rowKey: String,
    ): SessionInfoSidebarRow = projection.rows.single { it.rowKey == rowKey }
}
