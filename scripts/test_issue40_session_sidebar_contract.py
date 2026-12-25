"""Focused static contract checks for the Issue #40 session sidebar.

This check reads source only. It intentionally does not invoke Gradle, Kotlin,
Android, WebView, HTTP, a runtime, an APK, CI, ADB, an emulator, or a device.
"""
from __future__ import annotations

import unittest
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SIDEBAR = ROOT / "android/app/src/main/java/io/github/hermesandroid/ui/session/SessionInfoSidebar.kt"
CONTRACT_TEST = ROOT / "android/app/src/test/java/io/github/hermesandroid/ui/session/SessionInfoSidebarContractTest.kt"


class Issue40SessionSidebarSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.sidebar = SIDEBAR.read_text(encoding="utf-8")
        cls.contract_test = CONTRACT_TEST.read_text(encoding="utf-8")

    def test_host_and_projection_are_present(self) -> None:
        for symbol in (
            "HermesSessionInfoSidebarHost",
            "SessionInfoSidebarProjection",
            "projectSessionInfoSidebar",
            "SessionInfoSidebarRow",
            "SessionInfoSidebarBreakpoint",
        ):
            with self.subTest(symbol=symbol):
                self.assertIn(symbol, self.sidebar)

    def test_host_routes_open_state_to_compact_dialog_or_wide_panel(self) -> None:
        host = self.sidebar[self.sidebar.index("fun HermesSessionInfoSidebarHost"):]
        host = host[:host.index("internal val SessionInfoSidebarBreakpoint")]
        self.assertRegex(host, r"if \(!isOpen\) return")
        self.assertRegex(host, r"BoxWithConstraints\(modifier = modifier\.fillMaxSize\(\)\)")
        self.assertRegex(host, r"if \(maxWidth < SessionInfoSidebarBreakpoint\)")
        self.assertEqual(host.count("projectSessionInfoSidebar(state)"), 2)
        self.assertIn("Dialog(", host)
        self.assertIn("onDismissRequest = onDismissRequest", host)
        self.assertIn("CompactSidebarSurface(", host)
        self.assertIn("WideSidebarSurface(", host)

    def test_projection_uses_canonical_rows_and_guards_context_before_percentage(self) -> None:
        projection = self.sidebar[
            self.sidebar.index("internal fun projectSessionInfoSidebar"):
        ]
        projection = projection[:projection.index("private fun connectionRow")]
        for phrase in (
            'SessionInfoSidebarRow("session", R.string.sidebar_row_session',
            "connectionRow(state.connection.status, state.connection.error)",
            "contextRow(state.contextUsage, sessionLoading, session == null)",
            'modelRow("current-model", R.string.sidebar_row_current_model',
            'modelRow("default-model", R.string.sidebar_row_default_model',
            "availableModelsRow(state.models, sessionLoading, session == null)",
            "thinkingRow(state.models, sessionLoading, session == null)",
            "workspaceRow(state, sessionLoading, session == null)",
            "terminalRow(state, sessionLoading, session == null)",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, projection)
        context = self.sidebar[self.sidebar.index("private fun contextRow"):]
        context = context[:context.index("private fun modelRow")]
        self.assertLess(context.index("if (sessionLoading)"), context.index("val maximum"))
        self.assertLess(context.index("if (maximum == null || maximum <= 0L)"), context.index("val percentage"))
        self.assertIn("coerceIn(0.0, 1.0)", context)

    def test_findings_are_structurally_guarded(self) -> None:
        connection = self.sidebar[self.sidebar.index("private fun connectionRow"):]
        connection = connection[:connection.index("private fun modelIdentity")]
        self.assertRegex(
            connection,
            r"ConnectionStatus\.ERROR\s*->\s*SidebarValueState\.ERROR",
        )
        self.assertRegex(
            connection,
            r"ConnectionStatus\.DEGRADED\s*->\s*SidebarValueState\.DEGRADED",
        )
        # Connecting and disconnected keep their own connection states instead of
        # collapsing into generic loading/unavailable wording.
        self.assertRegex(
            connection,
            r"ConnectionStatus\.CONNECTING\s*->\s*SidebarValueState\.CONNECTING",
        )
        self.assertRegex(
            connection,
            r"ConnectionStatus\.DISCONNECTED\s*->\s*SidebarValueState\.DISCONNECTED",
        )
        localized = self.sidebar[self.sidebar.index("private fun localizedRowValue"):]
        self.assertIn("SidebarValueState.CONNECTING -> stringResource(R.string.status_label_connecting)", localized)
        self.assertIn("SidebarValueState.DISCONNECTED -> stringResource(R.string.status_label_disconnected)", localized)
        # DEGRADED resolves to its own localized wording; the ERROR row falls back
        # to the error state resource when the raw provider value is blank, so a
        # raw-blank or missing-fallback change must not leave the script green.
        self.assertIn("SidebarValueState.DEGRADED -> stringResource(R.string.sidebar_state_degraded)", localized)
        self.assertIn(
            "SidebarValueState.ERROR -> rawValue.ifBlank { stringResource(R.string.sidebar_state_error) }",
            localized,
        )
        # Abnormal wording resolves through string resources in the composable layer;
        # the projection keeps the state enum and the raw provider error verbatim.
        self.assertIn("R.string.sidebar_row_connection", connection)
        self.assertIn("value = errorRaw ?: \"\"", connection)
        self.assertRegex(
            self.sidebar,
            r"(?s:private fun modelIdentity\(model: ModelRef\).*?model\.providerId.*?model\.modelId)",
            msg="model identity must visibly preserve provider and model id",
        )
        self.assertEqual(self.sidebar.count("let(::modelIdentity)"), 2)

    def test_wide_sidebar_dismisses_system_back_without_changing_compact_dialog(self) -> None:
        wide = self.sidebar[self.sidebar.index("private fun WideSidebarSurface"):]
        wide = wide[:wide.index("private fun SidebarPanel")]
        self.assertIn("BackHandler(enabled = true, onBack = onDismissRequest)", wide)
        self.assertIn("onDismissRequest: () -> Unit", wide)
        compact = self.sidebar[self.sidebar.index("private fun CompactSidebarSurface"):]
        compact = compact[:compact.index("private fun WideSidebarSurface")]
        self.assertIn("Dialog(", self.sidebar[self.sidebar.index("fun HermesSessionInfoSidebarHost"):])
        self.assertIn("dismissOnBackPress = true", compact if "dismissOnBackPress" in compact else self.sidebar)

    def test_responsive_and_accessibility_contract_is_explicit(self) -> None:
        for phrase in (
            "DialogProperties",
            "dismissOnBackPress = true",
            "dismissOnClickOutside = true",
            "hermes-session-info-sidebar-compact",
            "hermes-session-info-sidebar-wide",
            "R.string.sidebar_heading",
            "R.string.sidebar_close_description",
            "semanticsLabel",
            "heading()",
            "contentDescription",
            "testTag",
            "row.testTag",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, self.sidebar)

    def test_unknown_loading_and_unavailable_states_are_not_zero_placeholders(self) -> None:
        for phrase in (
            "SidebarValueState.LOADING",
            "SidebarValueState.UNKNOWN",
            "SidebarValueState.UNAVAILABLE",
            "R.string.sidebar_state_loading",
            "R.string.sidebar_state_unknown",
            "R.string.sidebar_state_unavailable",
            "R.string.sidebar_identity_no_session",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, self.sidebar)
        self.assertIn("missingContextDenominatorIsUnknownNotZero", self.contract_test)
        self.assertIn("loadingStateNeverReportsZeroContext", self.contract_test)
        self.assertNotIn('"0%"', self.sidebar)

    def test_host_is_read_only_and_has_no_parallel_transport_surface(self) -> None:
        forbidden = (
            "WebView",
            "evaluateJavascript",
            "HttpURLConnection",
            "AgentJobClient",
            "HermesRuntime",
            "fetch(",
            "/api/",
            "terminal/start",
            "reasoning",
            "upload",
            "selectModel(",
            "setDefaultModel(",
            "setThinkingLength(",
        )
        for phrase in forbidden:
            with self.subTest(phrase=phrase):
                self.assertNotIn(phrase, self.sidebar)
        self.assertIn("state: HermesUiState", self.sidebar)
        self.assertIn("onDismissRequest: () -> Unit", self.sidebar)
        self.assertIn("Issue #38 integration hook", self.sidebar)

    def test_contract_tests_cover_empty_loading_populated_stale_and_layout(self) -> None:
        for test_name in (
            "emptyStateUsesExplicitUnavailableOrUnknownValues",
            "loadingStateNeverReportsZeroContext",
            "missingContextDenominatorIsUnknownNotZero",
            "populatedStateKeepsCanonicalRowsDistinctAndAccessible",
            "projectionIsSessionFenceBoundAndDoesNotAcceptASeparateStalePayload",
            "layoutBreakpointSelectsCompactBelowAndWideAtBreakpoint",
        ):
            with self.subTest(test_name=test_name):
                self.assertIn(test_name, self.contract_test)


if __name__ == "__main__":
    unittest.main()
