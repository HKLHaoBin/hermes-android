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
import org.junit.Assert.assertTrue
import org.junit.Test
import androidx.compose.ui.unit.dp

class SessionInfoSidebarContractTest {
    @Test
    fun emptyStateUsesExplicitUnavailableOrUnknownValues() {
        val projection = projectSessionInfoSidebar(HermesUiState())

        assertEquals("No active session", row(projection, "Session").value)
        assertEquals("Disconnected", row(projection, "Connection").value)
        assertEquals("Unavailable", row(projection, "Context usage").value)
        assertEquals("Unavailable", row(projection, "Workspace").value)
        assertEquals("Unavailable", row(projection, "Terminal").value)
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

        assertEquals("Error", row(projection, "Connection").value)
        assertEquals("provider-a/same-name", row(projection, "Current model").value)
        assertEquals("provider-b/same-name", row(projection, "Default model").value)
        assertEquals(
            "Current model: provider-a/same-name",
            row(projection, "Current model").semanticsLabel,
        )
    }

    @Test
    fun degradedConnectionRemainsDistinctFromError() {
        val projection = projectSessionInfoSidebar(
            HermesUiState(
                connection = ConnectionState(ConnectionStatus.DEGRADED),
                session = SessionState(SessionFence("degraded", 0), status = SessionStatus.READY),
            ),
        )

        assertEquals("Degraded", row(projection, "Connection").value)
        assertEquals(SidebarValueState.DEGRADED, row(projection, "Connection").state)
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

        assertEquals("Loading", row(projection, "Context usage").value)
        assertEquals("Loading", row(projection, "Current model").value)
        assertEquals("Loading", row(projection, "Workspace").value)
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

        assertEquals("Unknown", row(projection, "Context usage").value)
        assertEquals(SidebarValueState.UNKNOWN, row(projection, "Context usage").state)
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

        assertEquals("Connected", row(projection, "Connection").value)
        assertEquals("250 / 1000 tokens (25%)", row(projection, "Context usage").value)
        assertEquals("Alpha", row(projection, "Available models").value)
        assertEquals("provider-a/alpha", row(projection, "Current model").value)
        assertEquals("provider-b/beta", row(projection, "Default model").value)
        assertEquals("auto", row(projection, "Thinking length").value)
        assertEquals("/workspace/project", row(projection, "Workspace").value)
        assertEquals("Running", row(projection, "Terminal").value)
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

        assertEquals("New", row(projection, "Session").value)
        assertEquals("Loading", row(projection, "Workspace").value)
        assertTrue(projection.rows.none { it.value == "/old" || it.value == "Old" })
    }

    @Test
    fun layoutBreakpointSelectsCompactBelowAndWideAtBreakpoint() {
        assertTrue(599.dp < SessionInfoSidebarBreakpoint)
        assertTrue(SessionInfoSidebarBreakpoint <= 600.dp)
    }

    private fun row(
        projection: SessionInfoSidebarProjection,
        label: String,
    ): SessionInfoSidebarRow = projection.rows.single { it.label == label }
}
