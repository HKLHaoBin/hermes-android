"""Focused static contract checks for the Issue #40 session sidebar.

This check reads source only. It intentionally does not invoke Gradle, Kotlin,
Android, WebView, HTTP, a runtime, an APK, CI, ADB, an emulator, or a device.
"""
from __future__ import annotations

import unittest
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

    def test_responsive_and_accessibility_contract_is_explicit(self) -> None:
        for phrase in (
            "DialogProperties",
            "dismissOnBackPress = true",
            "dismissOnClickOutside = true",
            "hermes-session-info-sidebar-compact",
            "hermes-session-info-sidebar-wide",
            "Session information",
            "Close session information",
            "semanticsLabel",
            "heading()",
            "contentDescription",
            "testTag",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, self.sidebar)

    def test_unknown_loading_and_unavailable_states_are_not_zero_placeholders(self) -> None:
        for phrase in (
            "SidebarValueState.LOADING",
            "SidebarValueState.UNKNOWN",
            "SidebarValueState.UNAVAILABLE",
            '"Loading"',
            '"Unknown"',
            '"Unavailable"',
            '"No active session"',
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
