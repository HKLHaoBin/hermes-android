"""Executable contract checks for the Issue #8 component manifest foundation.

These checks are intentionally independent of Gradle, Android, network access,
archives, and devices.
"""
from __future__ import annotations

import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / "docs/android-component-manifest.schema.json"
DOC = ROOT / "docs/android-component-manager.md"


class ComponentManifestContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
        cls.doc = DOC.read_text(encoding="utf-8")

    def test_schema_is_versioned_and_covers_all_kinds(self) -> None:
        self.assertEqual(self.schema["properties"]["schema_version"]["const"], 1)
        self.assertEqual(
            set(self.schema["properties"]["kind"]["enum"]),
            {"skill", "plugin", "mcp", "provider"},
        )
        self.assertIn("profile_id", self.schema["required"])
        for field in (
            "dependencies", "abi", "api_level", "libc", "toolchain_capabilities",
            "permissions", "network", "file_scopes", "secret_references",
        ):
            self.assertIn(field, self.schema["properties"])

    def test_schema_rejects_secret_values_by_contract(self) -> None:
        secret = self.schema["properties"]["secret_references"]["items"]["pattern"]
        self.assertIn("secret-ref:", secret)
        self.assertNotIn("api_key", json.dumps(self.schema))
        self.assertNotIn("password", json.dumps(self.schema))
        self.assertNotIn("token", json.dumps(self.schema))

    def test_document_declares_foundation_boundary(self) -> None:
        for phrase in (
            "profile-scoped",
            "AtomicFile",
            "generation",
            "CapabilitySnapshot",
            "secret-ref:",
            "downloads",
            "process launch",
            "device tests",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, self.doc)


if __name__ == "__main__":
    unittest.main()
