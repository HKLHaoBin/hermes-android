"""Deterministic, adapter-free tests for the Issue #11 transfer contract."""
from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path
from typing import Any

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
    TransferManifest,
    TransferPackage,
    TransferValidationError,
    UnknownFutureVersionError,
    UnsupportedDowngradeError,
    UnsupportedSectionError,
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
        with self.assertRaises(TransferValidationError):
            malformed_requested: Any = [[]]
            DEFAULT_SECTION_REGISTRY.plan(malformed_requested)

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
            {"note": "{}"},
        )
        self.assertEqual(
            sanitize_transfer_data({"note": '{"password":"live","client_secret":"live"}'}).value,
            {"note": "{}"},
        )
        self.assertEqual(
            sanitize_transfer_data({"note": '{"authorizationHeader":"Bearer live"}'}).value,
            {"note": "{}"},
        )
        self.assertEqual(sanitize_transfer_data({"note": '{"token":"live"}'}).value, {"note": "{}"})
        self.assertEqual(
            sanitize_transfer_data({"note": '{"authorization":"Token live"}'}).value,
            {"note": "{}"},
        )
        self.assertEqual(sanitize_transfer_data({"api_keys": ["sk-live"]}).value, {})
        self.assertEqual(sanitize_transfer_data({"note": '{"tokens":["live"]}'}).value, {"note": "{}"})
        self.assertEqual(sanitize_transfer_data({"provider_api_keys": ["sk-live"]}).value, {})
        self.assertEqual(sanitize_transfer_data({"authorization_values": ["Bearer live"]}).value, {})
        self.assertEqual(
            sanitize_transfer_data({"note": '{"api\\u005fkey":"sk-live"}'}).value,
            {"note": "{}"},
        )
        reference_json = '{"api_key":{"secret_ref":"profile/default/provider/openai"}}'
        self.assertEqual(sanitize_transfer_data(reference_json).value, reference_json)
        duplicate_json = '{"api_key":"sk-live","api_key":{"secret_ref":"profile/openai"}}'
        with self.assertRaises(TransferValidationError):
            sanitize_transfer_data(duplicate_json)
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
        self.assertEqual(sanitize_transfer_data({"note": "sk-live"}).value, {})
        self.assertEqual(sanitize_transfer_data({"labels": {"sk-live": "value"}}).value, {"labels": {}})
        self.assertTrue(all("sk-live" not in path for path in sanitize_transfer_data({"sk-live": "value"}).redacted_paths))
        self.assertTrue(all("api_key" not in path for path in sanitize_transfer_data({"api_key": "sk-live"}).redacted_paths))
        with self.assertRaises(SecretDataError):
            sanitize_transfer_data({"api_key": {"secret_ref": "sk-live"}}, SecretMode.REJECT)
        with self.assertRaises(SecretDataError):
            sanitize_transfer_data(
                {"api_key": {"secret_ref": "sk-live", "secret_reference": "profile/openai"}},
                SecretMode.REJECT,
            )
        with self.assertRaises(TransferValidationError):
            sanitize_transfer_data(
                {"secret_ref": "profile/openai", "secret_reference": "profile/anthropic"}
            )
        with self.assertRaises(TransferValidationError):
            sanitize_transfer_data({}, "invalid-mode")
        self.assertEqual(
            sanitize_transfer_data({"key": "value", "key_id": "public", "public_key": "value"}).value,
            {"key": "value", "key_id": "public", "public_key": "value"},
        )
        escaped_scalar = '"sk\\u002dlive"'
        self.assertIsNone(sanitize_transfer_data(escaped_scalar).value)
        mixed_reference_json = '{"api_key":{"secret_ref":"profile/openai","label":"x"}}'
        self.assertEqual(
            sanitize_transfer_data(mixed_reference_json).value,
            '{"api_key":{"secret_ref":"profile/openai"}}',
        )

    def test_package_json_rejects_duplicate_object_keys(self):
        with self.assertRaises(TransferValidationError):
            TransferPackage.from_json('{"manifest":{},"manifest":{}}')
        with self.assertRaises(TransferValidationError):
            sanitize_transfer_data('{"api_key":"sk-live","api_key":{"secret_ref":"profile/openai"}}')
        invalid_mode = json.loads(fixture_package().to_json())
        invalid_mode["manifest"]["secret_policy"]["mode"] = "invalid"
        with self.assertRaises(TransferValidationError):
            TransferPackage.from_dict(invalid_mode)
        with self.assertRaises(TransferValidationError):
            TransferPackage.from_json(b"\xff")
        with self.assertRaises(TransferValidationError):
            TransferPackage.from_json(fixture_package().to_json().decode("utf-8").encode("utf-16"))
        lone_surrogate = json.loads(fixture_package().to_json())
        lone_surrogate["manifest"]["producer"]["product"] = "\ud800"
        with self.assertRaises(TransferValidationError):
            TransferPackage.from_json(json.dumps(lone_surrogate).encode("utf-8"))
        exposed_path = json.loads(fixture_package().to_json())
        exposed_path["manifest"]["secret_policy"]["redacted_paths"] = ["$.sections.profiles.sk-live"]
        with self.assertRaises(TransferValidationError):
            TransferPackage.from_dict(exposed_path)
        exposed_key_path = json.loads(fixture_package().to_json())
        exposed_key_path["manifest"]["secret_policy"]["redacted_paths"] = ["$.sections.profiles.api_key"]
        with self.assertRaises(TransferValidationError):
            TransferPackage.from_dict(exposed_key_path)
        with self.assertRaises(TransferValidationError):
            sanitize_transfer_data({"note": "x", 1: "y"})
        with self.assertRaises(TransferValidationError):
            mixed_section_data: Any = {"profiles": {}, 1: {}}
            TransferPackage.build(
                registry=DEFAULT_SECTION_REGISTRY,
                requested_sections=["profiles"],
                section_data=mixed_section_data,
                producer=PRODUCER,
                runtime=RUNTIME,
            )

    def test_section_payload_data_is_isolated(self):
        package = fixture_package()
        before = package.to_json()
        package.sections[0].data["mutated"] = True
        self.assertEqual(package.to_json(), before)
        caller_manifest = package.manifest
        detached_package = TransferPackage(caller_manifest, package.sections)
        detached_before = detached_package.to_json()
        object.__setattr__(caller_manifest, "payload_size", 0)
        self.assertEqual(detached_package.to_json(), detached_before)

    def test_future_format_and_non_topological_sections_are_rejected(self):
        future = json.loads(fixture_package().to_json())
        future["manifest"]["format"]["version"] = 2
        with self.assertRaises(UnknownFutureVersionError):
            TransferPackage.from_dict(future)

        future_section = json.loads(fixture_package().to_json())
        future_section["manifest"]["sections"][0]["schema_version"] = 2
        future_section["sections"][0]["schema_version"] = 2
        with self.assertRaises(UnknownFutureVersionError):
            TransferManifest.from_dict(future_section["manifest"])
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
        order = ["profiles", "sessions", "provider_model_settings"]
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
        with self.assertRaises(TransferValidationError):
            malformed_skip: Any = [[]]
            preview_conflicts(package, existing, skip_sections=malformed_skip)
        with self.assertRaises(TransferValidationError):
            preview_conflicts(package, existing, supported_sections=["unknown_section"])
        unknown_skip = preview_conflicts(package, existing, skip_sections=["unknown_section"])
        self.assertTrue(any(item.outcome is ConflictOutcome.INVALID for item in unknown_skip.items))

    def test_restore_success_and_failure_preserve_previous_state(self):
        package = fixture_package()
        stores = {section: FakeSectionStore(section, {}) for section in package.manifest.selected_sections}
        success = RestoreTransaction("tx-success").execute(package, stores)
        self.assertEqual(success.status, RestoreStatus.COMPLETED)
        self.assertEqual(success.phase_history, tuple(RestorePhase))

        unchanged_stores = {
            section.section_id: FakeSectionStore(section.section_id, section.data)
            for section in package.sections
        }
        unchanged_result = RestoreTransaction("tx-unchanged").execute(package, unchanged_stores)
        self.assertEqual(unchanged_result.status, RestoreStatus.COMPLETED)
        for store in unchanged_stores.values():
            self.assertIn("stage", store.operation_log)
            self.assertIn("cleanup", store.operation_log)

        class FailSnapshotStore(FakeSectionStore):
            def snapshot(self):
                raise RuntimeError("snapshot failed")

        snapshot_failure_stores = {
            "profiles": FakeSectionStore("profiles", {}),
            "provider_model_settings": FailSnapshotStore("provider_model_settings", {}),
            "sessions": FakeSectionStore("sessions", {}),
        }
        snapshot_failure = RestoreTransaction("tx-snapshot-failure").execute(
            package, snapshot_failure_stores
        )
        self.assertEqual(snapshot_failure.status, RestoreStatus.FAILED)
        self.assertNotIn("rollback", snapshot_failure_stores["profiles"].operation_log)

        class RollbackVerificationSnapshotFailsStore(FakeSectionStore):
            def __init__(self, section_id, current):
                super().__init__(section_id, current)
                self.snapshot_calls = 0

            def snapshot(self):
                self.snapshot_calls += 1
                if self.snapshot_calls > 1:
                    raise RuntimeError("rollback verification snapshot failed")
                return super().snapshot()

        verification_failure_stores = {
            "profiles": RollbackVerificationSnapshotFailsStore("profiles", {}),
            "provider_model_settings": FakeSectionStore("provider_model_settings", {}),
            "sessions": FakeSectionStore("sessions", {}),
        }
        verification_failure = RestoreTransaction(
            "tx-rollback-verification", failure_injector=FailureInjector(["verify"])
        ).execute(package, verification_failure_stores)
        self.assertEqual(verification_failure.status, RestoreStatus.FAILED)
        self.assertTrue(verification_failure.previous_state_preserved)

        class CapturingStore(FakeSectionStore):
            def __init__(self, section_id, current):
                super().__init__(section_id, current)
                self.staged_payload = None
                self.preserved_record_ids = set()

            def stage(self, transaction_id, data, *, preserve_record_ids=()):
                self.staged_payload = copy.deepcopy(data)
                self.preserved_record_ids = set(preserve_record_ids)
                return super().stage(
                    transaction_id,
                    data,
                    preserve_record_ids=preserve_record_ids,
                )

        mixed_package = TransferPackage.build(
            registry=DEFAULT_SECTION_REGISTRY,
            requested_sections=["sessions"],
            section_data={
                "profiles": {"default": {"id": "default", "name": "Default"}},
                "sessions": {
                    "session-1": package.sections[-1].data["session-1"],
                    "session-new": {"id": "session-new", "title": "New", "messages": []},
                },
            },
            producer=PRODUCER,
            runtime=RUNTIME,
        )
        session_store = CapturingStore("sessions", {"session-1": package.sections[-1].data["session-1"]})
        mixed_stores = {
            "profiles": FakeSectionStore("profiles", {}),
            "sessions": session_store,
        }
        mixed_result = RestoreTransaction("tx-mixed").execute(mixed_package, mixed_stores)
        self.assertEqual(mixed_result.status, RestoreStatus.COMPLETED)
        staged_payload = session_store.staged_payload
        self.assertEqual(set(staged_payload or {}), {"session-1", "session-new"})
        self.assertEqual(session_store.preserved_record_ids, {"session-1"})
        self.assertEqual(stores["profiles"].current["default"]["name"], "Default")

        failing = {section: FakeSectionStore(section, {}) for section in package.manifest.selected_sections}
        result = RestoreTransaction("tx-failure", failure_injector=FailureInjector(["verify"])).execute(package, failing)
        self.assertEqual(result.status, RestoreStatus.FAILED)
        self.assertTrue(result.previous_state_preserved)
        self.assertEqual({section: store.current for section, store in failing.items()}, {section: {} for section in failing})

        targeted = {section: FakeSectionStore(section, {}) for section in package.manifest.selected_sections}
        targeted_result = RestoreTransaction(
            "tx-targeted", failure_injector=FailureInjector(["verify:sessions"])
        ).execute(package, targeted)
        self.assertEqual(targeted_result.status, RestoreStatus.FAILED)
        self.assertTrue(targeted_result.previous_state_preserved)

        validation_targeted = {section: FakeSectionStore(section, {}) for section in package.manifest.selected_sections}
        validation_result = RestoreTransaction(
            "tx-validate-targeted", failure_injector=FailureInjector(["validate:sessions"])
        ).execute(package, validation_targeted)
        self.assertEqual(validation_result.status, RestoreStatus.FAILED)
        self.assertTrue(validation_result.previous_state_preserved)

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
        migration_calls = []
        future_registry.register_format(1, 2, lambda value: migration_calls.append(True) or value)
        future_registry.register_section("profiles", 1, 2, lambda value: value)
        with self.assertRaises(UnknownFutureVersionError):
            future_registry.migrate_package(fixture_package())
        self.assertEqual(migration_calls, [])
        current_registry = MigrationRegistry(
            current_format_version=1,
            current_section_versions={"profiles": 1, "provider_model_settings": 1, "sessions": 1},
        )
        with self.assertRaises(UnsupportedSectionError):
            current_registry.migrate_package(fixture_package(), target_section_versions={"unknown": 1})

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
