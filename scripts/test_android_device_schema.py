#!/usr/bin/env python3
"""Bidirectional structural/lexical schema parity; no hardware execution.

JSON Schema does not compare sibling values or inspect evidence files. The
runtime additionally enforces those contextual bindings, tested in the harness
suite. These tests exercise the same precondition/hash language in both paths.
"""
from __future__ import annotations

import copy
import json
import re
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker, validators

import android_device_matrix as matrix
import test_android_device_matrix as fixtures
from test_android_device_matrix import receipt_fixture


ROOT = Path(__file__).resolve().parents[1]
_STRICT_TYPE_CHECKER = Draft202012Validator.TYPE_CHECKER.redefine(
    "integer", lambda _checker, instance: type(instance) is int
)
StrictDraft202012Validator = validators.extend(Draft202012Validator, type_checker=_STRICT_TYPE_CHECKER)


class ReceiptSchemaParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = json.loads((ROOT / "docs/android-device-receipt.schema.json").read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(cls.schema)
        cls.assert_strict_integer_comment = cls.schema.get("$comment", "")
        cls.validator = StrictDraft202012Validator(cls.schema, format_checker=FormatChecker())

    def assert_both(self, receipt, accepted):
        schema_errors = list(self.validator.iter_errors(receipt))
        runtime_errors = matrix.validate_receipt(receipt)
        self.assertEqual(not schema_errors, accepted, [error.message for error in schema_errors])
        self.assertEqual(not runtime_errors, accepted, runtime_errors)

    def test_not_run_and_pass_metadata_are_accepted_by_both_paths(self):
        self.assertIn("strict JSON integer semantics", self.assert_strict_integer_comment)
        self.assert_both(receipt_fixture(), True)
        self.assert_both(fixtures.AndroidDeviceMatrixTests()._pass_receipt(), True)

    def test_every_enum_value_has_the_same_schema_and_runtime_language(self):
        for field, values in matrix._PRECONDITION_ENUMS.items():
            self.assertEqual(self.schema["$defs"]["preconditions"]["properties"][field]["properties"]["value"]["enum"], list(values))
            for value in values:
                with self.subTest(field=field, value=value):
                    receipt = receipt_fixture()
                    record = receipt["preconditions"][field]
                    record["value"] = value
                    if field == "screen_state":
                        record["evidence"] = "mWakefulness=Awake" if value == "interactive" else "mWakefulness=Asleep"
                    elif field == "battery_optimization":
                        record["evidence"] = "reported-by-deviceidle" if value == "exempt" else "reported-by-deviceidle-whitelist-absent"
                    elif field != "install_mode":
                        record["evidence"] = value
                    if field == "notification_permission":
                        receipt["device"]["notification_permission"] = value
                    elif field == "battery_optimization":
                        receipt["device"]["battery"]["optimization"] = value
                        receipt["device"]["battery"]["optimization_evidence"] = record["evidence"]
                    elif field == "network_mode":
                        receipt["device"]["network"]["mode"] = value
                    self.assert_both(receipt, True)

    def test_unknown_placeholder_or_missing_preconditions_are_rejected_by_both(self):
        invalid = ("unknown", "UNKNOWN", "n/a", "none", "unset", "fixture", "test-only", "operator-set-before-run", "NOT AVAILABLE", "", " ")
        for field in matrix._PRECONDITION_SOURCES:
            for value in invalid:
                with self.subTest(field=field, value=value):
                    receipt = receipt_fixture()
                    receipt["preconditions"][field]["value"] = value
                    self.assert_both(receipt, False)
            for missing in ("value", "source", "observed_at", "evidence"):
                receipt = receipt_fixture()
                del receipt["preconditions"][field][missing]
                self.assert_both(receipt, False)

    def test_identity_placeholders_are_rejected_by_schema_and_runtime_for_each_identity_class(self):
        paths = (
            ("operator", "id"),
            ("operator", "authorization_ref"),
            ("device", "device_id"),
            ("device", "model"),
            ("device", "webview", "package"),
            ("device", "webview", "version"),
            ("device", "webview", "provider"),
            ("artifact", "apk", "filename"),
            ("artifact", "apk", "application_id"),
            ("artifact", "apk", "version_name"),
            ("artifact", "build", "repository"),
            ("artifact", "build", "workflow"),
            ("artifact", "build", "artifact_name"),
            ("artifact", "runtime", "version"),
            ("artifact", "runtime", "payload_id"),
            ("tests", 0, "installed_apk", "application_id"),
            ("tests", 0, "installed_apk", "version_name"),
        )
        for path in paths:
            for value in ("unknown", "UNKNOWN", "n/a", "none", "unset", "fixture", "mock", "not available"):
                with self.subTest(path=path, value=value):
                    receipt = receipt_fixture()
                    target = receipt
                    for key in path[:-1]:
                        target = target[key]
                    target[path[-1]] = value
                    self.assert_both(receipt, False)

    def test_embedded_wildcard_identity_tokens_are_rejected_without_rejecting_real_names(self):
        for value in ("any.device", "device.any", "any/device", "any:device", "any_device"):
            with self.subTest(value=value):
                receipt = receipt_fixture()
                receipt["device"]["device_id"] = value
                self.assert_both(receipt, False)
        for value in ("many.device", "company-device", "anybody-device"):
            with self.subTest(value=value):
                receipt = receipt_fixture()
                receipt["device"]["device_id"] = value
                self.assert_both(receipt, True)

    def test_all_hash_boundaries_reject_uppercase_whitespace_and_wrong_length(self):
        paths = (
            ("artifact", "apk", "sha256"), ("artifact", "apk", "signer_sha256"),
            ("artifact", "build", "head_sha"), ("artifact", "runtime", "sha256"),
            ("artifact", "runtime", "source_commit"), ("artifact", "webui_revision"),
            ("device", "serial_sha256"), ("tests", 0, "installed_apk", "sha256"),
        )
        for path in paths:
            original = receipt_fixture()
            target = original
            for key in path:
                target = target[key]
            assert isinstance(target, str)
            for value in ("A" * len(target), target + "\n", " " + target, target[:-1]):
                with self.subTest(path=path, value_kind=len(value)):
                    receipt = copy.deepcopy(original)
                    parent = receipt
                    for key in path[:-1]:
                        parent = parent[key]
                    parent[path[-1]] = value
                    self.assert_both(receipt, False)

    def test_sha_validation_does_not_normalize_caller_values(self):
        for length in (40, 64):
            for value, accepted in (("a" * length, True), ("A" * length, False), ("a" * length + "\n", False)):
                errors = []
                matrix._sha(value, "digest", errors, length=length)
                self.assertEqual(not errors, accepted)

    def test_precondition_and_path_regexes_are_shared_exactly(self):
        self.assertEqual(self.schema["$defs"]["known_precondition"]["pattern"], matrix._KNOWN_PRECONDITION_PATTERN)
        self.assertEqual(self.schema["$defs"]["known_precondition"]["pattern"], matrix._KNOWN_IDENTITY_PATTERN)
        self.assertEqual(self.schema["$defs"]["installed_path"]["pattern"], matrix._INSTALLED_PATH.pattern)
        self.assertEqual(self.schema["$defs"]["evidence"]["properties"]["path"]["pattern"], matrix._EVIDENCE_PATH.pattern)
        self.assertEqual(self.schema["$defs"]["oem_policy_observation"]["properties"]["source"]["pattern"], matrix._OEM_POLICY_SOURCE_PATTERN)
        self.assertEqual(self.schema["$defs"]["oem_policy_observation"]["properties"]["evidence"]["pattern"], matrix._OEM_POLICY_EVIDENCE_PATTERN)
        self.assertEqual(self.schema["$defs"]["artifact"]["properties"]["build"]["properties"]["repository"]["pattern"], matrix._REPOSITORY_PATTERN)

    def test_oem_deviceidle_components_are_rejected_but_other_vendor_names_are_accepted(self):
        for source in (
            "adb:oem-policy:vendor-device-idle",
            "adb:oem-policy:vendor-deviceidle",
            "adb:oem-policy:vendor.device_idle",
        ):
            with self.subTest(source=source):
                receipt = receipt_fixture()
                receipt["device"]["battery"]["oem_policy_evidence"]["source"] = source
                self.assert_both(receipt, False)
        for source in (
            "adb:oem-policy:vendor-settings",
            "adb:oem-policy:vendor-operator-tag",
            "adb:oem-policy:vendor-unknown-tag",
        ):
            with self.subTest(source=source):
                receipt = receipt_fixture()
                receipt["device"]["battery"]["oem_policy_evidence"]["source"] = source
                self.assert_both(receipt, True)

    def test_schema_and_runtime_reject_whitespace_float_and_invalid_utc_calendar_values(self):
        mutations = (
            ("receipt_id", "   "),
            ("device.serial_suffix", "\t\n"),
            ("device.serial_suffix", "1234\n"),
            ("device.input.ime", "   "),
            ("tests[0].reason", " \t"),
            ("device.api_level", 33.0),
            ("device.build_fingerprint", "not-a-fingerprint"),
            ("device.build_fingerprint", "google/pixel/pixel8:13/2026/1234567::/release-keys"),
            ("device.build_fingerprint", "google/pixel/pixel8:13/2026/1234567:user/none"),
            ("device.battery.oem_policy", "reported-by-deviceidle"),
            ("device.battery.optimization_evidence", "operator-asserted"),
            ("artifact.build.repository", "owner"),
            ("artifact.build.repository", "owner/repo\n"),
            ("artifact.build.repository", "owner/repo\x00"),
            ("artifact.build.repository", "owner/repo\x7f"),
            ("device.oem", "any"),
            ("schema_version", 1.0),
            ("artifact.schema_version", 1.0),
            ("artifact.build.run_id", "123\n"),
            ("tests[0].evidence[0].path", " "),
            ("tests[0].observed", "   "),
            ("generated_at", "2026-02-29T00:00:00Z"),
            ("generated_at", "2026-01-01T24:00:00Z"),
        )
        for path, value in mutations:
            with self.subTest(path=path, value=value):
                receipt = fixtures.AndroidDeviceMatrixTests()._pass_receipt() if path.startswith("tests[0].") else receipt_fixture()
                target = receipt
                parts = re.findall(r"[A-Za-z_]+|\d+", path)
                for key in parts[:-1]:
                    target = target[int(key)] if key.isdigit() else target[key]
                target[parts[-1]] = value
                self.assert_both(receipt, False)
        leap = receipt_fixture()
        leap["generated_at"] = "2028-02-29T00:00:00Z"
        self.assert_both(leap, True)

    def test_per_test_expected_observed_and_evidence_kinds_match_runtime(self):
        branches = self.schema["$defs"]["test_contract"]["oneOf"]
        self.assertEqual(len(branches), len(matrix.TEST_IDS))
        for branch, test_id in zip(branches, matrix.TEST_IDS):
            contract = matrix.TEST_CONTRACT[test_id]
            self.assertEqual(branch["properties"]["id"]["const"], test_id)
            self.assertEqual(branch["properties"]["expected"]["const"], contract["expected"])
            self.assertEqual(branch["then"]["properties"]["observed"]["const"], contract["expected"])
            self.assertEqual(branch["properties"]["evidence"]["items"]["properties"]["kind"]["enum"], list(contract["evidence_kinds"]))
        for test_id in ("RD-ID-01", "RD-MIGRATION-01", "RD-MEMORY-01", "RD-PROCESS-01", "RD-LARGE-01"):
            for field in ("expected", "observed", "kind"):
                with self.subTest(test_id=test_id, field=field):
                    receipt = fixtures.AndroidDeviceMatrixTests()._pass_receipt()
                    row = next(test for test in receipt["tests"] if test["id"] == test_id)
                    if field == "kind":
                        row["evidence"].append({**row["evidence"][0], "kind": "network"})
                    else:
                        row[field] = "arbitrary static result"
                    self.assert_both(receipt, False)

    def test_duplicate_test_ids_cannot_replace_a_required_test_in_either_path(self):
        receipt = receipt_fixture()
        receipt["tests"][1] = copy.deepcopy(receipt["tests"][0])
        receipt["tests"][1]["notes"] = "different row with a repeated ID"
        self.assert_both(receipt, False)

    def test_600dp_boundary_and_compact_phone_are_rejected_in_large_screen_slot(self):
        for minimum, accepted in ((599, False), (600, True), (800, True)):
            receipt = receipt_fixture()
            receipt["device"]["slot_id"] = "Large-screen"
            receipt["device"]["display"] = {"width": minimum * 2, "height": 2400, "density": 320}
            receipt["device"]["screen_capability"] = {
                "kind": "large-screen" if minimum >= 600 else "phone",
                "minimum_dimension_dp": minimum, "source": "adb:wm",
            }
            self.assert_both(receipt, accepted)

    def test_pass_requires_json_proof_descriptor_and_utc_timestamps_in_both_paths(self):
        for field, value in (("started_at", "2026-11-26T00:00:00+00:00"), ("finished_at", "2026-11-26T00:01:00Z\n")):
            receipt = fixtures.AndroidDeviceMatrixTests()._pass_receipt()
            receipt["tests"][0][field] = value
            self.assert_both(receipt, False)
        receipt = fixtures.AndroidDeviceMatrixTests()._pass_receipt()
        receipt["tests"][0]["evidence"][0]["kind"] = "device-metadata"
        self.assert_both(receipt, False)


if __name__ == "__main__":
    unittest.main()
