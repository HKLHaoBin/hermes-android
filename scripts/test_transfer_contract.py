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
    MigrationError,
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
    TransferValidationError,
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
        self.assertEqual(sanitize_transfer_data({"private_signing_key": "live"}).value, {})
        self.assertEqual(sanitize_transfer_data({"provider_signing_key": "live"}).value, {})
        self.assertEqual(sanitize_transfer_data({"provider_credentials": "live"}).value, {})
        self.assertEqual(sanitize_transfer_data({"providerSigningKey": "live"}).value, {})
        self.assertEqual(sanitize_transfer_data({"accessToken": "live"}).value, {})
        self.assertEqual(
            sanitize_transfer_data({"note": '{"api_key":"sk-live"}'}).value,
            {},
        )
        self.assertEqual(
            sanitize_transfer_data({"note": '{"password":"live","client_secret":"live"}'}).value,
            {},
        )
        self.assertEqual(
            sanitize_transfer_data({"note": '{"authorizationHeader":"Bearer live"}'}).value,
            {},
        )
        self.assertEqual(sanitize_transfer_data({"note": '{"token":"live"}'}).value, {})
        self.assertEqual(
            sanitize_transfer_data({"note": '{"authorization":"Token live"}'}).value,
            {},
        )
        self.assertEqual(sanitize_transfer_data({"api_keys": ["sk-live"]}).value, {})
        self.assertEqual(sanitize_transfer_data({"note": '{"tokens":["live"]}'}).value, {})
        self.assertEqual(sanitize_transfer_data({"provider_api_keys": ["sk-live"]}).value, {})
        self.assertEqual(sanitize_transfer_data({"authorization_values": ["Bearer live"]}).value, {})
        self.assertEqual(
            sanitize_transfer_data({"note": '{"api\\u005fkey":"sk-live"}'}).value,
            {},
        )
        reference_json = '{"api_key":{"secret_ref":"profile/default/provider/openai"}}'
        self.assertEqual(sanitize_transfer_data(reference_json).value, reference_json)
        duplicate_json = '{"api_key":"sk-live","api_key":{"secret_ref":"profile/openai"}}'
        self.assertIsNone(sanitize_transfer_data(duplicate_json).value)
        plural_reference_json = '{"provider_api_keys":[{"secret_ref":"profile/openai"}]}'
        self.assertEqual(
            sanitize_transfer_data(plural_reference_json).value,
            plural_reference_json,
        )
        mapped_reference_json = '{"api_keys":{"openai":{"secret_ref":"profile/openai"}}}'
        self.assertEqual(
            sanitize_transfer_data(mapped_reference_json).value,
            mapped_reference_json,
        )
        self.assertEqual(sanitize_transfer_data({"providerapikeys": ["sk-live"]}).value, {})

    def test_package_json_rejects_duplicate_object_keys(self):
        with self.assertRaises(TransferValidationError):
            TransferPackage.from_json('{"manifest":{},"manifest":{}}')

    def test_future_format_and_non_topological_sections_are_rejected(self):
        future = json.loads(fixture_package().to_json())
        future["manifest"]["format"]["version"] = 2
        with self.assertRaises(UnknownFutureVersionError):
            TransferPackage.from_dict(future)

        future_section = json.loads(fixture_package().to_json())
        future_section["manifest"]["sections"][0]["schema_version"] = 2
        future_section["sections"][0]["schema_version"] = 2
        with self.assertRaises(UnknownFutureVersionError):
            TransferPackage.from_dict(future_section)

        malformed_dependency = json.loads(fixture_package().to_json())
        malformed_dependency["manifest"]["sections"][0]["dependencies"] = ["missing"]
        with self.assertRaises(TransferValidationError):
            TransferPackage.from_dict(malformed_dependency)

        untrusted_dependencies = json.loads(fixture_package().to_json())
        untrusted_dependencies["manifest"]["selection"] = {
            "requested_sections": ["provider_model_settings"],
            "selected_sections": ["provider_model_settings"],
            "dependency_closure": [],
        }
        provider_metadata = next(
            item for item in untrusted_dependencies["manifest"]["sections"]
            if item["id"] == "provider_model_settings"
        )
        provider_metadata["dependencies"] = []
        untrusted_dependencies["manifest"]["sections"] = [provider_metadata]
        untrusted_dependencies["sections"] = [
            item for item in untrusted_dependencies["sections"]
            if item["id"] == "provider_model_settings"
        ]
        with self.assertRaises(TransferValidationError):
            TransferPackage.from_dict(untrusted_dependencies)

        reordered = json.loads(fixture_package().to_json())
        order = ["provider_model_settings", "profiles", "sessions"]
        metadata = {item["id"]: item for item in reordered["manifest"]["sections"]}
        payloads = {item["id"]: item for item in reordered["sections"]}
        reordered["manifest"]["selection"]["selected_sections"] = order
        reordered["manifest"]["sections"] = [metadata[item] for item in order]
        reordered["sections"] = [payloads[item] for item in order]
        with self.assertRaises(TransferValidationError):
            TransferPackage.from_dict(reordered)

        unrequested = json.loads(fixture_package().to_json())
        unrequested["manifest"]["selection"]["requested_sections"] = ["profiles"]
        unrequested["manifest"]["selection"]["dependency_closure"] = [
            "provider_model_settings",
            "sessions",
        ]
        with self.assertRaises(TransferValidationError):
            TransferPackage.from_dict(unrequested)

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
        with self.assertRaises(MigrationError):
            registry.register_format(1, 3, lambda value: value)
        future_registry = MigrationRegistry(current_format_version=2, current_section_versions={"profiles": 2})
        future_registry.register_format(1, 2, lambda value: value)
        future_registry.register_section("profiles", 1, 2, lambda value: value)
        with self.assertRaises(UnknownFutureVersionError):
            future_registry.migrate_package(fixture_package())

    def test_recovery_does_not_repeat_completed_rollbacks(self):
        class FailOnceRollbackStore(FakeSectionStore):
            def __init__(self, section_id, current):
                super().__init__(section_id, current)
                self.failed_once = False

            def rollback(self, transaction_id, previous):
                if not self.failed_once:
                    self.failed_once = True
                    self.operation_log.append("rollback")
                    raise RuntimeError("rollback failed once")
                return super().rollback(transaction_id, previous)

        class OneShotRollbackStore(FakeSectionStore):
            def rollback(self, transaction_id, previous):
                if "rollback" in self.operation_log:
                    self.operation_log.append("rollback")
                    raise RuntimeError("rollback repeated")
                return super().rollback(transaction_id, previous)

        package = fixture_package()
        stores = {
            "profiles": FailOnceRollbackStore("profiles", {}),
            "provider_model_settings": FakeSectionStore("provider_model_settings", {}),
            "sessions": OneShotRollbackStore("sessions", {}),
        }
        transaction = RestoreTransaction(
            "tx-recovery", failure_injector=FailureInjector(["complete"])
        )
        result = transaction.execute(package, stores)
        self.assertEqual(result.status, RestoreStatus.RECOVERY_REQUIRED)
        self.assertTrue(transaction.recover())
        self.assertEqual(stores["sessions"].operation_log.count("rollback"), 1)

    def test_cleanup_is_attempted_once_when_cleanup_fails(self):
        package = fixture_package()
        stores = {
            section: FakeSectionStore(section, {}, failures=["cleanup"])
            for section in package.manifest.selected_sections
        }
        result = RestoreTransaction("tx-cleanup").execute(package, stores)
        self.assertEqual(result.status, RestoreStatus.FAILED)
        for store in stores.values():
            self.assertEqual(store.operation_log.count("cleanup"), 1)

    def test_rollback_removes_staged_data_when_cleanup_fails_before_commit(self):
        package = fixture_package()
        stores = {
            section: FakeSectionStore(section, {}, failures=["cleanup"])
            for section in package.manifest.selected_sections
        }
        result = RestoreTransaction(
            "tx-staged-cleanup",
            failure_injector=FailureInjector(["verify"]),
        ).execute(package, stores)
        self.assertEqual(result.status, RestoreStatus.FAILED)
        self.assertTrue(result.previous_state_preserved)
        for store in stores.values():
            self.assertEqual(store._staged, {})


class SchemaFixtureTests(unittest.TestCase):
    def test_documented_schema_is_valid_json(self):
        path = Path(__file__).resolve().parents[1] / "docs/transfer-manifest.schema.json"
        value = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(value["properties"]["format"]["properties"]["name"]["const"], "hermes-selective-transfer")


if __name__ == "__main__":
    unittest.main()
