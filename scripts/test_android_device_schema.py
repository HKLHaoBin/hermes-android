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

# Independent oracle: these values are copied from the published acceptance
# contract, not imported from the executable validator.  The parity suite must
# still fail if runtime constants and the schema are weakened together.
CANONICAL_TEST_IDS = (
    "RD-ID-01", "RD-INSTALL-01", "RD-INSTALL-02", "RD-COLD-01", "RD-UPGRADE-01",
    "RD-MIGRATION-01", "RD-ROLLBACK-01", "RD-RUNTIME-01", "RD-RUNTIME-02",
    "RD-RUNTIME-03", "RD-RUNTIME-04", "RD-RUNTIME-05", "RD-JOB-01", "RD-JOB-02",
    "RD-WEB-01", "RD-WEB-02", "RD-STREAM-01", "RD-STREAM-02", "RD-TERM-01",
    "RD-SAF-01", "RD-SAF-02", "RD-SAF-03", "RD-SAF-04", "RD-SAF-05",
    "RD-BG-01", "RD-BG-02", "RD-BG-03", "RD-BG-04", "RD-MEMORY-01",
    "RD-PROCESS-01", "RD-LARGE-01", "RD-UX-01", "RD-UX-02", "RD-UX-03", "RD-UX-04",
)
CANONICAL_TEST_CONTRACT = {
    "RD-ID-01": ("Authorized physical device identity matches the assigned matrix slot.", ("device-metadata", "json")),
    "RD-INSTALL-01": ("Exact signed APK installs without clearing application data.", ("apk-install", "log", "json")),
    "RD-INSTALL-02": ("Installed package reports the exact artifact application and version identity.", ("apk-install", "json")),
    "RD-COLD-01": ("Cold start reaches the expected ready state.", ("runtime-status", "log", "json")),
    "RD-UPGRADE-01": ("Same-signer upgrade preserves application data and starts.", ("apk-upgrade", "log", "json")),
    "RD-MIGRATION-01": ("Existing application data migrates to the expected current schema without loss.", ("migration", "json", "log")),
    "RD-ROLLBACK-01": ("Declared rollback path restores the previous known-good application state.", ("rollback", "log", "json")),
    "RD-RUNTIME-01": ("Runtime launches with the manifest payload and reaches ready state.", ("runtime-status", "log", "json")),
    "RD-RUNTIME-02": ("Hermes runtime and WebUI report the expected pinned revisions.", ("runtime-status", "json")),
    "RD-RUNTIME-03": ("Capability diagnostics report the expected Android API and ABI.", ("capabilities", "json")),
    "RD-RUNTIME-04": ("Runtime restart preserves the expected session and service state.", ("runtime-status", "log", "json")),
    "RD-RUNTIME-05": ("Unsupported capability is reported with an explicit bounded state.", ("capabilities", "json")),
    "RD-JOB-01": ("An actual integrated Agent job completes with durable ledger state.", ("job-ledger", "notification", "log", "json")),
    "RD-JOB-02": ("A recovered job resumes or fails with bounded retry and notification state.", ("job-ledger", "notification", "log", "json")),
    "RD-WEB-01": ("WebView origin and feature isolation remain within the expected boundary.", ("webview", "screenshot", "log", "json")),
    "RD-WEB-02": ("WebView authentication and CSRF behavior match the expected policy.", ("webview", "network", "log", "json")),
    "RD-STREAM-01": ("Streaming response reaches the expected terminal state.", ("stream", "log", "json")),
    "RD-STREAM-02": ("Network loss and reconnect preserve the expected stream and session state.", ("stream", "network", "log", "json")),
    "RD-TERM-01": ("Terminal authentication and transport controls enforce the expected policy.", ("terminal", "log", "json")),
    "RD-SAF-01": ("Scoped-storage picker imports the selected file with an exact receipt.", ("file-import", "json")),
    "RD-SAF-02": ("Unsupported or failed picker input produces the expected visible failure.", ("file-import", "log", "json")),
    "RD-SAF-03": ("Duplicate import handling preserves the expected file identity.", ("file-import", "json")),
    "RD-SAF-04": ("Image import preserves the expected metadata and ownership.", ("file-import", "json")),
    "RD-SAF-05": ("Large or non-image import remains within the expected storage boundary.", ("file-import", "log", "json")),
    "RD-BG-01": ("Locked-screen foreground operation preserves the expected job state.", ("job-ledger", "notification", "log", "json")),
    "RD-BG-02": ("Backgrounding preserves the expected service and job state.", ("job-ledger", "notification", "log", "json")),
    "RD-BG-03": ("Process death recovery produces the expected durable job state.", ("job-ledger", "log", "json")),
    "RD-BG-04": ("OEM battery policy and task removal produce the expected explicit outcome.", ("job-ledger", "notification", "log", "json")),
    "RD-MEMORY-01": ("Memory pressure preserves or recovers the expected runtime and job state.", ("memory-pressure", "job-ledger", "log", "json")),
    "RD-PROCESS-01": ("System process recreation restores the expected service and session state.", ("process-recreation", "job-ledger", "log", "json")),
    "RD-LARGE-01": ("Large-screen or foldable layout exposes every required surface at the expected usable size.", ("large-screen", "layout", "screenshot", "json")),
    "RD-UX-01": ("TalkBack exposes the expected labels and focus order.", ("accessibility", "screenshot", "json")),
    "RD-UX-02": ("The selected IME produces the expected input and focus behavior.", ("ime", "screenshot", "json")),
    "RD-UX-03": ("Rotation and font scale preserve the expected layout and interaction state.", ("layout", "screenshot", "json")),
    "RD-UX-04": ("Large-screen or split-screen layout preserves the expected usable surfaces.", ("layout", "screenshot", "json")),
}
CANONICAL_PRECONDITION_ENUMS = {
    "install_mode": ("installed",),
    "notification_permission": ("allow", "deny", "default"),
    "battery_optimization": ("optimized", "exempt"),
    "network_mode": ("connected", "disconnected", "airplane"),
    "screen_state": ("interactive", "non-interactive"),
}
CANONICAL_KNOWN_IDENTITY_PATTERN = (
    r"^(?!.*[\x00-\x1f\x7f-\x9f])"
    r"(?!.*[uU][nN][kK][nN][oO][wW][nN])"
    r"(?!.*(?:^|[^A-Za-z0-9])[aA][nN][yY](?:$|[^A-Za-z0-9]))"
    r"(?!.*(?:^|[-_\s])(?:[nN]/?[aA]|[nN][oO][nN][eE]|[nN][uU][lL][lL]|[uU][nN][sS][eE][tT]|"
    r"[fF][iI][xX][tT][uU][rR][eE]|[mM][oO][cC][kK]|[tT][eE][sS][tT][-_ ]?[oO][nN][lL][yY]|"
    r"[nN][oO][tT][-_ ]+[aA][vV][aA][iI][lL][aA][bB][lL][eE]|"
    r"[oO][pP][eE][rR][aA][tT][oO][rR]-[sS][eE][tT]-[bB][eE][fF][oO][rR][eE]-[rR][uU][nN])(?:$|[-_\s]))"
    r"(?=\S)(?=.*\S$).+(?![\s\S])"
)
CANONICAL_INSTALLED_PATH_PATTERN = r"^(?!.*(?:^|/)\.\.(?:/|$))/(?:data/app|product/app|system/app|system/priv-app)/[^\\\x00-\x1f\x7f-\x9f]+\.apk(?![\s\S])"
CANONICAL_EVIDENCE_PATH_PATTERN = r"^(?!/)(?![A-Za-z]:)(?!.*(?:^|/)\.\.(?:/|$))[^\\\x00-\x1f\x7f-\x9f]+(?![\s\S])"
CANONICAL_RELEASE_APK_FILENAME_PATTERN = r"^(?:hermes-android-[A-Za-z0-9._+~\-]+|Hermes-Android)\.apk(?![\s\S])"
CANONICAL_PAYLOAD_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._~+-]*-[0-9a-f]{12}-webui-[0-9a-f]{16}(?![\s\S])"
CANONICAL_PACKAGE_IDENTIFIER_PATTERN = r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+(?![\s\S])"
CANONICAL_PACKAGE_SERIAL_EXCLUSION_PATTERN = r"(?:^|\.)(?:[a-z]{1,6}[0-9]{6,}|[a-z]{2,8}[0-9]{3,}|[a-z][a-z0-9]{0,5}_(?:[a-z]{1,6})?[0-9]{6,})(?:\.|$)|(?:^|[._])(?:abcdefghi|bcdefghij|cdefghijk|defghijkl|efghijklm|fghijklmn|ghijklmno|hijklmnop|ijklmnopq|jklmnopqr|klmnopqrs|lmnopqrst|mnopqrstu|nopqrstuv|opqrstuvw|pqrstuvwx|qrstuvwxy|rstuvwxyz)[a-z]*(?:[._]|$)"
CANONICAL_IME_COMPONENT_PATTERN = r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*/[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)*(?![\s\S])"
CANONICAL_IME_SERIAL_EXCLUSION_PATTERN = r"(?:^|[./])(?:[a-z]{1,6}[0-9]{6,}|[a-z]{2,8}[0-9]{3,}|[a-z][a-z0-9]{0,5}_(?:[a-z]{1,6})?[0-9]{6,}|[A-Z]{1,6}[0-9]{6,})(?:[./]|$)|(?:^|[._/])(?:abcdefghi|bcdefghij|cdefghijk|defghijkl|efghijklm|fghijklmn|ghijklmno|hijklmnop|ijklmnopq|jklmnopqr|klmnopqrs|lmnopqrst|mnopqrstu|nopqrstuv|opqrstuvw|pqrstuvwx|qrstuvwxy|rstuvwxyz)[a-z]*(?:[._/]|$)|(?:^|[./])(?=[A-Z0-9]{9,}(?:[./]|$))[A-Z]{2,}[0-9]{3,}(?:[./]|$)"
CANONICAL_OEM_SOURCE_PATTERN = (
    r"^adb:oem-policy:"
    r"(?![uU][nN][kK][nN][oO][wW][nN](?:$|[-_.]))"
    r"(?![oO][pP][eE][rR][aA][tT][oO][rR](?:$|[-_.]))"
    r"(?![A-Za-z0-9_.-]*[dD][eE][vV][iI][cC][eE](?:[^\w]|_)*[iI][dD][lL][eE])"
    r"[A-Za-z0-9_.-]+(?![\s\S])"
)
CANONICAL_OEM_EVIDENCE_PATTERN = r"^sha256:[0-9a-f]{64}(?![\s\S])"
CANONICAL_REPOSITORY_PATTERN = r"^[^/\s\x00-\x1f\x7f]+/[^/\s\x00-\x1f\x7f]+(?![\s\S])"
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
        self.assertEqual(matrix._PRECONDITION_ENUMS, CANONICAL_PRECONDITION_ENUMS)
        for field, values in CANONICAL_PRECONDITION_ENUMS.items():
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

    def test_payload_id_uses_one_canonical_format_in_schema_and_runtime(self):
        self.assertEqual(
            self.schema["$defs"]["artifact"]["properties"]["runtime"]["properties"]["payload_id"]["pattern"],
            CANONICAL_PAYLOAD_ID_PATTERN,
        )
        self.assertEqual(matrix._CANONICAL_PAYLOAD_ID_PATTERN, CANONICAL_PAYLOAD_ID_PATTERN)
        for value in ("R58 M1234567", "payload id with spaces", "payload-test"):
            with self.subTest(value=value):
                receipt = receipt_fixture()
                receipt["artifact"]["runtime"]["payload_id"] = value
                self.assert_both(receipt, False)

    def test_ime_component_uses_one_canonical_format_in_schema_runtime_and_fixture(self):
        self.assertEqual(
            self.schema["$defs"]["ime_component"]["pattern"],
            CANONICAL_IME_COMPONENT_PATTERN,
        )
        self.assertEqual(
            self.schema["$defs"]["ime_component"]["not"]["pattern"],
            CANONICAL_IME_SERIAL_EXCLUSION_PATTERN,
        )
        self.assertEqual(matrix._CANONICAL_IME_COMPONENT_PATTERN, CANONICAL_IME_COMPONENT_PATTERN)
        valid = receipt_fixture()
        self.assert_both(valid, True)
        valid["device"]["input"]["ime"] = "com.example.long_component_name/com.example.LongComponentName"
        self.assert_both(valid, True)
        for value in ("abc123456789", "com.example.input", "com.example.input/123456789", "com.example.a123456/com.example.InputMethod", "com.example.a_b123456/com.example.InputMethod", "com.android.abc123456789/com.example.InputMethod", "com.abc.defghijkl/com.example.InputMethod", "com.example.foo_abcdefghij/com.example.InputMethod", "com.example/ABC123456789"):
            with self.subTest(value=value):
                receipt = receipt_fixture()
                receipt["device"]["input"]["ime"] = value
                self.assert_both(receipt, False)

    def test_package_identity_uses_one_canonical_safe_component_format(self):
        package_schema = self.schema["$defs"]["package_identifier"]
        self.assertEqual(package_schema["pattern"], CANONICAL_PACKAGE_IDENTIFIER_PATTERN)
        self.assertEqual(package_schema["not"]["pattern"], CANONICAL_PACKAGE_SERIAL_EXCLUSION_PATTERN)
        paths = (
            ("device", "webview", "package"),
            ("device", "webview", "provider"),
            ("artifact", "apk", "application_id"),
            ("tests", 0, "installed_apk", "application_id"),
        )
        for path in paths:
            with self.subTest(path=path):
                valid = receipt_fixture()
                target = valid
                for key in path:
                    target = target[key]
                self.assertTrue(isinstance(target, str))
                self.assert_both(valid, True)
                for value in (
                    "not a package",
                    "com.abc123456789",
                    "com.R58M1234567",
                    "com.example.a123456",
                    "com.example.a_b123456",
                    "com.abc.defghijkl",
                    "com.foo_123456789",
                    "com.abc_foo123456",
                ):
                    invalid = receipt_fixture()
                    parent = invalid
                    for key in path[:-1]:
                        parent = parent[key]
                    parent[path[-1]] = value
                    self.assert_both(invalid, False)

    def test_new_short_mixed_package_and_ime_forms_match_schema_runtime_rejection(self):
        for path, value in (
            (("device", "webview", "package"), "com.abcdef123"),
            (("device", "input", "ime"), "com.example/A12345678"),
        ):
            with self.subTest(path=path, value=value):
                receipt = receipt_fixture()
                parent = receipt
                for key in path[:-1]:
                    parent = parent[key]
                parent[path[-1]] = value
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
        self.assertEqual(self.schema["$defs"]["known_precondition"]["pattern"], CANONICAL_KNOWN_IDENTITY_PATTERN)
        self.assertEqual(self.schema["$defs"]["installed_path"]["pattern"], CANONICAL_INSTALLED_PATH_PATTERN)
        self.assertEqual(self.schema["$defs"]["evidence"]["properties"]["path"]["pattern"], CANONICAL_EVIDENCE_PATH_PATTERN)
        self.assertEqual(self.schema["$defs"]["artifact"]["properties"]["apk"]["properties"]["filename"]["pattern"], CANONICAL_RELEASE_APK_FILENAME_PATTERN)
        self.assertEqual(self.schema["$defs"]["oem_policy_observation"]["properties"]["source"]["pattern"], CANONICAL_OEM_SOURCE_PATTERN)
        self.assertEqual(self.schema["$defs"]["oem_policy_observation"]["properties"]["evidence"]["pattern"], CANONICAL_OEM_EVIDENCE_PATTERN)
        self.assertEqual(self.schema["$defs"]["artifact"]["properties"]["build"]["properties"]["repository"]["pattern"], CANONICAL_REPOSITORY_PATTERN)
        self.assertEqual(matrix._KNOWN_PRECONDITION_PATTERN, CANONICAL_KNOWN_IDENTITY_PATTERN)
        self.assertEqual(matrix._KNOWN_IDENTITY_PATTERN, CANONICAL_KNOWN_IDENTITY_PATTERN)
        self.assertEqual(matrix._INSTALLED_PATH.pattern, CANONICAL_INSTALLED_PATH_PATTERN)
        self.assertEqual(matrix._EVIDENCE_PATH.pattern, CANONICAL_EVIDENCE_PATH_PATTERN)
        self.assertEqual(matrix._RELEASE_APK_FILENAME_PATTERN, CANONICAL_RELEASE_APK_FILENAME_PATTERN)
        self.assertEqual(matrix._OEM_POLICY_SOURCE_PATTERN, CANONICAL_OEM_SOURCE_PATTERN)
        self.assertEqual(matrix._OEM_POLICY_EVIDENCE_PATTERN, CANONICAL_OEM_EVIDENCE_PATTERN)
        self.assertEqual(matrix._REPOSITORY_PATTERN, CANONICAL_REPOSITORY_PATTERN)

    def test_independent_identity_oracle_rejects_embedded_c0_c1_controls(self):
        for control in ("\x00", "\x1f", "\x7f", "\x80", "\x9f"):
            with self.subTest(control=ord(control)):
                value = f"Pixel{control}8"
                self.assertIsNone(re.fullmatch(CANONICAL_KNOWN_IDENTITY_PATTERN, value))
                receipt = receipt_fixture()
                receipt["device"]["model"] = value
                self.assert_both(receipt, False)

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
        leap["receipt_id"] = "A13-Google-111111111111-20280229T000000Z"
        self.assert_both(leap, True)

    def test_per_test_expected_observed_and_evidence_kinds_match_runtime(self):
        branches = self.schema["$defs"]["test_contract"]["oneOf"]
        self.assertEqual(tuple(CANONICAL_TEST_CONTRACT), CANONICAL_TEST_IDS)
        self.assertEqual(tuple(matrix.TEST_IDS), CANONICAL_TEST_IDS)
        self.assertEqual(len(branches), len(CANONICAL_TEST_IDS))
        for branch, test_id in zip(branches, CANONICAL_TEST_IDS):
            expected, evidence_kinds = CANONICAL_TEST_CONTRACT[test_id]
            contract = matrix.TEST_CONTRACT[test_id]
            self.assertEqual(branch["properties"]["id"]["const"], test_id)
            self.assertEqual(branch["properties"]["expected"]["const"], expected)
            self.assertEqual(branch["then"]["properties"]["observed"]["const"], expected)
            self.assertEqual(branch["properties"]["evidence"]["items"]["properties"]["kind"]["enum"], list(evidence_kinds))
            self.assertEqual(contract["expected"], expected)
            self.assertEqual(tuple(contract["evidence_kinds"]), evidence_kinds)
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
            receipt["receipt_id"] = "Large-screen-111111111111-20261126T000000Z"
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
