"""Contract checks for the narrow Android browser capability boundary.

These checks are source- and documentation-bound. They intentionally do not
invoke Gradle, Kotlin, Android, a browser backend, a process, or a device.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
KOTLIN = ROOT / "android/app/src/main/java/io/github/hermesandroid/BrowserCapabilityBoundary.kt"
RUNTIME = ROOT / "android/app/src/main/java/io/github/hermesandroid/HermesRuntime.kt"
DOC = ROOT / "docs/android-browser-capability.md"
WORKFLOW = ROOT / ".github/workflows/build-apk.yml"

CAPABILITIES = {"WEBVIEW", "BROWSER_AUTOMATION", "COMPUTER_USE"}
REASON_CODES = {
    "embedded_webview_only",
    "backend_registry_empty",
    "backend_unverified",
    "capability_unsupported",
    "consent_required",
    "consent_expired",
    "session_lease_expired",
    "network_constraint",
    "storage_constraint",
    "accessibility_constraint",
    "oem_constraint",
    "cleanup_required",
    "invalid_request",
    "backend_execution_not_implemented",
}
FORBIDDEN_STATUS_KEYS = (
    '"consentToken"',
    '"url"',
    '"prompt"',
    '"credential"',
    '"backendHandle"',
    '"exception"',
)


class AndroidBrowserCapabilityContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.source = KOTLIN.read_text(encoding="utf-8") if KOTLIN.is_file() else ""
        cls.runtime = RUNTIME.read_text(encoding="utf-8")
        cls.doc = DOC.read_text(encoding="utf-8") if DOC.is_file() else ""
        cls.workflow = WORKFLOW.read_text(encoding="utf-8")

    def test_typed_capabilities_and_structured_results_exist(self) -> None:
        match = re.search(
            r"enum class BrowserCapabilityKind\s*\{(?P<body>.*?)\}",
            self.source,
            re.DOTALL,
        )
        if match is None:
            self.fail("BrowserCapabilityKind enum is missing")
        self.assertEqual(
            set(re.findall(r"\b(WEBVIEW|BROWSER_AUTOMATION|COMPUTER_USE)\b", match.group("body"))),
            CAPABILITIES,
        )
        for symbol in (
            "BrowserCapabilityBoundary",
            "BrowserCapabilitySnapshot",
            "BrowserCapabilityDiagnostic",
            "BrowserCapabilityPreflightResult",
            "BrowserBackendRegistry",
            "BrowserConsentScope",
            "BrowserSessionLease",
            "BrowserAuditEvent",
            "BrowserAuditLog",
        ):
            with self.subTest(symbol=symbol):
                self.assertIn(symbol, self.source)
        self.assertIn("fun preflight(", self.source)
        self.assertIn("fun admit(", self.source)
        self.assertIn("fun cleanup(", self.source)
        self.assertIn("reasonCode", self.source)
        self.assertIn("supported", self.source)

    def test_default_registry_and_boundary_fail_closed(self) -> None:
        self.assertRegex(
            self.source,
            r"class BrowserBackendRegistry\(\s*registrations:\s*Collection<BrowserBackendRegistration>\s*=\s*emptyList\(\)",
        )
        self.assertRegex(
            self.source,
            r"class BrowserCapabilityBoundary\(\s*private val backendRegistry:\s*BrowserBackendRegistry\s*=\s*BrowserBackendRegistry\(\)",
        )
        self.assertIn("BACKEND_REGISTRY_EMPTY", self.source)
        self.assertIn("BACKEND_UNVERIFIED", self.source)
        self.assertIn("registeredCount", self.source)
        self.assertIn("verifiedCapabilities", self.source)
        self.assertIn("registrationsForKind", self.source)
        self.assertIn("BrowserCapabilityState.UNSUPPORTED", self.source)
        self.assertIn("Collections.unmodifiableList", self.source)
        self.assertIn("Collections.unmodifiableSet", self.source)

    def test_stable_reason_codes_are_allow_listed_and_documented(self) -> None:
        values = set(re.findall(r'\b[A-Z][A-Z0-9_]+\("([a-z0-9_]+)"\)', self.source))
        self.assertTrue(REASON_CODES <= values)
        for reason_code in sorted(REASON_CODES):
            with self.subTest(reason_code=reason_code):
                self.assertIn(reason_code, self.doc)

    def test_lease_cleanup_and_bounded_redacted_audit_are_contract_only(self) -> None:
        for phrase in (
            "DEFAULT_LEASE_DURATION_MILLIS",
            "MAX_LEASE_DURATION_MILLIS",
            "isActive",
            "MAX_AUDIT_EVENTS",
            "CopyOnWriteArrayList",
            "record(event:",
            "snapshot(): List<BrowserAuditEvent>",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, self.source)
        for forbidden in ("ProcessBuilder", "Runtime.getRuntime", "HttpURLConnection", "startActivity"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, self.source)

    def test_mixed_verified_and_unverified_registrations_fail_closed(self) -> None:
        preflight_start = self.source.index("fun preflight(")
        admit_start = self.source.index("    /** Admission never crosses", preflight_start)
        preflight = self.source[preflight_start:admit_start]
        self.assertRegex(
            preflight,
            r"registrationsForKind\.isNotEmpty\(\)\s*&&\s*registrationsForKind\.any\s*\{\s*!it\.verified\s*\}",
        )
        self.assertNotRegex(
            preflight,
            r"registrationsForKind\.none\s*\{\s*it\.verified\s*\}",
        )

    def test_lease_activity_is_bounded_by_consent_expiry(self) -> None:
        lease_start = self.source.index("class BrowserSessionLease(")
        admission_start = self.source.index("class BrowserCapabilityAdmission", lease_start)
        lease = self.source[lease_start:admission_start]
        admit_start = self.source.index("fun admit(")
        cleanup_start = self.source.index("    /** Cleanup", admit_start)
        admit = self.source[admit_start:cleanup_start]
        self.assertRegex(lease, r"val consentExpiresAtMillis:\s*Long")
        self.assertIn("require(consentExpiresAtMillis > issuedAtMillis)", lease)
        self.assertRegex(
            lease,
            r"fun isActive\(nowMillis: Long\): Boolean =\s*!closed\s*&&\s*nowMillis < expiresAtMillis\s*&&\s*nowMillis < consentExpiresAtMillis",
        )
        self.assertIn("consentExpiresAtMillis = consent.expiresAtMillis", admit)

    def test_sanitized_status_snapshot_is_the_only_browser_status_surface(self) -> None:
        self.assertIn('put("browserCapabilities", browserCapabilitySnapshotJson())', self.runtime)
        self.assertIn("BrowserCapabilityBoundary().snapshot()", self.runtime)
        for key in FORBIDDEN_STATUS_KEYS:
            with self.subTest(key=key):
                self.assertNotIn(f"put({key}", self.source)
        for serialized_key in ('"kind"', '"state"', '"reasonCode"', '"backendRegistry"'):
            with self.subTest(serialized_key=serialized_key):
                self.assertIn(serialized_key, self.source)

    def test_document_covers_platform_constraints_and_webview_boundary(self) -> None:
        for phrase in (
            "WebView is not Computer Use",
            "network",
            "storage",
            "accessibility",
            "OEM",
            "embedded-WebView-only",
            "contract-only",
            "no backend",
            "consent-scoped",
            "cleanup",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, self.doc)

    def test_workflow_registers_only_the_contract_check(self) -> None:
        command = "python3 scripts/test_android_browser_capability_contract.py"
        self.assertEqual(self.workflow.count(command), 1)
        self.assertIn("Android browser capability boundary contract regressions", self.workflow)


if __name__ == "__main__":
    unittest.main()
