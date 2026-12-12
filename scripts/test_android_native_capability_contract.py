"""Static contract checks for the Issue #13 native capability foundation.

These checks read the production Kotlin/source boundaries only. They do not
invoke Gradle, Kotlin, Android, an APK, a device, or a native capability.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JAVA = ROOT / "android/app/src/main/java/io/github/hermesandroid"
BOUNDARY = JAVA / "NativeCapabilityBoundary.kt"
ACTIVITY = JAVA / "MainActivity.kt"
RUNTIME = JAVA / "HermesRuntime.kt"
DOC = ROOT / "docs/android-native-capability.md"
MANIFEST = ROOT / "android/app/src/main/AndroidManifest.xml"
BUILD = ROOT / "android/app/build.gradle.kts"

EXPECTED_METHODS = {
    "start",
    "stop",
    "restart",
    "keepAwake",
    "setKeepAwake",
    "autoStart",
    "setAutoStart",
    "batteryOptimized",
    "requestBatteryExemption",
    "openAppSettings",
    "openExternal",
    "copyText",
    "shareText",
    "takeSharedText",
    "clearSharedText",
    "toast",
    "deviceInfo",
    "registerAgentJob",
    "activateAgentJob",
    "reconcileAgentJob",
    "bindAgentJob",
    "scheduleAgentJob",
    "resumeAgentJob",
    "pauseAgentJob",
    "cancelAgentJob",
}
EXPECTED_CAPABILITIES = {
    "SERVICE_CONTROL",
    "PREFERENCES",
    "BATTERY_OPTIMIZATION",
    "APP_SETTINGS",
    "EXTERNAL_LINK",
    "CLIPBOARD",
    "SHARING",
    "SHARED_TEXT",
    "USER_FEEDBACK",
    "DEVICE_INFO",
    "AGENT_JOBS",
    "MEDIA",
    "CAMERA",
    "MICROPHONE",
}
FORBIDDEN_BOUNDARY_TEXT = (
    "addJavascriptInterface",
    "ProcessBuilder",
    "Runtime.getRuntime",
    "HttpURLConnection",
    "startActivity",
    "clipboardText",
    "exceptionText",
)


class AndroidNativeCapabilityContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.boundary = BOUNDARY.read_text(encoding="utf-8")
        cls.activity = ACTIVITY.read_text(encoding="utf-8")
        cls.runtime = RUNTIME.read_text(encoding="utf-8")
        cls.doc = DOC.read_text(encoding="utf-8")
        cls.manifest = MANIFEST.read_text(encoding="utf-8")
        cls.build = BUILD.read_text(encoding="utf-8")

    def test_allowlist_matches_every_current_bridge_method(self) -> None:
        bridge_start = self.activity.index("inner class Bridge")
        bridge = self.activity[bridge_start:]
        bridge_methods = set(re.findall(r"\n\s+fun\s+(\w+)\s*\(", bridge))
        self.assertEqual(bridge_methods, EXPECTED_METHODS)

        mapping = re.findall(
            r'\n\s+\w+\("([A-Za-z][A-Za-z0-9]*)",\s*NativeCapabilityKind\.([A-Z_]+)\)',
            self.boundary,
        )
        self.assertEqual({name for name, _ in mapping}, EXPECTED_METHODS)
        self.assertEqual(len(mapping), len(EXPECTED_METHODS))
        self.assertEqual(
            {capability for _, capability in mapping},
            {
                "SERVICE_CONTROL",
                "PREFERENCES",
                "BATTERY_OPTIMIZATION",
                "APP_SETTINGS",
                "EXTERNAL_LINK",
                "CLIPBOARD",
                "SHARING",
                "SHARED_TEXT",
                "USER_FEEDBACK",
                "DEVICE_INFO",
                "AGENT_JOBS",
            },
        )
        policy_capabilities = set(
            re.findall(
                r"NativeCapabilityKind\.([A-Z_]+) to (?:availablePolicy|unavailablePermissionPolicy)\(\)",
                self.boundary,
            )
        )
        self.assertEqual(policy_capabilities, EXPECTED_CAPABILITIES)
        dispatch_methods = set(re.findall(r'\n\s+"([A-Za-z][A-Za-z0-9]*)"\s*->', self.activity))
        self.assertEqual(dispatch_methods, EXPECTED_METHODS)

    def test_boundary_has_independent_states_and_fail_closed_admission(self) -> None:
        for symbol in (
            "NativeCapabilityAvailability",
            "NativeCapabilityPermission",
            "NativeCapabilityAuthorization",
            "NativeCapabilityFailureCode",
            "NativeCapabilityStatus",
            "NativeCapabilityAdmission",
            "fun admit(methodName: String)",
            "NativeCapabilityFailureCode.UNKNOWN_METHOD",
            "NativeCapabilityFailureCode.PERMISSION_NOT_DECLARED",
            "NativeCapabilityFailureCode.NATIVE_DISABLED",
            "NativeCapabilityFailureCode.NOT_AUTHORIZED",
            "status.availability",
            "status.permission",
            "status.authorization",
            "status.failureCode",
        ):
            with self.subTest(symbol=symbol):
                self.assertIn(symbol, self.boundary)
        self.assertIn("if (method == null)", self.boundary)
        self.assertIn("admitted = false", self.boundary)
        self.assertIn("NativeCapabilityBoundary.shared", self.activity)

    def test_media_camera_microphone_are_unavailable_without_declared_permission(self) -> None:
        for capability in ("MEDIA", "CAMERA", "MICROPHONE"):
            with self.subTest(capability=capability):
                self.assertIn(f"NativeCapabilityKind.{capability} to unavailablePermissionPolicy()", self.boundary)
        self.assertIn("NativeCapabilityAvailability.UNAVAILABLE", self.boundary)
        self.assertIn("NativeCapabilityPermission.NOT_DECLARED", self.boundary)
        self.assertIn("NativeCapabilityAuthorization.NOT_AUTHORIZED", self.boundary)
        self.assertIn("NativeCapabilityFailureCode.PERMISSION_NOT_DECLARED", self.boundary)
        self.assertNotIn("CAMERA", self.manifest)
        self.assertNotIn("RECORD_AUDIO", self.manifest)
        self.assertNotIn("android.permission.CAMERA", self.manifest)
        self.assertNotIn("android.permission.RECORD_AUDIO", self.manifest)

    def test_native_only_disable_and_bounded_redacted_audit(self) -> None:
        for phrase in (
            "internal fun disableNative(capability: NativeCapabilityKind)",
            "CopyOnWriteArrayList<NativeCapabilityAuditEvent>",
            "DEFAULT_MAX_AUDIT_EVENTS",
            "MAX_AUDIT_EVENTS",
            "while (events.size > maxEvents)",
            "internal fun auditSnapshot()",
            "NativeCapabilityAuditOutcome.DISABLED",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, self.boundary)
        for forbidden in FORBIDDEN_BOUNDARY_TEXT:
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, self.boundary)
        self.assertNotIn("fun enable", self.boundary)
        self.assertIn("val method: NativeBridgeMethod?", self.boundary)
        self.assertIn("val failureCode: NativeCapabilityFailureCode", self.boundary)

    def test_main_activity_preserves_transport_gates_and_uses_one_admission_point(self) -> None:
        for phrase in (
            "if (!isMainFrame || sourceOrigin.toString() != \"http://${AssetServer.SHELL_HOST}:$port\") return",
            "if (id.isBlank() || nonce != bridgeNonce) return",
            "private fun bridgeAuthorized(nonce: String): Boolean",
            "return nonce == bridgeNonce && shellPageReady",
            "val admission = nativeCapabilityBoundary.admit(methodName)",
            "if (!admission.admitted)",
            "WebViewCompat.addWebMessageListener",
            "setOf(\"http://${AssetServer.SHELL_HOST}:$port\")",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, self.activity)
        self.assertNotIn("addJavascriptInterface", self.activity)
        self.assertEqual(self.activity.count("nativeCapabilityBoundary.admit(methodName)"), 1)
        self.assertEqual(self.activity.count("val nativeCapabilityBoundary = NativeCapabilityBoundary.shared"), 1)

    def test_main_activity_orders_shell_ready_gate_before_admission_and_dispatch(self) -> None:
        handle_start = self.activity.index("    private fun handleNativeMessage(")
        handle_end = self.activity.index("    private fun installDashboardHistoryScript(", handle_start)
        handle = self.activity[handle_start:handle_end]
        shell_ready = handle.index("if (!shellPageReady) return")
        admission = handle.index("val admission = nativeCapabilityBoundary.admit(methodName)")
        dispatch = handle.index("val result: Any? = when (methodName)")
        self.assertLess(shell_ready, admission)
        self.assertLess(admission, dispatch)

    def test_status_projection_contains_only_sanitized_native_snapshot(self) -> None:
        self.assertIn('put("nativeCapabilities", nativeCapabilitySnapshotJson())', self.runtime)
        self.assertIn("NativeCapabilityBoundary.shared.snapshot().toJson()", self.runtime)
        for forbidden in (
            'put("nonce"',
            'put("bridgeArgs"',
            'put("clipboardText"',
            'put("shareText"',
            'put("uri"',
            'put("path"',
            'put("exception"',
            'put("audit"',
        ):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, self.boundary + self.runtime)
        self.assertIn('put("availability", availability.value)', self.boundary)
        self.assertIn('put("permission", permission.value)', self.boundary)
        self.assertIn('put("authorization", authorization.value)', self.boundary)
        self.assertIn('put("failure", failureCode.value)', self.boundary)

    def test_document_and_scope_guards_are_explicit(self) -> None:
        for phrase in (
            "Closed-world method map",
            "exact `http://hermes.localhost:19123` shell origin",
            "main-frame",
            "per-activity nonce",
            "shellPageReady",
            "media",
            "camera",
            "microphone",
            "not_declared",
            "permission_not_declared",
            "native-only",
            "Bounded redacted audit",
            "file chooser remains",
            "Gradle/Kotlin/Android/APK/CI/container/ADB/emulator/device",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, self.doc)

    def test_no_manifest_or_build_scope_change_is_needed(self) -> None:
        self.assertNotIn("NativeCapability", self.manifest)
        self.assertNotIn("NativeCapability", self.build)


if __name__ == "__main__":
    unittest.main()
