"""Source-bound checks for the Issue #8 Kotlin foundation surfaces."""
from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "android/app/src/main/java/io/github/hermesandroid/component"


class ComponentManagerSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.sources = {
            path.name: path.read_text(encoding="utf-8")
            for path in COMPONENT.glob("*.kt")
        }
        cls.all_source = "\n".join(cls.sources.values())

    def test_recommended_surfaces_exist(self) -> None:
        for name in (
            "ComponentManifest.kt", "ComponentLifecycle.kt", "ComponentStore.kt",
            "ComponentPreflight.kt", "ComponentDiagnostics.kt", "ComponentManager.kt",
        ):
            self.assertIn(name, self.sources)

    def test_dependency_and_preflight_contracts_are_explicit(self) -> None:
        for phrase in (
            "MISSING_DEPENDENCY", "VERSION_CONFLICT", "DEPENDENCY_CYCLE",
            "ABI_UNSUPPORTED", "API_LEVEL_UNSUPPORTED", "LIBC_UNSUPPORTED",
            "TOOLCHAIN_CAPABILITY_MISSING", "PERMISSION_UNAVAILABLE",
            "NETWORK_HOST_UNALLOWED", "NETWORK_PORT_UNALLOWED", "TLS_REQUIRED",
            "PATH_TRAVERSAL", "SYMLINK_REJECTED", "secret-ref:",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, self.all_source)

    def test_atomic_revision_and_redaction_guards_are_present(self) -> None:
        self.assertIn("AtomicFile", self.all_source)
        self.assertIn("startWrite()", self.all_source)
        self.assertIn("finishWrite", self.all_source)
        self.assertIn("failWrite", self.all_source)
        self.assertIn("expectedGeneration", self.all_source)
        self.assertIn("internal fun applyPreflight", self.all_source)
        self.assertIn("MAX_PENDING_PREFLIGHTS", self.all_source)
        self.assertIn("requireNonSensitiveManifestText", self.all_source)
        self.assertIn("Collections.unmodifiableList", self.all_source)
        self.assertIn("Collections.unmodifiableSet", self.all_source)
        self.assertIn("class ComponentManifest(", self.all_source)
        self.assertIn("class NetworkContract(", self.all_source)
        self.assertIn("class ComponentPreflightResult(", self.all_source)
        self.assertIn("class CapabilitySnapshot(", self.all_source)
        self.assertIn("class ComponentAuditEvent(", self.all_source)
        self.assertNotIn("data class ComponentManifest(", self.all_source)
        self.assertNotIn("data class NetworkContract(", self.all_source)
        self.assertIn("class JsonKeyScanner", self.all_source)
        self.assertIn("JSON_NUMBER.matches", self.all_source)
        self.assertIn("decodeUtf8Strict", self.all_source)
        self.assertIn("sortedBy { it.version }", self.all_source)
        self.assertIn("VersionConstraint.matches", self.all_source)
        self.assertNotIn("} ?: candidates.firstOrNull()", self.all_source)
        self.assertIn("traversedComponents", self.all_source)
        self.assertIn("matchingCandidates.ifEmpty { candidates }", self.all_source)
        self.assertIn("listOf(baseFile, backupFile, stagedFile)", self.all_source)
        self.assertIn("requiredManifestKeys", self.all_source)
        self.assertIn("requireNoDuplicateJsonKeys(payload)", self.all_source)
        self.assertIn("reasonCode is not allow-listed", self.all_source)
        self.assertIn("CopyOnWriteArrayList", self.all_source)
        self.assertIn("MAX_EVENTS_LIMIT", self.all_source)
        self.assertNotIn("ProcessBuilder", self.all_source)
        self.assertNotIn("HttpURLConnection", self.all_source)

    def test_profile_path_and_lifecycle_are_visible(self) -> None:
        store = self.sources["ComponentStore.kt"]
        lifecycle = self.sources["ComponentLifecycle.kt"]
        self.assertIn('"profiles/$profileId/components"', store)
        self.assertIn("profileId", store)
        for state in ("DECLARED", "PREFLIGHTING", "READY", "BLOCKED", "FAILED", "DISABLED", "REMOVED"):
            self.assertIn(state, lifecycle)


if __name__ == "__main__":
    unittest.main()
