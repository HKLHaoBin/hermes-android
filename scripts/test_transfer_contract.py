"""Deterministic, adapter-free tests for the Issue #11 transfer contract."""
from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from transfer_contract import (  # noqa: E402
    ConflictOutcome,
    DEFAULT_SECTION_REGISTRY,
    FailureInjector,
    FakeSectionStore,
    MigrationRegistry,
    MissingMigrationError,
    ProducerIdentity,
    RestorePhase,
    RestoreStatus,
    RestoreTransaction,
    RuntimeIdentity,
    SecretDataError,
    SecretMode,
    TransferPackage,
    UnknownFutureVersionError,
    UnsupportedDowngradeError,
    preview_conflicts,
    sanitize_transfer_data,
)


PRODUCER = ProducerIdentity("Hermes Android", "0.1.0-fixture", "fixture-build")
RUNTIME = RuntimeIdentity("runtime-fixture", "1.0.0", "android-arm64")


def fixture_package() -> TransferPackage:
    return TransferPackage.build(
        registry=DEFAULT_SECTION_REGISTRY,
        requested_sections=["provider_model_settings", "sessions"],
        section_data={
            "profiles": {"default": {"id": "default", "name": "Default"}},
            "provider_model_settings": {
                "default": {
                    "provider": "openai",
                    "model": "gpt-4o-mini",
                    "api_key": {"secret_ref": "profile/default/provider/openai"},
                }
            },
            "sessions": {
                "session-1": {
                    "id": "session-1",
                    "title": "Fixture session",
                    "messages": [{"role": "user", "content": "hello"}],
                }
            },
        },
        producer=PRODUCER,
        runtime=RUNTIME,
    )


class TransferPackageTests(unittest.TestCase):
    def test_fixture_is_canonical_and_selection_closes_dependencies(self):
        package = fixture_package()
        expected = (
            "fd51e97e1caa703972acc03ae9d1df7946f117b543aafb4f88dcd05d192f3474"
        )
        self.assertEqual(package.manifest.payload_sha256, expected)
        self.assertEqual(package.manifest.selected_sections, ("profiles", "provider_model_settings", "sessions"))
        self.assertEqual(package.manifest.dependency_closure, ("profiles",))
        self.assertEqual(package.to_json(), TransferPackage.from_json(package.to_json()).to_json())

    def test_secret_values_are_stripped_and_references_are_retained(self):
        result = sanitize_transfer_data(
            {"api_key": "sk-live", "headers": {"Authorization": "Bearer live"}, "ref": {"secret_ref": "p/openai"}}
        )
        self.assertEqual(result.value, {"headers": {}, "ref": {"secret_ref": "p/openai"}})
        self.assertTrue(result.redacted_paths)
        with self.assertRaises(SecretDataError):
            sanitize_transfer_data({"token": "live"}, SecretMode.REJECT)

    def test_conflict_preview_has_all_outcomes_and_does_not_mutate(self):
        package = fixture_package()
        existing = {
            "profiles": {"default": {"id": "default", "name": "Default"}},
            "provider_model_settings": {"default": {"provider": "other"}},
            "sessions": {"session-1": package.sections[-1].data["session-1"], "session-old": {"id": "session-old"}},
        }
        before = copy.deepcopy(existing)
        preview = preview_conflicts(package, existing, skip_sections=["profiles"])
        self.assertEqual(preview.counts(), {"create": 0, "unchanged": 1, "skip": 1, "conflict": 1, "unsupported": 0, "invalid": 0})
        self.assertTrue(preview.blocking)
        self.assertEqual(existing, before)
        self.assertTrue(any(item.outcome is ConflictOutcome.CONFLICT for item in preview.items))

    def test_restore_success_and_failure_preserve_previous_state(self):
        package = fixture_package()
        stores = {section: FakeSectionStore(section, {}) for section in package.manifest.selected_sections}
        success = RestoreTransaction("tx-success").execute(package, stores)
        self.assertEqual(success.status, RestoreStatus.COMPLETED)
        self.assertEqual(success.phase_history, tuple(RestorePhase))
        self.assertEqual(stores["profiles"].current["default"]["name"], "Default")

        failing = {section: FakeSectionStore(section, {}) for section in package.manifest.selected_sections}
        result = RestoreTransaction("tx-failure", failure_injector=FailureInjector(["verify"])).execute(package, failing)
        self.assertEqual(result.status, RestoreStatus.FAILED)
        self.assertTrue(result.previous_state_preserved)
        self.assertEqual({section: store.current for section, store in failing.items()}, {section: {} for section in failing})

    def test_migration_registry_is_explicit_and_forward_only(self):
        registry = MigrationRegistry(current_format_version=2, current_section_versions={"profiles": 2})
        registry.register_format(1, 2, lambda value: {**value, "migrated": True})
        registry.register_section("profiles", 1, 2, lambda value: {**value, "v2": True})
        self.assertTrue(registry.migrate_format({"v": 1}, 1)["migrated"])
        self.assertTrue(registry.migrate_section("profiles", {"v": 1}, 1)["v2"])
        with self.assertRaises(MissingMigrationError):
            MigrationRegistry(current_format_version=3).migrate_format({}, 1)
        with self.assertRaises(UnknownFutureVersionError):
            registry.migrate_format({}, 1, 3)
        with self.assertRaises(UnsupportedDowngradeError):
            registry.migrate_format({}, 2, 1)


class SchemaFixtureTests(unittest.TestCase):
    def test_documented_schema_is_valid_json(self):
        path = Path(__file__).resolve().parents[1] / "docs/transfer-manifest.schema.json"
        value = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(value["properties"]["format"]["properties"]["name"]["const"], "hermes-selective-transfer")


if __name__ == "__main__":
    unittest.main()
