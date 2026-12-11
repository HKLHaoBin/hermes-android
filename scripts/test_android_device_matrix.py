#!/usr/bin/env python3
"""TDD coverage for the Issue #14 device matrix harness.

The valid receipts used here are synthetic in-memory validation fixtures only. No
fixture is a device result, and the tests never create a hardware receipt.
"""
from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import re
import struct
import sys
import tempfile
import unittest
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import android_device_matrix as matrix


def _png_1x1(idat_payload: bytes | None = None) -> bytes:
    def chunk(kind: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + kind
            + payload
            + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)
        )

    if idat_payload is None:
        idat_payload = zlib.compress(b"\x00\xff\x00\x00\xff")
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", idat_payload)
        + chunk(b"IEND", b"")
    )


def _png_chunk(kind: bytes, payload: bytes) -> bytes:
    return (
        struct.pack(">I", len(payload))
        + kind
        + payload
        + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)
    )


def _png_1x1_with_chunks(chunks: list[tuple[bytes, bytes]]) -> bytes:
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
        + b"".join(_png_chunk(kind, payload) for kind, payload in chunks)
        + _png_chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00\xff"))
        + _png_chunk(b"IEND", b"")
    )


def _png_1x1_with_text(text: bytes) -> bytes:
    return _png_1x1_with_chunks([(b"tEXt", b"Comment\x00" + text)])


def _jpeg_1x1(scan_data: bytes = b"\x3f", *, width: int = 1, height: int = 1) -> bytes:
    def segment(marker: int, payload: bytes) -> bytes:
        return b"\xff" + bytes([marker]) + struct.pack(">H", len(payload) + 2) + payload

    quant = bytes([0]) + bytes([1]) * 64
    dc_table = bytes([0]) + bytes([1]) + bytes(15) + bytes([0])
    ac_table = bytes([0x10]) + bytes([1]) + bytes(15) + bytes([0])

    return (
        b"\xff\xd8"
        + segment(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00")
        + segment(0xDB, quant)
        + segment(0xC4, dc_table + ac_table)
        + segment(0xC0, b"\x08" + struct.pack(">HH", height, width) + b"\x01\x01\x11\x00")
        + segment(0xDA, b"\x01\x01\x00\x00\x3f\x00")
        + scan_data
        + b"\xff\xd9"
    )


def _jpeg_1x1_with_app(payload: bytes) -> bytes:
    segment = b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload
    base = _jpeg_1x1()
    return base[:2] + segment + base[2:]


def artifact_fixture() -> dict:
    return {
        "artifact_kind": matrix.ARTIFACT_KIND,
        "schema_version": matrix.SCHEMA_VERSION,
        "apk": {
            "filename": "hermes-android-test.apk",
            "sha256": "a" * 64,
            "size_bytes": 123,
            "application_id": "io.github.hkhaobin.hermeswebui",
            "version_name": "0.1.2",
            "version_code": 99,
            "signer_sha256": "b" * 64,
        },
        "build": {
            "repository": "HKLHaoBin/hermes-android",
            "workflow": "Build APK",
            "artifact_name": "apk",
            "run_id": "12345",
            "head_sha": "c" * 40,
        },
        "runtime": {
            "version": "0.23.2~canary.test-1",
            "sha256": "d" * 64,
            "source_commit": "e" * 40,
            "payload_id": "0.23.2~canary.test-1-0123456789ab-webui-0123456789abcdef",
        },
        "webui_revision": "f" * 40,
    }


def installed_apk_fixture(artifact=None) -> dict:
    apk = (artifact or artifact_fixture())["apk"]
    return {
        "package_path": "/data/app/~~captured/base.apk",
        "sha256": apk["sha256"],
        "size_bytes": apk["size_bytes"],
        "application_id": apk["application_id"],
        "version_name": apk["version_name"],
        "version_code": apk["version_code"],
    }


def precondition_fixture(field: str, value: str, evidence: str | None = None) -> dict:
    return {
        "value": value, "source": matrix._PRECONDITION_SOURCES[field],
        "observed_at": "2026-11-26T00:00:00Z", "evidence": value if evidence is None else evidence,
    }


def proof_fixture(receipt, test):
    test_id = test["id"]
    expected = matrix.TEST_CONTRACT[test_id]["expected"]
    measurements = {
        "RD-MIGRATION-01": {"schema_before": 1, "schema_after": 2, "records_before": 3, "records_after": 3,
                            "data_before_sha256": "4" * 64, "data_after_sha256": "4" * 64},
        "RD-JOB-01": {"job_id": "job-123", "profile_id": "profile-123", "ledger_state": "succeeded",
                      "ledger_rows": 1, "notification_id": "notification-123", "notification_state": "posted",
                      "retry_count": 0, "terminal_state": "succeeded"},
        "RD-JOB-02": {"job_id": "job-456", "profile_id": "profile-123", "recovery_state": "resumed",
                      "ledger_state": "succeeded", "retry_count": 1, "retry_limit": 3,
                      "notification_id": "notification-456", "notification_state": "updated", "terminal_state": "succeeded"},
        "RD-MEMORY-01": {"pressure_event": "trim-memory-running-critical", "pressure_at": "2026-11-26T00:00:30Z",
                         "job_id": "job-123", "ledger_preserved": True, "terminal_state": "running"},
        "RD-PROCESS-01": {"pid_before": 101, "pid_after": 102, "recreated_at": "2026-11-26T00:00:30Z",
                          "session_before": "session-123", "session_after": "session-123", "service_state": "ready"},
        "RD-LARGE-01": {"minimum_dimension_dp": receipt["device"]["screen_capability"]["minimum_dimension_dp"],
                        "surfaces": {"messages": True, "composer": True, "tabs": True, "console-frame": True}},
    }.get(test_id, {"observed_state": expected})
    result = {
        "evidence_schema_version": matrix.EVIDENCE_SCHEMA_VERSION, "kind": "json", "test_id": test_id,
        "receipt_id": receipt["receipt_id"], "expected": expected, "observed": expected,
        "device": {"slot_id": receipt["device"]["slot_id"], "device_id": receipt["device"]["device_id"],
                   "serial_sha256": receipt["device"]["serial_sha256"], "identity_sha256": matrix._device_identity_digest(receipt["device"])},
        "artifact": {"filename": receipt["artifact"]["apk"]["filename"], "sha256": receipt["artifact"]["apk"]["sha256"],
                     "identity_sha256": matrix._artifact_identity_digest(receipt["artifact"])},
        "preconditions_sha256": matrix._stable_digest(receipt["preconditions"]),
        "scenario": {"name": matrix.SCENARIO_CONTRACT[test_id]["name"]},
        "assertions": [{"name": name, "expected": expected, "observed": expected, "passed": True}
                       for name in matrix.SCENARIO_CONTRACT[test_id]["assertions"]],
        "measurements": measurements,
        "started_at": "2026-11-26T00:00:00Z", "finished_at": "2026-11-26T00:01:00Z",
    }
    if test_id == "RD-LARGE-01":
        result["capability"] = copy.deepcopy(receipt["device"]["screen_capability"])
    return result


def receipt_fixture() -> dict:
    tests = [
        {
            "id": test_id,
            "status": "NOT RUN",
            "expected": matrix.TEST_CONTRACT[test_id]["expected"],
            "observed": "",
            "reason": "Not executed: no authorized hardware run in this fixture.",
            "failure_class": None,
            "installed_apk": installed_apk_fixture(),
            "evidence": [],
            "redaction_checked": True,
        }
        for test_id in matrix.TEST_IDS
    ]
    return {
        "receipt_kind": matrix.RECEIPT_KIND,
        "schema_version": matrix.SCHEMA_VERSION,
        "receipt_id": "A13-Google-111111111111-20261126T000000Z",
        "generated_at": "2026-11-26T00:00:00Z",
        "aggregate_status": "NOT RUN",
        "operator": {"id": "operator-01", "authorization_ref": "unit-test-authorization"},
        "device": {
            "slot_id": "A13-Google",
            "device_id": "pixel-serial-redacted",
            "manufacturer": "Google",
            "model": "Pixel 8",
            "oem": "Google",
            "oem_skin": "AOSP-2026",
            "abi": "arm64-v8a",
            "android_release": "13",
            "api_level": 33,
            "build_fingerprint": "google/pixel/pixel8:13/2026/1234567:user/release-keys",
            "security_patch_level": "2026-01-01",
            "serial_sha256": "1" * 64,
            "serial_suffix": "1234",
            "serial_length": 12,
            "authorized": True,
            "authorization_ref": "unit-test-authorization",
            "is_emulator": False,
            "transport": "usb",
            "webview": {
                "package": "com.test.webview",
                "version": "1.2.3",
                "provider": "com.test.webview",
            },
            "display": {"width": 1080, "height": 2400, "density": 420},
            "screen_capability": {"kind": "phone", "minimum_dimension_dp": 411, "source": "adb:wm"},
            "input": {"ime": "com.google.android.inputmethod.latin/com.google.android.inputmethod.latin.LatinIME", "talkback": False},
            "battery": {
                "optimization": "optimized",
                "optimization_evidence": "reported-by-deviceidle-whitelist-absent",
                "oem_policy": "allowed",
                "oem_policy_evidence": {
                    "source": "adb:oem-policy:vendor-settings",
                    "observed_at": "2026-11-26T00:00:00Z",
                    "evidence": "sha256:" + "0" * 64,
                },
            },
            "notification_permission": "default",
            "network": {"mode": "connected", "backend_id": "controlled-lab"},
        },
        "artifact": artifact_fixture(),
        "preconditions": {
            "install_mode": precondition_fixture("install_mode", "installed", installed_apk_fixture()["package_path"]),
            "notification_permission": precondition_fixture("notification_permission", "default"),
            "battery_optimization": precondition_fixture("battery_optimization", "optimized", "reported-by-deviceidle-whitelist-absent"),
            "network_mode": precondition_fixture("network_mode", "connected"),
            "screen_state": precondition_fixture("screen_state", "interactive", "mWakefulness=Awake"),
            "backend_id": precondition_fixture("backend_id", "controlled-lab"),
        },
        "tests": tests,
        "redaction": {
            "policy_version": matrix.REDACTION_POLICY_VERSION,
            "raw_serial_stored": False,
            "secrets_stored": False,
            "patterns_checked": True,
        },
    }


class AndroidDeviceMatrixTests(unittest.TestCase):
    def _pass_receipt(self, slot_id="A13-Google", artifact=None):
        receipt = receipt_fixture()
        slot = next(item for item in matrix.REQUIRED_SLOTS if item["slot_id"] == slot_id)
        receipt["device"]["slot_id"] = slot_id
        receipt["receipt_id"] = f"{slot_id}-111111111111-20261126T000000Z"
        api_level = slot["api_level"] or 33
        oem = "Google" if slot["oem"] == "any" else slot["oem"]
        release = str(api_level - 20)
        receipt["device"].update(
            api_level=api_level,
            oem=oem,
            manufacturer=oem,
            device_id=f"{oem}-test-device",
            android_release=release,
            build_fingerprint=f"{oem.lower()}/test/test:{release}/2026/1234567:user/release-keys",
        )
        receipt["device"]["display"] = {"width": 1600, "height": 2560, "density": 320}
        receipt["device"]["screen_capability"] = {"kind": "large-screen", "minimum_dimension_dp": 800, "source": "adb:wm"}
        receipt["artifact"] = copy.deepcopy(artifact or artifact_fixture())
        for test in receipt["tests"]:
            test.update(
                status="PASS",
                expected=matrix.TEST_CONTRACT[test["id"]]["expected"],
                observed=matrix.TEST_CONTRACT[test["id"]]["expected"],
                reason="Expected state observed with clean evidence.",
                failure_class=None,
                installed_apk=installed_apk_fixture(receipt["artifact"]),
                evidence=[{"path": f"evidence/{test['id']}.log", "sha256": "a" * 64, "kind": "json"}],
                started_at="2026-11-26T00:00:00Z",
                finished_at="2026-11-26T00:01:00Z",
            )
        receipt["aggregate_status"] = "PASS"
        return receipt

    def _materialize_pass_receipt(self, root, slot_id="A13-Google", artifact=None, device_updates=None):
        receipt = self._pass_receipt(slot_id, artifact)
        if device_updates:
            receipt["device"].update(device_updates)
        root.mkdir(parents=True, exist_ok=True)
        for test in receipt["tests"]:
            evidence_path = root / f"{test['id']}.log"
            evidence_path.write_text(json.dumps(proof_fixture(receipt, test)), encoding="utf-8")
            test["evidence"] = [{
                "path": evidence_path.name,
                "sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest(),
                "kind": "json",
            }]
        return receipt

    def test_manifest_creation_accepts_pinned_runtime_identity(self):
        pinned = matrix._PINNED_RUNTIME_VERSION
        payload_id = f"{pinned}-0123456789ab-webui-0123456789abcdef"
        with tempfile.TemporaryDirectory() as tmp:
            apk = Path(tmp) / "candidate.apk"
            apk.write_bytes(b"test apk")
            manifest = matrix.build_artifact_manifest(
                apk,
                application_id="io.github.hkhaobin.hermeswebui",
                version_name="0.1.2",
                version_code=99,
                signer_sha256="b" * 64,
                build_run_id="12345",
                head_sha="c" * 40,
                runtime_version=pinned,
                runtime_sha256="d" * 64,
                runtime_source_commit="e" * 40,
                payload_id=payload_id,
                webui_revision="f" * 40,
                repository="Cloudflare/workers",
            )
        self.assertEqual(manifest["runtime"]["version"], pinned)
        self.assertEqual(matrix.validate_artifact(manifest), [])

    def test_pinned_payload_id_still_scans_serial_shaped_digest_components(self):
        pinned = matrix._PINNED_RUNTIME_VERSION
        unsafe_payload_ids = (
            f"{pinned}-abcdef123456-webui-0123456789abcdef",
            f"{pinned}-ABCDEF123456-webui-0123456789abcdef",
            f"{pinned}-Abcdef123456-webui-0123456789abcdef",
        )
        for payload_id in unsafe_payload_ids:
            with self.subTest(payload_id=payload_id):
                artifact = artifact_fixture()
                artifact["runtime"]["payload_id"] = payload_id
                errors = matrix.validate_artifact(artifact)
                self.assertTrue(errors)
                self.assertNotIn(payload_id, "\n".join(errors))
                with tempfile.TemporaryDirectory() as tmp:
                    apk = Path(tmp) / "candidate.apk"
                    apk.write_bytes(b"synthetic artifact bytes")
                    with self.assertRaises(matrix.HarnessError) as raised:
                        matrix.build_artifact_manifest(
                            apk,
                            application_id="io.github.hkhaobin.hermeswebui",
                            version_name="0.1.2",
                            version_code=99,
                            signer_sha256="b" * 64,
                            build_run_id="12345",
                            head_sha="c" * 40,
                            runtime_version=pinned,
                            runtime_sha256="d" * 64,
                            runtime_source_commit="e" * 40,
                            payload_id=payload_id,
                            webui_revision="f" * 40,
                            repository="Cloudflare/workers",
                        )
                    self.assertNotIn(payload_id, str(raised.exception))

    def test_artifact_repository_scans_delimiter_composite_serial_components(self):
        unsafe_repositories = ("foo-abcdefghi1:bar/repo", "foo-Abcdefghi1:bar/repo")
        safe_repositories = ("HKLHaoBin/hermes-android", "Cloudflare/workers", "ordinary-owner/repo")
        for repository in unsafe_repositories:
            with self.subTest(repository=repository):
                artifact = artifact_fixture()
                artifact["build"]["repository"] = repository
                errors = matrix.validate_artifact(artifact)
                self.assertTrue(errors)
                self.assertNotIn(repository, "\n".join(errors))

        for repository in safe_repositories:
            with self.subTest(repository=repository):
                artifact = artifact_fixture()
                artifact["build"]["repository"] = repository
                self.assertEqual(matrix.validate_artifact(artifact), [])

        with tempfile.TemporaryDirectory() as tmp:
            apk = Path(tmp) / "candidate.apk"
            apk.write_bytes(b"synthetic artifact bytes")
            for repository in unsafe_repositories:
                with self.subTest(build_repository=repository):
                    with self.assertRaises(matrix.HarnessError) as raised:
                        matrix.build_artifact_manifest(
                            apk,
                            application_id="io.github.hkhaobin.hermeswebui",
                            version_name="0.1.2",
                            version_code=99,
                            signer_sha256="b" * 64,
                            build_run_id="12345",
                            head_sha="c" * 40,
                            runtime_version="runtime-test",
                            runtime_sha256="d" * 64,
                            runtime_source_commit="e" * 40,
                            payload_id="runtime-test-0123456789ab-webui-0123456789abcdef",
                            webui_revision="f" * 40,
                            repository=repository,
                        )
                    self.assertNotIn(repository, str(raised.exception))
            for repository in safe_repositories:
                with self.subTest(build_repository=repository):
                    manifest = matrix.build_artifact_manifest(
                        apk,
                        application_id="io.github.hkhaobin.hermeswebui",
                        version_name="0.1.2",
                        version_code=99,
                        signer_sha256="b" * 64,
                        build_run_id="12345",
                        head_sha="c" * 40,
                        runtime_version="runtime-test",
                        runtime_sha256="d" * 64,
                        runtime_source_commit="e" * 40,
                        payload_id="runtime-test-0123456789ab-webui-0123456789abcdef",
                        webui_revision="f" * 40,
                        repository=repository,
                    )
                    self.assertEqual(manifest["build"]["repository"], repository)

    def test_pinned_payload_does_not_exempt_numeric_serial_without_receipt_binding(self):
        pinned = matrix._PINNED_RUNTIME_VERSION
        raw_serial = "123456789012"
        payload_id = f"{pinned}-{raw_serial}-webui-0123456789abcdef"
        artifact = artifact_fixture()
        artifact["runtime"]["version"] = pinned
        artifact["runtime"]["payload_id"] = payload_id
        artifact_errors = matrix.validate_artifact(artifact)
        self.assertTrue(artifact_errors)
        self.assertNotIn(raw_serial, "\n".join(artifact_errors))

        receipt = receipt_fixture()
        receipt["artifact"]["runtime"]["version"] = pinned
        receipt["artifact"]["runtime"]["payload_id"] = payload_id
        receipt["device"].update(serial_sha256="0" * 64, serial_suffix="STALE", serial_length=12)
        receipt_errors = matrix.validate_receipt(receipt)
        self.assertTrue(receipt_errors)
        self.assertNotIn(raw_serial, "\n".join(receipt_errors))
        gate = matrix.evaluate_gate(
            [receipt],
            matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
            expected_artifact=artifact_fixture(),
            expected_run_id="12345",
        )
        self.assertEqual(gate["status"], "BLOCKED")
        self.assertNotIn(raw_serial, json.dumps(gate))

    def test_canonical_composites_scan_grouped_serials_before_splitting(self):
        grouped = "R58-M1234567"
        artifact = artifact_fixture()
        artifact["apk"]["version_name"] = grouped
        artifact["runtime"]["payload_id"] = f"{grouped}-0123456789ab-webui-0123456789abcdef"
        artifact_errors = matrix.validate_artifact(artifact)
        self.assertTrue(artifact_errors)
        self.assertNotIn(grouped, "\n".join(artifact_errors))

        receipt = receipt_fixture()
        receipt["device"]["webview"]["version"] = grouped
        receipt["device"]["build_fingerprint"] = f"google/pixel/pixel8:13/2026/{grouped}:user/release-keys"
        receipt_errors = matrix.validate_receipt(receipt)
        self.assertTrue(receipt_errors)
        self.assertNotIn(grouped, "\n".join(receipt_errors))

    def test_canonical_identity_fields_keep_grouped_serial_scanning_with_stale_metadata(self):
        cases = (
            (("device", "model"), "R58 M1234567"),
            (("operator", "id"), "R58\u2003M1234567"),
        )
        for path, raw_serial in cases:
            with self.subTest(path=path):
                receipt = receipt_fixture()
                receipt["device"].update(serial_sha256="0" * 64, serial_suffix="STALE", serial_length=9)
                target = receipt
                for key in path[:-1]:
                    target = target[key]
                target[path[-1]] = raw_serial
                errors = matrix.validate_receipt(receipt)
                self.assertTrue(errors)
                self.assertNotIn(raw_serial, "\n".join(errors))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad_root = root / "A13-Google"
            bad_receipt = self._materialize_pass_receipt(bad_root, device_updates={"model": "R58 M1234567"})
            bad_receipt["device"].update(serial_sha256="0" * 64, serial_suffix="STALE", serial_length=9)
            receipts = [bad_receipt]
            roots = [bad_root]
            for slot in (item for item in matrix.REQUIRED_SLOTS if item["required"] and item["slot_id"] != "A13-Google"):
                slot_root = root / slot["slot_id"]
                receipts.append(self._materialize_pass_receipt(slot_root, slot["slot_id"]))
                roots.append(slot_root)
            gate = matrix.evaluate_gate(
                receipts,
                matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                receipt_roots=roots,
                expected_artifact=artifact_fixture(),
                expected_run_id="12345",
            )
            self.assertEqual(gate["status"], "BLOCKED")
            self.assertFalse(gate["eligible"])
            self.assertNotIn("R58 M1234567", json.dumps(gate))

    def test_short_mixed_serials_are_rejected_from_stale_identity_and_gate_diagnostics(self):
        for raw_serial in ("A12345678", "abcdef123", "A12345678:", "abcdef123:"):
            with self.subTest(raw_serial=raw_serial):
                self.assertTrue(matrix._public_serial_like_token(raw_serial, allow_package_identifier=False))
                self.assertNotIn(raw_serial, matrix._redact_unknown_diagnostic_text(f"invalid test id: {raw_serial}"))

                receipt = receipt_fixture()
                receipt["device"].update(
                    model=raw_serial,
                    serial_sha256="0" * 64,
                    serial_suffix="STALE",
                    serial_length=9,
                )
                receipt_errors = matrix.validate_receipt(receipt)
                rendered = "\n".join(receipt_errors)
                self.assertTrue(receipt_errors)
                self.assertNotIn(raw_serial, rendered)

                evidence_receipt = self._pass_receipt("A13-Google")
                evidence_test = next(test for test in evidence_receipt["tests"] if test["id"] == "RD-JOB-01")
                evidence = proof_fixture(evidence_receipt, evidence_test)
                evidence["measurements"]["job_id"] = raw_serial
                evidence_errors = matrix._evidence_content_findings(
                    json.dumps(evidence).encode("utf-8"),
                    "evidence.json",
                    "0" * 64,
                    "STALE",
                    9,
                    kind="json",
                )
                self.assertTrue(evidence_errors)
                self.assertNotIn(raw_serial, "\n".join(evidence_errors))

                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    bad_root = root / "A13-Google"
                    bad_receipt = self._materialize_pass_receipt(bad_root, device_updates={"model": raw_serial})
                    bad_receipt["device"].update(
                        serial_sha256="0" * 64,
                        serial_suffix="STALE",
                        serial_length=9,
                    )
                    receipts = [bad_receipt]
                    roots = [bad_root]
                    for slot in (
                        item for item in matrix.REQUIRED_SLOTS
                        if item["required"] and item["slot_id"] != "A13-Google"
                    ):
                        slot_root = root / slot["slot_id"]
                        receipts.append(self._materialize_pass_receipt(slot_root, slot["slot_id"]))
                        roots.append(slot_root)
                    gate = matrix.evaluate_gate(
                        receipts,
                        matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                        receipt_roots=roots,
                        expected_artifact=artifact_fixture(),
                        expected_run_id="12345",
                    )
                    self.assertEqual(gate["status"], "BLOCKED")
                    self.assertFalse(gate["eligible"])
                    self.assertNotIn(raw_serial, json.dumps(gate))

    def test_delimiter_bearing_mixed_serial_components_are_rejected_from_public_paths(self):
        safe_values = ("ordinary-prose-with-colons:bar", "foo-pixelmodel1:bar", "2026-11-26T00:00:00Z", "com.example.long_component_name")
        for safe_value in safe_values:
            self.assertFalse(matrix._contains_public_serial_like_token(safe_value), safe_value)

        for raw_serial in ("foo-abcdef123:bar", "foo-A12345678:bar", "foo-Abcdefghi1:bar", "foo-abcdefghi1:bar"):
            with self.subTest(raw_serial=raw_serial):
                self.assertTrue(matrix._contains_public_serial_like_token(raw_serial))
                self.assertTrue(
                    matrix._contains_public_serial_like_token(
                        raw_serial,
                        allow_mixed_alphanumeric=False,
                        allow_grouped_mixed_serial=False,
                    )
                )
                self.assertNotIn(raw_serial, matrix._redact_unknown_diagnostic_text(f"invalid test id: {raw_serial}"))

                receipt = receipt_fixture()
                receipt["device"].update(
                    model=raw_serial,
                    serial_sha256="0" * 64,
                    serial_suffix="STALE",
                    serial_length=9,
                )
                receipt_errors = matrix.validate_receipt(receipt)
                self.assertTrue(receipt_errors)
                self.assertNotIn(raw_serial, "\n".join(receipt_errors))

                evidence_errors = matrix._evidence_content_findings(
                    json.dumps({"observed": raw_serial}).encode("utf-8"),
                    "evidence.json",
                    "0" * 64,
                    "STALE",
                    9,
                    kind="json",
                )
                self.assertTrue(evidence_errors)
                self.assertNotIn(raw_serial, "\n".join(evidence_errors))

                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    bad_root = root / "A13-Google"
                    bad_receipt = self._materialize_pass_receipt(bad_root, device_updates={"model": raw_serial})
                    bad_receipt["device"].update(
                        serial_sha256="0" * 64,
                        serial_suffix="STALE",
                        serial_length=9,
                    )
                    receipts = [bad_receipt]
                    roots = [bad_root]
                    for slot in (
                        item for item in matrix.REQUIRED_SLOTS
                        if item["required"] and item["slot_id"] != "A13-Google"
                    ):
                        slot_root = root / slot["slot_id"]
                        receipts.append(self._materialize_pass_receipt(slot_root, slot["slot_id"]))
                        roots.append(slot_root)
                    gate = matrix.evaluate_gate(
                        receipts,
                        matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                        receipt_roots=roots,
                        expected_artifact=artifact_fixture(),
                        expected_run_id="12345",
                    )
                    self.assertEqual(gate["status"], "BLOCKED")
                    self.assertFalse(gate["eligible"])
                    self.assertNotIn(raw_serial, json.dumps(gate))

    def test_display_numeric_bounds_reject_serial_shaped_leaves_before_gate(self):
        raw_dimension = 123456789
        receipt = receipt_fixture()
        receipt["device"]["display"]["width"] = raw_dimension
        errors = matrix.validate_receipt(receipt)
        rendered = "\n".join(errors)
        self.assertTrue(errors)
        self.assertIn("display.width", rendered)
        self.assertNotIn(str(raw_dimension), rendered)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad_root = root / "A13-Google"
            bad_receipt = self._materialize_pass_receipt(
                bad_root,
                device_updates={"display": {"width": raw_dimension, "height": 2400, "density": 420}},
            )
            receipts = [bad_receipt]
            roots = [bad_root]
            for slot in (
                item for item in matrix.REQUIRED_SLOTS
                if item["required"] and item["slot_id"] != "A13-Google"
            ):
                slot_root = root / slot["slot_id"]
                receipts.append(self._materialize_pass_receipt(slot_root, slot["slot_id"]))
                roots.append(slot_root)
            gate = matrix.evaluate_gate(
                receipts,
                matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                receipt_roots=roots,
                expected_artifact=artifact_fixture(),
                expected_run_id="12345",
            )
            self.assertEqual(gate["status"], "BLOCKED")
            self.assertFalse(gate["eligible"])
            self.assertIsNone(re.search(rf"(?<![0-9]){raw_dimension}(?![0-9])", json.dumps(gate)))

    def test_jpeg_restart_segments_are_bounded_before_allocation(self):
        restart_count = matrix._MAX_JPEG_RESTART_SEGMENTS + 100
        scan_data = b"\x3f" + b"".join(b"\xff\xd0\x3f" for _ in range(restart_count)) + b"\x3f"
        error = matrix._jpeg_screenshot_error(_jpeg_1x1(scan_data))
        self.assertIsNotNone(error)
        assert error is not None
        self.assertIn("restart", error.lower())

    def test_adb_subprocess_timeout_and_output_limits_become_blocked(self):
        class FakeProcess:
            def __init__(self, stdout=b"", stderr=b"", *, timeout=False):
                self.stdout = io.BytesIO(stdout)
                self.stderr = io.BytesIO(stderr)
                self.timeout = timeout
                self.killed = False
                self.wait_calls = []
                self.returncode = 0

            def wait(self, timeout=None):
                self.wait_calls.append(timeout)
                if self.timeout and timeout is not None:
                    raise matrix.subprocess.TimeoutExpired("adb", timeout)
                self.returncode = -9 if self.killed else 0
                return self.returncode

            def kill(self):
                self.killed = True

        timed_out = FakeProcess(timeout=True)
        with patch.object(matrix.subprocess, "Popen", return_value=timed_out):
            with self.assertRaises(matrix.BlockedError) as raised:
                matrix._run_adb("adb", "R58M1234567", "shell", "getprop")
            self.assertIn("timed out", str(raised.exception))
        self.assertEqual(timed_out.wait_calls[0], matrix._ADB_TIMEOUT_SECONDS)

        oversized = FakeProcess(stdout=b"x" * (matrix._MAX_ADB_OUTPUT_BYTES + 1))
        with patch.object(matrix.subprocess, "Popen", return_value=oversized):
            with self.assertRaises(matrix.BlockedError) as raised:
                matrix.list_adb_devices("adb")
            self.assertIn("bounded limit", str(raised.exception))

        normal = FakeProcess(stdout=b"List of devices attached\nR58M1234567\tdevice\n")
        with patch.object(matrix.subprocess, "Popen", return_value=normal):
            self.assertEqual(matrix.list_adb_devices("adb"), [{"serial": "R58M1234567", "state": "device"}])

    def test_payload_id_requires_canonical_format_across_artifact_release_receipt_and_gate(self):
        invalid_values = ("R58 M1234567", "payload id with spaces")
        for invalid in invalid_values:
            with self.subTest(invalid=invalid):
                artifact = artifact_fixture()
                artifact["runtime"]["payload_id"] = invalid
                self.assertTrue(matrix.validate_artifact(artifact))
                self.assertTrue(matrix.validate_release_artifact(artifact))
                receipt = receipt_fixture()
                receipt["artifact"]["runtime"]["payload_id"] = invalid
                receipt_errors = matrix.validate_receipt(receipt)
                self.assertTrue(receipt_errors)
                self.assertNotIn(invalid, "\n".join(receipt_errors))

        invalid = invalid_values[0]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            unsafe_artifact = artifact_fixture()
            unsafe_artifact["runtime"]["payload_id"] = invalid
            bad_root = root / "A13-Google"
            bad_receipt = self._materialize_pass_receipt(bad_root, "A13-Google", artifact=unsafe_artifact)
            receipts = [bad_receipt]
            roots = [bad_root]
            for slot in (item for item in matrix.REQUIRED_SLOTS if item["required"] and item["slot_id"] != "A13-Google"):
                slot_root = root / slot["slot_id"]
                receipts.append(self._materialize_pass_receipt(slot_root, slot["slot_id"]))
                roots.append(slot_root)
            gate = matrix.evaluate_gate(
                receipts,
                matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                receipt_roots=roots,
                expected_artifact=unsafe_artifact,
                expected_run_id="12345",
            )
            self.assertEqual(gate["status"], "BLOCKED")
            self.assertFalse(gate["eligible"])
            self.assertNotIn(invalid, json.dumps(gate))

    def test_receipt_schema_document_is_valid_and_has_no_raw_serial_field(self):
        schema_path = ROOT / "docs/android-device-receipt.schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        self.assertEqual(schema["properties"]["receipt_kind"]["const"], matrix.RECEIPT_KIND)
        self.assertNotIn("serial", schema["$defs"]["device"]["properties"])
        self.assertIn("serial_length", schema["$defs"]["device"]["required"])
        self.assertIn("is_emulator", schema["$defs"]["device"]["required"])
        self.assertIn("transport", schema["$defs"]["device"]["required"])
        self.assertIn("artifact_name", schema["$defs"]["artifact"]["properties"]["build"]["required"])
        self.assertIn("expected", schema["$defs"]["test"]["required"])
        self.assertIn("installed_apk", schema["$defs"]["test"]["required"])
        self.assertEqual(schema["properties"]["tests"]["minItems"], len(matrix.TEST_IDS))
        self.assertIn("package_path", schema["$defs"]["test"]["properties"]["installed_apk"]["required"])
        self.assertIn("allOf", schema["$defs"]["test"])
        self.assertTrue(any("started_at" in branch.get("then", {}).get("required", []) for branch in schema["$defs"]["test"]["allOf"]))
        receipt_id_schema = schema["properties"]["receipt_id"]
        self.assertIn("A13-Google", receipt_id_schema["pattern"])
        self.assertIn("[0-9a-f]{12}", receipt_id_schema["pattern"])
        self.assertIn("device.slot_id", receipt_id_schema["description"])
        self.assertNotIn("unknown", schema["$defs"]["device"]["properties"]["battery"]["properties"]["optimization"]["enum"])
        self.assertNotIn("unknown", schema["$defs"]["device"]["properties"]["notification_permission"]["enum"])
        self.assertEqual(schema["$defs"]["test"]["properties"]["reason"]["minLength"], 1)
        self.assertEqual(schema["$defs"]["redaction"]["properties"]["raw_serial_stored"]["const"], False)

    def test_repository_matrix_has_required_api_slots_and_large_screen_gate(self):
        matrix_data = matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH)
        self.assertEqual(matrix.validate_matrix(matrix_data), [])
        required_scenarios = {"RD-MIGRATION-01", "RD-MEMORY-01", "RD-PROCESS-01", "RD-LARGE-01"}
        self.assertTrue(required_scenarios.issubset(matrix.TEST_IDS))
        self.assertTrue(required_scenarios.issubset(matrix_data["test_ids"]))
        required = [slot for slot in matrix_data["slots"] if slot["required"]]
        self.assertEqual({slot["api_level"] for slot in required if slot["api_level"]}, {33, 34, 35, 36})
        self.assertTrue(next(slot for slot in required if slot["slot_id"] == "Large-screen")["required"])
        for slot in required:
            self.assertNotIn("model", slot)
            self.assertNotIn("serial", slot)

    def test_validate_receipt_uses_canonical_test_contract_not_caller_matrix(self):
        for caller_test_ids in ([], ["RD-ID-01"]):
            with self.subTest(caller_test_ids=caller_test_ids):
                receipt = receipt_fixture()
                receipt["tests"] = receipt["tests"][:len(caller_test_ids)]
                receipt["aggregate_status"] = "NOT RUN"
                errors = matrix.validate_receipt(receipt, {"test_ids": caller_test_ids})
                self.assertTrue(errors)
                self.assertTrue(any("missing test id" in error for error in errors), errors)

    def test_public_evidence_path_diagnostics_are_safe_without_serial_metadata(self):
        raw_serial = "R58M1234567"
        for path_mode in ("missing", "mismatched"):
            with self.subTest(path_mode=path_mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                receipt = receipt_fixture()
                receipt["device"].update(serial_sha256=None, serial_suffix=None, serial_length=None)
                evidence = root / f"{path_mode}-{raw_serial}.txt"
                if path_mode == "mismatched":
                    evidence.write_text("safe evidence\n", encoding="utf-8")
                test = receipt["tests"][0]
                test.update(
                    status="FAIL",
                    observed="The evidence path was rejected.",
                    reason="The evidence path was not valid.",
                    failure_class="device",
                    evidence=[{
                        "path": evidence.name,
                        "sha256": "0" * 64,
                        "kind": "device-metadata",
                    }],
                    started_at="2026-11-26T00:00:00Z",
                    finished_at="2026-11-26T00:01:00Z",
                )
                receipt["aggregate_status"] = "FAIL"
                errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
                rendered = "\n".join(errors)
                self.assertTrue(errors)
                self.assertNotIn(raw_serial, rendered)
                self.assertIn("<redacted-evidence-path>", rendered)

                receipt_path = root / "receipt.json"
                receipt_path.write_text(json.dumps(receipt_fixture()), encoding="utf-8")
                missing = root / f"record-{raw_serial}.txt"
                with self.assertRaises(matrix.HarnessError) as raised:
                    matrix.record_test(
                        receipt_path,
                        "RD-ID-01",
                        status="FAIL",
                        observed="The evidence path was rejected.",
                        reason="The evidence path was not valid.",
                        failure_class="device",
                        evidence_paths=[missing],
                        evidence_kinds=["device-metadata"],
                    )
                self.assertNotIn(raw_serial, str(raised.exception))
                self.assertIn("<redacted-evidence-path>", str(raised.exception))

    def test_public_evidence_redaction_rejects_raw_serials_when_declared_metadata_is_stale(self):
        dotted_serial = "abc.defghijkl"
        underscore_serial = "abc_defghijkl"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "A13-Google"
            receipt = self._materialize_pass_receipt(root)
            receipt["device"].update(
                serial_sha256="0" * 64,
                serial_suffix="SAFE",
                serial_length=9,
            )
            target = next(test for test in receipt["tests"] if test["id"] == "RD-JOB-01")
            for test in receipt["tests"]:
                evidence_path = root / test["evidence"][0]["path"]
                proof = proof_fixture(receipt, test)
                if test is target:
                    proof["measurements"]["job_id"] = dotted_serial
                    proof["measurements"]["profile_id"] = underscore_serial
                evidence_path.write_text(json.dumps(proof), encoding="utf-8")
                test["evidence"][0]["sha256"] = hashlib.sha256(evidence_path.read_bytes()).hexdigest()

            errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
            rendered = "\n".join(errors)
            self.assertTrue(errors)
            self.assertNotIn(dotted_serial, rendered)
            self.assertNotIn(underscore_serial, rendered)
            self.assertTrue(any("redaction" in error or "serial" in error for error in errors), errors)

            for index, package_like_serial in enumerate(("io.abcdefghijk", "device.abcdefghijk")):
                package_root = Path(tmp) / f"package-like-{index}"
                package_receipt = self._materialize_pass_receipt(package_root)
                package_receipt["device"].update(
                    serial_sha256="0" * 64,
                    serial_suffix="STALE",
                    serial_length=9,
                    device_id=package_like_serial,
                )
                package_target = next(test for test in package_receipt["tests"] if test["id"] == "RD-JOB-01")
                for package_test in package_receipt["tests"]:
                    package_evidence = package_root / package_test["evidence"][0]["path"]
                    package_proof = proof_fixture(package_receipt, package_test)
                    if package_test is package_target:
                        package_proof["measurements"]["job_id"] = package_like_serial
                    package_evidence.write_text(json.dumps(package_proof), encoding="utf-8")
                    package_test["evidence"][0]["sha256"] = hashlib.sha256(package_evidence.read_bytes()).hexdigest()
                package_errors = matrix.validate_receipt(package_receipt, receipt_root=package_root, check_evidence=True)
                package_rendered = "\n".join(package_errors)
                self.assertTrue(package_errors)
                self.assertNotIn(package_like_serial, package_rendered)

    def test_json_evidence_scans_arbitrary_object_keys_through_record_and_gate(self):
        raw_key = "R58 M1234567"
        spaced_policy_key = "t o k e n"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "A13-Google"
            receipt = self._materialize_pass_receipt(root)
            receipt["device"].update(serial_sha256="0" * 64, serial_suffix="STALE", serial_length=9)
            target = next(test for test in receipt["tests"] if test["id"] == "RD-JOB-01")
            target.update(status="FAIL", failure_class="device", reason="Supplemental log was rejected.")
            for test in receipt["tests"]:
                evidence_path = root / test["evidence"][0]["path"]
                proof = proof_fixture(receipt, test)
                if test is target:
                    proof["measurements"][raw_key] = "ok"
                    proof["measurements"][spaced_policy_key] = "opaque-secret"
                    test["evidence"][0]["kind"] = "log"
                evidence_path.write_text(json.dumps(proof), encoding="utf-8")
                test["evidence"][0]["sha256"] = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
            receipt["aggregate_status"] = "FAIL"
            errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
            rendered = "\n".join(errors)
            self.assertTrue(errors)
            self.assertNotIn(raw_key, rendered)
            self.assertNotIn(spaced_policy_key, rendered)

            receipt_path = root / "record-receipt.json"
            receipt_path.write_text(json.dumps(receipt_fixture()), encoding="utf-8")
            evidence_path = root / "supplemental.log"
            evidence_path.write_text(json.dumps({raw_key: "ok", spaced_policy_key: "opaque-secret"}), encoding="utf-8")
            with self.assertRaises(matrix.HarnessError) as raised:
                matrix.record_test(
                    receipt_path,
                    "RD-JOB-01",
                    status="FAIL",
                    observed="Supplemental evidence was rejected.",
                    reason="The log contained an undeclared serial-like key.",
                    failure_class="device",
                    evidence_paths=[evidence_path],
                    evidence_kinds=["log"],
                )
            self.assertNotIn(raw_key, str(raised.exception))
            self.assertNotIn(spaced_policy_key, str(raised.exception))

            gate = matrix.evaluate_gate(
                [receipt],
                matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                receipt_roots=[root],
                expected_artifact=artifact_fixture(),
                expected_run_id="12345",
            )
            self.assertEqual(gate["status"], "BLOCKED")
            self.assertNotIn(raw_key, json.dumps(gate))
            self.assertNotIn(spaced_policy_key, json.dumps(gate))

    def test_json_key_format_characters_are_normalized_before_evidence_policy_checks(self):
        secret_key = "token\u200b"
        serial_key = "R58\u200bM1234567"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "A13-Google"
            receipt = self._materialize_pass_receipt(root)
            target = next(test for test in receipt["tests"] if test["id"] == "RD-JOB-01")
            for test in receipt["tests"]:
                evidence_path = root / test["evidence"][0]["path"]
                proof = proof_fixture(receipt, test)
                if test is target:
                    proof["measurements"][secret_key] = "opaque-secret"
                    proof["measurements"][serial_key] = "ok"
                    test["evidence"][0]["kind"] = "log"
                evidence_path.write_text(json.dumps(proof), encoding="utf-8")
                test["evidence"][0]["sha256"] = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
            errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
            rendered = "\n".join(errors)
            self.assertTrue(errors)
            self.assertIn("field name is forbidden", rendered)
            self.assertIn("object key is forbidden", rendered)
            self.assertNotIn(secret_key, rendered)
            self.assertNotIn(serial_key, rendered)

    def test_json_policy_key_normalization_collapses_spaced_variants_and_preserves_safe_keys(self):
        forbidden = (
            "t o k e n",
            "r a w _ s e r i a l",
            "t\u200bo\u200bk\u200be\u200bn",
            "r\u200ba\u200bw_\u200bs\u200be\u200br\u200bi\u200ba\u200bl",
        )
        for key in forbidden:
            with self.subTest(key=key):
                findings = matrix._redaction_findings({key: "opaque-secret"})
                rendered = "\n".join(findings)
                self.assertTrue(findings)
                self.assertNotIn(key, rendered)
                self.assertTrue(any("forbidden" in finding for finding in findings), findings)

        safe = {
            "a u t h o r i z a t i o n _ r e f": "unit-test-authorization",
            "p o l i c y _ v e r s i o n": "v1",
            "s\u200bo\u200bu\u200br\u200bc\u200be_\u200bc\u200bo\u200bm\u200bm\u200bi\u200bt": "a" * 40,
        }
        self.assertEqual(matrix._redaction_findings(safe), [])

    def test_structural_fail_and_blocked_diagnostics_normalize_policy_keys(self):
        variants = ("t o k e n", "r a w _ s e r i a l", "to\u200bken")
        for key in variants:
            with self.subTest(key=key):
                field_name = matrix._diagnostic_field_name(key)
                safe_value = matrix._safe_diagnostic_value(key)
                self.assertNotIn(key, field_name)
                self.assertNotIn(key, safe_value)
                self.assertIn(field_name, {"<redacted-secret-field>", "<redacted-serial>"})

                structural_errors: list[str] = []
                matrix._object_shape(
                    {key: "token=opaque-secret"},
                    "structured",
                    required=set(),
                    allowed=set(),
                    errors=structural_errors,
                )
                failure_errors = matrix._failure_evidence_errors(
                    json.dumps({"failure_class": "device", "message": "blocked", key: "opaque-secret"}).encode("utf-8"),
                    "failure.json",
                    test={"id": "RD-ID-01", "failure_class": "device"},
                )
                blocked_errors = matrix._blocked_evidence_numeric_errors(
                    json.dumps({key: 7}).encode("utf-8"),
                    "blocked.json",
                )
                for errors in (structural_errors, failure_errors, blocked_errors):
                    rendered = "\n".join(errors)
                    self.assertNotIn(key, rendered)
                    self.assertNotIn("opaque-secret", rendered)
                    self.assertNotIn("token=", rendered)

    def test_artifact_validation_sanitizes_undeclared_grouped_serial_keys(self):
        for raw_key in ("R58 M1234567", "R58\u2003M1234567"):
            with self.subTest(raw_key=raw_key):
                artifact = artifact_fixture()
                artifact[raw_key] = "ok"
                artifact_errors = matrix.validate_artifact(artifact)
                release_errors = matrix.validate_release_artifact(artifact)
                self.assertTrue(artifact_errors)
                self.assertTrue(release_errors)
                self.assertNotIn(raw_key, "\n".join(artifact_errors + release_errors))

        raw_key = "R58 M1234567"
        artifact = artifact_fixture()
        artifact[raw_key] = "ok"
        gate = matrix.evaluate_gate(
            [],
            matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
            expected_artifact=artifact,
            expected_run_id="12345",
        )
        self.assertEqual(gate["status"], "BLOCKED")
        self.assertNotIn(raw_key, json.dumps(gate))

    def test_public_serial_policy_rejects_prefixed_and_single_digit_mixed_tokens(self):
        self.assertTrue(matrix._contains_public_serial_like_token("R58 M1234567"))
        self.assertTrue(matrix._contains_public_serial_like_token("abc123456789"))
        self.assertFalse(matrix._contains_public_serial_like_token("Ordinary prose describes a model with seven lights."))
        raw_serials = ("test-R58M1234567", "android-R58M1234567", "android-abc123456789", "R58 M1234567", "abc123456789", "ABCDEFGHI", "Abcdefghi1", "Abcdefgh1")
        for raw_serial in raw_serials:
            with self.subTest(raw_serial=raw_serial), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "A13-Google"
                receipt = self._materialize_pass_receipt(root)
                receipt["device"].update(serial_sha256="0" * 64, serial_suffix="STALE", serial_length=9)
                receipt["device"]["webview"]["version"] = raw_serial
                target = next(test for test in receipt["tests"] if test["id"] == "RD-JOB-01")
                for test in receipt["tests"]:
                    evidence_path = root / test["evidence"][0]["path"]
                    proof = proof_fixture(receipt, test)
                    if test is target:
                        proof["measurements"]["job_id"] = raw_serial
                    evidence_path.write_text(json.dumps(proof), encoding="utf-8")
                    test["evidence"][0]["sha256"] = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
                errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
                rendered = "\n".join(errors)
                self.assertTrue(errors)
                self.assertNotIn(raw_serial, rendered)
                self.assertTrue(any("redaction" in error.lower() or "serial" in error.lower() for error in errors), errors)

                record_root = Path(tmp) / "record"
                record_root.mkdir()
                record_receipt = receipt_fixture()
                record_receipt["device"].update(serial_sha256="0" * 64, serial_suffix="STALE", serial_length=9)
                record_receipt["device"]["webview"]["version"] = raw_serial
                record_path = record_root / "receipt.json"
                record_path.write_text(json.dumps(record_receipt), encoding="utf-8")
                record_evidence = record_root / "proof.json"
                record_test = next(test for test in record_receipt["tests"] if test["id"] == "RD-JOB-01")
                record_proof = proof_fixture(record_receipt, record_test)
                record_proof["measurements"]["job_id"] = raw_serial
                record_evidence.write_text(json.dumps(record_proof), encoding="utf-8")
                with self.assertRaises(matrix.HarnessError) as raised:
                    matrix.record_test(
                        record_path,
                        "RD-JOB-01",
                        status="FAIL",
                        observed="The evidence contained a serial-like token.",
                        reason="Public redaction must reject stale-metadata serial-like evidence.",
                        failure_class="device",
                        evidence_paths=[record_evidence],
                        evidence_kinds=["json"],
                    )
                self.assertNotIn(raw_serial, str(raised.exception))

                gate_receipts = [receipt]
                gate_roots = [root]
                for slot in (item for item in matrix.REQUIRED_SLOTS if item["required"] and item["slot_id"] != "A13-Google"):
                    slot_root = Path(tmp) / "gate" / slot["slot_id"]
                    gate_receipts.append(self._materialize_pass_receipt(slot_root, slot["slot_id"]))
                    gate_roots.append(slot_root)
                gate = matrix.evaluate_gate(
                    gate_receipts,
                    matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                    receipt_roots=gate_roots,
                    expected_artifact=artifact_fixture(),
                    expected_run_id="12345",
                )
                self.assertEqual(gate["status"], "BLOCKED")
                self.assertFalse(gate["eligible"])
                self.assertNotIn(raw_serial, json.dumps(gate))
                self.assertTrue(any("redaction" in reason.lower() or "serial" in reason.lower() for reason in gate["reasons"]), gate)

                jpeg_root = Path(tmp) / "jpeg"
                jpeg_root.mkdir()
                jpeg = _jpeg_1x1_with_app(b"COM\x00prefix-" + raw_serial.encode("ascii") + b"-suffix\x00")
                jpeg_path = jpeg_root / "serial.jpg"
                jpeg_path.write_bytes(jpeg)
                jpeg_receipt = receipt_fixture()
                jpeg_receipt["device"].update(serial_sha256="0" * 64, serial_suffix="STALE", serial_length=9)
                jpeg_test = next(test for test in jpeg_receipt["tests"] if test["id"] == "RD-WEB-01")
                jpeg_test.update(
                    status="FAIL",
                    observed="The screenshot evidence exposed a serial-like token.",
                    reason="JPEG metadata must remain covered by public redaction checks.",
                    failure_class="webview",
                    evidence=[{"path": jpeg_path.name, "sha256": hashlib.sha256(jpeg).hexdigest(), "kind": "screenshot"}],
                    started_at="2026-11-26T00:00:00Z",
                    finished_at="2026-11-26T00:01:00Z",
                )
                jpeg_receipt["aggregate_status"] = "FAIL"
                jpeg_errors = matrix.validate_receipt(jpeg_receipt, receipt_root=jpeg_root, check_evidence=True)
                jpeg_rendered = "\n".join(jpeg_errors)
                self.assertTrue(jpeg_errors)
                self.assertNotIn(raw_serial, jpeg_rendered)
                self.assertTrue(any("redaction" in error.lower() or "serial" in error.lower() for error in jpeg_errors), jpeg_errors)

    def test_fail_json_redacts_free_form_sha_and_separator_tokens_through_public_paths(self):
        raw_values = (
            "0123456789abcdef" * 4,
            "sha256:" + ("0123456789abcdef" * 4),
            "1234.5678.9012",
            "1234-5678-9012",
            "abcd-efgh-ijklm",
        )
        for raw_value in raw_values:
            with self.subTest(raw_value=raw_value), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                receipt = receipt_fixture()
                receipt["device"].update(serial_sha256="0" * 64, serial_suffix="STALE", serial_length=9)
                failed = receipt["tests"][0]
                observed = "The device identity check failed."
                reason = "The failure details were rejected."
                failed.update(
                    status="FAIL",
                    observed=observed,
                    reason=reason,
                    failure_class="device",
                    started_at="2026-11-26T00:00:00Z",
                    finished_at="2026-11-26T00:01:00Z",
                )
                evidence_path = root / "failure.json"
                evidence_path.write_text(json.dumps({
                    "failure_class": "device",
                    "message": f"Failure context: {raw_value}",
                    "observed": observed,
                    "reason": reason,
                    "details": {"context": raw_value},
                }), encoding="utf-8")
                failed["evidence"] = [{
                    "path": evidence_path.name,
                    "sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest(),
                    "kind": "json",
                }]
                receipt["aggregate_status"] = "FAIL"
                receipt_path = root / "receipt.json"
                receipt_path.write_text(json.dumps(receipt), encoding="utf-8")

                errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
                rendered = "\n".join(errors)
                self.assertTrue(errors)
                self.assertNotIn(raw_value, rendered)
                self.assertTrue(any("redaction" in error.lower() or "serial" in error.lower() for error in errors), errors)

                printed = []
                with patch("builtins.print", side_effect=lambda *args, **kwargs: printed.append(" ".join(map(str, args)))):
                    self.assertEqual(
                        matrix.main(["validate-receipt", "--receipt", str(receipt_path), "--check-evidence"]),
                        matrix.EXIT_FAIL,
                    )
                cli_output = "\n".join(printed)
                self.assertNotIn(raw_value, cli_output)
                self.assertIn('"valid": false', cli_output)

                with self.assertRaises(matrix.HarnessError) as raised:
                    matrix.record_test(
                        receipt_path,
                        "RD-ID-01",
                        status="FAIL",
                        observed=observed,
                        reason=reason,
                        failure_class="device",
                        evidence_paths=[evidence_path],
                        evidence_kinds=["json"],
                    )
                self.assertNotIn(raw_value, str(raised.exception))

                gate = matrix.evaluate_gate(
                    [receipt],
                    matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                    receipt_roots=[root],
                    expected_artifact=artifact_fixture(),
                    expected_run_id="12345",
                )
                self.assertEqual(gate["status"], "BLOCKED")
                self.assertNotIn(raw_value, json.dumps(gate))

    def test_canonical_stable_values_scan_embedded_serials_through_receipt_artifact_and_gate(self):
        unsafe_fingerprint = "google/pixel/pixel8:13/2026/R58M1234567:user/release-keys"
        unsafe_version = "0.1.2~R58M1234567"
        unsafe_serial = "ABC-123-456"
        unsafe_payload_id = "0.1.2~ABC-123-456-0123456789ab-webui-0123456789abcdef"
        safe_receipt = receipt_fixture()
        self.assertEqual(matrix.validate_receipt(safe_receipt), [])
        safe_artifact = artifact_fixture()
        self.assertEqual(matrix.validate_artifact(safe_artifact), [])

        receipt = receipt_fixture()
        receipt["device"]["build_fingerprint"] = unsafe_fingerprint
        receipt_errors = matrix.validate_receipt(receipt)
        receipt_rendered = "\n".join(receipt_errors)
        self.assertTrue(receipt_errors)
        self.assertNotIn(unsafe_fingerprint, receipt_rendered)
        self.assertTrue(any("redaction" in error.lower() for error in receipt_errors), receipt_errors)

        artifact = artifact_fixture()
        artifact["runtime"]["version"] = unsafe_version
        artifact_errors = matrix.validate_artifact(artifact)
        artifact_rendered = "\n".join(artifact_errors)
        self.assertTrue(artifact_errors)
        self.assertNotIn(unsafe_version, artifact_rendered)
        self.assertTrue(any("redaction" in error.lower() for error in artifact_errors), artifact_errors)

        serial_receipt = receipt_fixture()
        serial_receipt["device"].update(
            serial_sha256=hashlib.sha256(unsafe_serial.encode("utf-8")).hexdigest(),
            serial_suffix=unsafe_serial[-4:],
            serial_length=len(unsafe_serial),
        )
        serial_receipt["artifact"]["apk"]["filename"] = f"hermes-android-{unsafe_serial}.apk"
        serial_receipt["artifact"]["runtime"]["payload_id"] = unsafe_payload_id
        serial_errors = matrix.validate_receipt(serial_receipt)
        serial_rendered = "\n".join(serial_errors)
        self.assertTrue(serial_errors)
        self.assertNotIn(unsafe_serial, serial_rendered)
        self.assertTrue(any("redaction" in error.lower() for error in serial_errors), serial_errors)

        for digest_serial, payload_id in (
            ("0123456789ab", "0.1.2~canary.test-1-0123456789ab-webui-aaaaaaaaaaaaaaaa"),
            ("0123456789abcdef", "0.1.2~canary.test-1-aaaaaaaaaaaa-webui-0123456789abcdef"),
        ):
            with self.subTest(digest_serial=digest_serial):
                digest_receipt = receipt_fixture()
                digest_receipt["device"].update(
                    serial_sha256=hashlib.sha256(digest_serial.encode("utf-8")).hexdigest(),
                    serial_suffix=digest_serial[-4:],
                    serial_length=len(digest_serial),
                )
                digest_receipt["artifact"]["runtime"]["payload_id"] = payload_id
                digest_errors = matrix.validate_receipt(digest_receipt)
                self.assertTrue(digest_errors)
                self.assertNotIn(digest_serial, "\n".join(digest_errors))

        with tempfile.TemporaryDirectory() as tmp:
            unsafe_artifact = artifact_fixture()
            unsafe_artifact["runtime"]["version"] = unsafe_version
            unsafe_artifact["apk"]["filename"] = f"hermes-android-{unsafe_serial}.apk"
            unsafe_artifact["runtime"]["payload_id"] = unsafe_payload_id
            bad_root = Path(tmp) / "bad"
            bad_receipt = self._materialize_pass_receipt(
                bad_root,
                artifact=unsafe_artifact,
                device_updates={
                    "build_fingerprint": unsafe_fingerprint,
                    "serial_sha256": hashlib.sha256(unsafe_serial.encode("utf-8")).hexdigest(),
                    "serial_suffix": unsafe_serial[-4:],
                    "serial_length": len(unsafe_serial),
                },
            )
            receipts = [bad_receipt]
            roots = [bad_root]
            for slot in (item for item in matrix.REQUIRED_SLOTS if item["required"] and item["slot_id"] != "A13-Google"):
                slot_root = Path(tmp) / slot["slot_id"]
                receipts.append(self._materialize_pass_receipt(slot_root, slot["slot_id"]))
                roots.append(slot_root)
            gate = matrix.evaluate_gate(
                receipts,
                matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                receipt_roots=roots,
                expected_artifact=artifact_fixture(),
                expected_run_id="12345",
            )
            self.assertEqual(gate["status"], "BLOCKED")
            self.assertNotIn(unsafe_fingerprint, json.dumps(gate))
            self.assertNotIn(unsafe_version, json.dumps(gate))
            self.assertNotIn(unsafe_serial, json.dumps(gate))
            self.assertNotIn(unsafe_payload_id, json.dumps(gate))

    def test_short_component_dotted_serials_block_artifact_receipt_and_gate(self):
        dotted_values = ("12.345.6789", "1.2345.67890")
        for dotted in dotted_values:
            with self.subTest(dotted=dotted):
                artifact_cases = (
                    lambda artifact: artifact["runtime"].update(version=dotted),
                    lambda artifact: artifact["apk"].update(version_name=dotted),
                    lambda artifact: artifact["runtime"].update(
                        payload_id=f"{dotted}-0123456789ab-webui-0123456789abcdef"
                    ),
                    lambda artifact: artifact["apk"].update(
                        filename=f"hermes-android-0.1.2-{dotted}.apk"
                    ),
                )
                for mutate in artifact_cases:
                    artifact = artifact_fixture()
                    mutate(artifact)
                    self.assertTrue(matrix.validate_artifact(artifact))
                    self.assertTrue(matrix.validate_release_artifact(artifact))

                receipt = receipt_fixture()
                receipt["device"]["webview"]["version"] = dotted
                receipt["device"]["build_fingerprint"] = (
                    f"google/pixel/pixel8:13/2026/{dotted}:user/release-keys"
                )
                receipt_errors = matrix.validate_receipt(receipt)
                self.assertTrue(receipt_errors)
                self.assertNotIn(dotted, "\n".join(receipt_errors))

        dotted = dotted_values[0]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            unsafe_artifact = artifact_fixture()
            unsafe_artifact["runtime"]["version"] = dotted
            bad_root = root / "A13-Google"
            webview = copy.deepcopy(receipt_fixture()["device"]["webview"])
            webview["version"] = dotted
            bad_receipt = self._materialize_pass_receipt(
                bad_root,
                "A13-Google",
                artifact=unsafe_artifact,
                device_updates={
                    "webview": webview,
                    "build_fingerprint": f"google/pixel/pixel8:13/2026/{dotted}:user/release-keys",
                },
            )
            receipts = [bad_receipt]
            roots = [bad_root]
            for slot in (item for item in matrix.REQUIRED_SLOTS if item["required"] and item["slot_id"] != "A13-Google"):
                slot_root = root / slot["slot_id"]
                receipts.append(self._materialize_pass_receipt(slot_root, slot["slot_id"]))
                roots.append(slot_root)
            gate = matrix.evaluate_gate(
                receipts,
                matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                receipt_roots=roots,
                expected_artifact=unsafe_artifact,
                expected_run_id="12345",
            )
            self.assertEqual(gate["status"], "BLOCKED")
            self.assertFalse(gate["eligible"])
            self.assertNotIn(dotted, json.dumps(gate))

    def test_unicode_separators_are_normalized_for_receipt_log_and_image_serial_scans(self):
        raw_serial = "R58M1234567"
        serial_digest = hashlib.sha256(raw_serial.encode("utf-8")).hexdigest()
        grouped = "R58\u200bM1234567"
        aligned = "R58M\u20031234567"
        receipt = receipt_fixture()
        receipt["device"].update(
            serial_sha256=serial_digest,
            serial_suffix=raw_serial[-4:],
            serial_length=len(raw_serial),
        )
        receipt["receipt_id"] = f"A13-Google-{serial_digest[:12]}-20261126T000000Z"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = receipt["tests"][0]
            target.update(
                status="FAIL",
                observed="The grouped serial evidence was rejected.",
                reason="Serial separators must not bypass redaction.",
                failure_class="device",
                started_at="2026-11-26T00:00:00Z",
                finished_at="2026-11-26T00:01:00Z",
            )
            evidence_path = root / "serial.log"
            evidence_path.write_text(f"metadata={grouped}\nlog={aligned}\n", encoding="utf-8")
            target["evidence"] = [{"path": evidence_path.name, "sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest(), "kind": "log"}]
            receipt["aggregate_status"] = "FAIL"
            errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
            rendered = "\n".join(errors)
            self.assertTrue(errors)
            self.assertNotIn(grouped, rendered)
            self.assertNotIn(aligned, rendered)

            jpeg = _jpeg_1x1_with_app(b"COM\x00" + aligned.encode("utf-16-le") + b"\x00")
            jpeg_path = root / "serial.jpg"
            jpeg_path.write_bytes(jpeg)
            image_receipt = receipt_fixture()
            image_receipt["device"].update(
                serial_sha256=serial_digest,
                serial_suffix=raw_serial[-4:],
                serial_length=len(raw_serial),
            )
            image_receipt["receipt_id"] = f"A13-Google-{serial_digest[:12]}-20261126T000000Z"
            image_test = next(item for item in image_receipt["tests"] if item["id"] == "RD-WEB-01")
            image_test.update(
                status="FAIL",
                observed="The screenshot serial evidence was rejected.",
                reason="Image metadata must remain redacted.",
                failure_class="webview",
                evidence=[{"path": jpeg_path.name, "sha256": hashlib.sha256(jpeg).hexdigest(), "kind": "screenshot"}],
                started_at="2026-11-26T00:00:00Z",
                finished_at="2026-11-26T00:01:00Z",
            )
            image_receipt["aggregate_status"] = "FAIL"
            image_errors = matrix.validate_receipt(image_receipt, receipt_root=root, check_evidence=True)
            self.assertTrue(image_errors)
            self.assertNotIn(aligned, "\n".join(image_errors))

            opaque_png = _png_1x1_with_chunks([(
                b"zzZZ",
                b"opaque-prefix-" + grouped.encode("utf-8") + b"-opaque-suffix",
            )])
            opaque_path = root / "opaque.png"
            opaque_path.write_bytes(opaque_png)
            opaque_receipt = receipt_fixture()
            opaque_receipt["device"].update(
                serial_sha256=serial_digest,
                serial_suffix=raw_serial[-4:],
                serial_length=len(raw_serial),
            )
            opaque_receipt["receipt_id"] = f"A13-Google-{serial_digest[:12]}-20261126T000000Z"
            opaque_test = next(item for item in opaque_receipt["tests"] if item["id"] == "RD-WEB-01")
            opaque_test.update(
                status="FAIL",
                observed="Opaque image metadata was rejected.",
                reason="Opaque image chunks must remain redacted.",
                failure_class="webview",
                evidence=[{"path": opaque_path.name, "sha256": hashlib.sha256(opaque_png).hexdigest(), "kind": "screenshot"}],
                started_at="2026-11-26T00:00:00Z",
                finished_at="2026-11-26T00:01:00Z",
            )
            opaque_receipt["aggregate_status"] = "FAIL"
            opaque_errors = matrix.validate_receipt(opaque_receipt, receipt_root=root, check_evidence=True)
            self.assertTrue(opaque_errors)
            self.assertNotIn(grouped, "\n".join(opaque_errors))

            gate = matrix.evaluate_gate(
                [receipt],
                matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                receipt_roots=[root],
                expected_artifact=artifact_fixture(),
                expected_run_id="12345",
            )
            self.assertEqual(gate["status"], "BLOCKED")

    def test_gate_rejects_utf8_grouped_serial_in_opaque_image(self):
        raw_serial = "R58M1234567"
        grouped = "R58\u200bM1234567"
        serial_digest = hashlib.sha256(raw_serial.encode("utf-8")).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipts = []
            roots = []
            for slot in (item for item in matrix.REQUIRED_SLOTS if item["required"]):
                slot_root = root / slot["slot_id"]
                if slot["slot_id"] == "A13-Google":
                    receipt = self._pass_receipt(slot["slot_id"])
                    receipt["device"].update(
                        serial_sha256=serial_digest,
                        serial_suffix=raw_serial[-4:],
                        serial_length=len(raw_serial),
                    )
                    receipt["receipt_id"] = f"A13-Google-{serial_digest[:12]}-20261126T000000Z"
                    slot_root.mkdir(parents=True, exist_ok=True)
                    for test in receipt["tests"]:
                        evidence_path = slot_root / f"{test['id']}.log"
                        evidence_path.write_text(json.dumps(proof_fixture(receipt, test)), encoding="utf-8")
                        test["evidence"] = [{
                            "path": evidence_path.name,
                            "sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest(),
                            "kind": "json",
                        }]
                    opaque_png = _png_1x1_with_chunks([(
                        b"zzZZ",
                        b"opaque-prefix-" + grouped.encode("utf-8") + b"-opaque-suffix",
                    )])
                    opaque_path = slot_root / "opaque.png"
                    opaque_path.write_bytes(opaque_png)
                    target = next(item for item in receipt["tests"] if item["id"] == "RD-WEB-01")
                    target["evidence"] = [{
                        "path": opaque_path.name,
                        "sha256": hashlib.sha256(opaque_png).hexdigest(),
                        "kind": "screenshot",
                    }]
                else:
                    receipt = self._materialize_pass_receipt(slot_root, slot["slot_id"])
                receipts.append(receipt)
                roots.append(slot_root)
            gate = matrix.evaluate_gate(
                receipts,
                matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                receipt_roots=roots,
                expected_artifact=artifact_fixture(),
                expected_run_id="12345",
            )
        self.assertEqual(gate["status"], "BLOCKED")
        rendered = json.dumps(gate)
        self.assertNotIn(grouped, rendered)
        self.assertNotIn(raw_serial, rendered)

    def test_receipt_bound_serial_matching_accepts_grouped_hyphen_space_and_format_variants(self):
        raw_serial = "R58M1234567"
        serial_digest = hashlib.sha256(raw_serial.encode("utf-8")).hexdigest()
        variants = ("R58-M1234567", "R58 M1234567", "R58\u2060M1234567")
        for variant in variants:
            with self.subTest(variant=variant), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                receipt = receipt_fixture()
                receipt["device"].update(
                    model=variant,
                    serial_sha256=serial_digest,
                    serial_suffix=raw_serial[-4:],
                    serial_length=len(raw_serial),
                )
                receipt["receipt_id"] = f"A13-Google-{serial_digest[:12]}-20261126T000000Z"
                evidence = root / "serial.log"
                evidence.write_text(f"serial={variant}\n", encoding="utf-8")
                receipt["tests"][0].update(
                    status="FAIL",
                    observed="Grouped serial evidence was rejected.",
                    reason="Receipt-bound grouped serials must remain protected.",
                    failure_class="device",
                    evidence=[{"path": evidence.name, "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(), "kind": "log"}],
                    started_at="2026-11-26T00:00:00Z",
                    finished_at="2026-11-26T00:01:00Z",
                )
                receipt["aggregate_status"] = "FAIL"
                errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
                rendered = "\n".join(errors)
                self.assertTrue(errors)
                self.assertNotIn(variant, rendered)
                self.assertTrue(matrix._serial_digest_matches(variant, serial_digest, raw_serial[-4:], len(raw_serial)))

    def test_gate_rejects_empty_optional_only_and_tampered_matrices(self):
        canonical = matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH)
        matrices = {
            "empty": {"slots": []},
            "optional-only": {
                **canonical,
                "slots": [slot for slot in canonical["slots"] if not slot["required"]],
            },
            "tampered": {
                **canonical,
                "slots": [
                    {**slot, "required": False} if slot["slot_id"] == "A13-Google" else slot
                    for slot in canonical["slots"]
                ],
            },
        }
        for name, candidate in matrices.items():
            with self.subTest(matrix=name):
                gate = matrix.evaluate_gate(
                    [],
                    candidate,
                    receipt_roots=[],
                    expected_artifact=artifact_fixture(),
                    expected_run_id="12345",
                )
                self.assertEqual(gate["status"], "BLOCKED")
                self.assertFalse(gate["eligible"])
                self.assertTrue(gate["reasons"])

    def test_stale_serial_metadata_keeps_public_free_form_evidence_redacted(self):
        raw_serial = "R58M1234567"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = receipt_fixture()
            receipt["device"].update(serial_sha256="0" * 64, serial_suffix="STALE", serial_length=11)
            evidence_path = root / f"failure-{raw_serial}.json"
            evidence_path.write_text(json.dumps({
                "failure_class": "device",
                "message": raw_serial,
                "observed": raw_serial,
                "reason": raw_serial,
            }), encoding="utf-8")
            target = receipt["tests"][0]
            target.update(
                status="FAIL",
                observed=raw_serial,
                reason=raw_serial,
                failure_class="device",
                evidence=[{"path": evidence_path.name, "sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest(), "kind": "json"}],
                started_at="2026-11-26T00:00:00Z",
                finished_at="2026-11-26T00:01:00Z",
            )
            receipt["aggregate_status"] = "FAIL"
            errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
            rendered = "\n".join(errors)
            self.assertTrue(errors)
            self.assertNotIn(raw_serial, rendered)

            record_path = root / "record.json"
            record_path.write_text(json.dumps(receipt_fixture()), encoding="utf-8")
            with self.assertRaises(matrix.HarnessError) as raised:
                matrix.record_test(
                    record_path,
                    "RD-ID-01",
                    status="FAIL",
                    observed=raw_serial,
                    reason=raw_serial,
                    failure_class="device",
                    evidence_paths=[evidence_path],
                    evidence_kinds=["json"],
                )
            self.assertNotIn(raw_serial, str(raised.exception))

            gate = matrix.evaluate_gate(
                [receipt],
                matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                receipt_roots=[root],
                expected_artifact=artifact_fixture(),
                expected_run_id="12345",
            )
            self.assertEqual(gate["status"], "BLOCKED")
            self.assertNotIn(raw_serial, json.dumps(gate))

    def test_free_form_prose_is_not_classified_as_serial_like(self):
        prose = "The background operation completed successfully."
        self.assertFalse(matrix._public_serial_like_token("background", allow_package_identifier=False))
        self.assertEqual(matrix._redact_unknown_diagnostic_text(prose), prose)
        receipt = receipt_fixture()
        test = receipt["tests"][0]
        test.update(
            status="FAIL",
            observed=prose,
            reason=prose,
            failure_class="device",
            evidence=[{"path": "evidence/prose.log", "sha256": "a" * 64, "kind": "json"}],
            started_at="2026-11-26T00:00:00Z",
            finished_at="2026-11-26T00:01:00Z",
        )
        receipt["aggregate_status"] = "FAIL"
        self.assertEqual(matrix.validate_receipt(receipt), [])

    def test_gate_malformed_slot_type_fails_closed_without_traceback(self):
        receipt = receipt_fixture()
        receipt["device"]["slot_id"] = {"untrusted": "slot"}
        with tempfile.TemporaryDirectory() as tmp:
            gate = matrix.evaluate_gate(
                [receipt],
                matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                receipt_roots=[Path(tmp)],
                expected_artifact=artifact_fixture(),
                expected_run_id="12345",
            )
        self.assertEqual(gate["status"], "BLOCKED")
        rendered = json.dumps(gate)
        self.assertNotIn("untrusted", rendered)

    def test_binary_screenshot_metadata_rejects_utf16_secrets_for_jpeg_and_png(self):
        for secret in ("password=pass", "Bearer x", "password = secret", "token\u2003=\u2003x", "password\u200b=\u200bvalue", "api_key\ufeff=\ufeffvalue"):
            screenshots = {
                "utf16-le.jpg": _jpeg_1x1_with_app(b"COM\x00" + secret.encode("utf-16-le") + b"\x00"),
                "utf16-be.png": _png_1x1_with_text(secret.encode("utf-16-be")),
            }
            for filename, data in screenshots.items():
                with self.subTest(secret=secret, filename=filename), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    screenshot_path = root / filename
                    screenshot_path.write_bytes(data)
                    receipt = receipt_fixture()
                    test = next(item for item in receipt["tests"] if item["id"] == "RD-WEB-01")
                    test.update(
                        status="FAIL",
                        observed="The screenshot metadata was rejected.",
                        reason="Screenshot metadata must not contain secrets.",
                        failure_class="webview",
                        evidence=[{"path": filename, "sha256": hashlib.sha256(data).hexdigest(), "kind": "screenshot"}],
                        started_at="2026-11-26T00:00:00Z",
                        finished_at="2026-11-26T00:01:00Z",
                    )
                    receipt["aggregate_status"] = "FAIL"
                    errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
                    rendered = "\n".join(errors)
                    self.assertTrue(errors)
                    self.assertIn("secret", rendered.lower())
                    self.assertNotIn(secret, rendered)

    def test_fail_json_rejects_numeric_serial_scalar_details_before_record_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = receipt_fixture()
            test = receipt["tests"][0]
            observed = "The device identity check failed."
            reason = "Numeric serial-like details were rejected."
            test.update(
                status="FAIL",
                observed=observed,
                reason=reason,
                failure_class="device",
                started_at="2026-11-26T00:00:00Z",
                finished_at="2026-11-26T00:01:00Z",
            )
            evidence_path = root / "failure.json"
            evidence_path.write_text(json.dumps({
                "failure_class": "device",
                "message": "Failure details were rejected.",
                "observed": observed,
                "reason": reason,
                "details": {
                    "context": 123456789,
                    "actual": 12345678.9,
                    "expected": 99999999.0,
                    "error_code": 7,
                    "source": False,
                },
            }), encoding="utf-8")
            test["evidence"] = [{
                "path": evidence_path.name,
                "sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest(),
                "kind": "json",
            }]
            receipt["aggregate_status"] = "FAIL"
            receipt_path = root / "receipt.json"
            receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
            original = receipt_path.read_text(encoding="utf-8")

            errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
            rendered = "\n".join(errors)
            self.assertTrue(errors)
            self.assertIn("numeric", rendered.lower())
            self.assertNotIn("123456789", rendered)
            with self.assertRaises(matrix.HarnessError):
                matrix.record_test(
                    receipt_path,
                    "RD-ID-01",
                    status="FAIL",
                    observed=observed,
                    reason=reason,
                    failure_class="device",
                    evidence_paths=[evidence_path],
                    evidence_kinds=["json"],
                )
            self.assertEqual(receipt_path.read_text(encoding="utf-8"), original)
            gate = matrix.evaluate_gate(
                [receipt],
                matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                receipt_roots=[root],
                expected_artifact=artifact_fixture(),
                expected_run_id="12345",
            )
            self.assertEqual(gate["status"], "BLOCKED")
            gate_text = json.dumps(gate)
            self.assertNotIn("12345678.9", gate_text)
            self.assertNotIn("99999999.0", gate_text)

    def test_blocked_json_rejects_numeric_serials_before_record_and_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = receipt_fixture()
            test = receipt["tests"][0]
            test.update(status="BLOCKED", observed="Blocked", reason="Blocked evidence", failure_class="device")
            evidence_path = root / "blocked.json"
            evidence_path.write_text(json.dumps({"value": 123456789, "decimal": 12345678.9, "safe": 7, "flag": False}), encoding="utf-8")
            test["evidence"] = [{
                "path": evidence_path.name,
                "sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest(),
                "kind": "json",
            }]
            receipt["aggregate_status"] = "BLOCKED"
            receipt_path = root / "receipt.json"
            receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
            original = receipt_path.read_text(encoding="utf-8")

            errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
            rendered = "\n".join(errors)
            self.assertTrue(errors)
            self.assertIn("numeric", rendered.lower())
            self.assertNotIn("123456789", rendered)
            with self.assertRaises(matrix.HarnessError):
                matrix.record_test(
                    receipt_path,
                    "RD-ID-01",
                    status="BLOCKED",
                    observed="Blocked",
                    reason="Blocked evidence",
                    failure_class="device",
                    evidence_paths=[evidence_path],
                    evidence_kinds=["json"],
                )
            self.assertEqual(receipt_path.read_text(encoding="utf-8"), original)
            gate = matrix.evaluate_gate(
                [receipt],
                matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                receipt_roots=[root],
                expected_artifact=artifact_fixture(),
                expected_run_id="12345",
            )
            self.assertEqual(gate["status"], "BLOCKED")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt_path = root / "safe.json"
            receipt_path.write_text(json.dumps(receipt_fixture()), encoding="utf-8")
            safe_evidence = root / "safe.jsonl"
            safe_evidence.write_text(json.dumps({"value": 7, "actual": 0.5, "expected": False}), encoding="utf-8")
            updated = matrix.record_test(
                receipt_path,
                "RD-ID-01",
                status="BLOCKED",
                observed="Blocked",
                reason="Safe blocked evidence",
                failure_class="device",
                evidence_paths=[safe_evidence],
                evidence_kinds=["json"],
            )
            self.assertEqual(next(item for item in updated["tests"] if item["id"] == "RD-ID-01")["status"], "BLOCKED")

    def test_blocked_json_depth_is_bounded_through_record_and_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = receipt_fixture()
            test = receipt["tests"][0]
            test.update(status="BLOCKED", observed="Blocked", reason="Blocked evidence", failure_class="device")
            nested: dict[str, object] = {}
            cursor: dict[str, object] = nested
            for _ in range(matrix._MAX_JSON_DEPTH + 8):
                child: dict[str, object] = {}
                cursor["nested"] = child
                cursor = child
            cursor["value"] = 7
            evidence_path = root / "deep-blocked.json"
            evidence_path.write_text(json.dumps(nested), encoding="utf-8")
            test["evidence"] = [{
                "path": evidence_path.name,
                "sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest(),
                "kind": "json",
            }]
            receipt["aggregate_status"] = "BLOCKED"
            receipt_path = root / "receipt.json"
            receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
            original = receipt_path.read_text(encoding="utf-8")

            errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
            rendered = "\n".join(errors)
            self.assertTrue(errors)
            self.assertIn("maximum JSON nesting depth", rendered)
            self.assertNotIn("RecursionError", rendered)
            self.assertNotIn("Traceback", rendered)
            with self.assertRaises(matrix.HarnessError) as raised:
                matrix.record_test(
                    receipt_path,
                    "RD-ID-01",
                    status="BLOCKED",
                    observed="Blocked",
                    reason="Blocked evidence",
                    failure_class="device",
                    evidence_paths=[evidence_path],
                    evidence_kinds=["json"],
                )
            record_error = str(raised.exception)
            self.assertIn("maximum JSON nesting depth", record_error)
            self.assertNotIn("RecursionError", record_error)
            self.assertNotIn("Traceback", record_error)
            self.assertEqual(receipt_path.read_text(encoding="utf-8"), original)

            gate = matrix.evaluate_gate(
                [receipt],
                matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                receipt_roots=[root],
                expected_artifact=artifact_fixture(),
                expected_run_id="12345",
            )
            gate_text = json.dumps(gate)
            self.assertEqual(gate["status"], "BLOCKED")
            self.assertNotIn("RecursionError", gate_text)
            self.assertNotIn("Traceback", gate_text)

    def test_fail_and_blocked_json_giant_integer_fail_closed_through_public_paths(self):
        giant = "9" * 5000
        cases = (
            ("FAIL", '{"failure_class":"device","message":"blocked","details":{"context":' + giant + "}}"),
            ("BLOCKED", '{"value":' + giant + "}"),
        )
        for status, evidence_text in cases:
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                receipt = receipt_fixture()
                target = receipt["tests"][0]
                target.update(status=status, observed="Blocked", reason="Giant integer evidence", failure_class="device")
                evidence_path = root / f"{status.lower()}.json"
                evidence_path.write_text(evidence_text, encoding="utf-8")
                target["evidence"] = [{
                    "path": evidence_path.name,
                    "sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest(),
                    "kind": "json",
                }]
                receipt["aggregate_status"] = status
                receipt_path = root / "receipt.json"
                receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
                original = receipt_path.read_text(encoding="utf-8")

                errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
                rendered = "\n".join(errors)
                self.assertTrue(errors)
                self.assertIn("integer", rendered.lower())
                self.assertNotIn(giant, rendered)
                self.assertNotIn("ValueError", rendered)
                self.assertNotIn("Traceback", rendered)

                with self.assertRaises(matrix.HarnessError) as raised:
                    matrix.record_test(
                        receipt_path,
                        "RD-ID-01",
                        status=status,
                        observed="Blocked",
                        reason="Giant integer evidence",
                        failure_class="device",
                        evidence_paths=[evidence_path],
                        evidence_kinds=["json"],
                    )
                record_error = str(raised.exception)
                self.assertNotIn(giant, record_error)
                self.assertNotIn("ValueError", record_error)
                self.assertNotIn("Traceback", record_error)
                self.assertEqual(receipt_path.read_text(encoding="utf-8"), original)

                gate = matrix.evaluate_gate(
                    [receipt],
                    matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                    receipt_roots=[root],
                    expected_artifact=artifact_fixture(),
                    expected_run_id="12345",
                )
                gate_text = json.dumps(gate)
                self.assertEqual(gate["status"], "BLOCKED")
                self.assertNotIn(giant, gate_text)
                self.assertNotIn("ValueError", gate_text)
                self.assertNotIn("Traceback", gate_text)

                printed: list[str] = []
                with patch("builtins.print", side_effect=lambda *args, **kwargs: printed.append(" ".join(map(str, args)))):
                    exit_code = matrix.main(["validate-receipt", "--receipt", str(receipt_path), "--check-evidence"])
                cli_output = "\n".join(printed)
                self.assertEqual(exit_code, matrix.EXIT_FAIL)
                self.assertIn('"valid": false', cli_output)
                self.assertNotIn(giant, cli_output)
                self.assertNotIn("ValueError", cli_output)
                self.assertNotIn("Traceback", cli_output)

    def test_pass_structured_evidence_rejects_numeric_serials_before_record_and_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = self._materialize_pass_receipt(root)
            target = next(item for item in receipt["tests"] if item["id"] == "RD-JOB-01")
            evidence_path = root / target["evidence"][0]["path"]
            proof = proof_fixture(receipt, target)
            proof["measurements"]["ledger_rows"] = 123456789
            evidence_path.write_text(json.dumps(proof), encoding="utf-8")
            target["evidence"][0]["sha256"] = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
            receipt_path = root / "receipt.json"
            receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
            original = receipt_path.read_text(encoding="utf-8")

            errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
            rendered = "\n".join(errors)
            self.assertTrue(errors)
            self.assertIn("numeric", rendered.lower())
            self.assertNotIn("123456789", rendered)
            with self.assertRaises(matrix.HarnessError):
                matrix.record_test(
                    receipt_path,
                    "RD-JOB-01",
                    status="PASS",
                    observed=target["observed"],
                    reason=target["reason"],
                    failure_class=None,
                    evidence_paths=[evidence_path],
                    evidence_kinds=["json"],
                )
            self.assertEqual(receipt_path.read_text(encoding="utf-8"), original)
            gate = matrix.evaluate_gate(
                [receipt],
                matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                receipt_roots=[root],
                expected_artifact=artifact_fixture(),
                expected_run_id="12345",
            )
            self.assertEqual(gate["status"], "BLOCKED")

    def test_receipt_id_exemption_requires_canonical_path_and_format(self):
        valid_id = "A13-Google-111111111111-20261126T000000Z"
        valid = receipt_fixture()
        valid["receipt_id"] = valid_id
        self.assertEqual(matrix.validate_receipt(valid), [])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "valid"
            valid_receipt = self._materialize_pass_receipt(root)
            valid_receipt["receipt_id"] = valid_id
            for test in valid_receipt["tests"]:
                evidence_path = root / test["evidence"][0]["path"]
                evidence_path.write_text(json.dumps(proof_fixture(valid_receipt, test)), encoding="utf-8")
                test["evidence"][0]["sha256"] = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
            self.assertEqual(matrix.validate_receipt(valid_receipt, receipt_root=root, check_evidence=True), [])

            optional_root = Path(tmp) / "optional-valid"
            optional = self._materialize_pass_receipt(optional_root, "OEM-stress")
            optional["receipt_id"] = "OEM-stress-111111111111-20261126T000000Z"
            for test in optional["tests"]:
                evidence_path = optional_root / test["evidence"][0]["path"]
                evidence_path.write_text(json.dumps(proof_fixture(optional, test)), encoding="utf-8")
                test["evidence"][0]["sha256"] = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
            self.assertEqual(matrix.validate_receipt(optional, receipt_root=optional_root, check_evidence=True), [])

            malicious_id = "A13-Google-R58M1234567"
            malicious_root = Path(tmp) / "malicious"
            malicious = self._materialize_pass_receipt(malicious_root)
            malicious["receipt_id"] = malicious_id
            for test in malicious["tests"]:
                evidence_path = malicious_root / test["evidence"][0]["path"]
                evidence_path.write_text(json.dumps(proof_fixture(malicious, test)), encoding="utf-8")
                test["evidence"][0]["sha256"] = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
            errors = matrix.validate_receipt(malicious, receipt_root=malicious_root, check_evidence=True)
            rendered = "\n".join(errors)
            self.assertTrue(errors)
            self.assertNotIn(malicious_id, rendered)
            self.assertTrue(any("redaction" in error.lower() or "serial" in error.lower() for error in errors), errors)

            nested_root = Path(tmp) / "nested"
            nested = self._materialize_pass_receipt(nested_root)
            target = next(test for test in nested["tests"] if test["id"] == "RD-JOB-01")
            for test in nested["tests"]:
                evidence_path = nested_root / test["evidence"][0]["path"]
                proof = proof_fixture(nested, test)
                if test is target:
                    proof["measurements"]["receipt_id"] = malicious_id
                evidence_path.write_text(json.dumps(proof), encoding="utf-8")
                test["evidence"][0]["sha256"] = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
            nested_errors = matrix.validate_receipt(nested, receipt_root=nested_root, check_evidence=True)
            nested_rendered = "\n".join(nested_errors)
            self.assertTrue(nested_errors)
            self.assertNotIn(malicious_id, nested_rendered)
            self.assertTrue(any("redaction" in error.lower() for error in nested_errors), nested_errors)

            gate_receipts = [malicious]
            gate_roots = [malicious_root]
            for slot in (item for item in matrix.REQUIRED_SLOTS if item["required"] and item["slot_id"] != "A13-Google"):
                slot_root = Path(tmp) / "gate" / slot["slot_id"]
                gate_receipts.append(self._materialize_pass_receipt(slot_root, slot["slot_id"]))
                gate_roots.append(slot_root)
            gate = matrix.evaluate_gate(
                gate_receipts,
                matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                receipt_roots=gate_roots,
                expected_artifact=artifact_fixture(),
                expected_run_id="12345",
            )
            self.assertEqual(gate["status"], "BLOCKED")
            self.assertFalse(gate["eligible"])
            self.assertNotIn(malicious_id, json.dumps(gate))

    def test_package_exemption_is_schema_path_scoped_for_measurements_and_optional_gate(self):
        canonical = receipt_fixture()
        canonical["device"]["webview"]["package"] = "io.github.hkhaobin.hermeswebui"
        canonical["device"]["webview"]["provider"] = "io.github.hkhaobin.hermeswebui"
        canonical["device"]["input"]["ime"] = "io.github.hkhaobin.hermeswebui/io.github.hkhaobin.hermeswebui.InputMethod"
        self.assertFalse(any("redaction" in error.lower() for error in matrix.validate_receipt(canonical)), matrix.validate_receipt(canonical))
        raw_package = "io.R58M1234567"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "optional"
            optional = self._materialize_pass_receipt(root, "OEM-stress")
            target = next(test for test in optional["tests"] if test["id"] == "RD-JOB-01")
            for test in optional["tests"]:
                evidence_path = root / test["evidence"][0]["path"]
                proof = proof_fixture(optional, test)
                if test is target:
                    proof["measurements"]["package"] = raw_package
                evidence_path.write_text(json.dumps(proof), encoding="utf-8")
                test["evidence"][0]["sha256"] = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
            errors = matrix.validate_receipt(optional, receipt_root=root, check_evidence=True)
            rendered = "\n".join(errors)
            self.assertTrue(errors)
            self.assertNotIn(raw_package, rendered)
            self.assertTrue(any("redaction" in error.lower() for error in errors), errors)

            receipts = []
            roots = []
            for slot in (item for item in matrix.REQUIRED_SLOTS if item["required"]):
                slot_root = Path(tmp) / "gate" / slot["slot_id"]
                receipts.append(self._materialize_pass_receipt(slot_root, slot["slot_id"]))
                roots.append(slot_root)
            receipts.append(optional)
            roots.append(root)
            gate = matrix.evaluate_gate(
                receipts,
                matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                receipt_roots=roots,
                expected_artifact=artifact_fixture(),
                expected_run_id="12345",
            )
            self.assertEqual(gate["status"], "PASS")
            self.assertTrue(gate["eligible"])
            self.assertNotIn(raw_package, json.dumps(gate))
            self.assertTrue(any("redaction" in reason.lower() for report in gate["optional_failures"] for reason in report.get("reasons", [])), gate)

    def test_public_diagnostics_require_exact_safe_paths(self):
        raw_token = "device.R58M1234567"
        receipt = receipt_fixture()
        receipt[raw_token] = "undeclared value"
        rendered = "\n".join(matrix.validate_receipt(receipt))
        self.assertTrue(rendered)
        self.assertNotIn(raw_token, rendered)
        self.assertIn("<redacted-serial>", rendered)
        self.assertEqual(matrix._diagnostic_field_name("device.device_id"), "device.device_id")
        self.assertNotEqual(matrix._diagnostic_field_name(raw_token), raw_token)
        for malformed in ("RD-ID-01.device_id", "device.receipt_id", "receipt.device_id"):
            with self.subTest(malformed=malformed):
                malformed_receipt = receipt_fixture()
                malformed_receipt[malformed] = "undeclared value"
                malformed_rendered = "\n".join(matrix.validate_receipt(malformed_receipt))
                self.assertNotIn(malformed, malformed_rendered)
        for exact_path in ("device.device_id", "RD-ID-01.evidence[0].bytes"):
            self.assertIn(exact_path, matrix._redact_unknown_diagnostic_text(f"exact path: {exact_path}"))

    def test_unicode_alignment_serial_diagnostics_are_redacted(self):
        raw_token = "ABC\u2003DEFGHIJK"
        rendered = matrix._redact_unknown_diagnostic_text(f"unknown test id: {raw_token}")
        self.assertNotIn(raw_token, rendered)
        self.assertIn("<unknown-serial>", rendered)
        for grouped in ("r\u200b5\u200b8\u200bm1234567", "R\u20035\u20028\u2003M\u20031\u20032\u20033\u20034\u20035\u20036\u20037", "ABCD-EFGHIJKL", "ABCD:EFGHIJKL", "ABC\u2060DEFGHIJKL"):
            diagnostic = matrix._redact_serial_diagnostic(
                f"adb failed for {grouped}",
                hashlib.sha256("R58M1234567".encode("utf-8")).hexdigest(),
                "4567",
                11,
            )
            self.assertNotIn(grouped, diagnostic)
            self.assertTrue(any(placeholder in diagnostic for placeholder in ("<unknown-serial>", "<redacted-serial>")))
        stderr = io.StringIO()
        with patch("sys.stderr", stderr):
            exit_code = matrix.main([
                "record", "--receipt", "missing-receipt.json", "--test-id", raw_token,
                "--status", "PASS", "--observed", "observed", "--reason", "reason",
            ])
        self.assertEqual(exit_code, matrix.EXIT_FAIL)
        self.assertNotIn(raw_token, stderr.getvalue())

    def test_adb_diagnostics_redact_ascii_and_unicode_whitespace_grouped_serials(self):
        for grouped in ("R58 M1234567", "R58\tM1234567", "R58\u2003M1234567", "abc123456789", "android-abc123456789"):
            with self.subTest(grouped=grouped):
                diagnostic = matrix._sanitize_adb_diagnostic(f"adb failed for {grouped}")
                self.assertNotIn(grouped, diagnostic)
                self.assertIn("<unknown-serial>", diagnostic)
        prose = "adb failed: retry"
        self.assertEqual(matrix._sanitize_adb_diagnostic(prose), prose)

    def test_path_fields_reject_c0_c1_controls_through_validate_record_and_gate(self):
        control_values = (
            "/data/app/~~captured/base\x00.apk",
            "evidence/status\x7f.log",
        )
        for bad_path in control_values:
            with self.subTest(path=bad_path):
                receipt = receipt_fixture()
                if bad_path.startswith("/data/app"):
                    receipt["tests"][0]["installed_apk"]["package_path"] = bad_path
                else:
                    receipt["tests"][0]["evidence"] = [{"path": bad_path, "sha256": "a" * 64, "kind": "json"}]
                errors = matrix.validate_receipt(receipt)
                self.assertTrue(errors)

                gate = matrix.evaluate_gate(
                    [receipt],
                    matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                    expected_artifact=artifact_fixture(),
                    expected_run_id="12345",
                )
                self.assertEqual(gate["status"], "BLOCKED")

                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    receipt_path = root / "receipt.json"
                    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
                    evidence = root / ("safe\x7f.txt" if not bad_path.startswith("/data/app") else "safe.txt")
                    evidence.write_text("safe evidence\n", encoding="utf-8")
                    with self.assertRaises(matrix.HarnessError):
                        matrix.record_test(
                            receipt_path,
                            "RD-ID-01",
                            status="FAIL",
                            observed="Path rejected",
                            reason="Control character rejected",
                            failure_class="device",
                            evidence_paths=[evidence],
                            evidence_kinds=["device-metadata"],
                        )

    def test_public_package_prefixes_are_denied_outside_canonical_paths_and_evidence(self):
        for raw_value in ("io.abcdefghijk", "com.R58M1234567"):
            with self.subTest(raw_value=raw_value), tempfile.TemporaryDirectory() as tmp:
                receipt = receipt_fixture()
                receipt[raw_value] = "undeclared value"
                rendered = "\n".join(matrix.validate_receipt(receipt))
                self.assertNotIn(raw_value, rendered)
                root = Path(tmp)
                evidence_path = root / "raw.log"
                evidence_path.write_text(raw_value, encoding="utf-8")
                test = receipt["tests"][0]
                test.update(
                    status="FAIL",
                    observed="The evidence was rejected.",
                    reason="Free-text package-like values are not canonical package identifiers.",
                    failure_class="device",
                    evidence=[{"path": evidence_path.name, "sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest(), "kind": "log"}],
                    started_at="2026-11-26T00:00:00Z",
                    finished_at="2026-11-26T00:01:00Z",
                )
                receipt["aggregate_status"] = "FAIL"
                evidence_errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
                evidence_rendered = "\n".join(evidence_errors)
                self.assertTrue(evidence_errors)
                self.assertNotIn(raw_value, evidence_rendered)
                canonical = receipt_fixture()
                canonical["device"]["webview"]["package"] = "io.github.hkhaobin.hermeswebui"
                canonical["device"]["webview"]["provider"] = "io.github.hkhaobin.hermeswebui"
                canonical["device"]["input"]["ime"] = "io.github.hkhaobin.hermeswebui/io.github.hkhaobin.hermeswebui.InputMethod"
                self.assertFalse(any("redaction" in error.lower() for error in matrix.validate_receipt(canonical)), raw_value)
                malformed = receipt_fixture()
                malformed["device"]["webview"]["package"] = f"com.R58M1234567:secret"
                malformed_errors = matrix.validate_receipt(malformed)
                malformed_rendered = "\n".join(malformed_errors)
                self.assertTrue(malformed_errors)
                self.assertNotIn("com.R58M1234567:secret", malformed_rendered)
                record_root = Path(tmp) / "record"
                record_root.mkdir()
                record_path = record_root / "receipt.json"
                record_path.write_text(json.dumps(malformed), encoding="utf-8")
                safe_evidence = record_root / "safe.log"
                safe_evidence.write_text("safe evidence", encoding="utf-8")
                with self.assertRaises(matrix.HarnessError) as raised:
                    matrix.record_test(
                        record_path,
                        "RD-ID-01",
                        status="FAIL",
                        observed="The malformed package value was rejected.",
                        reason="Canonical package fields must validate their full format.",
                        failure_class="device",
                        evidence_paths=[safe_evidence],
                        evidence_kinds=["log"],
                    )
                self.assertNotIn("com.R58M1234567:secret", str(raised.exception))

    def test_package_exemptions_require_canonical_identifiers_and_gate_blocks_invalid_values(self):
        valid = receipt_fixture()
        valid["device"]["webview"]["package"] = "com.example.long_component_name"
        valid["device"]["webview"]["provider"] = "com.example.long_component_name"
        valid["device"]["input"]["ime"] = "com.example.long_component_name/com.example.LongComponentName"
        self.assertEqual(matrix.validate_receipt(valid), [])
        invalid_values = {
            ("device", "webview", "package"): ("abc123456789", "a123456", "a_b123456", "com.example.a123456", "com.example.a_b123456", "com.abc123456789", "com.abc.defghijkl", "com.foo_123456789", "com.abc_foo123456"),
            ("device", "webview", "provider"): ("abc123456789", "a123456", "a_b123456", "com.example.a123456", "com.example.a_b123456", "com.abc123456789", "com.abc.defghijkl", "com.foo_123456789", "com.abc_foo123456"),
            ("device", "input", "ime"): (
                "abc123456789",
                "com.example.a123456/com.example.InputMethod",
                "com.example.a_b123456/com.example.InputMethod",
                "com.android.abc123456789/com.example.InputMethod",
                "com.abc.defghijkl/com.example.InputMethod",
                "com.example.foo_abcdefghij/com.example.InputMethod",
                "com.example/ABC123456789",
            ),
        }
        for path, values in invalid_values.items():
            for invalid in values:
                with self.subTest(path=path, invalid=invalid):
                    receipt = receipt_fixture()
                    target = receipt
                    for key in path[:-1]:
                        target = target[key]
                    target[path[-1]] = invalid
                    errors = matrix.validate_receipt(receipt)
                    self.assertTrue(errors)
                    self.assertNotIn(invalid, "\n".join(errors))

        artifact = artifact_fixture()
        artifact["apk"]["application_id"] = "com.abc123456789"
        artifact_errors = matrix.validate_artifact(artifact)
        release_errors = matrix.validate_release_artifact(artifact)
        self.assertTrue(artifact_errors)
        self.assertTrue(release_errors)
        self.assertNotIn("com.abc123456789", "\n".join(artifact_errors + release_errors))
        gate = matrix.evaluate_gate(
            [],
            matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
            expected_artifact=artifact,
            expected_run_id="12345",
        )
        self.assertEqual(gate["status"], "BLOCKED")
        self.assertNotIn("com.abc123456789", json.dumps(gate))

    def test_lowercase_mixed_serial_classifier_keeps_canonical_identifiers_and_stable_ids_safe(self):
        self.assertFalse(
            matrix._public_serial_like_token(
                "com.example.hermes",
                allow_package_identifier=True,
            )
        )
        self.assertFalse(
            matrix._public_serial_like_token(
                "com.example.input/com.example.input.LatinIME",
                allow_package_identifier=True,
            )
        )
        self.assertFalse(
            matrix._public_serial_like_token(
                "runtime-test",
                allow_package_identifier=False,
                allow_stable_identifier=True,
            )
        )
        for field in ("device_id", "model"):
            receipt = receipt_fixture()
            receipt["device"][field] = "android-abc123456789"
            errors = matrix.validate_receipt(receipt)
            rendered = "\n".join(errors)
            self.assertTrue(errors)
            self.assertNotIn("android-abc123456789", rendered)
        for field, value in (
            ("filename", "hermes-android-abc123456789.apk"),
            ("payload_id", "abc123456789-0123456789ab-webui-0123456789abcdef"),
            ("filename", "hermes-android-android-abc123456789.apk"),
            ("payload_id", "android-abc123456789-0123456789ab-webui-0123456789abcdef"),
        ):
            with self.subTest(field=field):
                artifact = artifact_fixture()
                if field == "filename":
                    artifact["apk"][field] = value
                else:
                    artifact["runtime"][field] = value
                errors = matrix.validate_release_artifact(artifact)
                self.assertTrue(errors)
                self.assertNotIn(value, "\n".join(errors))

    def test_filename_suffix_exemption_does_not_hide_serial_like_basename(self):
        for value in ("abc123456789.log", "android-abc123456789.json"):
            with self.subTest(value=value):
                self.assertTrue(matrix._unknown_sensitive_diagnostic_token(value))
                self.assertNotIn(value, matrix._safe_diagnostic_value(value))
                self.assertNotIn(value, matrix._redact_unknown_diagnostic_text(f"invalid evidence: {value}"))
                artifact = artifact_fixture()
                artifact["apk"]["filename"] = value
                errors = matrix.validate_release_artifact(artifact)
                self.assertTrue(errors)
                self.assertNotIn(value, "\n".join(errors))
                stderr = io.StringIO()
                with patch("sys.stderr", stderr):
                    exit_code = matrix.main([
                        "record", "--receipt", "missing-receipt.json", "--test-id", value,
                        "--status", "PASS", "--observed", "observed", "--reason", "reason",
                    ])
                self.assertEqual(exit_code, matrix.EXIT_FAIL)
                self.assertNotIn(value, stderr.getvalue())
        for safe in ("evidence/RD-JOB-01.json", "safe.log"):
            with self.subTest(safe=safe):
                self.assertFalse(matrix._unknown_sensitive_diagnostic_token(safe))
                self.assertEqual(matrix._safe_diagnostic_value(safe), safe)

    def test_release_filename_rejects_unicode_format_and_whitespace_spoofing(self):
        for filename in (
            "hermes-android-0.1.2\u200b .apk",
            "hermes-android-0.1.2\u200b.apk",
        ):
            with self.subTest(filename=filename):
                artifact = artifact_fixture()
                artifact["apk"]["filename"] = filename
                errors = matrix.validate_release_artifact(artifact)
                self.assertTrue(errors)
                self.assertNotIn(filename, "\n".join(errors))
                gate = matrix.evaluate_gate(
                    [],
                    matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                    expected_artifact=artifact,
                    expected_run_id="12345",
                )
                self.assertEqual(gate["status"], "BLOCKED")
                self.assertNotIn(filename, json.dumps(gate))

    def test_public_diagnostics_redact_lowercase_dotted_and_underscore_serial_like_keys_but_keep_packages(self):
        for raw_token in ("abc.defghijkl", "abc_defghijkl"):
            with self.subTest(raw_token=raw_token):
                receipt = receipt_fixture()
                receipt["device"].update(serial_sha256=None, serial_suffix=None, serial_length=None)
                receipt[raw_token] = "undeclared value"
                rendered = "\n".join(matrix.validate_receipt(receipt))
                self.assertTrue(rendered)
                self.assertNotIn(raw_token, rendered)
                self.assertIn("<redacted-serial>", rendered)

        receipt = receipt_fixture()
        receipt["device"].update(serial_sha256=None, serial_suffix=None, serial_length=None)
        package_key = "io.github.hkhaobin.hermeswebui"
        receipt["device"]["webview"]["package"] = package_key
        rendered = "\n".join(matrix.validate_receipt(receipt))
        self.assertNotIn("redaction", rendered)
        self.assertNotIn("<redacted-serial>", rendered)

    def test_public_diagnostics_redact_unknown_sensitive_values_without_serial_metadata(self):
        raw_serial = "R58M1234567"
        bearer = "Bearer diagnostic-secret-123"
        receipt = receipt_fixture()
        receipt["device"].update(serial_sha256=None, serial_suffix=None, serial_length=None)
        receipt["tests"].append({"id": raw_serial})
        receipt["aggregate_status"] = bearer

        errors = matrix.validate_receipt(receipt)
        rendered = "\n".join(errors)
        self.assertTrue(errors)
        self.assertNotIn(raw_serial, rendered)
        self.assertNotIn(bearer, rendered)
        self.assertTrue(any("unknown-serial" in error or "redacted" in error for error in errors), errors)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt_path = root / "receipt.json"
            receipt_path.write_text(json.dumps(receipt_fixture()), encoding="utf-8")
            evidence = root / "safe.txt"
            evidence.write_text("safe evidence\n", encoding="utf-8")

            with self.assertRaises(matrix.HarnessError) as unknown_test:
                matrix.record_test(
                    receipt_path,
                    raw_serial,
                    status="FAIL",
                    observed="The test identifier was rejected.",
                    reason="The test identifier is not in the public catalog.",
                    failure_class="operator",
                    evidence_paths=[evidence],
                    evidence_kinds=["device-metadata"],
                )
            self.assertNotIn(raw_serial, str(unknown_test.exception))

            with self.assertRaises(matrix.HarnessError) as invalid_kind:
                matrix.record_test(
                    receipt_path,
                    "RD-ID-01",
                    status="FAIL",
                    observed="The evidence kind was rejected.",
                    reason="The evidence kind is not permitted for this test.",
                    failure_class="operator",
                    evidence_paths=[evidence],
                    evidence_kinds=[bearer],
                )
            self.assertNotIn(bearer, str(invalid_kind.exception))

    def test_public_diagnostics_redact_alpha_only_serial_like_tokens_without_serial_metadata(self):
        raw_serial = "ABCDEFGHIJKL"
        receipt = receipt_fixture()
        receipt["device"].update(serial_sha256=None, serial_suffix=None, serial_length=None)
        receipt[raw_serial] = "undeclared value"
        errors = matrix.validate_receipt(receipt)
        rendered = "\n".join(errors)
        self.assertTrue(errors)
        self.assertNotIn(raw_serial, rendered)
        self.assertIn("<redacted-serial>", rendered)

    def test_public_diagnostics_redact_lowercase_alpha_only_serial_like_tokens_without_serial_metadata(self):
        raw_serial = "abcdefghijkl"
        receipt = receipt_fixture()
        receipt["device"].update(serial_sha256=None, serial_suffix=None, serial_length=None)
        receipt[raw_serial] = "undeclared value"
        errors = matrix.validate_receipt(receipt)
        rendered = "\n".join(errors)
        self.assertTrue(errors)
        self.assertNotIn(raw_serial, rendered)
        self.assertIn("<redacted-serial>", rendered)

    def test_public_diagnostics_redact_lowercase_alphabetic_unknown_test_ids(self):
        raw_token = "abcdefghijkl"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt_path = root / "receipt.json"
            receipt_path.write_text(json.dumps(receipt_fixture()), encoding="utf-8")
            evidence = root / "safe.txt"
            evidence.write_text("safe evidence\n", encoding="utf-8")
            with self.assertRaises(matrix.HarnessError) as raised:
                matrix.record_test(
                    receipt_path,
                    raw_token,
                    status="FAIL",
                    observed="The test identifier was rejected.",
                    reason="The test identifier is not in the public catalog.",
                    failure_class="operator",
                    evidence_paths=[evidence],
                    evidence_kinds=["device-metadata"],
                )
            rendered = str(raised.exception)
            self.assertNotIn(raw_token, rendered)
            self.assertIn("<unknown-serial>", rendered)
            self.assertNotIn(raw_token, matrix._redact_unknown_diagnostic_text(f"unknown test id: {raw_token}"))

    def test_public_diagnostics_redact_dotted_tcp_serials_and_dotted_serial_like_keys(self):
        dotted_values = ("192.168.1.1:5555", "serial.R58M.1234567")
        for raw_value in dotted_values:
            with self.subTest(raw_value=raw_value):
                receipt = receipt_fixture()
                receipt["device"].update(serial_sha256=None, serial_suffix=None, serial_length=None)
                receipt[raw_value] = "undeclared value"
                rendered = "\n".join(matrix.validate_receipt(receipt))
                self.assertTrue(rendered)
                self.assertNotIn(raw_value, rendered)
                self.assertTrue(any("unknown-serial" in error or "redacted-serial" in error for error in rendered.splitlines()), rendered)

    def test_public_load_and_validation_outputs_redact_caller_supplied_paths(self):
        raw_token = "ABCDEFGHIJKL"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / f"input-{raw_token}"
            root.mkdir()
            missing = root / "missing.json"
            with self.assertRaises(matrix.HarnessError) as raised:
                matrix.load_json(missing)
            self.assertNotIn(raw_token, str(raised.exception))
            self.assertIn("<redacted-input-path>", str(raised.exception))

            artifact = root / "artifact.json"
            artifact.write_text(json.dumps(artifact_fixture()), encoding="utf-8")
            printed = []
            with patch("builtins.print", side_effect=lambda *args, **kwargs: printed.append(" ".join(map(str, args)))):
                self.assertEqual(matrix.main(["validate-artifact", "--artifact", str(artifact)]), matrix.EXIT_PASS)
            rendered = "\n".join(printed)
            self.assertNotIn(raw_token, rendered)
            self.assertIn("<redacted-input-path>", rendered)

    def test_public_validation_and_record_fail_closed_for_non_object_device_metadata(self):
        for device_metadata in (None, [], "device-R58M1234567"):
            with self.subTest(device_metadata=device_metadata), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                evidence = root / "device-metadata.txt"
                evidence.write_text("safe device metadata\n", encoding="utf-8")
                receipt = receipt_fixture()
                receipt["device"] = device_metadata
                test = receipt["tests"][0]
                test.update(
                    status="FAIL",
                    observed="The device metadata was rejected.",
                    reason="The receipt device metadata is malformed.",
                    failure_class="device",
                    evidence=[{
                        "path": evidence.name,
                        "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
                        "kind": "device-metadata",
                    }],
                    started_at="2026-11-26T00:00:00Z",
                    finished_at="2026-11-26T00:01:00Z",
                )
                receipt["aggregate_status"] = "FAIL"
                errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
                self.assertTrue(errors)
                self.assertTrue(any("device" in error for error in errors), errors)

                receipt_path = root / "receipt.json"
                receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
                with self.assertRaises(matrix.HarnessError) as raised:
                    matrix.record_test(
                        receipt_path,
                        "RD-ID-01",
                        status="FAIL",
                        observed="The device metadata was rejected.",
                        reason="The receipt device metadata is malformed.",
                        failure_class="device",
                        evidence_paths=[evidence],
                        evidence_kinds=["device-metadata"],
                    )
                self.assertNotIn("AttributeError", str(raised.exception))

    def test_public_paths_reject_unhashable_serial_metadata_without_typeerror(self):
        cases = (
            ([], 12),
            ("1234", []),
            ({"suffix": "1234"}, {"length": 12}),
        )
        for serial_suffix, serial_length in cases:
            with self.subTest(serial_suffix=serial_suffix, serial_length=serial_length):
                receipt = receipt_fixture()
                receipt["device"].update(serial_suffix=serial_suffix, serial_length=serial_length)
                errors = matrix.validate_receipt(receipt)
                self.assertTrue(errors)
                self.assertFalse(any("TypeError" in error for error in errors), errors)

                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    receipt_path = root / "receipt.json"
                    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
                    evidence = root / "device-metadata.txt"
                    evidence.write_text("safe device metadata\n", encoding="utf-8")
                    with self.assertRaises(matrix.HarnessError) as raised:
                        matrix.record_test(
                            receipt_path,
                            "RD-ID-01",
                            status="FAIL",
                            observed="The malformed serial metadata was rejected.",
                            reason="Serial metadata must be validated before bounded cache lookup.",
                            failure_class="device",
                            evidence_paths=[evidence],
                            evidence_kinds=["device-metadata"],
                        )
                    self.assertNotIsInstance(raised.exception, TypeError)

                    result = matrix.evaluate_gate(
                        [receipt],
                        matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                        receipt_roots=[root],
                    )
                    self.assertEqual(result["status"], "BLOCKED")
                    self.assertFalse(any("TypeError" in reason for reason in result["reasons"]), result)

    def test_public_validation_rejects_unhashable_device_and_matrix_scalars(self):
        for field in ("transport", "notification_permission"):
            with self.subTest(field=field):
                receipt = receipt_fixture()
                receipt["device"][field] = []
                errors = matrix.validate_receipt(receipt)
                self.assertTrue(errors)
                self.assertTrue(any(field in error for error in errors), errors)
                self.assertFalse(any("TypeError" in error for error in errors), errors)

        matrix_data = matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH)
        for field, value in (("tier", []), ("api_level", [33])):
            with self.subTest(field=field):
                changed = copy.deepcopy(matrix_data)
                slot = next(item for item in changed["slots"] if item["slot_id"] == "A13-Google")
                slot[field] = value
                errors = matrix.validate_matrix(changed)
                self.assertTrue(errors)
                self.assertFalse(any("TypeError" in error for error in errors), errors)

    def test_serial_hash_budget_is_global_across_public_validation_operations(self):
        limit = 32
        values = [
            f"{index:04d}" + "z" * (matrix._SERIAL_SCAN_TOKEN_MAX - 4)
            for index in range(4)
        ]
        original_sha256 = hashlib.sha256

        def counted_sha256(data=b"", *args, **kwargs):
            if isinstance(data, (bytes, bytearray, memoryview)) and 9 <= len(data) <= matrix._SERIAL_SCAN_CANDIDATE_MAX:
                serial_hashes[0] += 1
                if serial_hashes[0] > limit:
                    raise AssertionError("serial hash budget exceeded")
            return original_sha256(data, *args, **kwargs)

        receipt = receipt_fixture()
        receipt["untrusted"] = values
        serial_hashes = [0]
        with patch.object(matrix, "_SERIAL_SCAN_HASH_BUDGET", limit), \
             patch.object(matrix.hashlib, "sha256", side_effect=counted_sha256):
            errors = matrix.validate_receipt(receipt)
        self.assertTrue(errors)
        self.assertLessEqual(serial_hashes[0], limit)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt_path = root / "receipt.json"
            receipt_path.write_text(json.dumps(receipt_fixture()), encoding="utf-8")
            evidence_paths = []
            for index, value in enumerate(values):
                evidence = root / f"evidence-{index}.log"
                evidence.write_text(value, encoding="utf-8")
                evidence_paths.append(evidence)
            serial_hashes = [0]
            with patch.object(matrix, "_SERIAL_SCAN_HASH_BUDGET", limit), \
                 patch.object(matrix.hashlib, "sha256", side_effect=counted_sha256):
                with self.assertRaises(matrix.HarnessError):
                    matrix.record_test(
                        receipt_path,
                        "RD-ID-01",
                        status="FAIL",
                        observed="Serial scanning was bounded.",
                        reason="The evidence scan must fail closed at its global budget.",
                        failure_class="device",
                        evidence_paths=evidence_paths,
                        evidence_kinds=["device-metadata"] * len(evidence_paths),
                    )
            self.assertLessEqual(serial_hashes[0], limit)

    def test_public_operations_bound_serial_cache_and_aggregate_evidence(self):
        receipt = receipt_fixture()
        receipt["untrusted"] = [f"{index:04d}" + "z" * 32 for index in range(8)]
        budget = matrix._SerialScanBudget(limit=1)
        with patch.object(matrix, "_SERIAL_SCAN_CACHE_MAX", 4, create=True):
            errors = matrix.validate_receipt(receipt, serial_scan_budget=budget)
        self.assertTrue(errors)
        self.assertLessEqual(len(budget.cache), 4)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = b"safe evidence\n"
            paths = []
            for index in range(3):
                path = root / f"evidence-{index}.txt"
                path.write_bytes(data)
                paths.append(path)

            receipt = receipt_fixture()
            test = receipt["tests"][0]
            test.update(
                status="FAIL",
                observed="Aggregate evidence bounds were exercised.",
                reason="The evidence set must remain bounded.",
                failure_class="operator",
                evidence=[
                    {"path": path.name, "sha256": hashlib.sha256(data).hexdigest(), "kind": "device-metadata"}
                    for path in paths
                ],
                started_at="2026-11-26T00:00:00Z",
                finished_at="2026-11-26T00:01:00Z",
            )
            receipt["aggregate_status"] = "FAIL"
            with patch.object(matrix, "_MAX_EVIDENCE_FILES", 2, create=True):
                errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
            self.assertTrue(any("evidence" in error.lower() and "limit" in error.lower() for error in errors), errors)

            receipt_path = root / "receipt.json"
            receipt_path.write_text(json.dumps(receipt_fixture()), encoding="utf-8")
            with patch.object(matrix, "_MAX_EVIDENCE_FILES", 2, create=True):
                with self.assertRaisesRegex(matrix.HarnessError, "evidence|limit"):
                    matrix.record_test(
                        receipt_path,
                        "RD-ID-01",
                        status="FAIL",
                        observed="Aggregate evidence bounds were exercised.",
                        reason="The evidence set must remain bounded.",
                        failure_class="operator",
                        evidence_paths=paths,
                        evidence_kinds=["device-metadata"] * len(paths),
                    )

            byte_receipt = receipt_fixture()
            byte_test = byte_receipt["tests"][0]
            byte_test.update(
                status="FAIL",
                observed="Aggregate evidence bytes were exercised.",
                reason="The evidence bytes must remain bounded.",
                failure_class="operator",
                evidence=[
                    {"path": path.name, "sha256": hashlib.sha256(data).hexdigest(), "kind": "device-metadata"}
                    for path in paths[:2]
                ],
                started_at="2026-11-26T00:00:00Z",
                finished_at="2026-11-26T00:01:00Z",
            )
            byte_receipt["aggregate_status"] = "FAIL"
            with patch.object(matrix, "_MAX_EVIDENCE_FILES", 10, create=True), patch.object(matrix, "_MAX_EVIDENCE_BYTES", len(data), create=True):
                errors = matrix.validate_receipt(byte_receipt, receipt_root=root, check_evidence=True)
            self.assertTrue(any("evidence" in error.lower() and "byte" in error.lower() for error in errors), errors)

    def test_public_paths_fail_closed_when_evidence_changes_during_bounded_read(self):
        data = b"safe evidence\n"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            evidence = root / "device-metadata.txt"
            evidence.write_bytes(data)
            receipt = receipt_fixture()
            test = receipt["tests"][0]
            test.update(
                status="FAIL",
                observed="The evidence changed during validation.",
                reason="The evidence file changed during the bounded read.",
                failure_class="device",
                evidence=[{
                    "path": evidence.name,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "kind": "device-metadata",
                }],
                started_at="2026-11-26T00:00:00Z",
                finished_at="2026-11-26T00:01:00Z",
            )
            receipt["aggregate_status"] = "FAIL"

            real_fstat = matrix.os.fstat

            def changed_fstat(fd):
                observed = real_fstat(fd)
                return SimpleNamespace(
                    st_size=observed.st_size + 1,
                    st_dev=observed.st_dev,
                    st_ino=observed.st_ino,
                )

            with patch.object(matrix.os, "fstat", side_effect=changed_fstat):
                errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
            self.assertTrue(any("changed" in error or "race" in error or "bounded" in error for error in errors), errors)

            receipt_path = root / "receipt.json"
            receipt_path.write_text(json.dumps(receipt_fixture()), encoding="utf-8")
            original = receipt_path.read_text(encoding="utf-8")
            with patch.object(matrix.os, "fstat", side_effect=changed_fstat):
                with self.assertRaisesRegex(matrix.HarnessError, "changed|race|bounded"):
                    matrix.record_test(
                        receipt_path,
                        "RD-ID-01",
                        status="FAIL",
                        observed="The evidence changed during recording.",
                        reason="The evidence file changed during the bounded read.",
                        failure_class="device",
                        evidence_paths=[evidence],
                        evidence_kinds=["device-metadata"],
                    )
            self.assertEqual(receipt_path.read_text(encoding="utf-8"), original)

    def test_public_validation_fails_closed_when_evidence_link_changes_after_containment_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "receipt"
            root.mkdir()
            inside = root / "inside.txt"
            outside = Path(tmp) / "outside.txt"
            link = root / "evidence.txt"
            inside.write_bytes(b"inside evidence\n")
            outside_data = b"outside evidence\n"
            outside.write_bytes(outside_data)
            try:
                os.symlink(inside, link)
            except OSError as exc:
                self.skipTest(f"symlink creation unavailable: {exc}")

            receipt = receipt_fixture()
            test = receipt["tests"][0]
            test.update(
                status="FAIL",
                observed="The evidence link was changed during validation.",
                reason="The evidence path must remain within the receipt directory.",
                failure_class="device",
                evidence=[{
                    "path": link.name,
                    "sha256": hashlib.sha256(outside_data).hexdigest(),
                    "kind": "device-metadata",
                }],
                started_at="2026-11-26T00:00:00Z",
                finished_at="2026-11-26T00:01:00Z",
            )
            receipt["aggregate_status"] = "FAIL"
            real_is_file = Path.is_file
            swapped = [False]

            def swap_after_preflight(candidate):
                result = real_is_file(candidate)
                if candidate == link and not swapped[0]:
                    link.unlink()
                    os.symlink(outside, link)
                    swapped[0] = True
                return result

            with patch.object(Path, "is_file", new=swap_after_preflight):
                errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
            self.assertTrue(errors)
            self.assertTrue(any("receipt directory" in error or "race" in error or "changed" in error for error in errors), errors)

    def test_required_scenarios_reject_unbound_static_json_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "A13-Google"
            receipt = self._materialize_pass_receipt(root)
            test = receipt["tests"][0]
            evidence = root / "RD-ID-01.json"
            evidence.write_text('{"phase":"running"}\n', encoding="utf-8")
            test["evidence"] = [{
                "path": evidence.name,
                "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
                "kind": "json",
            }]
            errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
            self.assertTrue(any("structured" in error or "bound" in error or "scenario" in error for error in errors))

    def test_integrated_job_passes_reject_generic_observed_state_proofs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "A13-Google"
            receipt = self._materialize_pass_receipt(root)
            for test_id in ("RD-JOB-01", "RD-JOB-02"):
                test = next(item for item in receipt["tests"] if item["id"] == test_id)
                evidence_path = root / test["evidence"][0]["path"]
                proof = json.loads(evidence_path.read_text(encoding="utf-8"))
                proof["scenario"] = {"name": f"issue14:{test_id}"}
                proof["assertions"] = [{
                    "name": f"{test_id}:expected-state",
                    "expected": test["expected"],
                    "observed": test["expected"],
                    "passed": True,
                }]
                proof["measurements"] = {"observed_state": test["expected"]}
                evidence_path.write_text(json.dumps(proof), encoding="utf-8")
                test["evidence"][0]["sha256"] = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
            errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
            self.assertTrue(
                any("scenario contract" in error or "required field" in error or "expected-state" in error for error in errors),
                errors,
            )

    def test_large_screen_slot_requires_measurable_capability_identity(self):
        receipt = self._pass_receipt("Large-screen")
        receipt["device"]["display"] = {"width": 1080, "height": 2400, "density": 420}
        receipt["device"]["screen_capability"] = {"kind": "phone", "minimum_dimension_dp": 411, "source": "adb:wm"}
        errors = matrix.validate_receipt(receipt)
        self.assertTrue(any("large-screen" in error or "screen" in error for error in errors))

    def test_preconditions_require_captured_enum_values_not_operator_reminders(self):
        receipt = receipt_fixture()
        receipt["preconditions"]["install_mode"] = "operator-set-before-run"
        receipt["preconditions"]["screen_state"] = "operator-set-before-run"
        errors = matrix.validate_receipt(receipt)
        self.assertTrue(any("install_mode" in error or "screen_state" in error for error in errors))

    def test_structured_json_evidence_rejects_raw_serial_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "A13-Google"
            receipt = self._materialize_pass_receipt(root)
            evidence = root / "RD-ID-01.json"
            evidence.write_text('{"serial":"raw-device-serial"}\n', encoding="utf-8")
            receipt["tests"][0]["evidence"] = [{
                "path": evidence.name,
                "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
                "kind": "json",
            }]
            errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
            self.assertTrue(any("serial" in error.lower() or "redaction" in error.lower() for error in errors))

    def test_schema_and_runtime_both_reject_uppercase_hashes_and_placeholder_preconditions(self):
        receipt = receipt_fixture()
        receipt["artifact"]["apk"]["sha256"] = "A" * 64
        receipt["preconditions"]["install_mode"] = "operator-set-before-run"
        errors = matrix.validate_receipt(receipt)
        self.assertTrue(any("sha256" in error for error in errors))
        schema = json.loads((ROOT / "docs/android-device-receipt.schema.json").read_text(encoding="utf-8"))
        self.assertIsNone(re.fullmatch(schema["$defs"]["sha256"]["pattern"], "A" * 64))
        precondition_schema = schema["$defs"]["preconditions"]["properties"]["install_mode"]["properties"]["value"]
        self.assertIn("enum", precondition_schema)
        self.assertNotIn("operator-set-before-run", precondition_schema["enum"])

    def test_proof_envelopes_bind_every_required_scenario_to_exact_receipt_device_and_artifact(self):
        mutations = (
            ("test_id", "RD-ID-01"), ("receipt_id", "another-run"),
            ("device.device_id", "another-device"), ("device.identity_sha256", "0" * 64),
            ("artifact.sha256", "0" * 64), ("artifact.identity_sha256", "0" * 64),
            ("started_at", "2026-11-25T00:00:00Z"), ("preconditions_sha256", "0" * 64),
            ("scenario.name", "unrelated-scenario"), ("measurements", {}),
        )
        for test_id in ("RD-MIGRATION-01", "RD-MEMORY-01", "RD-PROCESS-01", "RD-LARGE-01"):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                baseline = self._materialize_pass_receipt(root, "Large-screen")
                self.assertEqual(matrix.validate_receipt(baseline, receipt_root=root, check_evidence=True), [])
                for path, value in mutations:
                    with self.subTest(test_id=test_id, path=path):
                        receipt = copy.deepcopy(baseline)
                        test = next(item for item in receipt["tests"] if item["id"] == test_id)
                        proof = proof_fixture(receipt, test)
                        parent = proof
                        keys = path.split(".")
                        for key in keys[:-1]:
                            parent = parent[key]
                        parent[keys[-1]] = value
                        evidence = root / test["evidence"][0]["path"]
                        evidence.write_text(json.dumps(proof), encoding="utf-8")
                        test["evidence"][0]["sha256"] = matrix.sha256_file(evidence)
                        errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
                        self.assertTrue(any(test_id in error for error in errors), errors)

    def test_scenario_measurements_reject_static_success_flags_and_invalid_lifecycle_observations(self):
        mutations = {
            "RD-MIGRATION-01": {"schema_after": 1, "records_after": 2, "data_after_sha256": "5" * 64},
            "RD-MEMORY-01": {"pressure_event": "passed", "pressure_at": "2026-11-25T00:00:00Z", "ledger_preserved": False},
            "RD-PROCESS-01": {"pid_after": 101, "session_after": "different-session", "recreated_at": "2026-11-25T00:00:00Z"},
            "RD-LARGE-01": {"minimum_dimension_dp": 411, "surfaces": {"messages": True}},
        }
        for test_id, changes in mutations.items():
            receipt = self._pass_receipt("Large-screen")
            test = next(item for item in receipt["tests"] if item["id"] == test_id)
            for field, value in changes.items():
                with self.subTest(test_id=test_id, field=field):
                    proof = proof_fixture(receipt, test)
                    proof["measurements"][field] = value
                    errors = matrix._structured_evidence_errors(json.dumps(proof).encode(), "proof.json", item={"kind": "json"}, test=test, receipt=receipt)
                    self.assertTrue(any(test_id in error for error in errors), errors)
            proof = proof_fixture(receipt, test)
            proof["assertions"][0]["passed"] = False
            self.assertTrue(matrix._structured_evidence_errors(json.dumps(proof).encode(), "proof.json", item={"kind": "json"}, test=test, receipt=receipt))

    def test_large_screen_capability_is_recomputed_not_trusted_and_proof_must_match(self):
        receipt = self._pass_receipt("Large-screen")
        receipt["device"]["display"] = {"width": 1080, "height": 2400, "density": 420}
        self.assertTrue(any("measured" in error for error in matrix.validate_receipt(receipt)))
        self.assertEqual(matrix._screen_capability(1080, 2400, 420)["kind"], "phone")
        self.assertEqual(matrix._screen_capability(1440, 3200, 560)["kind"], "phone")
        receipt = self._pass_receipt("Large-screen")
        test = next(item for item in receipt["tests"] if item["id"] == "RD-LARGE-01")
        proof = proof_fixture(receipt, test)
        proof["capability"]["minimum_dimension_dp"] = 411
        self.assertTrue(matrix._structured_evidence_errors(json.dumps(proof).encode(), "proof.json", item={"kind": "json"}, test=test, receipt=receipt))

    def test_raw_serial_policy_applies_to_json_nested_fields_text_and_actual_serial_tokens(self):
        forbidden = (
            b'{"serial":"raw-device-serial"}', b'{"nested":[{"serial":"raw-device-serial"}]}',
            b'{"\\u0073erial":"raw-device-serial"}', b'serial=raw-device-serial',
            b'ro.serialno=raw-device-serial', b'adb -s raw-device-serial shell getprop',
            b'raw-device-serial\tdevice\n',
        )
        for data in forbidden:
            with self.subTest(data_kind=data[:20]):
                self.assertTrue(matrix._evidence_content_findings(data, "evidence"))
        digest = hashlib.sha256(b"ABCD12345678").hexdigest()
        self.assertTrue(matrix._evidence_content_findings(b"Observed ABCD12345678 in a log.", "evidence", digest))
        self.assertEqual(matrix._evidence_content_findings(b'{"serial_sha256":"aabb","serial_suffix":"1234"}', "evidence"), [])

        embedded_serial = "R58M1234567"
        embedded_digest = hashlib.sha256(embedded_serial.encode("utf-8")).hexdigest()
        for data in (
            b"device-R58M1234567",
            b"prefix-R58M1234567-suffix",
            b'{"note":"prefix-R58M1234567-suffix"}',
            b"device=-R58M1234567/",
        ):
            with self.subTest(embedded=data):
                self.assertTrue(matrix._evidence_content_findings(data, "evidence", embedded_digest))
        escaped = "prefix-" + "".join(f"\\u{ord(char):04x}" for char in embedded_serial) + "-suffix"
        self.assertTrue(matrix._evidence_content_findings(("{\"note\":\"" + escaped + "\"}").encode("ascii"), "evidence", embedded_digest))
        self.assertTrue(matrix._evidence_content_findings(("{\"" + escaped + "\":\"x\"}").encode("ascii"), "evidence", embedded_digest))
        self.assertTrue(matrix._evidence_content_findings(("{\"note\":\"" + escaped + "\",\"note\":\"expected\"}").encode("ascii"), "evidence", embedded_digest))
        safe_minified = (b'{"phase":"running","payload":"' + b"x" * 400 + b'"}')
        self.assertEqual(matrix._evidence_content_findings(safe_minified, "evidence", embedded_digest, embedded_serial[-4:], len(embedded_serial)), [])
        self.assertEqual(matrix._evidence_content_findings(b"safe-token-" + b"z" * 400, "evidence", embedded_digest, embedded_serial[-4:], len(embedded_serial)), [])
        self.assertEqual(matrix._evidence_content_findings(b"safe-token-" + b"z" * 400, "evidence", embedded_digest), [])
        self.assertTrue(
            matrix._evidence_content_findings(b"safe-token-" + b"z" * 4097, "evidence", embedded_digest),
            "oversized untrusted tokens must fail closed",
        )
        for suffix in ("ZZ", embedded_serial[-4:] + "\n"):
            with self.subTest(invalid_or_absent_suffix=suffix):
                self.assertTrue(
                    matrix._evidence_content_findings(
                        f"prefix-{embedded_serial}-safe".encode("ascii"),
                        "evidence",
                        embedded_digest,
                        suffix,
                        len(embedded_serial),
                    )
                )
        safe_long_with_serial_suffix = b"z" * 300 + embedded_serial[-4:].encode("ascii") + b"z" * 300
        self.assertEqual(
            matrix._evidence_content_findings(
                safe_long_with_serial_suffix,
                "evidence",
                embedded_digest,
                embedded_serial[-4:],
                len(embedded_serial),
            ),
            [],
        )
        long_embedded = b"z" * 300 + embedded_serial.encode("ascii") + b"z" * 300
        self.assertTrue(
            matrix._evidence_content_findings(
                long_embedded,
                "evidence",
                embedded_digest,
                embedded_serial[-4:],
                len(embedded_serial),
            )
        )
        hex_serial = "deadbeefcafe"
        hex_digest = hashlib.sha256(hex_serial.encode("ascii")).hexdigest()
        hex_token = "a" * 20 + hex_serial + "b" * 32
        self.assertEqual(len(hex_token), 64)
        self.assertTrue(matrix._evidence_content_findings(hex_token.encode("ascii"), "evidence", hex_digest, hex_serial[-4:], len(hex_serial)))
        long_serial = "R" + "9" * 64
        long_digest = hashlib.sha256(long_serial.encode("utf-8")).hexdigest()
        self.assertTrue(matrix._evidence_content_findings(f"prefix-{long_serial}-suffix".encode("ascii"), "evidence", long_digest))
        very_long_serial = "R" + "8" * 256
        very_long_digest = hashlib.sha256(very_long_serial.encode("utf-8")).hexdigest()
        self.assertTrue(matrix._evidence_content_findings(f"prefix-{very_long_serial}-suffix".encode("ascii"), "evidence", very_long_digest))
        dashed_serial = "R" * 150 + "-" + "S" * 150
        dashed_digest = hashlib.sha256(dashed_serial.encode("utf-8")).hexdigest()
        self.assertTrue(matrix._evidence_content_findings(f"prefix-{dashed_serial}-suffix".encode("ascii"), "evidence", dashed_digest))
        long_dashed_serial = "R" * 300 + "-" + "S" * 300
        long_dashed_digest = hashlib.sha256(long_dashed_serial.encode("utf-8")).hexdigest()
        self.assertTrue(matrix._evidence_content_findings(f"prefix-{long_dashed_serial}-suffix".encode("ascii"), "evidence", long_dashed_digest))
        receipt = receipt_fixture()
        receipt["device"]["serial_sha256"] = embedded_digest
        receipt["device"]["serial_suffix"] = embedded_serial[-4:]
        receipt["device"]["serial_length"] = len(embedded_serial)
        receipt["device"]["device_id"] = "device-R58M1234567"
        self.assertTrue(any("serial" in error.lower() for error in matrix.validate_receipt(receipt)))

    def test_serial_redaction_falls_back_when_declared_length_or_suffix_is_wrong(self):
        raw_serial = "R58M1234567"
        serial_digest = hashlib.sha256(raw_serial.encode("utf-8")).hexdigest()
        declared_length = len(raw_serial) + 1
        receipt = receipt_fixture()
        receipt["device"]["serial_sha256"] = serial_digest
        receipt["device"]["serial_suffix"] = "ZZZZ"
        receipt["device"]["serial_length"] = declared_length
        receipt["device"]["device_id"] = f"device-{raw_serial}"
        errors = matrix.validate_receipt(receipt)
        self.assertTrue(any("serial" in error.lower() for error in errors), errors)

        evidence = f'{{"note":"prefix-{raw_serial}-suffix"}}'.encode("ascii")
        self.assertTrue(
            matrix._evidence_content_findings(
                evidence,
                "evidence.bytes",
                serial_digest,
                raw_serial[-4:],
                declared_length,
            )
        )

    def test_gate_redaction_falls_back_when_declared_serial_suffix_is_wrong(self):
        raw_serial = "R58M1234567"
        receipt_digest = hashlib.sha256(raw_serial.encode("utf-8")).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "A13-Google"
            receipt = self._materialize_pass_receipt(root)
            receipt["device"].update(
                serial_sha256=receipt_digest,
                serial_suffix="ZZZZ",
                serial_length=len(raw_serial),
                device_id=f"device-{raw_serial}",
            )
            for test in receipt["tests"]:
                evidence_path = root / test["evidence"][0]["path"]
                evidence_path.write_text(json.dumps(proof_fixture(receipt, test)), encoding="utf-8")
                test["evidence"][0]["sha256"] = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
            result = matrix.evaluate_gate(
                [receipt],
                matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                receipt_roots=[root],
            )
            self.assertTrue(any("serial" in reason.lower() for reason in result["reasons"]), result)

    def test_gate_redaction_falls_back_when_declared_serial_metadata_is_stale(self):
        raw_serial = "R58M1234WXYZ"
        receipt_digest = hashlib.sha256(raw_serial.encode("utf-8")).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "A13-Google"
            receipt = self._materialize_pass_receipt(root)
            receipt["device"].update(
                serial_sha256=receipt_digest,
                serial_suffix="ZZZZ",
                serial_length=len(raw_serial) + 1,
            )
            for test in receipt["tests"]:
                if test["id"] == "RD-ID-01":
                    continue
                evidence_path = root / test["evidence"][0]["path"]
                evidence_path.write_text(json.dumps(proof_fixture(receipt, test)), encoding="utf-8")
                test["evidence"][0]["sha256"] = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
            test = next(item for item in receipt["tests"] if item["id"] == "RD-ID-01")
            evidence_path = root / "RD-ID-01.log"
            evidence_path.write_text(f"Observed device metadata: {raw_serial}\n", encoding="utf-8")
            test.update(
                status="FAIL",
                observed="The device metadata exposed the assigned serial.",
                reason="Aggregate gate redaction must not trust a stale serial length.",
                failure_class="device",
                evidence=[{
                    "path": evidence_path.name,
                    "sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest(),
                    "kind": "device-metadata",
                }],
                started_at="2026-11-26T00:00:00Z",
                finished_at="2026-11-26T00:01:00Z",
            )
            receipt["aggregate_status"] = "FAIL"
            result = matrix.evaluate_gate(
                [receipt],
                matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                receipt_roots=[root],
            )
            self.assertTrue(any("serial" in reason.lower() for reason in result["reasons"]), result)

    def test_gate_redaction_fallback_covers_lowercase_underscore_and_dotted_tokens(self):
        raw_serial = "abcdefghijkl"
        receipt_digest = hashlib.sha256(raw_serial.encode("utf-8")).hexdigest()
        tokens = (
            f"prefix_{raw_serial}_suffix",
            f"prefix.{raw_serial}.suffix",
            f"prefix-{raw_serial}-suffix",
        )
        for token in tokens:
            with self.subTest(token=token), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "A13-Google"
                receipt = self._materialize_pass_receipt(root)
                receipt["device"].update(
                    serial_sha256=receipt_digest,
                    serial_suffix="ZZZZ",
                    serial_length=len(raw_serial) + 1,
                )
                for test in receipt["tests"]:
                    if test["id"] == "RD-ID-01":
                        continue
                    evidence_path = root / test["evidence"][0]["path"]
                    evidence_path.write_text(json.dumps(proof_fixture(receipt, test)), encoding="utf-8")
                    test["evidence"][0]["sha256"] = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
                test = next(item for item in receipt["tests"] if item["id"] == "RD-ID-01")
                evidence_path = root / "RD-ID-01.log"
                evidence_path.write_text(f"Observed device metadata: {token}\n", encoding="utf-8")
                test.update(
                    status="FAIL",
                    observed="The device metadata exposed the assigned serial.",
                    reason="Aggregate gate redaction must cover serial-shaped tokens independent of stale hints.",
                    failure_class="device",
                    evidence=[{
                        "path": evidence_path.name,
                        "sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest(),
                        "kind": "device-metadata",
                    }],
                    started_at="2026-11-26T00:00:00Z",
                    finished_at="2026-11-26T00:01:00Z",
                )
                receipt["aggregate_status"] = "FAIL"
                result = matrix.evaluate_gate(
                    [receipt],
                    matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                    receipt_roots=[root],
                )
                self.assertTrue(any("serial" in reason.lower() for reason in result["reasons"]), result)

    def test_serial_redaction_fails_closed_before_hashing_an_unbounded_token(self):
        raw_serial = "R58M1234567"
        serial_digest = hashlib.sha256(raw_serial.encode("utf-8")).hexdigest()
        with patch.object(matrix.hashlib, "sha256", side_effect=AssertionError("unbounded serial scan")):
            self.assertTrue(matrix._serial_digest_matches("z" * 100_000, serial_digest))

    def test_public_record_and_validate_paths_fail_closed_when_serial_digest_cannot_verify_evidence(self):
        raw_serial = "R58M1234567"
        wrong_digest = hashlib.sha256(b"not-the-device-serial").hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt_path = root / "receipt.json"
            receipt = receipt_fixture()
            receipt["device"].update(
                serial_sha256=wrong_digest,
                serial_suffix=raw_serial[-4:],
                serial_length=len(raw_serial),
            )
            receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
            evidence = root / "device-metadata.txt"
            evidence.write_text(f"Observed {raw_serial} in the device metadata.\n", encoding="utf-8")
            original = receipt_path.read_text(encoding="utf-8")
            with self.assertRaisesRegex(matrix.HarnessError, "serial|redaction") as raised:
                matrix.record_test(
                    receipt_path,
                    "RD-ID-01",
                    status="FAIL",
                    observed="The device metadata was exposed.",
                    reason="The diagnostic evidence contains an unredacted serial.",
                    failure_class="device",
                    evidence_paths=[evidence],
                    evidence_kinds=["device-metadata"],
                )
            self.assertNotIn(raw_serial, str(raised.exception))
            self.assertEqual(receipt_path.read_text(encoding="utf-8"), original)

            receipt["tests"][0].update(
                status="FAIL",
                observed="The device metadata was exposed.",
                reason="The diagnostic evidence contains an unredacted serial.",
                failure_class="device",
                evidence=[{
                    "path": evidence.name,
                    "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
                    "kind": "device-metadata",
                }],
                started_at="2026-11-26T00:00:00Z",
                finished_at="2026-11-26T00:01:00Z",
                redaction_checked=True,
            )
            receipt["aggregate_status"] = "FAIL"
            errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
            self.assertTrue(any("serial" in error.lower() or "redaction" in error.lower() for error in errors), errors)

    def test_unverifiable_serial_diagnostics_use_a_safe_placeholder(self):
        raw_serial = "R58M1234567"
        wrong_digest = hashlib.sha256(b"not-the-device-serial").hexdigest()
        diagnostic = f"device_id contains {raw_serial}"
        rendered = matrix._redact_serial_diagnostic(
            diagnostic,
            wrong_digest,
            raw_serial[-4:],
            len(raw_serial),
        )
        self.assertNotIn(raw_serial, rendered)
        self.assertIn("<unknown-serial>", rendered)

    def test_validate_receipt_never_echoes_serial_when_structural_diagnostics_cannot_verify_it(self):
        raw_serial = "R58M1234567"
        receipt = receipt_fixture()
        receipt["device"].update(
            serial_sha256=hashlib.sha256(b"not-the-device-serial").hexdigest(),
            serial_suffix=raw_serial[-4:],
            serial_length=len(raw_serial),
            model=raw_serial + "\n",
        )
        errors = matrix.validate_receipt(receipt)
        rendered = "\n".join(errors)
        self.assertTrue(errors)
        self.assertNotIn(raw_serial, rendered)
        self.assertIn("<unknown-serial>", rendered)

    def test_public_identity_paths_do_not_echo_serial_with_malformed_or_missing_serial_metadata(self):
        raw_serial = "R58M1234567"
        metadata_variants = (
            ("malformed", {"serial_sha256": "not-a-sha256", "serial_suffix": "", "serial_length": 0}),
            ("missing", {"serial_sha256": None, "serial_suffix": None, "serial_length": None}),
        )
        for label, metadata in metadata_variants:
            with self.subTest(metadata=label):
                receipt = receipt_fixture()
                receipt["device"]["model"] = raw_serial + "\n"
                receipt["device"].update(metadata)
                errors = matrix.validate_receipt(receipt)
                rendered = "\n".join(errors)
                self.assertTrue(errors)
                self.assertNotIn(raw_serial, rendered)
                self.assertIn("<unknown-serial>", rendered)

                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    receipt_path = root / "receipt.json"
                    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
                    evidence = root / "device-metadata.txt"
                    evidence.write_text("safe device metadata\n", encoding="utf-8")
                    original = receipt_path.read_text(encoding="utf-8")
                    with self.assertRaises(matrix.HarnessError) as raised:
                        matrix.record_test(
                            receipt_path,
                            "RD-ID-01",
                            status="FAIL",
                            observed="The identity metadata was rejected.",
                            reason="The receipt contains malformed identity metadata.",
                            failure_class="device",
                            evidence_paths=[evidence],
                            evidence_kinds=["device-metadata"],
                        )
                    self.assertNotIn(raw_serial, str(raised.exception))
                    self.assertIn("<unknown-serial>", str(raised.exception))
                    self.assertEqual(receipt_path.read_text(encoding="utf-8"), original)

    def test_public_paths_fail_closed_for_utf16_and_non_utf8_evidence(self):
        raw_serial = "R58M1234567"
        serial_digest = hashlib.sha256(raw_serial.encode("utf-8")).hexdigest()
        evidence_variants = (
            ("utf-16le", ("Observed " + raw_serial + "\n").encode("utf-16-le")),
            ("non-utf8", b"Observed " + raw_serial.encode("ascii") + b"\xff\n"),
        )
        for label, data in evidence_variants:
            with self.subTest(encoding=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                evidence = root / "device-metadata.bin"
                evidence.write_bytes(data)
                evidence_item = {
                    "path": evidence.name,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "kind": "device-metadata",
                }

                receipt = receipt_fixture()
                receipt["device"].update(
                    serial_sha256=serial_digest,
                    serial_suffix=raw_serial[-4:],
                    serial_length=len(raw_serial),
                )
                receipt["tests"][0].update(
                    status="FAIL",
                    observed="The device metadata was rejected.",
                    reason="The evidence encoding cannot be safely verified.",
                    failure_class="device",
                    evidence=[evidence_item],
                    started_at="2026-11-26T00:00:00Z",
                    finished_at="2026-11-26T00:01:00Z",
                    redaction_checked=True,
                )
                receipt["aggregate_status"] = "FAIL"
                errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
                rendered = "\n".join(errors)
                self.assertTrue(errors, label)
                self.assertNotIn(raw_serial, rendered)
                self.assertTrue(any("decod" in error.lower() or "encoding" in error.lower() for error in errors), errors)

                receipt_path = root / "receipt.json"
                record_receipt = receipt_fixture()
                record_receipt["device"].update(
                    serial_sha256=serial_digest,
                    serial_suffix=raw_serial[-4:],
                    serial_length=len(raw_serial),
                )
                receipt_path.write_text(json.dumps(record_receipt), encoding="utf-8")
                original = receipt_path.read_text(encoding="utf-8")
                with self.assertRaisesRegex(matrix.HarnessError, "redaction|decod|encoding") as raised:
                    matrix.record_test(
                        receipt_path,
                        "RD-ID-01",
                        status="FAIL",
                        observed="The device metadata was rejected.",
                        reason="The evidence encoding cannot be safely verified.",
                        failure_class="device",
                        evidence_paths=[evidence],
                        evidence_kinds=["device-metadata"],
                    )
                self.assertNotIn(raw_serial, str(raised.exception))
                self.assertEqual(receipt_path.read_text(encoding="utf-8"), original)

    def test_public_paths_accept_valid_binary_png_and_jpeg_screenshot_evidence(self):
        cases = (
            ("png", _png_1x1()),
            ("jpeg", _jpeg_1x1()),
        )
        for label, data in cases:
            with self.subTest(kind=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                evidence = root / f"{label}.bin"
                evidence.write_bytes(data)
                receipt = receipt_fixture()
                test = next(item for item in receipt["tests"] if item["id"] == "RD-WEB-01")
                test.update(
                    status="FAIL",
                    observed="The screenshot evidence was captured.",
                    reason="The screenshot is a permitted binary evidence artifact.",
                    failure_class="webview",
                    evidence=[{
                        "path": evidence.name,
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "kind": "screenshot",
                    }],
                    started_at="2026-11-26T00:00:00Z",
                    finished_at="2026-11-26T00:01:00Z",
                )
                receipt["aggregate_status"] = "FAIL"
                self.assertEqual(matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True), [])

                receipt_path = root / "receipt.json"
                receipt_path.write_text(json.dumps(receipt_fixture()), encoding="utf-8")
                updated = matrix.record_test(
                    receipt_path,
                    "RD-WEB-01",
                    status="FAIL",
                    observed="The screenshot evidence was captured.",
                    reason="The screenshot is a permitted binary evidence artifact.",
                    failure_class="webview",
                    evidence_paths=[evidence],
                    evidence_kinds=["screenshot"],
                )
                recorded = next(item for item in updated["tests"] if item["id"] == "RD-WEB-01")
                self.assertEqual(recorded["evidence"][0]["kind"], "screenshot")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            evidence = root / "invalid.bin"
            evidence.write_bytes(b"not-an-image")
            receipt = receipt_fixture()
            test = next(item for item in receipt["tests"] if item["id"] == "RD-WEB-01")
            test.update(
                status="FAIL",
                observed="The screenshot evidence was rejected.",
                reason="The screenshot bytes are not a permitted image format.",
                failure_class="webview",
                evidence=[{
                    "path": evidence.name,
                    "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
                    "kind": "screenshot",
                }],
                started_at="2026-11-26T00:00:00Z",
                finished_at="2026-11-26T00:01:00Z",
            )
            receipt["aggregate_status"] = "FAIL"
            errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
            self.assertTrue(any("PNG" in error or "JPEG" in error or "screenshot" in error.lower() for error in errors), errors)

    def test_public_screenshot_paths_reject_serial_in_unknown_binary_metadata_with_stale_hints(self):
        raw_serial = "R58M1234567"
        serial_digest = hashlib.sha256(raw_serial.encode("utf-8")).hexdigest()
        cases = (
            (
                "png",
                _png_1x1_with_chunks([(b"vpAg", b"\x00prefix-" + raw_serial.encode("ascii") + b"-suffix\x00")]),
            ),
            (
                "jpeg",
                _jpeg_1x1_with_app(b"EXIF\x00prefix-" + raw_serial.encode("ascii") + b"-suffix\x00"),
            ),
        )
        for label, data in cases:
            with self.subTest(kind=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                evidence = root / f"{label}.bin"
                evidence.write_bytes(data)
                receipt = receipt_fixture()
                receipt["device"].update(
                    serial_sha256=serial_digest,
                    serial_suffix="ZZZZ",
                    serial_length=len(raw_serial) + 1,
                )
                test = next(item for item in receipt["tests"] if item["id"] == "RD-WEB-01")
                test.update(
                    status="FAIL",
                    observed="The screenshot evidence exposed the device serial.",
                    reason="Unknown image metadata must still be covered by redaction checks.",
                    failure_class="webview",
                    evidence=[{
                        "path": evidence.name,
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "kind": "screenshot",
                    }],
                    started_at="2026-11-26T00:00:00Z",
                    finished_at="2026-11-26T00:01:00Z",
                )
                receipt["aggregate_status"] = "FAIL"
                errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
                rendered = "\n".join(errors)
                self.assertTrue(errors, label)
                self.assertNotIn(raw_serial, rendered)
                self.assertTrue(any("redaction" in error.lower() or "serial" in error.lower() for error in errors), errors)

                receipt_path = root / "receipt.json"
                record_receipt = receipt_fixture()
                record_receipt["device"].update(
                    serial_sha256=serial_digest,
                    serial_suffix="ZZZZ",
                    serial_length=len(raw_serial) + 1,
                )
                receipt_path.write_text(json.dumps(record_receipt), encoding="utf-8")
                original = receipt_path.read_text(encoding="utf-8")
                with self.assertRaisesRegex(matrix.HarnessError, "redaction|serial"):
                    matrix.record_test(
                        receipt_path,
                        "RD-WEB-01",
                        status="FAIL",
                        observed="The screenshot evidence exposed the device serial.",
                        reason="Unknown image metadata must still be covered by redaction checks.",
                        failure_class="webview",
                        evidence_paths=[evidence],
                        evidence_kinds=["screenshot"],
                    )
                self.assertEqual(receipt_path.read_text(encoding="utf-8"), original)

    def test_public_jpeg_screenshot_paths_reject_lowercase_serial_like_metadata_with_stale_digest(self):
        raw_serial = "abc.defghijkl"
        data = _jpeg_1x1_with_app(b"COM\x00prefix-" + raw_serial.encode("ascii") + b"-suffix\x00")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            evidence = root / "jpeg.bin"
            evidence.write_bytes(data)
            receipt = receipt_fixture()
            receipt["device"].update(serial_sha256="0" * 64, serial_suffix="STALE", serial_length=9)
            test = next(item for item in receipt["tests"] if item["id"] == "RD-WEB-01")
            test.update(
                status="FAIL",
                observed="The screenshot evidence exposed a serial-like token.",
                reason="JPEG metadata must be covered by public redaction checks.",
                failure_class="webview",
                evidence=[{
                    "path": evidence.name,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "kind": "screenshot",
                }],
                started_at="2026-11-26T00:00:00Z",
                finished_at="2026-11-26T00:01:00Z",
            )
            receipt["aggregate_status"] = "FAIL"
            errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
            rendered = "\n".join(errors)
            self.assertTrue(errors)
            self.assertNotIn(raw_serial, rendered)
            self.assertTrue(any("redaction" in error.lower() or "serial" in error.lower() for error in errors), errors)

    def test_public_screenshot_paths_reject_utf16_serial_in_unknown_binary_metadata(self):
        raw_serial = "R58M1234567"
        serial_digest = hashlib.sha256(raw_serial.encode("utf-8")).hexdigest()
        encoded_text = f"prefix-{raw_serial}-suffix"
        cases = (
            ("png", _png_1x1_with_chunks([(b"vpAg", b"\x00" + encoded_text.encode("utf-16-le") + b"\x00")])),
            ("jpeg", _jpeg_1x1_with_app(b"EXIF\x00" + encoded_text.encode("utf-16-le") + b"\x00")),
        )
        for label, data in cases:
            with self.subTest(kind=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                evidence = root / f"{label}.bin"
                evidence.write_bytes(data)
                receipt = receipt_fixture()
                receipt["device"].update(
                    serial_sha256=serial_digest,
                    serial_suffix="ZZZZ",
                    serial_length=len(raw_serial) + 1,
                )
                test = next(item for item in receipt["tests"] if item["id"] == "RD-WEB-01")
                test.update(
                    status="FAIL",
                    observed="The screenshot evidence exposed the device serial.",
                    reason="Known UTF-16 metadata encodings must remain covered by redaction checks.",
                    failure_class="webview",
                    evidence=[{
                        "path": evidence.name,
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "kind": "screenshot",
                    }],
                    started_at="2026-11-26T00:00:00Z",
                    finished_at="2026-11-26T00:01:00Z",
                )
                receipt["aggregate_status"] = "FAIL"
                errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
                rendered = "\n".join(errors)
                self.assertTrue(errors, label)
                self.assertNotIn(raw_serial, rendered)
                self.assertTrue(any("redaction" in error.lower() or "serial" in error.lower() for error in errors), errors)

                receipt_path = root / "receipt.json"
                record_receipt = receipt_fixture()
                record_receipt["device"].update(
                    serial_sha256=serial_digest,
                    serial_suffix="ZZZZ",
                    serial_length=len(raw_serial) + 1,
                )
                receipt_path.write_text(json.dumps(record_receipt), encoding="utf-8")
                original = receipt_path.read_text(encoding="utf-8")
                with self.assertRaisesRegex(matrix.HarnessError, "redaction|serial"):
                    matrix.record_test(
                        receipt_path,
                        "RD-WEB-01",
                        status="FAIL",
                        observed="The screenshot evidence exposed the device serial.",
                        reason="Known UTF-16 metadata encodings must remain covered by redaction checks.",
                        failure_class="webview",
                        evidence_paths=[evidence],
                        evidence_kinds=["screenshot"],
                    )
                self.assertEqual(receipt_path.read_text(encoding="utf-8"), original)

    def test_screenshot_redaction_scans_png_metadata_and_archive_bytes(self):
        raw_serial = "R58M1234567"
        serial_digest = hashlib.sha256(raw_serial.encode("utf-8")).hexdigest()
        data = _png_1x1_with_text(
            f"serial={raw_serial}; Authorization: Bearer diagnostic-secret-123".encode("ascii")
        )
        findings = matrix._evidence_content_findings(
            data,
            "evidence.bytes",
            serial_digest,
            raw_serial[-4:],
            len(raw_serial),
            kind="screenshot",
        )
        self.assertTrue(findings)
        rendered = "\n".join(findings)
        self.assertNotIn(raw_serial, rendered)
        self.assertTrue(any("redaction" in finding.lower() for finding in findings), findings)

    def test_screenshot_scans_and_rejects_compressed_png_text_metadata(self):
        raw_serial = "R58M1234567"
        serial_digest = hashlib.sha256(raw_serial.encode("utf-8")).hexdigest()
        compressed_serial = zlib.compress(f"serial={raw_serial}".encode("ascii"))
        valid_cases = (
            _png_1x1_with_chunks([(b"zTXt", b"Comment\x00\x00" + compressed_serial)]),
            _png_1x1_with_chunks([(b"iTXt", b"Comment\x00\x01\x00\x00\x00" + compressed_serial)]),
        )
        for data in valid_cases:
            findings = matrix._evidence_content_findings(
                data,
                "evidence.bytes",
                serial_digest,
                raw_serial[-4:],
                len(raw_serial),
                kind="screenshot",
            )
            self.assertTrue(any("redaction" in finding.lower() for finding in findings), findings)

        oversized = zlib.compress(b"x" * (matrix._MAX_JSON_INPUT_BYTES + 1))
        malformed_cases = (
            ("zTXt compression method", _png_1x1_with_chunks([(b"zTXt", b"Comment\x00\x01" + compressed_serial)])),
            ("zTXt trailing bytes", _png_1x1_with_chunks([(b"zTXt", b"Comment\x00\x00" + compressed_serial + b"trailing")])),
            ("iTXt compression flag", _png_1x1_with_chunks([(b"iTXt", b"Comment\x00\x02\x00\x00\x00" + compressed_serial)])),
            ("iTXt trailing bytes", _png_1x1_with_chunks([(b"iTXt", b"Comment\x00\x01\x00\x00\x00" + compressed_serial + b"trailing")])),
            ("zTXt decompressed budget", _png_1x1_with_chunks([(b"zTXt", b"Comment\x00\x00" + oversized)])),
        )
        for label, data in malformed_cases:
            with self.subTest(metadata=label):
                findings = matrix._evidence_content_findings(data, "evidence.bytes", kind="screenshot")
                self.assertTrue(
                    any("metadata" in finding.lower() or "compressed" in finding.lower() for finding in findings),
                    findings,
                )

    def test_public_screenshot_path_rejects_aggregate_compressed_metadata_expansion(self):
        expanded = b"x" * (matrix._MAX_JSON_INPUT_BYTES // 2 + 1)
        compressed = zlib.compress(expanded)
        data = _png_1x1_with_chunks([
            (b"zTXt", b"Comment\x00\x00" + compressed),
            (b"zTXt", b"Comment2\x00\x00" + compressed),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            evidence = root / "expanded-metadata.png"
            evidence.write_bytes(data)
            receipt = receipt_fixture()
            test = next(item for item in receipt["tests"] if item["id"] == "RD-WEB-01")
            test.update(
                status="FAIL",
                observed="The screenshot metadata expansion was rejected.",
                reason="Compressed textual metadata must remain within one aggregate expansion budget.",
                failure_class="webview",
                evidence=[{
                    "path": evidence.name,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "kind": "screenshot",
                }],
                started_at="2026-11-26T00:00:00Z",
                finished_at="2026-11-26T00:01:00Z",
            )
            receipt["aggregate_status"] = "FAIL"
            errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
            self.assertTrue(
                any("aggregate" in error.lower() and "metadata" in error.lower() for error in errors),
                errors,
            )

    def test_public_screenshot_path_rejects_compressed_metadata_apng_and_jpeg_budget(self):
        raw_serial = "R58M1234567"
        compressed_serial = zlib.compress(f"serial={raw_serial}".encode("ascii"))
        cases = (
            (
                "compressed-serial",
                _png_1x1_with_chunks([(b"zTXt", b"Comment\x00\x00" + compressed_serial)]),
                "redaction",
                True,
            ),
            (
                "trailing-ztxt",
                _png_1x1_with_chunks([(b"zTXt", b"Comment\x00\x00" + zlib.compress(b"safe") + b"trailing")]),
                "metadata",
                False,
            ),
            (
                "apng",
                _png_1x1_with_chunks([(b"acTL", struct.pack(">II", 1, 0))]),
                "apng",
                False,
            ),
            (
                "large-jpeg",
                _jpeg_1x1(width=8193, height=8193),
                "decoded",
                False,
            ),
        )
        for label, data, expected, contains_serial in cases:
            with self.subTest(screenshot=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                evidence = root / f"{label}.bin"
                evidence.write_bytes(data)
                receipt = receipt_fixture()
                if contains_serial:
                    receipt["device"].update(
                        serial_sha256=hashlib.sha256(raw_serial.encode("utf-8")).hexdigest(),
                        serial_suffix=raw_serial[-4:],
                        serial_length=len(raw_serial),
                    )
                test = next(item for item in receipt["tests"] if item["id"] == "RD-WEB-01")
                test.update(
                    status="FAIL",
                    observed="The screenshot evidence was rejected by a bounded public path.",
                    reason="The screenshot contract did not accept the evidence.",
                    failure_class="webview",
                    evidence=[{
                        "path": evidence.name,
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "kind": "screenshot",
                    }],
                    started_at="2026-11-26T00:00:00Z",
                    finished_at="2026-11-26T00:01:00Z",
                )
                receipt["aggregate_status"] = "FAIL"
                errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
                self.assertTrue(any(expected in error.lower() for error in errors), errors)

    def test_screenshot_rejects_apng_animation_chunks(self):
        data = _png_1x1_with_chunks([(b"acTL", struct.pack(">II", 1, 0))])
        findings = matrix._evidence_content_findings(data, "evidence.apng", kind="screenshot")
        self.assertTrue(any("apng" in finding.lower() or "animation" in finding.lower() for finding in findings), findings)

    def test_screenshot_rejects_jpeg_dimensions_over_decoded_pixel_budget(self):
        data = _jpeg_1x1(width=8193, height=8193)
        findings = matrix._evidence_content_findings(data, "evidence.large.jpg", kind="screenshot")
        self.assertTrue(any("decoded" in finding.lower() or "pixel" in finding.lower() for finding in findings), findings)

    def test_screenshot_rejects_jpeg_oversized_frame_before_later_frame(self):
        small_frame = b"\xff\xc0" + struct.pack(">H", 11) + b"\x08\x00\x01\x00\x01\x01\x01\x11\x00"
        data = _jpeg_1x1(width=8193, height=8193).replace(b"\xff\xda", small_frame + b"\xff\xda", 1)
        findings = matrix._evidence_content_findings(data, "evidence.multiframe.jpg", kind="screenshot")
        self.assertTrue(any("decoded" in finding.lower() or "pixel" in finding.lower() or "frame" in finding.lower() for finding in findings), findings)

    def test_screenshot_rejects_repeated_jpeg_baseline_frame_headers(self):
        small_frame = b"\xff\xc0" + struct.pack(">H", 11) + b"\x08\x00\x01\x00\x01\x01\x01\x11\x00"
        data = _jpeg_1x1().replace(b"\xff\xda", small_frame + b"\xff\xda", 1)
        findings = matrix._evidence_content_findings(data, "evidence.repeated-frame.jpg", kind="screenshot")
        self.assertTrue(any("multiple" in finding.lower() or "repeated" in finding.lower() or "frame" in finding.lower() for finding in findings), findings)

    def test_screenshot_validation_rejects_invalid_png_inflate_and_jpeg_entropy(self):
        invalid_png = _png_1x1(b"not-a-zlib-stream")
        png_findings = matrix._evidence_content_findings(invalid_png, "png", kind="screenshot")
        self.assertTrue(any("PNG" in finding or "inflate" in finding or "zlib" in finding for finding in png_findings), png_findings)

        invalid_jpeg = _jpeg_1x1(b"\x00")
        jpeg_findings = matrix._evidence_content_findings(invalid_jpeg, "jpeg", kind="screenshot")
        self.assertTrue(any("JPEG" in finding or "entropy" in finding or "Huffman" in finding for finding in jpeg_findings), jpeg_findings)

    def test_public_paths_reject_truncated_image_screenshot_evidence(self):
        cases = (
            ("png", _png_1x1()[:-1]),
            ("jpeg", _jpeg_1x1()[:-1]),
            ("png-empty-idat", _png_1x1(b"")),
            ("jpeg-empty-scan", _jpeg_1x1(b"")),
        )
        for label, data in cases:
            with self.subTest(kind=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                evidence = root / f"{label}.bin"
                evidence.write_bytes(data)
                receipt = receipt_fixture()
                test = next(item for item in receipt["tests"] if item["id"] == "RD-WEB-01")
                test.update(
                    status="FAIL",
                    observed="The truncated screenshot was rejected.",
                    reason="The screenshot does not contain a complete bounded image.",
                    failure_class="webview",
                    evidence=[{
                        "path": evidence.name,
                        "sha256": hashlib.sha256(data).hexdigest(),
                        "kind": "screenshot",
                    }],
                    started_at="2026-11-26T00:00:00Z",
                    finished_at="2026-11-26T00:01:00Z",
                )
                receipt["aggregate_status"] = "FAIL"
                errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
                self.assertTrue(any("screenshot" in error.lower() or "truncated" in error.lower() for error in errors), errors)

                receipt_path = root / "receipt.json"
                receipt_path.write_text(json.dumps(receipt_fixture()), encoding="utf-8")
                with self.assertRaisesRegex(matrix.HarnessError, "screenshot|truncated"):
                    matrix.record_test(
                        receipt_path,
                        "RD-WEB-01",
                        status="FAIL",
                        observed="The truncated screenshot was rejected.",
                        reason="The screenshot does not contain a complete bounded image.",
                        failure_class="webview",
                        evidence_paths=[evidence],
                        evidence_kinds=["screenshot"],
                    )
                self.assertEqual(json.loads(receipt_path.read_text(encoding="utf-8"))["aggregate_status"], "NOT RUN")

    def test_validate_receipt_rejects_deep_nested_python_receipts_without_recursion_error(self):
        receipt = receipt_fixture()
        nested = "leaf"
        for _ in range(matrix._MAX_JSON_DEPTH + 2):
            nested = {"nested": nested}
        receipt["nested"] = nested
        errors = matrix.validate_receipt(receipt)
        self.assertTrue(errors)
        self.assertTrue(any("nesting" in error.lower() or "depth" in error.lower() for error in errors), errors)

    def test_record_and_load_paths_reject_bounded_json_depth_without_recursion_error(self):
        nested = "{}"
        for _ in range(matrix._MAX_JSON_DEPTH + 2):
            nested = "{\"nested\":" + nested + "}"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deep_path = root / "deep.json"
            deep_path.write_text(nested, encoding="utf-8")
            with self.assertRaises(matrix.HarnessError) as raised:
                matrix.load_json(deep_path)
            self.assertNotIsInstance(raised.exception, RecursionError)
            self.assertIn("depth", str(raised.exception).lower())

            receipt_path = root / "receipt.json"
            receipt_path.write_text(json.dumps(receipt_fixture()), encoding="utf-8")
            evidence = root / "proof.json"
            evidence.write_text(nested, encoding="utf-8")
            with self.assertRaises(matrix.HarnessError) as raised:
                matrix.record_test(
                    receipt_path,
                    "RD-ID-01",
                    status="FAIL",
                    observed="Deep evidence was rejected.",
                    reason="The evidence is too deeply nested.",
                    failure_class="operator",
                    evidence_paths=[evidence],
                    evidence_kinds=["device-metadata"],
                )
            self.assertNotIsInstance(raised.exception, RecursionError)
            self.assertIn("depth", str(raised.exception).lower())

            structured_receipt = receipt_fixture()
            structured_test = structured_receipt["tests"][0]
            structured_test.update(
                status="FAIL",
                observed="Deep evidence was rejected.",
                reason="The evidence is too deeply nested.",
                failure_class="operator",
                evidence=[{
                    "path": evidence.name,
                    "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
                    "kind": "json",
                }],
                started_at="2026-11-26T00:00:00Z",
                finished_at="2026-11-26T00:01:00Z",
            )
            structured_receipt["aggregate_status"] = "FAIL"
            errors = matrix.validate_receipt(structured_receipt, receipt_root=root, check_evidence=True)
            self.assertTrue(errors)
            self.assertTrue(any("depth" in error.lower() for error in errors), errors)

    def test_load_and_record_paths_reject_oversized_json_inputs(self):
        payload = b'{"payload":"' + b"x" * matrix._MAX_JSON_INPUT_BYTES + b'"}'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            oversized = root / "oversized.json"
            oversized.write_bytes(payload)
            with self.assertRaisesRegex(matrix.HarnessError, "bounded"):
                matrix.load_json(oversized)

            receipt_path = root / "receipt.json"
            receipt_path.write_text(json.dumps(receipt_fixture()), encoding="utf-8")
            with self.assertRaisesRegex(matrix.HarnessError, "bounded|redaction"):
                matrix.record_test(
                    receipt_path,
                    "RD-ID-01",
                    status="FAIL",
                    observed="Oversized evidence was rejected.",
                    reason="The evidence exceeds the bounded parser input.",
                    failure_class="operator",
                    evidence_paths=[oversized],
                    evidence_kinds=["device-metadata"],
                )

    def test_validate_receipt_redacts_raw_serial_from_structural_diagnostics(self):
        raw_serial = "R58M1234567"
        receipt = receipt_fixture()
        receipt["device"].update(
            serial_sha256=hashlib.sha256(raw_serial.encode("utf-8")).hexdigest(),
            serial_suffix="ZZZZ",
            serial_length=len(raw_serial) + 1,
        )
        receipt["device"][raw_serial] = "leaked-value"
        errors = matrix.validate_receipt(receipt)
        rendered = "\n".join(errors)
        self.assertTrue(errors)
        self.assertNotIn(raw_serial, rendered)
        self.assertIn("<redacted-serial>", rendered)

    def test_validate_receipt_redacts_raw_serial_from_structured_proof_diagnostics(self):
        raw_serial = "R58M1234567"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = self._materialize_pass_receipt(root)
            receipt["device"].update(
                serial_sha256=hashlib.sha256(raw_serial.encode("utf-8")).hexdigest(),
                serial_suffix="ZZZZ",
                serial_length=len(raw_serial) + 1,
            )
            identity_sha256 = matrix._device_identity_digest(receipt["device"])
            target = receipt["tests"][0]
            for test in receipt["tests"]:
                evidence_path = root / test["evidence"][0]["path"]
                proof = json.loads(evidence_path.read_text(encoding="utf-8"))
                proof["device"]["serial_sha256"] = receipt["device"]["serial_sha256"]
                proof["device"]["identity_sha256"] = identity_sha256
                if test is target:
                    proof[raw_serial] = "leaked-value"
                evidence_path.write_text(json.dumps(proof), encoding="utf-8")
                test["evidence"][0]["sha256"] = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
            errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
            rendered = "\n".join(errors)
            self.assertTrue(errors)
            self.assertNotIn(raw_serial, rendered)
            self.assertIn("<redacted-serial>", rendered)

    def test_raw_serial_diagnostics_never_echo_serial_in_json_key_or_capture_error(self):
        raw_serial = "R58M1234567"
        serial_digest = hashlib.sha256(raw_serial.encode("utf-8")).hexdigest()
        findings = matrix._evidence_content_findings(
            json.dumps({raw_serial: "present"}).encode("utf-8"),
            "evidence.bytes",
            serial_digest,
            raw_serial[-4:],
            len(raw_serial) + 1,
        )
        self.assertTrue(findings)
        self.assertNotIn(raw_serial, "\\n".join(findings))

        with patch.object(matrix, "list_adb_devices", return_value=[{"serial": "other-device", "state": "device"}]), self.assertRaises(matrix.BlockedError) as raised:
            matrix.capture_receipt(
                artifact=artifact_fixture(),
                output=Path(tempfile.mkdtemp()) / "receipt.json",
                slot_id="A13-Google",
                serial=raw_serial,
                adb="adb",
                operator_id="operator",
                authorization_ref="auth-record",
                backend_id="controlled",
            )
        self.assertNotIn(raw_serial, str(raised.exception))

    def test_public_validate_record_and_gate_reject_nine_character_alphabetic_serial(self):
        raw_serial = "Abcdefghi"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "A13-Google"
            receipt = self._materialize_pass_receipt(root)
            receipt["receipt_id"] = raw_serial
            receipt["device"]["device_id"] = raw_serial
            receipt["tests"][0]["reason"] = raw_serial
            errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
            rendered = "\n".join(errors)
            self.assertTrue(errors)
            self.assertNotIn(raw_serial, rendered)

            record_path = Path(tmp) / "record.json"
            record_path.write_text(json.dumps(receipt), encoding="utf-8")
            with self.assertRaises(matrix.HarnessError) as raised:
                matrix.record_test(
                    record_path,
                    "RD-ID-01",
                    status="FAIL",
                    observed="The stale metadata receipt was rejected.",
                    reason="Public serial redaction must cover alphabetic serials.",
                    failure_class="device",
                    evidence_paths=[],
                    evidence_kinds=[],
                )
            self.assertNotIn(raw_serial, str(raised.exception))

            gate = matrix.evaluate_gate(
                [receipt],
                matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                receipt_roots=[root],
                expected_artifact=artifact_fixture(),
                expected_run_id="12345",
            )
            self.assertEqual(gate["status"], "BLOCKED")
            self.assertFalse(gate["eligible"])
            self.assertNotIn(raw_serial, json.dumps(gate))

    def test_public_validate_record_and_gate_reject_uppercase_separator_serial(self):
        raw_serial = "ABCD-EFGHIJKL"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "A13-Google"
            receipt = self._materialize_pass_receipt(root)
            receipt["device"]["device_id"] = raw_serial
            receipt["tests"][0]["reason"] = raw_serial
            evidence = receipt["tests"][0]["evidence"][0]
            old_evidence_path = root / evidence["path"]
            new_evidence_path = root / f"{raw_serial}.log"
            old_evidence_path.rename(new_evidence_path)
            evidence["path"] = new_evidence_path.name
            errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
            rendered = "\n".join(errors)
            self.assertTrue(errors)
            self.assertNotIn(raw_serial, rendered)

            record_path = Path(tmp) / "record.json"
            record_path.write_text(json.dumps(receipt), encoding="utf-8")
            with self.assertRaises(matrix.HarnessError) as raised:
                matrix.record_test(
                    record_path,
                    "RD-ID-01",
                    status="FAIL",
                    observed="The separator-form identity was rejected.",
                    reason="Public serial redaction must cover uppercase separator forms.",
                    failure_class="device",
                    evidence_paths=[],
                    evidence_kinds=[],
                )
            self.assertNotIn(raw_serial, str(raised.exception))

            gate = matrix.evaluate_gate(
                [receipt],
                matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                receipt_roots=[root],
                expected_artifact=artifact_fixture(),
                expected_run_id="12345",
            )
            self.assertEqual(gate["status"], "BLOCKED")
            self.assertNotIn(raw_serial, json.dumps(gate))

    def test_capture_redacts_untrusted_successful_getprop_abi_in_blocked_error(self):
        raw_abi = "Abcdefgh1"
        getprop = "\n".join(
            (
                "[ro.product.cpu.abilist]: [" + raw_abi + "]",
                "[ro.build.version.sdk]: [33]",
                "[ro.product.manufacturer]: [Google]",
            )
        )
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(matrix, "list_adb_devices", return_value=[{"serial": "R58M1234567", "state": "device"}]), \
                 patch.object(matrix, "_run_adb", return_value=getprop):
                with self.assertRaises(matrix.BlockedError) as raised:
                    matrix.capture_receipt(
                        artifact=artifact_fixture(),
                        output=Path(tmp) / "receipt.json",
                        slot_id="A13-Google",
                        serial="R58M1234567",
                        adb="adb",
                        operator_id="operator",
                        authorization_ref="auth-record",
                        backend_id="controlled",
                    )
        self.assertNotIn(raw_abi, str(raised.exception))
        self.assertIn("<unknown-serial>", str(raised.exception))

    def test_capture_bounds_and_sanitizes_untrusted_sdk_values(self):
        for raw_sdk in ("123456789", "9" * 4096, "abcdef123"):
            getprop = "\n".join(
                (
                    "[ro.product.cpu.abilist]: [arm64-v8a]",
                    f"[ro.build.version.sdk]: [{raw_sdk}]",
                    "[ro.product.manufacturer]: [Google]",
                )
            )
            with self.subTest(raw_sdk=raw_sdk), tempfile.TemporaryDirectory() as tmp:
                with patch.object(matrix, "list_adb_devices", return_value=[{"serial": "R58M1234567", "state": "device"}]), \
                     patch.object(matrix, "_run_adb", return_value=getprop):
                    with self.assertRaises(matrix.BlockedError) as raised:
                        matrix.capture_receipt(
                            artifact=artifact_fixture(),
                            output=Path(tmp) / "receipt.json",
                            slot_id="A13-Google",
                            serial="R58M1234567",
                            adb="adb",
                            operator_id="operator",
                            authorization_ref="auth-record",
                            backend_id="controlled",
                        )
                self.assertNotIn(raw_sdk, str(raised.exception))
                self.assertNotIn("ValueError", str(raised.exception))

    def test_capture_redacts_structured_getprop_abi_and_slot_oem_errors(self):
        cases = (
            ("A13-Google", "foo-Abcdefghi-bar", "Google"),
            ("A14-Samsung", "arm64-v8a", "foo-Abcdefghi-bar"),
            ("A14-Samsung", "arm64-v8a", "Bearer api-key-secret"),
        )
        for slot_id, abi, manufacturer in cases:
            with self.subTest(slot_id=slot_id, abi=abi, manufacturer=manufacturer), tempfile.TemporaryDirectory() as tmp:
                getprop = "\n".join(
                    (
                        f"[ro.product.cpu.abilist]: [{abi}]",
                        "[ro.build.version.sdk]: [33]",
                        f"[ro.product.manufacturer]: [{manufacturer}]",
                    )
                )
                with patch.object(matrix, "list_adb_devices", return_value=[{"serial": "R58M1234567", "state": "device"}]), \
                     patch.object(matrix, "_run_adb", return_value=getprop):
                    with self.assertRaises(matrix.BlockedError) as raised:
                        matrix.capture_receipt(
                            artifact=artifact_fixture(),
                            output=Path(tmp) / "receipt.json",
                            slot_id=slot_id,
                            serial="R58M1234567",
                            adb="adb",
                            operator_id="operator",
                            authorization_ref="auth-record",
                            backend_id="controlled",
                        )
                message = str(raised.exception)
                self.assertNotIn("Abcdefghi", message)
                self.assertNotIn("foo-Abcdefghi-bar", message)
                self.assertNotIn("Bearer api-key-secret", message)
                self.assertTrue("<unknown-serial>" in message or "<redacted-secret>" in message, message)

    def test_load_json_rejects_duplicate_keys_in_receipt_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "duplicate.json"
            raw_serial = "R58M1234567"
            path.write_text(f'{{"device_id":"device-{raw_serial}","device_id":"safe-device"}}\n', encoding="utf-8")
            with self.assertRaises(matrix.HarnessError) as raised:
                matrix.load_json(path)
            self.assertNotIn(raw_serial, str(raised.exception))

    def test_list_adb_devices_suppresses_serial_bearing_daemon_failure_output(self):
        raw_serial = "R58M1234567"
        completed = type(
            "Completed",
            (),
            {
                "returncode": 1,
                "stdout": f"List of devices attached\n{raw_serial}\tdevice\n",
                "stderr": f"adb server failed while inspecting {raw_serial}",
            },
        )()
        with patch.object(matrix, "_run_bounded_subprocess", return_value=(completed.returncode, completed.stdout, completed.stderr)):
            with self.assertRaises(matrix.BlockedError) as raised:
                matrix.list_adb_devices("adb")
        self.assertNotIn(raw_serial, str(raised.exception))
        self.assertIn("daemon diagnostics suppressed", str(raised.exception))

    def test_run_adb_failure_redacts_casefolded_transformed_and_other_serials(self):
        selected = "ABCDEFGHIJKL"
        casefolded = selected.lower()
        transformed = "-".join(selected)
        other = "ZYXWVUTSRQPO"
        other_transformed = "-".join(other)
        other_lower = other.lower()
        dotted = "1234.5678.9012"
        numeric_hyphenated = "1234-5678-9012"
        hyphenated = "abcd-efgh-ijklm"
        completed = type(
            "Completed",
            (),
            {
                "returncode": 1,
                "stdout": "",
                "stderr": f"failed for {casefolded} via {transformed}; other={other}; transformed={other_transformed}; lower={other_lower}; dotted={dotted}; numeric_hyphenated={numeric_hyphenated}; hyphenated={hyphenated}",
            },
        )()
        with patch.object(matrix, "_run_bounded_subprocess", return_value=(completed.returncode, completed.stdout, completed.stderr)), \
             patch.object(matrix, "list_adb_devices", return_value=[{"serial": selected, "state": "device"}]), \
             tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(matrix.BlockedError) as raised:
                matrix.capture_receipt(
                    artifact=artifact_fixture(),
                    output=Path(tmp) / "receipt.json",
                    slot_id="A13-Google",
                    serial=selected,
                    adb="adb",
                    operator_id="operator",
                    authorization_ref="auth-record",
                    backend_id="controlled",
                )
        rendered = str(raised.exception)
        for secret in (selected, casefolded, transformed, other, other_transformed, other_lower, dotted, numeric_hyphenated, hyphenated):
            self.assertNotIn(secret, rendered)
        self.assertIn("<unknown-serial>", rendered)

    def test_run_adb_failure_redacts_mixed_case_serial_with_one_digit(self):
        raw_serial = "Abcdefgh1"
        completed = type("Completed", (), {"returncode": 1, "stdout": "", "stderr": f"failed for {raw_serial}"})()
        with patch.object(matrix, "_run_bounded_subprocess", return_value=(completed.returncode, completed.stdout, completed.stderr)):
            with self.assertRaises(matrix.BlockedError) as raised:
                matrix._run_adb("adb", "serial", "shell", "getprop")
        self.assertNotIn(raw_serial, str(raised.exception))
        self.assertIn("<unknown-serial>", str(raised.exception))

    def test_parse_webview_requires_fallback_for_package_only_output(self):
        with self.assertRaises(matrix.BlockedError):
            matrix._parse_webview("com.android.webview")
        self.assertEqual(
            matrix._parse_webview("com.android.webview version 123.0.6312.80"),
            {"package": "com.android.webview", "version": "123.0.6312.80", "provider": "com.android.webview"},
        )

    def test_record_rejects_unbound_proof_without_overwriting_the_receipt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt_path = root / "receipt.json"
            original = json.dumps(receipt_fixture())
            receipt_path.write_text(original, encoding="utf-8")
            evidence = root / "unbound.json"
            evidence.write_text('{"passed":true}', encoding="utf-8")
            with self.assertRaisesRegex(matrix.HarnessError, "structured"):
                matrix.record_test(receipt_path, "RD-ID-01", status="PASS", observed=matrix.TEST_CONTRACT["RD-ID-01"]["expected"],
                                   reason="Claimed result", failure_class=None, evidence_paths=[evidence])
            self.assertEqual(receipt_path.read_text(encoding="utf-8"), original)

    def test_display_parsers_use_the_effective_override_measurements(self):
        self.assertEqual(matrix._parse_display("Physical size: 2400x3200\nOverride size: 1080x2400\n"), (1080, 2400))
        self.assertEqual(matrix._parse_density("Physical density: 320\nOverride density: 420\n"), 420)

    def test_harness_has_no_device_mutation_commands(self):
        source = (ROOT / "scripts/android_device_matrix.py").read_text(encoding="utf-8")
        self.assertNotIn('"install"', source)
        self.assertNotIn('"settings", "put"', source)
        self.assertNotIn("package_verifier_enable", source)
        self.assertNotIn('"pm", "grant"', source)

    def test_gate_checks_evidence_files_and_hashes(self):
        with tempfile.TemporaryDirectory() as tmp:
            artifact = artifact_fixture()
            matrix_data = matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH)
            receipts = []
            roots = []
            for slot in (item for item in matrix.REQUIRED_SLOTS if item["required"]):
                slot_root = Path(tmp) / "clean" / slot["slot_id"]
                receipts.append(self._materialize_pass_receipt(slot_root, slot["slot_id"]))
                roots.append(slot_root)
            clean_gate = matrix.evaluate_gate(
                receipts,
                matrix_data,
                receipt_roots=roots,
                expected_artifact=artifact,
                expected_run_id="12345",
            )
            self.assertEqual(clean_gate["status"], "PASS")
            self.assertTrue(clean_gate["eligible"])
            evidence = roots[0] / "RD-ID-01.log"
            evidence.write_text("tampered hardware evidence\n", encoding="utf-8")
            tampered = matrix.evaluate_gate(
                receipts,
                matrix_data,
                receipt_roots=roots,
                expected_artifact=artifact,
                expected_run_id="12345",
            )
            self.assertEqual(tampered["status"], "BLOCKED")
            self.assertFalse(tampered["eligible"])
            self.assertFalse(any("expected artifact" in reason or "run identity" in reason for reason in tampered["reasons"]), tampered)
            self.assertTrue(any("evidence" in reason.lower() or "hash" in reason.lower() for reason in tampered["reasons"]), tampered)
            evidence.unlink()
            missing = matrix.evaluate_gate(
                receipts,
                matrix_data,
                receipt_roots=roots,
                expected_artifact=artifact,
                expected_run_id="12345",
            )
            self.assertEqual(missing["status"], "BLOCKED")
            self.assertTrue(any("does not exist" in reason or "evidence" in reason.lower() for reason in missing["reasons"]), missing)

    def test_gate_cli_bounds_receipt_directory_before_loading_every_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "receipts"
            root.mkdir()
            artifact_path = root / "artifact.json"
            artifact_path.write_text(json.dumps(artifact_fixture()), encoding="utf-8")
            for index in range(matrix._MAX_GATE_RECEIPTS + 8):
                (root / f"{index:03d}.json").write_text("{}", encoding="utf-8")
            real_load_json = matrix.load_json
            loaded_receipts = []

            def spy_load_json(path):
                if Path(path).resolve() == matrix.DEFAULT_MATRIX_PATH.resolve():
                    return real_load_json(path)
                if Path(path).resolve() == artifact_path.resolve():
                    return artifact_fixture()
                loaded_receipts.append(Path(path))
                return {}

            with patch.object(matrix, "load_json", side_effect=spy_load_json):
                result = matrix.main(
                    [
                        "gate",
                        "--receipts-dir",
                        str(root),
                        "--artifact-manifest",
                        str(artifact_path),
                        "--expected-run-id",
                        "12345",
                        "--matrix",
                        str(matrix.DEFAULT_MATRIX_PATH),
                    ]
                )
            self.assertEqual(result, matrix.EXIT_BLOCKED)
            self.assertLessEqual(len(loaded_receipts), matrix._MAX_GATE_RECEIPTS)

    def test_gate_shares_serial_and_evidence_budgets_across_duplicate_receipts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first_root = root / "first"
            second_root = root / "second"
            first = self._materialize_pass_receipt(first_root)
            second = self._materialize_pass_receipt(second_root)
            serial_budget_type = matrix._SerialScanBudget
            evidence_budget_type = matrix._EvidenceScanBudget
            serial_instances = []
            evidence_instances = []

            class SpySerialBudget(serial_budget_type):
                def __init__(self, *args, **kwargs):
                    serial_instances.append(self)
                    super().__init__(*args, **kwargs)

            class SpyEvidenceBudget(evidence_budget_type):
                def __init__(self, *args, **kwargs):
                    evidence_instances.append(self)
                    super().__init__(*args, **kwargs)

            with patch.object(matrix, "_SerialScanBudget", SpySerialBudget), patch.object(matrix, "_EvidenceScanBudget", SpyEvidenceBudget):
                result = matrix.evaluate_gate([first, second], matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH), receipt_roots=[first_root, second_root])
            self.assertEqual(result["status"], "BLOCKED")
            self.assertEqual(len(serial_instances), 1)
            self.assertEqual(len(evidence_instances), 1)

    def test_gate_rejects_mixed_artifact_identity_across_required_slots(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipts = []
            roots = []
            for index, slot in enumerate(item for item in matrix.REQUIRED_SLOTS if item["required"]):
                slot_root = root / slot["slot_id"]
                artifact = artifact_fixture()
                if index == 3:
                    artifact["apk"]["sha256"] = "9" * 64
                receipts.append(self._materialize_pass_receipt(slot_root, slot["slot_id"], artifact))
                roots.append(slot_root)
            result = matrix.evaluate_gate(receipts, matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH), receipt_roots=roots)
            self.assertEqual(result["status"], "BLOCKED")
            self.assertFalse(result["eligible"])
            self.assertTrue(any("artifact identity" in reason for reason in result["reasons"]))

    def test_standalone_capture_and_gate_require_canonical_actions_artifact_identity(self):
        artifact = artifact_fixture()
        artifact["build"]["repository"] = "OtherOwner/other-repo"
        artifact["build"]["workflow"] = "Other workflow"
        artifact["build"]["artifact_name"] = "other"
        artifact["apk"]["filename"] = "other.apk"
        self.assertTrue(matrix.validate_artifact(artifact) == [])
        self.assertTrue(matrix.validate_release_artifact(artifact))
        output = Path(tempfile.mkdtemp()) / "receipt.json"
        with patch.object(matrix, "list_adb_devices", return_value=[]):
            with self.assertRaises(matrix.HarnessError):
                matrix.capture_receipt(
                    artifact=artifact,
                    output=output,
                    slot_id="A13-Google",
                    serial=None,
                    adb="adb",
                    operator_id="operator",
                    authorization_ref="auth-record",
                    backend_id="controlled",
                )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "A13-Google"
            receipt = self._materialize_pass_receipt(root)
            receipt["artifact"] = artifact
            result = matrix.evaluate_gate([receipt], matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH), receipt_roots=[root])
            self.assertEqual(result["status"], "BLOCKED")
            self.assertFalse(result["eligible"])

    def test_public_receipt_validation_enforces_release_artifact_and_assigned_slot_identity(self):
        matrix_data = matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH)
        foreign_artifact = receipt_fixture()
        foreign_artifact["artifact"]["build"].update(
            repository="OtherOwner/other-repo",
            workflow="Other workflow",
            artifact_name="other",
        )
        foreign_artifact["artifact"]["apk"]["filename"] = "other.apk"
        errors = matrix.validate_receipt(foreign_artifact, matrix_data)
        self.assertTrue(any("repository" in error or "workflow" in error or "filename" in error for error in errors), errors)

        mismatched_slot = receipt_fixture()
        mismatched_slot["device"].update(
            api_level=34,
            oem="Samsung",
            manufacturer="Samsung",
            android_release="14",
            build_fingerprint="samsung/test/test:14/2026/1234567:user/release-keys",
        )
        errors = matrix.validate_receipt(mismatched_slot, matrix_data)
        self.assertTrue(any("slot" in error.lower() or "matrix" in error.lower() for error in errors), errors)

    def test_release_validator_accepts_published_canonical_apk_filename(self):
        artifact = artifact_fixture()
        artifact["apk"]["filename"] = "Hermes-Android.apk"
        self.assertEqual(matrix.validate_release_artifact(artifact), [])

    def test_gate_accepts_required_slots_only_with_one_artifact_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipts = []
            roots = []
            for slot in (item for item in matrix.REQUIRED_SLOTS if item["required"]):
                slot_root = root / slot["slot_id"]
                receipts.append(self._materialize_pass_receipt(slot_root, slot["slot_id"]))
                roots.append(slot_root)
            result = matrix.evaluate_gate(
                receipts,
                matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                receipt_roots=roots,
                expected_artifact=artifact_fixture(),
                expected_run_id="12345",
            )
            self.assertEqual(result["status"], "PASS")
            self.assertTrue(result["eligible"])

    def test_gate_accepts_canonical_apk_filename_and_long_actions_run_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = artifact_fixture()
            artifact["apk"]["filename"] = "hermes-android-0.1.2-12345.apk"
            artifact["build"]["run_id"] = "123456789"
            receipts = []
            roots = []
            for slot in (item for item in matrix.REQUIRED_SLOTS if item["required"]):
                slot_root = root / slot["slot_id"]
                receipts.append(self._materialize_pass_receipt(slot_root, slot["slot_id"], artifact=artifact))
                roots.append(slot_root)
            result = matrix.evaluate_gate(
                receipts,
                matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                receipt_roots=roots,
                expected_artifact=artifact,
                expected_run_id="123456789",
            )
            self.assertEqual(result["status"], "PASS")
            self.assertTrue(result["eligible"])

    def test_receipt_serial_scan_exempts_only_canonical_artifact_filename_and_run_id(self):
        raw_serial = "123456789"
        actual_serial = "ABCDEF123"
        receipt = receipt_fixture()
        receipt["artifact"]["apk"]["filename"] = f"hermes-android-{raw_serial}.apk"
        receipt["artifact"]["build"]["run_id"] = raw_serial
        receipt["device"].update(
            serial_sha256=hashlib.sha256(actual_serial.encode("utf-8")).hexdigest(),
            serial_suffix=actual_serial[-4:],
            serial_length=len(actual_serial),
        )
        receipt["receipt_id"] = f"A13-Google-{receipt['device']['serial_sha256'][:12]}-20261126T000000Z"
        self.assertEqual(matrix.validate_receipt(receipt), [])
        receipt["tests"][0]["reason"] = raw_serial
        errors = matrix.validate_receipt(receipt)
        self.assertTrue(errors)
        self.assertNotIn(raw_serial, "\n".join(errors))
        nested = json.dumps({"nested": {"artifact": {"filename": f"hermes-android-{raw_serial}.apk"}}}).encode("utf-8")
        nested_findings = matrix._evidence_content_findings(
            nested,
            "RD-ID-01.evidence.bytes",
            receipt["device"]["serial_sha256"],
            receipt["device"]["serial_suffix"],
            receipt["device"]["serial_length"],
            kind="json",
        )
        self.assertTrue(nested_findings)
        self.assertNotIn(raw_serial, "\n".join(nested_findings))

    def test_record_cli_redacts_invalid_test_status_and_failure_class_values(self):
        cases = (
            ("--test-id", "R58M1234567", "RD-ID-01", "PASS"),
            ("--status", "R58M1234567", "RD-ID-01", "PASS"),
            ("--failure-class", "R58M1234567", "RD-ID-01", "FAIL"),
        )
        for option, raw_value, test_id, status in cases:
            argv = [
                "record", "--receipt", "missing-receipt.json", "--test-id", test_id,
                "--status", status, "--observed", "observed", "--reason", "reason",
            ]
            if option == "--test-id":
                argv[argv.index(option) + 1] = raw_value
            elif option == "--status":
                argv[argv.index(option) + 1] = raw_value
            else:
                argv.extend(["--failure-class", raw_value])
            stderr = io.StringIO()
            with self.subTest(option=option), patch("sys.stderr", stderr):
                exit_code = matrix.main(argv)
            self.assertEqual(exit_code, matrix.EXIT_FAIL)
            self.assertNotIn(raw_value, stderr.getvalue())
        stderr = io.StringIO()
        with patch("sys.stderr", stderr):
            exit_code = matrix.main([
                "artifact-manifest", "--apk", "candidate.apk", "--output", "artifact.json",
                "--application-id", "io.github.hkhaobin.hermeswebui", "--version-name", "0.1.2",
                "--version-code", "R58M1234567", "--signer-sha256", "b" * 64,
                "--build-run-id", "12345", "--head-sha", "c" * 40, "--runtime-version", "runtime-test",
                "--runtime-sha256", "d" * 64, "--runtime-source-commit", "e" * 40,
                "--payload-id", "runtime-test-0123456789ab-webui-0123456789abcdef", "--webui-revision", "f" * 40,
                "--repository", "ExampleOwner/example-repo",
            ])
        self.assertEqual(exit_code, matrix.EXIT_USAGE)
        self.assertNotIn("R58M1234567", stderr.getvalue())

    def test_capture_unknown_slot_redacts_caller_supplied_slot_id(self):
        raw_slot = "R58M1234567"
        getprop = "\n".join(
            (
                "[ro.product.cpu.abilist]: [arm64-v8a]",
                "[ro.build.version.sdk]: [33]",
                "[ro.product.manufacturer]: [Google]",
            )
        )
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(matrix, "list_adb_devices", return_value=[{"serial": "R58M1234567", "state": "device"}]), \
                 patch.object(matrix, "_run_adb", return_value=getprop):
                with self.assertRaises(matrix.HarnessError) as raised:
                    matrix.capture_receipt(
                        artifact=artifact_fixture(),
                        output=Path(tmp) / "receipt.json",
                        slot_id=raw_slot,
                        serial="R58M1234567",
                        adb="adb",
                        operator_id="operator",
                        authorization_ref="auth-record",
                        backend_id="controlled",
                    )
        self.assertNotIn(raw_slot, str(raised.exception))
        self.assertIn("<unknown-serial>", str(raised.exception))

    def test_gate_requires_matching_expected_artifact_and_run_identity_and_renders_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = artifact_fixture()
            receipts = []
            roots = []
            for slot in (item for item in matrix.REQUIRED_SLOTS if item["required"]):
                slot_root = root / slot["slot_id"]
                receipts.append(self._materialize_pass_receipt(slot_root, slot["slot_id"], artifact=artifact))
                roots.append(slot_root)
            expected = copy.deepcopy(artifact)
            expected["build"]["run_id"] = "99999"
            stale = matrix.evaluate_gate(
                receipts,
                matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                receipt_roots=roots,
                expected_artifact=expected,
                expected_run_id="99999",
            )
            self.assertEqual(stale["status"], "BLOCKED")
            self.assertFalse(stale["eligible"])
            self.assertTrue(any("expected artifact" in reason or "run identity" in reason for reason in stale["reasons"]), stale)

            matching = matrix.evaluate_gate(
                receipts,
                matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                receipt_roots=roots,
                expected_artifact=artifact,
                expected_run_id="12345",
            )
            self.assertEqual(matching["status"], "PASS")
            self.assertTrue(matching["eligible"])
            self.assertEqual(matching["artifact"]["build"]["run_id"], "12345")
            self.assertEqual(matching["expected_run_id"], "12345")

            missing = matrix.evaluate_gate(receipts, matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH), receipt_roots=roots)
            self.assertEqual(missing["status"], "BLOCKED")
            self.assertFalse(missing["eligible"])
            self.assertTrue(any("expected artifact" in reason for reason in missing["reasons"]), missing)

    def test_gate_omits_invalid_expected_artifact_from_public_output(self):
        invalid = artifact_fixture()
        invalid["build"]["repository"] = "Bearer api-key-secret"
        invalid["runtime"]["version"] = "raw-R58M1234567"
        result = matrix.evaluate_gate(
            [],
            matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
            receipt_roots=[],
            expected_artifact=invalid,
            expected_run_id="12345",
        )
        rendered = json.dumps(result)
        self.assertIsNone(result["artifact"])
        self.assertNotIn("Bearer api-key-secret", rendered)
        self.assertNotIn("raw-R58M1234567", rendered)
        self.assertTrue(any("expected artifact" in reason for reason in result["reasons"]), result)

    def test_gate_omits_schema_valid_but_unsafe_expected_artifact_identity(self):
        for unsafe_version in ("Bearer api-key-secret", "Abcdefghi"):
            with self.subTest(unsafe_version=unsafe_version):
                unsafe = artifact_fixture()
                unsafe["runtime"]["version"] = unsafe_version
                result = matrix.evaluate_gate(
                    [],
                    matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                    receipt_roots=[],
                    expected_artifact=unsafe,
                    expected_run_id="12345",
                )
                rendered = json.dumps(result)
                self.assertIsNone(result["artifact"])
                self.assertNotIn(unsafe_version, rendered)
                self.assertTrue(any("expected artifact" in reason for reason in result["reasons"]), result)

    def test_gate_omits_invalid_expected_run_identity_from_public_output(self):
        secret_run_id = "Bearer api-key-secret"
        result = matrix.evaluate_gate(
            [],
            matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
            receipt_roots=[],
            expected_artifact=artifact_fixture(),
            expected_run_id=secret_run_id,
        )
        rendered = json.dumps(result)
        self.assertIsNone(result["expected_run_id"])
        self.assertNotIn(secret_run_id, rendered)
        self.assertTrue(any("expected run identity" in reason for reason in result["reasons"]), result)

    def test_gate_rejects_manufacturer_oem_and_slot_identity_tuple_mismatches(self):
        cases = {
            "manufacturer": {"manufacturer": "Google"},
            "release": {"android_release": "13"},
            "fingerprint": {"build_fingerprint": "google/test/test:14/2026/1234567:user/release-keys"},
        }
        for case, device_updates in cases.items():
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                receipts = []
                roots = []
                for slot in (item for item in matrix.REQUIRED_SLOTS if item["required"]):
                    slot_root = root / slot["slot_id"]
                    updates = device_updates if slot["slot_id"] == "A14-Samsung" else None
                    receipts.append(self._materialize_pass_receipt(slot_root, slot["slot_id"], device_updates=updates))
                    roots.append(slot_root)
                result = matrix.evaluate_gate(receipts, matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH), receipt_roots=roots)
                self.assertEqual(result["status"], "BLOCKED")
                self.assertFalse(result["eligible"])
                self.assertTrue(any(case in reason or "identity" in reason for reason in result["reasons"]), result)

    def test_gate_rejects_any_wildcard_identity_for_required_large_screen(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipts = []
            roots = []
            for slot in (item for item in matrix.REQUIRED_SLOTS if item["required"]):
                slot_root = root / slot["slot_id"]
                updates = None
                if slot["slot_id"] == "Large-screen":
                    updates = {
                        "device_id": "any",
                        "manufacturer": "any",
                        "oem": "any",
                        "build_fingerprint": "any/pixel/pixel8:13/2026/1234567:user/release-keys",
                    }
                receipts.append(self._materialize_pass_receipt(slot_root, slot["slot_id"], device_updates=updates))
                roots.append(slot_root)
            result = matrix.evaluate_gate(receipts, matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH), receipt_roots=roots)
            self.assertEqual(result["status"], "BLOCKED")
            self.assertFalse(result["eligible"])
            self.assertTrue(any("wildcard" in reason or "concrete" in reason or "identity" in reason for reason in result["reasons"]), result)

    def test_gate_rejects_embedded_wildcard_identity_for_required_large_screen(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipts = []
            roots = []
            for slot in (item for item in matrix.REQUIRED_SLOTS if item["required"]):
                slot_root = root / slot["slot_id"]
                updates = {"device_id": "any.device"} if slot["slot_id"] == "Large-screen" else None
                receipts.append(self._materialize_pass_receipt(slot_root, slot["slot_id"], device_updates=updates))
                roots.append(slot_root)
            result = matrix.evaluate_gate(receipts, matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH), receipt_roots=roots)
            self.assertEqual(result["status"], "BLOCKED")
            self.assertFalse(result["eligible"])
            self.assertTrue(any("identity" in reason or "concrete" in reason for reason in result["reasons"]), result)

    def test_identity_validation_rejects_malformed_fingerprint_and_deviceidle_oem_policy(self):
        for fingerprint in (
            "not-a-fingerprint",
            "google/pixel/pixel8:13/2026/1234567",
            "google/pixel/pixel8:13/2026/1234567::/release-keys",
        ):
            malformed = receipt_fixture()
            malformed["device"]["build_fingerprint"] = fingerprint
            self.assertTrue(any("fingerprint" in error for error in matrix.validate_receipt(malformed)))

        deviceidle = receipt_fixture()
        deviceidle["device"]["battery"]["oem_policy_evidence"]["evidence"] = "reported-by-deviceidle"
        self.assertTrue(any("OEM policy" in error or "device-idle" in error for error in matrix.validate_receipt(deviceidle)))

        unicode_deviceidle = receipt_fixture()
        unicode_deviceidle["device"]["battery"]["oem_policy_evidence"]["evidence"] = "reported-by-device\u00a0idle"
        self.assertTrue(any("OEM policy" in error or "device-idle" in error for error in matrix.validate_receipt(unicode_deviceidle)))

        operator_asserted = receipt_fixture()
        operator_asserted["device"]["battery"]["oem_policy_evidence"]["source"] = "adb:oem-policy:operator"
        self.assertTrue(any("OEM policy" in error for error in matrix.validate_receipt(operator_asserted)))

        unknown_source = receipt_fixture()
        unknown_source["device"]["battery"]["oem_policy_evidence"]["source"] = "adb:oem-policy:unknown"
        self.assertTrue(any("OEM policy" in error for error in matrix.validate_receipt(unknown_source)))

        for forbidden_source in (
            "adb:oem-policy:Unknown",
            "adb:oem-policy:Operator",
            "adb:oem-policy:Device-Idle",
            "adb:oem-policy:DEVICEIDLE",
            "adb:oem-policy:vendor-deviceidle",
            "adb:oem-policy:vendor-device-idle",
        ):
            with self.subTest(forbidden_source=forbidden_source):
                forbidden = receipt_fixture()
                forbidden["device"]["battery"]["oem_policy_evidence"]["source"] = forbidden_source
                self.assertTrue(any("OEM policy" in error for error in matrix.validate_receipt(forbidden)))

        for valid_source in (
            "adb:oem-policy:vendor-settings",
            "adb:oem-policy:vendor-operator-tag",
            "adb:oem-policy:vendor-unknown-tag",
        ):
            with self.subTest(valid_source=valid_source):
                valid = receipt_fixture()
                valid["device"]["battery"]["oem_policy_evidence"]["source"] = valid_source
                self.assertFalse(any("OEM policy" in error for error in matrix.validate_receipt(valid)), matrix.validate_receipt(valid))

        unsupported_provenance = receipt_fixture()
        unsupported_provenance["device"]["battery"]["optimization_evidence"] = "operator-asserted"
        self.assertTrue(any("optimization provenance" in error for error in matrix.validate_receipt(unsupported_provenance)))

        contradictory_optimization = receipt_fixture()
        contradictory_optimization["device"]["battery"]["optimization_evidence"] = "reported-by-deviceidle"
        self.assertTrue(any("whitelist absence" in error for error in matrix.validate_receipt(contradictory_optimization)))

        malformed_optimization = receipt_fixture()
        malformed_optimization["device"]["battery"]["optimization"] = []
        self.assertTrue(matrix.validate_receipt(malformed_optimization))

        mismatched_provenance = receipt_fixture()
        mismatched_provenance["preconditions"]["battery_optimization"]["evidence"] = "reported-by-deviceidle"
        self.assertTrue(any("optimization provenance" in error for error in matrix.validate_receipt(mismatched_provenance)))

        false_manufacturer = receipt_fixture()
        false_manufacturer["device"].update(
            manufacturer="NotSamsung",
            oem="Samsung",
            api_level=34,
            android_release="14",
            build_fingerprint="samsung/test/device:14/2026/1234567:user/release-keys",
        )
        self.assertTrue(any("manufacturer/OEM" in error for error in matrix.validate_receipt(false_manufacturer)))

        mismatched_dotted = receipt_fixture()
        mismatched_dotted["device"]["android_release"] = "13.0.1"
        mismatched_dotted["device"]["build_fingerprint"] = "google/pixel/pixel8:13.0.2/2026/1234567:user/release-keys"
        self.assertTrue(any("release" in error or "fingerprint" in error for error in matrix.validate_receipt(mismatched_dotted)))

    def test_identity_validation_rejects_giant_numeric_release_without_traceback(self):
        giant = "1" * 5000
        for field, value in (
            ("android_release", giant),
            ("build_fingerprint", f"google/pixel/pixel8:13/{giant}/2026/1234567:user/release-keys"),
        ):
            with self.subTest(field=field):
                malformed = receipt_fixture()
                malformed["device"][field] = value
                errors = matrix.validate_receipt(malformed)
                self.assertTrue(errors)
                self.assertNotIn(giant, "\n".join(errors))

    def test_identity_validation_compares_unknown_vendor_labels_case_insensitively(self):
        receipt = receipt_fixture()
        receipt["device"].update(
            manufacturer="OnePlus",
            oem="OnePlus",
            build_fingerprint="oneplus/phone/device:13/2026/1234567:user/release-keys",
        )
        self.assertFalse(any("identity" in error or "fingerprint" in error for error in matrix.validate_receipt(receipt)), matrix.validate_receipt(receipt))

    def test_identity_validation_accepts_compatible_dotted_release_components(self):
        receipt = receipt_fixture()
        receipt["device"]["android_release"] = "13.0.1"
        receipt["device"]["build_fingerprint"] = "google/pixel/pixel8:13.0.1/2026/1234567:user/release-keys"
        self.assertFalse(any("identity" in error or "fingerprint" in error for error in matrix.validate_receipt(receipt)), matrix.validate_receipt(receipt))

    def test_optional_failures_are_reported_without_blocking_required_release_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipts = []
            roots = []
            for slot in (item for item in matrix.REQUIRED_SLOTS if item["required"]):
                slot_root = root / slot["slot_id"]
                receipts.append(self._materialize_pass_receipt(slot_root, slot["slot_id"]))
                roots.append(slot_root)
            optional_root = root / "OEM-stress"
            optional = self._materialize_pass_receipt(optional_root, "OEM-stress")
            failed = optional["tests"][0]
            failed.update(
                status="FAIL",
                observed="Observed optional OEM stress failure.",
                reason="Optional OEM stress scenario did not meet its observation.",
                failure_class="oem",
            )
            proof_path = optional_root / failed["evidence"][0]["path"]
            failure_evidence = {"failure_class": "oem", "message": failed["reason"]}
            proof_path.write_text(json.dumps(failure_evidence), encoding="utf-8")
            failed["evidence"][0]["sha256"] = hashlib.sha256(proof_path.read_bytes()).hexdigest()
            optional["aggregate_status"] = "FAIL"
            self.assertEqual(matrix.validate_receipt(optional), [])
            receipts.append(optional)
            roots.append(optional_root)

            result = matrix.evaluate_gate(
                receipts,
                matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                receipt_roots=roots,
                expected_artifact=artifact_fixture(),
                expected_run_id="12345",
            )

            self.assertEqual(result["status"], "PASS")
            self.assertTrue(result["eligible"])
            self.assertEqual(result["optional_failures"][0]["slot_id"], "OEM-stress")
            self.assertEqual(result["optional_failures"][0]["status"], "FAIL")

    def test_optional_identity_mismatch_does_not_block_required_release_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            expected_artifact = artifact_fixture()
            receipts = []
            roots = []
            for slot in (item for item in matrix.REQUIRED_SLOTS if item["required"]):
                slot_root = root / slot["slot_id"]
                receipts.append(self._materialize_pass_receipt(slot_root, slot["slot_id"], artifact=expected_artifact))
                roots.append(slot_root)
            optional_artifact = copy.deepcopy(expected_artifact)
            optional_artifact["build"]["run_id"] = "99999"
            optional_root = root / "OEM-stress"
            receipts.append(self._materialize_pass_receipt(optional_root, "OEM-stress", artifact=optional_artifact))
            roots.append(optional_root)
            result = matrix.evaluate_gate(
                receipts,
                matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                receipt_roots=roots,
                expected_artifact=expected_artifact,
                expected_run_id="12345",
            )
            self.assertEqual(result["status"], "PASS")
            self.assertTrue(result["eligible"])
            self.assertEqual(result["reasons"], [])
            self.assertEqual(result["optional_failures"][0]["slot_id"], "OEM-stress")
            self.assertEqual(result["optional_failures"][0]["status"], "BLOCKED")
            self.assertTrue(any("identity" in reason for reason in result["optional_failures"][0]["reasons"]))

    def test_record_test_scans_evidence_bytes_before_setting_redaction_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt_path = root / "receipt.json"
            receipt_path.write_text(json.dumps(receipt_fixture()), encoding="utf-8")
            evidence = root / "logcat.txt"
            evidence.write_text("Authorization: Bearer secret-value\n", encoding="utf-8")
            with self.assertRaisesRegex(matrix.HarnessError, "redaction"):
                matrix.record_test(
                    receipt_path,
                    "RD-ID-01",
                    status="PASS",
                    observed="Evidence was collected.",
                    reason="Evidence was collected.",
                    failure_class=None,
                    evidence_paths=[evidence],
                )
            self.assertEqual(json.loads(receipt_path.read_text(encoding="utf-8"))["aggregate_status"], "NOT RUN")

    def test_public_evidence_limits_reserve_before_read_for_validation_and_record(self):
        data = b"x" * 32
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            evidence = root / "evidence.log"
            evidence.write_bytes(data)
            receipt = receipt_fixture()
            test = receipt["tests"][0]
            test.update(
                status="FAIL",
                observed="The evidence exceeded the aggregate bound.",
                reason="The evidence must be rejected before reading over the operation limit.",
                failure_class="operator",
                evidence=[{
                    "path": evidence.name,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "kind": "device-metadata",
                }],
                started_at="2026-11-26T00:00:00Z",
                finished_at="2026-11-26T00:01:00Z",
            )
            receipt["aggregate_status"] = "FAIL"
            with patch.object(matrix, "_MAX_EVIDENCE_BYTES", len(data) - 1), \
                 patch.object(matrix.os, "read", side_effect=AssertionError("aggregate limit must be checked before os.read")):
                errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
            self.assertTrue(any("aggregate byte limit" in error for error in errors), errors)

            receipt_path = root / "receipt.json"
            receipt_path.write_text(json.dumps(receipt_fixture()), encoding="utf-8")
            with patch.object(matrix, "_MAX_EVIDENCE_BYTES", len(data) - 1), \
                 patch.object(matrix.os, "read", side_effect=AssertionError("aggregate limit must be checked before os.read")):
                with self.assertRaisesRegex(matrix.HarnessError, "aggregate byte limit"):
                    matrix.record_test(
                        receipt_path,
                        "RD-ID-01",
                        status="FAIL",
                        observed="The evidence exceeded the aggregate bound.",
                        reason="The evidence must be rejected before reading over the operation limit.",
                        failure_class="operator",
                        evidence_paths=[evidence],
                        evidence_kinds=["device-metadata"],
                    )
            self.assertEqual(json.loads(receipt_path.read_text(encoding="utf-8"))["aggregate_status"], "NOT RUN")

    def test_record_test_reuses_cached_evidence_for_final_public_validation(self):
        data = b"safe evidence for one bounded operation\n"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt_path = root / "receipt.json"
            receipt_path.write_text(json.dumps(receipt_fixture()), encoding="utf-8")
            evidence = root / "evidence.log"
            evidence.write_bytes(data)
            real_read = matrix.os.read
            reads = [0]

            def counted_read(fd, size):
                reads[0] += 1
                return real_read(fd, size)

            with patch.object(matrix, "_MAX_EVIDENCE_BYTES", len(data)), \
                 patch.object(matrix.os, "read", side_effect=counted_read):
                updated = matrix.record_test(
                    receipt_path,
                    "RD-ID-01",
                    status="FAIL",
                    observed="The evidence was recorded once.",
                    reason="The record operation must share its evidence budget and cache.",
                    failure_class="operator",
                    evidence_paths=[evidence],
                    evidence_kinds=["device-metadata"],
                )
            self.assertEqual(updated["aggregate_status"], "FAIL")
            self.assertEqual(reads[0], 1)

    def test_validate_device_rejects_emulator_identity(self):
        receipt = receipt_fixture()
        receipt["device"]["is_emulator"] = True
        receipt["device"]["transport"] = "emulator"
        errors = matrix.validate_receipt(receipt)
        self.assertTrue(any("emulator" in error.lower() for error in errors))

    def test_capture_rejects_emulator_before_metadata_capture(self):
        output = Path(tempfile.mkdtemp()) / "receipt.json"
        with patch.object(matrix, "list_adb_devices", return_value=[{"serial": "emulator-5554", "state": "device"}]), \
             patch.object(matrix, "_run_adb", side_effect=AssertionError("emulator must be rejected before metadata capture")):
            with self.assertRaises(matrix.BlockedError):
                matrix.capture_receipt(
                    artifact=artifact_fixture(),
                    output=output,
                    slot_id="A13-Google",
                    serial=None,
                    adb="adb",
                    operator_id="operator",
                    authorization_ref="auth-record",
                    backend_id="controlled",
                )
        self.assertFalse(output.exists())

    def test_validate_device_rejects_missing_or_unknown_identity_fields(self):
        for field in ("model", "android_release", "build_fingerprint", "security_patch_level", "oem_skin"):
            with self.subTest(field=field):
                receipt = receipt_fixture()
                receipt["device"][field] = "unknown"
                self.assertTrue(matrix.validate_receipt(receipt), field)
                receipt["device"].pop(field)
                self.assertTrue(matrix.validate_receipt(receipt), field)

    def test_receipt_metadata_rejects_serial_digest_matches_and_short_serial_suffix(self):
        raw_serial = "raw-device-serial"
        receipt = receipt_fixture()
        receipt["device"]["serial_sha256"] = hashlib.sha256(raw_serial.encode("utf-8")).hexdigest()
        receipt["device"]["serial_suffix"] = raw_serial[-4:]
        receipt["device"]["serial_length"] = len(raw_serial)
        receipt["device"]["device_id"] = raw_serial
        errors = matrix.validate_receipt(receipt)
        self.assertTrue(any("serial" in error.lower() for error in errors), errors)

        short_serial = "ABCD1234"
        receipt = receipt_fixture()
        receipt["device"]["serial_sha256"] = hashlib.sha256(short_serial.encode("utf-8")).hexdigest()
        receipt["device"]["serial_suffix"] = short_serial
        receipt["device"]["serial_length"] = len(short_serial)
        errors = matrix.validate_receipt(receipt)
        self.assertTrue(any("serial" in error.lower() for error in errors), errors)

        output = Path(tempfile.mkdtemp()) / "short-serial.json"
        with patch.object(matrix, "list_adb_devices", return_value=[{"serial": short_serial, "state": "device"}]), \
             patch.object(matrix, "_run_adb", side_effect=AssertionError("short serial must be blocked before metadata capture")):
            with self.assertRaises(matrix.BlockedError):
                matrix.capture_receipt(
                    artifact=artifact_fixture(),
                    output=output,
                    slot_id="A13-Google",
                    serial=None,
                    adb="adb",
                    operator_id="operator",
                    authorization_ref="auth-record",
                    backend_id="controlled",
                )
        self.assertFalse(output.exists())

    def test_receipt_validator_enforces_required_fields_and_rejects_extra_fields(self):
        receipt = self._pass_receipt()
        receipt["tests"][0].pop("reason")
        self.assertTrue(any("reason" in error for error in matrix.validate_receipt(receipt)))
        receipt = self._pass_receipt()
        receipt["tests"][0].pop("failure_class")
        self.assertTrue(any("failure_class" in error for error in matrix.validate_receipt(receipt)))
        receipt = self._pass_receipt()
        receipt["tests"][0]["undeclared"] = True
        self.assertTrue(any("undeclared" in error or "additional" in error for error in matrix.validate_receipt(receipt)))
        receipt = self._pass_receipt()
        receipt["undeclared"] = True
        self.assertTrue(any("undeclared" in error or "additional" in error for error in matrix.validate_receipt(receipt)))

    def test_receipt_requires_expected_state_evidence_kind_and_exact_installed_apk(self):
        receipt = self._pass_receipt()
        self.assertTrue(hasattr(matrix, "TEST_CONTRACT"))
        for test in receipt["tests"]:
            contract = matrix.TEST_CONTRACT[test["id"]]
            test["expected"] = contract["expected"]
            test["installed_apk"] = installed_apk_fixture(receipt["artifact"])
            test["evidence"][0]["kind"] = "json"
        self.assertEqual(matrix.validate_receipt(receipt), [])

        receipt["tests"][0]["expected"] = "arbitrary operator expectation"
        self.assertTrue(any("expected" in error for error in matrix.validate_receipt(receipt)))
        receipt = self._pass_receipt()
        for test in receipt["tests"]:
            contract = matrix.TEST_CONTRACT[test["id"]]
            test["expected"] = contract["expected"]
            test["installed_apk"] = installed_apk_fixture(receipt["artifact"])
            test["evidence"][0]["kind"] = "json"
        receipt["tests"][0]["evidence"][0]["kind"] = "arbitrary-text"
        self.assertTrue(any("evidence" in error for error in matrix.validate_receipt(receipt)))
        receipt["tests"][0]["evidence"][0]["kind"] = matrix.TEST_CONTRACT["RD-ID-01"]["evidence_kinds"][0]
        receipt["tests"][0]["installed_apk"]["sha256"] = "0" * 64
        self.assertTrue(any("installed_apk" in error or "artifact" in error for error in matrix.validate_receipt(receipt)))
        receipt = self._pass_receipt()
        receipt["tests"][0]["installed_apk"] = copy.deepcopy(receipt["artifact"]["apk"])
        self.assertTrue(any("installed_apk" in error or "package_path" in error for error in matrix.validate_receipt(receipt)))

    def test_runtime_validator_matches_schema_types_transport_and_suffix_contract(self):
        receipt = receipt_fixture()
        receipt["device"]["display"]["width"] = True
        self.assertTrue(any("display.width" in error for error in matrix.validate_receipt(receipt)))
        receipt = receipt_fixture()
        receipt["device"]["transport"] = "bluetooth"
        self.assertTrue(any("transport" in error for error in matrix.validate_receipt(receipt)))
        receipt = receipt_fixture()
        receipt["device"]["serial_suffix"] = "123456789"
        self.assertTrue(any("serial_suffix" in error for error in matrix.validate_receipt(receipt)))
        for suffix in ("1234\n", "1234\x00", "1234\x7f"):
            with self.subTest(suffix=suffix):
                receipt = receipt_fixture()
                receipt["device"]["serial_suffix"] = suffix
                self.assertTrue(any("serial_suffix" in error for error in matrix.validate_receipt(receipt)))

    def test_release_identity_rejects_embedded_controls_and_unsafe_apk_filename(self):
        for control in ("\x00", "\x1f", "\x7f", "\x80", "\x9f"):
            with self.subTest(control=ord(control)):
                receipt = receipt_fixture()
                receipt["device"]["model"] = f"Pixel{control}8"
                self.assertTrue(matrix.validate_receipt(receipt))

                artifact = artifact_fixture()
                artifact["apk"]["filename"] = f"hermes-android-x{control}.apk"
                self.assertTrue(matrix.validate_release_artifact(artifact))

    def test_unknown_battery_notification_and_oem_preconditions_are_not_release_valid(self):
        receipt = self._pass_receipt()
        receipt["device"]["battery"]["optimization"] = "unknown"
        receipt["device"]["battery"]["oem_policy"] = "unknown"
        receipt["device"]["notification_permission"] = "unknown"
        receipt["preconditions"]["battery_optimization"] = "unknown"
        receipt["preconditions"]["notification_permission"] = "unknown"
        errors = matrix.validate_receipt(receipt)
        self.assertTrue(any("unknown" in error.lower() or "precondition" in error.lower() for error in errors))

    def test_artifact_manifest_requires_explicit_repository_provenance(self):
        with tempfile.TemporaryDirectory() as tmp:
            apk = Path(tmp) / "candidate.apk"
            apk.write_bytes(b"test-only APK bytes")
            with self.assertRaisesRegex(ValueError, "repository"):
                matrix.build_artifact_manifest(
                    apk,
                    application_id="io.github.hkhaobin.hermeswebui",
                    version_name="0.1.2",
                    version_code=99,
                    signer_sha256="b" * 64,
                    build_run_id="12345",
                    head_sha="c" * 40,
                    runtime_version="runtime-test",
                    runtime_sha256="d" * 64,
                    runtime_source_commit="e" * 40,
                    payload_id="runtime-test-0123456789ab-webui-0123456789abcdef",
                    webui_revision="f" * 40,
                )
            manifest = matrix.build_artifact_manifest(
                apk,
                application_id="io.github.hkhaobin.hermeswebui",
                version_name="0.1.2",
                version_code=99,
                signer_sha256="b" * 64,
                build_run_id="12345",
                head_sha="c" * 40,
                runtime_version="runtime-test",
                runtime_sha256="d" * 64,
                runtime_source_commit="e" * 40,
                payload_id="runtime-test-0123456789ab-webui-0123456789abcdef",
                webui_revision="f" * 40,
                owner="ExampleOwner",
                repo="example-repo",
            )
            self.assertEqual(manifest["build"]["repository"], "ExampleOwner/example-repo")
            cloudflare_artifact = artifact_fixture()
            cloudflare_artifact["build"]["repository"] = "Cloudflare/workers"
            self.assertEqual(matrix.validate_artifact(cloudflare_artifact), [])
            for unsafe_repository in ("Abcdefghi/hermes-android", "abc-defghi/hermes-android", "abc_defghi/hermes-android"):
                with self.subTest(repository=unsafe_repository), self.assertRaises(matrix.HarnessError):
                    matrix.build_artifact_manifest(
                        apk,
                        application_id="io.github.hkhaobin.hermeswebui",
                        version_name="0.1.2",
                        version_code=99,
                        signer_sha256="b" * 64,
                        build_run_id="12345",
                        head_sha="c" * 40,
                        runtime_version="runtime-test",
                        runtime_sha256="d" * 64,
                        runtime_source_commit="e" * 40,
                        payload_id="runtime-test-0123456789ab-webui-0123456789abcdef",
                        webui_revision="f" * 40,
                        repository=unsafe_repository,
                    )

    def test_repository_provenance_does_not_strip_raw_whitespace_or_controls(self):
        for value in (
            "HKLHaoBin/hermes-android\n",
            " HKLHaoBin/hermes-android",
            "HKLHaoBin/hermes-android\t",
            "HKLHaoBin/hermes-android\x00",
            "HKLHaoBin/hermes-android\x7f",
        ):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "repository"):
                matrix._resolve_repository(value, None, None)
        with self.assertRaisesRegex(ValueError, "repository"):
            matrix._resolve_repository(None, "HKLHaoBin\n", "hermes-android")

    def test_artifact_manifest_cli_accepts_explicit_repository(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            apk = root / "candidate.apk"
            output = root / "artifact.json"
            apk.write_bytes(b"test-only APK bytes")
            result = matrix.main([
                "artifact-manifest",
                "--apk", str(apk),
                "--output", str(output),
                "--application-id", "io.github.hkhaobin.hermeswebui",
                "--version-name", "0.1.2",
                "--version-code", "99",
                "--signer-sha256", "b" * 64,
                "--build-run-id", "12345",
                "--head-sha", "c" * 40,
                "--runtime-version", "runtime-test",
                "--runtime-sha256", "d" * 64,
                "--runtime-source-commit", "e" * 40,
                "--payload-id", "runtime-test-0123456789ab-webui-0123456789abcdef",
                "--webui-revision", "f" * 40,
                "--repository", "ExampleOwner/example-repo",
            ])
            self.assertEqual(result, matrix.EXIT_PASS)
            self.assertEqual(matrix.load_json(output)["build"]["repository"], "ExampleOwner/example-repo")
            self.assertEqual(matrix.load_json(output)["build"]["artifact_name"], "apk")

    def test_validate_artifact_cli_accepts_manifest_and_rejects_missing_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            apk = root / "candidate.apk"
            output = root / "artifact.json"
            apk.write_bytes(b"test-only APK bytes")
            manifest = matrix.build_artifact_manifest(
                apk,
                application_id="io.github.hkhaobin.hermeswebui",
                version_name="0.1.2",
                version_code=99,
                signer_sha256="b" * 64,
                build_run_id="12345",
                head_sha="c" * 40,
                runtime_version="runtime-test",
                runtime_sha256="d" * 64,
                runtime_source_commit="e" * 40,
                payload_id="runtime-test-0123456789ab-webui-0123456789abcdef",
                webui_revision="f" * 40,
                repository="ExampleOwner/example-repo",
            )
            output.write_text(json.dumps(manifest), encoding="utf-8")
            self.assertEqual(matrix.main(["validate-artifact", "--artifact", str(output)]), matrix.EXIT_PASS)
            manifest["build"].pop("artifact_name")
            output.write_text(json.dumps(manifest), encoding="utf-8")
            self.assertEqual(matrix.main(["validate-artifact", "--artifact", str(output)]), matrix.EXIT_FAIL)

    def test_validate_matrix_checks_each_required_slot_contract(self):
        matrix_data = matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH)
        expected = next(item for item in matrix.REQUIRED_SLOTS if item["slot_id"] == "A13-Google")
        for field, value in {
            "api_level": 34,
            "oem": "Samsung",
            "abi": "x86_64",
            "tier": "M1",
            "required": False,
        }.items():
            with self.subTest(field=field):
                changed = copy.deepcopy(matrix_data)
                slot = next(item for item in changed["slots"] if item["slot_id"] == expected["slot_id"])
                slot[field] = value
                self.assertTrue(matrix.validate_matrix(changed), field)

    def test_validate_matrix_rejects_malformed_slots_without_throwing(self):
        matrix_data = matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH)
        malformed_slots = ([None], ["not-a-slot"], [{"slot_id": []}])
        for slots in malformed_slots:
            with self.subTest(slots=slots):
                changed = copy.deepcopy(matrix_data)
                changed["slots"] = slots
                errors = matrix.validate_matrix(changed)
                self.assertTrue(errors)
                self.assertTrue(all(isinstance(error, str) for error in errors))

    def test_not_run_receipt_is_valid_but_not_release_eligible(self):
        receipt = receipt_fixture()
        self.assertEqual(matrix.validate_receipt(receipt), [])
        result = matrix.evaluate_gate([receipt], matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH))
        self.assertEqual(result["status"], "BLOCKED")
        self.assertFalse(result["eligible"])

    def test_pass_requires_observed_text_and_evidence(self):
        receipt = receipt_fixture()
        test = receipt["tests"][0]
        test.update(
            status="PASS",
            observed="Observed expected state.",
            reason="",
            evidence=[{"path": "evidence/status.json", "sha256": "a" * 64, "kind": "json"}],
            started_at="2026-11-26T00:00:00Z",
            finished_at="2026-11-26T00:01:00Z",
        )
        receipt["aggregate_status"] = "PASS"
        errors = matrix.validate_receipt(receipt)
        self.assertTrue(any("aggregate_status" in error or "observed" in error for error in errors))
        receipt["aggregate_status"] = "NOT RUN"
        test["status"] = "NOT RUN"
        test["observed"] = ""
        test["evidence"] = []
        test["reason"] = "Not executed."
        test.pop("started_at", None)
        test.pop("finished_at", None)
        self.assertEqual(matrix.validate_receipt(receipt), [])

    def test_pass_rejects_zero_byte_evidence_and_arbitrary_observed_text(self):
        receipt = receipt_fixture()
        test = receipt["tests"][0]
        test.update(
            status="PASS",
            observed="operator says it passed",
            reason="Observed state was reported.",
            evidence=[{"path": "RD-ID-01.log", "sha256": "a" * 64, "kind": "log"}],
            started_at="2026-11-26T00:00:00Z",
            finished_at="2026-11-26T00:01:00Z",
        )
        receipt["aggregate_status"] = "NOT RUN"
        self.assertTrue(any("observed" in error for error in matrix.validate_receipt(receipt)))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "A13-Google"
            materialized = self._materialize_pass_receipt(root)
            empty = root / "RD-ID-01.log"
            empty.write_bytes(b"")
            materialized["tests"][0]["evidence"][0]["sha256"] = hashlib.sha256(b"").hexdigest()
            result = matrix.evaluate_gate([materialized], matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH), receipt_roots=[root])
            self.assertEqual(result["status"], "BLOCKED")
            self.assertTrue(any("non-empty" in reason for reason in result["reasons"]))

    def test_fail_and_blocked_require_failure_class_and_reason(self):
        receipt = receipt_fixture()
        test = receipt["tests"][0]
        test.update(
            status="FAIL",
            observed="Mismatch",
            reason="",
            failure_class=None,
            evidence=[{"path": "evidence/status.json", "sha256": "a" * 64, "kind": "json"}],
            started_at="2026-11-26T00:00:00Z",
            finished_at="2026-11-26T00:01:00Z",
        )
        receipt["aggregate_status"] = "FAIL"
        errors = matrix.validate_receipt(receipt)
        self.assertTrue(any("failure_class" in error for error in errors))
        test["failure_class"] = "app"
        self.assertTrue(any("reason" in error for error in matrix.validate_receipt(receipt)))
        test["reason"] = "Expected state was not observed."
        self.assertEqual(matrix.validate_receipt(receipt), [])

    def test_secret_redaction_rejects_raw_tokens_and_serials(self):
        receipt = receipt_fixture()
        receipt["tests"][0]["observed"] = "Authorization: Bearer should-never-be-stored"
        errors = matrix.validate_receipt(receipt)
        self.assertTrue(any("redaction" in error.lower() for error in errors))
        receipt = receipt_fixture()
        receipt["device"]["serial"] = "raw-serial"
        errors = matrix.validate_receipt(receipt)
        self.assertTrue(any("serial" in error.lower() for error in errors))
        receipt = receipt_fixture()
        receipt["tests"][0]["observed"] = '{"password":"secret-value"}'
        errors = matrix.validate_receipt(receipt)
        self.assertTrue(any("redaction" in error.lower() for error in errors))
        for assignment in ("password-value=secret", "password.value=***", "api-key=secret", "access.token=secret", "authorization_header=secret"):
            with self.subTest(assignment=assignment):
                receipt = receipt_fixture()
                receipt["tests"][0]["observed"] = assignment
                errors = matrix.validate_receipt(receipt)
                self.assertTrue(any("redaction" in error.lower() for error in errors), errors)
                artifact = artifact_fixture()
                artifact["runtime"]["version"] = assignment
                artifact_errors = matrix.validate_artifact(artifact)
                self.assertTrue(any("redaction" in error.lower() for error in artifact_errors), artifact_errors)

    def test_canonical_exemptions_are_exact_and_whole_composites_are_scanned(self):
        raw_serial = "0123456789ab"
        receipt = receipt_fixture()
        receipt["device"].update(
            serial_sha256=hashlib.sha256(raw_serial.encode("utf-8")).hexdigest(),
            serial_suffix=raw_serial[-4:],
            serial_length=len(raw_serial),
        )
        receipt["untrusted"] = {
            "device": {"webview": {"package": raw_serial}},
            "evidence": {"sha256": raw_serial},
        }
        receipt["receipt_id"] = "RD-ID-01:" + raw_serial
        errors = matrix.validate_receipt(receipt)
        rendered = "\n".join(errors)
        self.assertTrue(errors)
        self.assertNotIn(raw_serial, rendered)
        self.assertTrue(any("redaction" in error.lower() or "receipt_id" in error for error in errors), errors)

        for field, value in (
            ("runtime.version", "0.1.2~foo-1234567"),
            ("apk.filename", "hermes-android-foo-1234567.apk"),
        ):
            with self.subTest(field=field):
                artifact = artifact_fixture()
                if field == "runtime.version":
                    artifact["runtime"]["version"] = value
                else:
                    artifact["apk"]["filename"] = value
                artifact_errors = matrix.validate_artifact(artifact)
                self.assertTrue(artifact_errors)
                self.assertNotIn(value, "\n".join(artifact_errors))
                self.assertTrue(any("redaction" in error.lower() for error in artifact_errors), artifact_errors)

    def test_precondition_placeholders_are_blocked(self):
        for value in ("n/a", "none", "unset", "fixture", "test-only"):
            with self.subTest(value=value):
                receipt = receipt_fixture()
                receipt["preconditions"]["network_mode"] = value
                errors = matrix.validate_receipt(receipt)
                self.assertTrue(any("network_mode" in error for error in errors))

    def test_artifact_manifest_hashes_apk_and_rejects_bad_sidecar(self):
        with tempfile.TemporaryDirectory() as tmp:
            apk = Path(tmp) / "candidate.apk"
            payload = b"test-only APK bytes"
            apk.write_bytes(payload)
            manifest = matrix.build_artifact_manifest(
                apk,
                application_id="io.github.hkhaobin.hermeswebui",
                version_name="0.1.2",
                version_code=99,
                signer_sha256="b" * 64,
                build_run_id="12345",
                head_sha="c" * 40,
                runtime_version="runtime-test",
                runtime_sha256="d" * 64,
                runtime_source_commit="e" * 40,
                payload_id="runtime-test-0123456789ab-webui-0123456789abcdef",
                webui_revision="f" * 40,
                repository="ExampleOwner/example-repo",
            )
            self.assertEqual(manifest["apk"]["sha256"], hashlib.sha256(payload).hexdigest())
            self.assertEqual(matrix.validate_artifact(manifest), [])
            with self.assertRaisesRegex(matrix.HarnessError, "redaction"):
                matrix.build_artifact_manifest(
                    apk,
                    application_id="io.github.hkhaobin.hermeswebui",
                    version_name="0.1.2",
                    version_code=99,
                    signer_sha256="b" * 64,
                    build_run_id="12345",
                    head_sha="c" * 40,
                    runtime_version="0.1.2~R58M1234567",
                    runtime_sha256="d" * 64,
                    runtime_source_commit="e" * 40,
                    payload_id="runtime-test-0123456789ab-webui-0123456789abcdef",
                    webui_revision="f" * 40,
                    repository="ExampleOwner/example-repo",
                )
            (Path(str(apk) + ".sha256")).write_text("0" * 64 + "  candidate.apk\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "sidecar"):
                matrix.build_artifact_manifest(
                    apk,
                    application_id="io.github.hkhaobin.hermeswebui",
                    version_name="0.1.2",
                    version_code=99,
                    signer_sha256="b" * 64,
                    build_run_id="12345",
                    head_sha="c" * 40,
                    runtime_version="runtime-test",
                    runtime_sha256="d" * 64,
                    runtime_source_commit="e" * 40,
                    payload_id="runtime-test-0123456789ab-webui-0123456789abcdef",
                    webui_revision="f" * 40,
                    repository="ExampleOwner/example-repo",
                )

    def test_capture_is_blocked_without_authorized_adb_device_and_writes_nothing(self):
        receipt = Path(tempfile.mkdtemp()) / "receipt.json"
        with patch.object(matrix, "list_adb_devices", return_value=[]):
            with self.assertRaises(matrix.BlockedError):
                matrix.capture_receipt(
                    artifact=artifact_fixture(),
                    output=receipt,
                    slot_id="A13-Google",
                    serial=None,
                    adb="adb",
                    operator_id="operator",
                    authorization_ref="auth-record",
                    backend_id="controlled",
                )
        self.assertFalse(receipt.exists())

    def test_battery_capture_uses_authoritative_exemption_query_and_blocks_unknown(self):
        package = "io.github.hkhaobin.hermeswebui"
        calls = []

        def run_deviceidle(_adb, _serial, *args):
            calls.append(args)
            if args == ("shell", "dumpsys", "deviceidle"):
                return "DeviceIdleController state: active\n"
            if args == ("shell", "dumpsys", "deviceidle", "whitelist"):
                return "Whitelist user apps:\n  com.example.other\n"
            raise AssertionError(args)

        with patch.object(matrix, "_run_adb", side_effect=run_deviceidle):
            optimized, optimized_evidence = matrix._battery_optimization("adb", "serial", package)
        self.assertEqual(optimized, "optimized")
        self.assertIn("whitelist", optimized_evidence)
        self.assertIn(("shell", "dumpsys", "deviceidle", "whitelist"), calls)

        calls.clear()

        def run_exempt(_adb, _serial, *args):
            calls.append(args)
            if args == ("shell", "dumpsys", "deviceidle"):
                return "DeviceIdleController state: active\n"
            if args == ("shell", "dumpsys", "deviceidle", "whitelist"):
                return f"Whitelist user apps:\n  {package}\n"
            raise AssertionError(args)

        with patch.object(matrix, "_run_adb", side_effect=run_exempt):
            exempt, exempt_evidence = matrix._battery_optimization("adb", "serial", package)
        self.assertEqual(exempt, "exempt")
        self.assertIn("deviceidle", exempt_evidence)
        self.assertEqual(calls, [("shell", "dumpsys", "deviceidle"), ("shell", "dumpsys", "deviceidle", "whitelist")])

        def run_query_failure(_adb, _serial, *args):
            if args == ("shell", "dumpsys", "deviceidle"):
                return "DeviceIdleController state: active\n"
            raise matrix.BlockedError("authoritative whitelist query failed")

        with patch.object(matrix, "_run_adb", side_effect=run_query_failure):
            unknown, unknown_evidence = matrix._battery_optimization("adb", "serial", package)
        self.assertEqual(unknown, "unknown")
        self.assertIn("unknown", unknown_evidence)

        def run_malformed_whitelist(_adb, _serial, *args):
            if args == ("shell", "dumpsys", "deviceidle"):
                return "DeviceIdleController state: active\n"
            if args == ("shell", "dumpsys", "deviceidle", "whitelist"):
                return "Unknown command: whitelist\n"
            raise AssertionError(args)

        with patch.object(matrix, "_run_adb", side_effect=run_malformed_whitelist):
            malformed, malformed_evidence = matrix._battery_optimization("adb", "serial", package)
        self.assertEqual(malformed, "unknown")
        self.assertIn("malformed", malformed_evidence)

        def run_malformed_bare(_adb, _serial, *args):
            if args == ("shell", "dumpsys", "deviceidle"):
                return "DeviceIdleController state: active\n"
            if args == ("shell", "dumpsys", "deviceidle", "whitelist"):
                return "Unknown\n"
            raise AssertionError(args)

        with patch.object(matrix, "_run_adb", side_effect=run_malformed_bare):
            bare_malformed, bare_malformed_evidence = matrix._battery_optimization("adb", "serial", package)
        self.assertEqual(bare_malformed, "unknown")
        self.assertIn("malformed", bare_malformed_evidence)

        def run_malformed_summary(_adb, _serial, *args):
            if args == ("shell", "dumpsys", "deviceidle"):
                return f"malformed output {package}\n"
            if args == ("shell", "dumpsys", "deviceidle", "whitelist"):
                return f"malformed output {package}\n"
            raise AssertionError(args)

        with patch.object(matrix, "_run_adb", side_effect=run_malformed_summary):
            malformed_summary, malformed_summary_evidence = matrix._battery_optimization("adb", "serial", package)
        self.assertEqual(malformed_summary, "unknown")
        self.assertIn("malformed", malformed_summary_evidence)

        def run_aosp_whitelist(_adb, _serial, *args):
            if args == ("shell", "dumpsys", "deviceidle"):
                return "DeviceIdleController state: active\n"
            if args == ("shell", "dumpsys", "deviceidle", "whitelist"):
                return "system-excidle,com.example.other,1000\nuser,com.example.user,10001\n"
            raise AssertionError(args)

        with patch.object(matrix, "_run_adb", side_effect=run_aosp_whitelist):
            aosp_optimized, _ = matrix._battery_optimization("adb", "serial", package)
        self.assertEqual(aosp_optimized, "optimized")

        def run_empty_header(_adb, _serial, *args):
            if args == ("shell", "dumpsys", "deviceidle"):
                return "DeviceIdleController state: active\n"
            if args == ("shell", "dumpsys", "deviceidle", "whitelist"):
                return "Whitelist user apps:\n"
            raise AssertionError(args)

        with patch.object(matrix, "_run_adb", side_effect=run_empty_header):
            header_optimized, header_evidence = matrix._battery_optimization("adb", "serial", package)
        self.assertEqual(header_optimized, "unknown")
        self.assertIn("ambiguous", header_evidence)

        def run_multiple_empty_headers(_adb, _serial, *args):
            if args == ("shell", "dumpsys", "deviceidle"):
                return "DeviceIdleController state: active\n"
            if args == ("shell", "dumpsys", "deviceidle", "whitelist"):
                return "Whitelist system apps:\nWhitelist user apps:\nWhitelist (except idle) user apps:\n"
            raise AssertionError(args)

        with patch.object(matrix, "_run_adb", side_effect=run_multiple_empty_headers):
            multiple_optimized, multiple_evidence = matrix._battery_optimization("adb", "serial", package)
        self.assertEqual(multiple_optimized, "unknown")
        self.assertIn("ambiguous", multiple_evidence)

        def run_empty_summary(_adb, _serial, *args):
            if args == ("shell", "dumpsys", "deviceidle"):
                return ""
            if args == ("shell", "dumpsys", "deviceidle", "whitelist"):
                return ""
            raise AssertionError(args)

        with patch.object(matrix, "_run_adb", side_effect=run_empty_summary):
            empty_summary_optimized, empty_summary_evidence = matrix._battery_optimization("adb", "serial", package)
        self.assertEqual(empty_summary_optimized, "unknown")
        self.assertIn("empty", empty_summary_evidence)

        serial = "R58M1234567"
        props = "\n".join(
            [
                "[ro.product.cpu.abilist]: [arm64-v8a,armeabi-v7a]",
                "[ro.build.version.sdk]: [33]",
                "[ro.product.manufacturer]: [Google]",
                "[ro.product.model]: [Pixel 8]",
                "[ro.build.version.release]: [13]",
                "[ro.build.fingerprint]: [google/pixel/pixel8:13/2026/1234567:user/release-keys]",
                "[ro.build.version.security_patch]: [2026-01-01]",
                "[ro.build.display.id]: [AOSP-2026]",
            ]
        )

        def run_capture(_adb, selected_serial, *args):
            self.assertEqual(selected_serial, serial)
            if args == ("shell", "getprop"):
                return props
            if args == ("shell", "wm", "size"):
                return "Physical size: 1080x2400\n"
            if args == ("shell", "wm", "density"):
                return "Physical density: 420\n"
            if args == ("shell", "cmd", "webviewupdate", "get-current-webview-package"):
                return "com.test.webview 1.2.3\n"
            if args == ("shell", "settings", "get", "secure", "enabled_accessibility_services"):
                return "\n"
            if args == ("shell", "settings", "get", "secure", "default_input_method"):
                return "com.google.android.inputmethod.latin/com.google.android.inputmethod.latin.LatinIME\n"
            if args == ("shell", "settings", "get", "global", "airplane_mode_on"):
                return "0\n"
            raise AssertionError(args)

        for battery_value in ("optimized", "exempt"):
            with self.subTest(battery_value=battery_value), tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp) / "receipt.json"
                with patch.object(matrix, "list_adb_devices", return_value=[{"serial": serial, "state": "device"}]), \
                     patch.object(matrix, "_run_adb", side_effect=run_capture), \
                     patch.object(matrix, "_parse_webview", return_value={"package": "com.test.webview", "version": "1.2.3", "provider": "com.test.webview"}), \
                     patch.object(matrix, "_installed_apk_metadata", return_value=installed_apk_fixture()), \
                     patch.object(matrix, "_notification_permission", return_value="default"), \
                     patch.object(matrix, "_battery_optimization", return_value=(battery_value, "reported-by-deviceidle" if battery_value == "exempt" else "reported-by-deviceidle-whitelist-absent")), \
                     patch.object(matrix, "_oem_policy", return_value=("allowed", {"source": "adb:oem-policy:vendor-settings", "observed_at": "2026-11-26T00:00:00Z", "evidence": "sha256:" + "0" * 64})), \
                     patch.object(matrix, "_network_mode", return_value="connected"), \
                     patch.object(matrix, "_screen_state", return_value=("interactive", "mWakefulness=Awake")):
                    receipt = matrix.capture_receipt(
                        artifact=artifact_fixture(),
                        output=output,
                        slot_id="A13-Google",
                        serial=None,
                        adb="adb",
                        operator_id="operator",
                        authorization_ref="auth-record",
                        backend_id="controlled",
                    )
                self.assertEqual(receipt["device"]["battery"]["optimization"], battery_value)
                self.assertEqual(receipt["preconditions"]["battery_optimization"]["value"], battery_value)
                self.assertTrue(output.exists())

        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "unknown-battery.json"
            with patch.object(matrix, "list_adb_devices", return_value=[{"serial": serial, "state": "device"}]), \
                 patch.object(matrix, "_run_adb", side_effect=run_capture), \
                 patch.object(matrix, "_parse_webview", return_value={"package": "com.test.webview", "version": "1.2.3", "provider": "com.test.webview"}), \
                 patch.object(matrix, "_installed_apk_metadata", return_value=installed_apk_fixture()), \
                 patch.object(matrix, "_notification_permission", return_value="default"), \
                 patch.object(matrix, "_battery_optimization", return_value=("unknown", "unknown")), \
                 patch.object(matrix, "_oem_policy", return_value=("allowed", {"source": "adb:oem-policy:vendor-settings", "observed_at": "2026-11-26T00:00:00Z", "evidence": "sha256:" + "0" * 64})), \
                 patch.object(matrix, "_network_mode", return_value="connected"), \
                 patch.object(matrix, "_screen_state", return_value=("interactive", "mWakefulness=Awake")):
                with self.assertRaises(matrix.BlockedError):
                    matrix.capture_receipt(
                        artifact=artifact_fixture(),
                        output=output,
                        slot_id="A13-Google",
                        serial=None,
                        adb="adb",
                        operator_id="operator",
                        authorization_ref="auth-record",
                        backend_id="controlled",
                    )
            self.assertFalse(output.exists())

    def test_network_parser_uses_effective_default_network_and_fails_closed_on_ambiguity(self):
        cases = (
            ("Active default network: 100\nNetworkAgentInfo{netId=100 state=CONNECTED}\nNetworkAgentInfo{netId=101 state=DISCONNECTED}\n", "connected"),
            ("Active default network: 100 state=CONNECTED\nNetworkAgentInfo{netId=100 state=DISCONNECTED}\n", "unknown"),
            ("Active default network: 100 state=CONNECTED/DISCONNECTED\n", "unknown"),
            ("Active default network: 100\nNetworkAgentInfo{netId=100 state=CONNECTED}\nNetworkAgentInfo{netId=100 state=DISCONNECTED}\n", "unknown"),
            ("Active default network: 100\nNetworkAgentInfo{netId=100 state=DISCONNECTING/CONNECTED}\n", "unknown"),
            ("mActiveDefaultNetwork=-1 state=CONNECTED\n", "unknown"),
            ("Active default network: 100\nNetworkAgentInfo{netId=100 state=LINGERING/CONNECTED}\n", "unknown"),
            ("Active default network: 100\nNetworkAgentInfo network{100} state: CONNECTED/CONNECTING\n", "unknown"),
            ("Active default network: 100\nNetworkAgentInfo [WIFI () - 100] CONNECTED/CONNECTED\nNetworkAgentInfo [MOBILE () - 101] DISCONNECTED/DISCONNECTED\n", "connected"),
            ("Active default network: 100\nNetworkAgentInfo network{100} state: CONNECTED\nNetworkAgentInfo network{101} state: DISCONNECTED\n", "connected"),
            ("Active default network: 100\nNetworkAgentInfo{netId=100 state=DISCONNECTED}\nNetworkAgentInfo{netId=101 state=CONNECTED}\n", "disconnected"),
            ("NetworkAgentInfo{netId=100 state=CONNECTED}\nNetworkAgentInfo{netId=101 state=DISCONNECTED}\n", "unknown"),
            ("Active default network: 100\nActive default network: 101\nNetworkAgentInfo{netId=100 state=CONNECTED}\nNetworkAgentInfo{netId=101 state=DISCONNECTED}\n", "unknown"),
            ("Active default network: 100\nNetworkAgentInfo{netId=100 state=CONNECTED}\nNetworkAgentInfo{netId=100 state=DISCONNECTED}\n", "unknown"),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                with patch.object(matrix, "_run_adb", return_value=raw):
                    self.assertEqual(matrix._network_mode("adb", "serial"), expected)

    def test_capture_receipt_uses_one_timestamp_for_id_and_generated_at(self):
        serial = "R58M1234567"
        props = "\n".join(
            (
                "[ro.product.cpu.abilist]: [arm64-v8a]",
                "[ro.build.version.sdk]: [33]",
                "[ro.product.manufacturer]: [Google]",
                "[ro.product.model]: [Pixel 8]",
                "[ro.build.version.release]: [13]",
                "[ro.build.fingerprint]: [google/pixel/pixel8:13/2026/1234567:user/release-keys]",
                "[ro.build.version.security_patch]: [2026-01-01]",
                "[ro.build.display.id]: [AOSP-2026]",
            )
        )

        def run_capture(_adb, selected_serial, *args):
            self.assertEqual(selected_serial, serial)
            if args == ("shell", "getprop"):
                return props
            if args == ("shell", "wm", "size"):
                return "Physical size: 1080x2400\n"
            if args == ("shell", "wm", "density"):
                return "Physical density: 420\n"
            if args == ("shell", "cmd", "webviewupdate", "get-current-webview-package"):
                return "com.test.webview 1.2.3\n"
            if args == ("shell", "settings", "get", "secure", "enabled_accessibility_services"):
                return "\n"
            if args == ("shell", "settings", "get", "secure", "default_input_method"):
                return "com.google.android.inputmethod.latin/com.google.android.inputmethod.latin.LatinIME\n"
            if args == ("shell", "settings", "get", "global", "airplane_mode_on"):
                return "0\n"
            raise AssertionError(args)

        base = datetime(2026, 11, 26, 0, 0, 59, 999999, tzinfo=timezone.utc)

        class AdvancingDateTime(datetime):
            calls = 0

            @classmethod
            def now(cls, tz=None):
                value = base + timedelta(seconds=cls.calls)
                cls.calls += 1
                return value if tz is None else value.astimezone(tz)

        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "receipt.json"
            with patch.object(matrix, "datetime", AdvancingDateTime), \
                 patch.object(matrix, "list_adb_devices", return_value=[{"serial": serial, "state": "device"}]), \
                 patch.object(matrix, "_run_adb", side_effect=run_capture), \
                 patch.object(matrix, "_parse_webview", return_value={"package": "com.test.webview", "version": "1.2.3", "provider": "com.test.webview"}), \
                 patch.object(matrix, "_installed_apk_metadata", return_value=installed_apk_fixture()), \
                 patch.object(matrix, "_notification_permission", return_value="default"), \
                 patch.object(matrix, "_battery_optimization", return_value=("optimized", "reported-by-deviceidle-whitelist-absent")), \
                 patch.object(matrix, "_oem_policy", return_value=("allowed", {"source": "adb:oem-policy:vendor-settings", "observed_at": "2026-11-26T00:00:00Z", "evidence": "sha256:" + "0" * 64})), \
                 patch.object(matrix, "_network_mode", return_value="connected"), \
                 patch.object(matrix, "_screen_state", return_value=("interactive", "mWakefulness=Awake")):
                receipt = matrix.capture_receipt(
                    artifact=artifact_fixture(),
                    output=output,
                    slot_id="A13-Google",
                    serial=None,
                    adb="adb",
                    operator_id="operator",
                    authorization_ref="auth-record",
                    backend_id="controlled",
                )
            timestamp = receipt["generated_at"].replace("-", "").replace(":", "")
            self.assertEqual(receipt["receipt_id"].rsplit("-", 1)[1], timestamp)
            self.assertEqual(matrix.validate_receipt(receipt), [])
            self.assertEqual([test["id"] for test in receipt["tests"]], list(matrix.TEST_IDS))
            self.assertEqual(json.loads(output.read_text(encoding="utf-8")), receipt)
            self.assertTrue(output.exists())

    def test_capture_accepts_model_and_numeric_operator_backend_ids(self):
        serial = "R58M1234567"
        props = "\n".join(
            (
                "[ro.product.cpu.abilist]: [arm64-v8a]",
                "[ro.build.version.sdk]: [33]",
                "[ro.product.manufacturer]: [Google]",
                "[ro.product.model]: [2312DRA50G]",
                "[ro.build.version.release]: [13]",
                "[ro.build.fingerprint]: [google/pixel/pixel8:13/2026/1234567:user/release-keys]",
                "[ro.build.version.security_patch]: [2026-01-01]",
                "[ro.build.display.id]: [AOSP-2026]",
            )
        )

        def run_capture(_adb, selected_serial, *args):
            self.assertEqual(selected_serial, serial)
            if args == ("shell", "getprop"):
                return props
            if args == ("shell", "wm", "size"):
                return "Physical size: 1080x2400\n"
            if args == ("shell", "wm", "density"):
                return "Physical density: 420\n"
            if args == ("shell", "cmd", "webviewupdate", "get-current-webview-package"):
                return "com.test.webview 1.2.3\n"
            if args == ("shell", "settings", "get", "secure", "enabled_accessibility_services"):
                return "\n"
            if args == ("shell", "settings", "get", "secure", "default_input_method"):
                return "com.google.android.inputmethod.latin/com.google.android.inputmethod.latin.LatinIME\n"
            if args == ("shell", "settings", "get", "global", "airplane_mode_on"):
                return "0\n"
            raise AssertionError(args)

        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "receipt.json"
            with patch.object(matrix, "list_adb_devices", return_value=[{"serial": serial, "state": "device"}]), \
                 patch.object(matrix, "_run_adb", side_effect=run_capture), \
                 patch.object(matrix, "_parse_webview", return_value={"package": "com.test.webview", "version": "1.2.3", "provider": "com.test.webview"}), \
                 patch.object(matrix, "_installed_apk_metadata", return_value=installed_apk_fixture()), \
                 patch.object(matrix, "_notification_permission", return_value="default"), \
                 patch.object(matrix, "_battery_optimization", return_value=("optimized", "reported-by-deviceidle-whitelist-absent")), \
                 patch.object(matrix, "_oem_policy", return_value=("allowed", {"source": "adb:oem-policy:vendor-settings", "observed_at": "2026-11-26T00:00:00Z", "evidence": "sha256:" + "0" * 64})), \
                 patch.object(matrix, "_network_mode", return_value="connected"), \
                 patch.object(matrix, "_screen_state", return_value=("interactive", "mWakefulness=Awake")):
                receipt = matrix.capture_receipt(
                    artifact=artifact_fixture(),
                    output=output,
                    slot_id="A13-Google",
                    serial=None,
                    adb="adb",
                    operator_id="operator-2026",
                    authorization_ref="auth-record",
                    backend_id="backend-42",
                )
            self.assertEqual(receipt["device"]["model"], "2312DRA50G")
            self.assertEqual(receipt["operator"]["id"], "operator-2026")
            self.assertEqual(receipt["device"]["network"]["backend_id"], "backend-42")
            self.assertEqual(matrix.validate_receipt(receipt), [])

    def test_mixed_identifiers_survive_record_and_gate_but_bound_serial_is_rejected(self):
        model = "2312DRA50G"
        operator_id = "operator-2026"
        backend_id = "backend-42"
        with tempfile.TemporaryDirectory() as tmp:
            safe_root = Path(tmp) / "safe" / "A13-Google"
            safe_receipt = self._pass_receipt()
            safe_receipt["device"]["model"] = model
            safe_receipt["device"]["network"]["backend_id"] = backend_id
            safe_receipt["operator"]["id"] = operator_id
            safe_receipt["preconditions"]["backend_id"]["value"] = backend_id
            safe_receipt["preconditions"]["backend_id"]["evidence"] = backend_id
            safe_root.mkdir(parents=True, exist_ok=True)
            for test in safe_receipt["tests"]:
                evidence_path = safe_root / f"{test['id']}.log"
                evidence_path.write_text(json.dumps(proof_fixture(safe_receipt, test)), encoding="utf-8")
                test["evidence"] = [{
                    "path": evidence_path.name,
                    "sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest(),
                    "kind": "json",
                }]
            self.assertEqual(matrix.validate_receipt(safe_receipt, receipt_root=safe_root, check_evidence=True), [])

            record_path = safe_root / "record.json"
            record_path.write_text(json.dumps(safe_receipt), encoding="utf-8")
            failure_path = safe_root / "failure.json"
            failure_path.write_text(json.dumps({
                "failure_class": "device",
                "message": "The mixed model identity was observed.",
                "observed": "The mixed model identity was observed.",
                "reason": "The legitimate model and backend identifiers remain valid.",
            }), encoding="utf-8")
            matrix.record_test(
                record_path,
                "RD-ID-01",
                status="FAIL",
                observed="The mixed model identity was observed.",
                reason="The legitimate model and backend identifiers remain valid.",
                failure_class="device",
                evidence_paths=[failure_path],
                evidence_kinds=["json"],
            )
            self.assertEqual(matrix.validate_receipt(json.loads(record_path.read_text(encoding="utf-8"))), [])

            gate_receipts = [safe_receipt]
            gate_roots = [safe_root]
            for slot in (item for item in matrix.REQUIRED_SLOTS if item["required"] and item["slot_id"] != "A13-Google"):
                slot_root = Path(tmp) / "gate" / slot["slot_id"]
                gate_receipts.append(self._materialize_pass_receipt(slot_root, slot["slot_id"]))
                gate_roots.append(slot_root)
            gate = matrix.evaluate_gate(
                gate_receipts,
                matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                receipt_roots=gate_roots,
                expected_artifact=artifact_fixture(),
                expected_run_id="12345",
            )
            self.assertEqual(gate["status"], "PASS")

            raw_serial = "R58M1234567"
            bound = receipt_fixture()
            bound_digest = hashlib.sha256(raw_serial.encode("utf-8")).hexdigest()
            bound["device"].update(
                model=raw_serial,
                serial_sha256=bound_digest,
                serial_suffix=raw_serial[-4:],
                serial_length=len(raw_serial),
            )
            bound["receipt_id"] = f"A13-Google-{bound_digest[:12]}-20261126T000000Z"
            bound_errors = matrix.validate_receipt(bound)
            self.assertTrue(bound_errors)
            self.assertNotIn(raw_serial, "\n".join(bound_errors))


    def test_oem_policy_is_separate_from_battery_provenance_and_unknown_blocks_capture(self):
        self.assertEqual(matrix._oem_policy("adb", "serial", "io.github.hkhaobin.hermeswebui")[0], "unknown")
        serial = "R58M1234567"
        props = "\n".join(
            [
                "[ro.product.cpu.abilist]: [arm64-v8a,armeabi-v7a]",
                "[ro.build.version.sdk]: [33]",
                "[ro.product.manufacturer]: [Google]",
                "[ro.product.model]: [Pixel 8]",
                "[ro.build.version.release]: [13]",
                "[ro.build.fingerprint]: [google/pixel/pixel8:13/2026/1234567:user/release-keys]",
                "[ro.build.version.security_patch]: [2026-01-01]",
                "[ro.build.display.id]: [AOSP-2026]",
            ]
        )

        def run_capture(_adb, selected_serial, *args):
            self.assertEqual(selected_serial, serial)
            if args == ("shell", "getprop"):
                return props
            if args == ("shell", "wm", "size"):
                return "Physical size: 1080x2400\n"
            if args == ("shell", "wm", "density"):
                return "Physical density: 420\n"
            if args == ("shell", "cmd", "webviewupdate", "get-current-webview-package"):
                return "com.test.webview 1.2.3\n"
            if args == ("shell", "settings", "get", "secure", "enabled_accessibility_services"):
                return "\n"
            if args == ("shell", "settings", "get", "secure", "default_input_method"):
                return "com.google.android.inputmethod.latin/com.google.android.inputmethod.latin.LatinIME\n"
            if args == ("shell", "settings", "get", "global", "airplane_mode_on"):
                return "0\n"
            raise AssertionError(args)

        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "unknown-oem-policy.json"
            with patch.object(matrix, "list_adb_devices", return_value=[{"serial": serial, "state": "device"}]), \
                 patch.object(matrix, "_run_adb", side_effect=run_capture), \
                 patch.object(matrix, "_parse_webview", return_value={"package": "com.test.webview", "version": "1.2.3", "provider": "com.test.webview"}), \
                 patch.object(matrix, "_installed_apk_metadata", return_value=installed_apk_fixture()), \
                 patch.object(matrix, "_notification_permission", return_value="default"), \
                 patch.object(matrix, "_battery_optimization", return_value=("optimized", "reported-by-deviceidle-whitelist-absent")), \
                 patch.object(matrix, "_oem_policy", return_value=("unknown", {"source": "unknown", "observed_at": "2026-11-26T00:00:00Z", "evidence": "sha256:" + "0" * 64})), \
                 patch.object(matrix, "_network_mode", return_value="connected"), \
                 patch.object(matrix, "_screen_state", return_value=("interactive", "mWakefulness=Awake")):
                with self.assertRaises(matrix.BlockedError):
                    matrix.capture_receipt(
                        artifact=artifact_fixture(),
                        output=output,
                        slot_id="A13-Google",
                        serial=None,
                        adb="adb",
                        operator_id="operator",
                        authorization_ref="auth-record",
                        backend_id="controlled",
                    )
            self.assertFalse(output.exists())

    def test_fail_json_diagnostic_is_validated_without_pass_proof_envelope(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt_path = root / "receipt.json"
            receipt = self._materialize_pass_receipt(root)
            receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
            evidence = root / "failure.json"
            evidence.write_text(json.dumps({"failure_class": "device", "message": "The device identity check failed."}), encoding="utf-8")
            updated = matrix.record_test(
                receipt_path,
                "RD-ID-01",
                status="FAIL",
                observed="The device identity check failed.",
                reason="The diagnostic JSON recorded the bounded failure.",
                failure_class="device",
                evidence_paths=[evidence],
                evidence_kinds=["json"],
            )
            failed = next(item for item in updated["tests"] if item["id"] == "RD-ID-01")
            self.assertEqual(failed["status"], "FAIL")
            self.assertEqual(failed["evidence"][0]["kind"], "json")
            self.assertIsInstance(failed["started_at"], str)
            self.assertIsInstance(failed["finished_at"], str)
            self.assertEqual(matrix.validate_receipt(updated, receipt_root=root, check_evidence=True), [])

    def test_fail_json_rejects_malformed_and_pass_style_proof_payloads(self):
        for payload in (b"not-json", None):
            with self.subTest(payload_kind="malformed" if payload is not None else "pass-proof"), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                receipt = self._materialize_pass_receipt(root)
                failed = receipt["tests"][0]
                failed.update(
                    status="FAIL",
                    observed="The device identity check failed.",
                    reason="The diagnostic evidence did not satisfy the failure contract.",
                    failure_class="device",
                )
                evidence_path = root / "failure.json"
                if payload is None:
                    evidence = proof_fixture(receipt, failed)
                    evidence_path.write_text(json.dumps(evidence), encoding="utf-8")
                else:
                    evidence_path.write_bytes(payload)
                failed["evidence"] = [{"path": evidence_path.name, "sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest(), "kind": "json"}]
                receipt["aggregate_status"] = "FAIL"
                errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
                self.assertTrue(errors)
                self.assertTrue(any("evidence" in error or "failure_evidence" in error or "missing field" in error for error in errors), errors)

    def test_fail_json_rejects_malicious_nested_details_and_stale_serial_properties(self):
        raw_serial = "R58M1234567"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt = self._materialize_pass_receipt(root)
            failed = receipt["tests"][0]
            failed.update(
                status="FAIL",
                observed="The device identity check failed.",
                reason="The failure details were rejected.",
                failure_class="device",
            )
            receipt["device"].update(serial_sha256="0" * 64, serial_suffix="STALE", serial_length=9)
            evidence_path = root / "failure.json"
            evidence_path.write_text(json.dumps({
                "failure_class": "device",
                "message": "The device identity check failed.",
                "details": {raw_serial: {"nested": "PASS-style proof"}},
            }), encoding="utf-8")
            failed["evidence"] = [{"path": evidence_path.name, "sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest(), "kind": "json"}]
            receipt["aggregate_status"] = "FAIL"
            errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
            rendered = "\n".join(errors)
            self.assertTrue(errors)
            self.assertTrue(any("details" in error or "undeclared" in error for error in errors), errors)

    def test_unicode_separator_secret_assignments_reject_public_evidence_and_recording(self):
            for secret_assignment in ("api\u2003key=x", "password\tvalue=x", "password\u200b=\u200bvalue", "api_key\ufeff=\ufeffvalue"):
                with self.subTest(secret_assignment=secret_assignment), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    receipt = receipt_fixture()
                    evidence_path = root / "evidence.json"
                    evidence_path.write_text(secret_assignment, encoding="utf-8")
                    target = receipt["tests"][0]
                    target.update(
                        status="PASS",
                        expected=matrix.TEST_CONTRACT[target["id"]]["expected"],
                        observed=matrix.TEST_CONTRACT[target["id"]]["expected"],
                        reason="Evidence redaction was checked.",
                        failure_class=None,
                        evidence=[{
                            "path": evidence_path.name,
                            "sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest(),
                            "kind": "json",
                        }],
                        redaction_checked=True,
                    )
                    receipt["aggregate_status"] = "PASS"
                    errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
                    rendered = "\n".join(errors)
                    self.assertTrue(errors)
                    self.assertIn("secret", rendered.lower())
                    self.assertNotIn(secret_assignment, rendered)
                    receipt_path = root / "receipt.json"
                    receipt_path.write_text(json.dumps(receipt_fixture()), encoding="utf-8")
                    with self.assertRaises(matrix.HarnessError):
                        matrix.record_test(
                            receipt_path,
                            "RD-ID-01",
                            status="PASS",
                            observed=matrix.TEST_CONTRACT["RD-ID-01"]["expected"],
                            reason="Evidence redaction was checked.",
                            failure_class=None,
                            evidence_paths=[evidence_path],
                            evidence_kinds=["json"],
                        )

    def test_webview_version_exact_path_accepts_dotted_versions_and_scans_composites(self):
        receipt = receipt_fixture()
        receipt["device"]["webview"]["version"] = "131.0.6778.104"
        self.assertEqual(matrix.validate_receipt(receipt), [])

        receipt["device"]["webview"]["version"] = "131.0.6778.104-R58M1234567"
        errors = matrix.validate_receipt(receipt)
        rendered = "\n".join(errors)
        self.assertTrue(errors)
        self.assertNotIn("R58M1234567", rendered)

        unknown_path_errors = matrix._redaction_findings({
            "untrusted": {"device": {"webview": {"version": "131.0.6778.104"}}},
        })
        self.assertTrue(unknown_path_errors)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipts = []
            roots = []
            for slot in (item for item in matrix.REQUIRED_SLOTS if item["required"]):
                slot_root = root / slot["slot_id"]
                slot_receipt = self._materialize_pass_receipt(slot_root, slot["slot_id"])
                slot_receipt["device"]["webview"]["version"] = "131.0.6778.104"
                for test in slot_receipt["tests"]:
                    evidence_path = slot_root / test["evidence"][0]["path"]
                    evidence_path.write_text(json.dumps(proof_fixture(slot_receipt, test)), encoding="utf-8")
                    test["evidence"][0]["sha256"] = hashlib.sha256(evidence_path.read_bytes()).hexdigest()
                receipts.append(slot_receipt)
                roots.append(slot_root)
            gate = matrix.evaluate_gate(
                receipts,
                matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                receipt_roots=roots,
                expected_artifact=artifact_fixture(),
                expected_run_id="12345",
            )
            self.assertEqual(gate["status"], "PASS")

    def test_canonical_filename_scans_numeric_dotted_serial_fragments(self):
        artifact = artifact_fixture()
        unsafe_filename = "hermes-android-0.1.2-1234.5678.9012.apk"
        artifact["apk"]["filename"] = unsafe_filename
        errors = matrix.validate_release_artifact(artifact)
        rendered = "\n".join(errors)
        self.assertTrue(errors)
        self.assertNotIn(unsafe_filename, rendered)
        self.assertTrue(any("serial" in error.lower() or "redaction" in error.lower() for error in errors), errors)
        pinned = matrix._PINNED_RUNTIME_VERSION
        for separator in ("~", "+"):
            safe_artifact = artifact_fixture()
            safe_artifact["apk"]["filename"] = f"hermes-android-{pinned}{separator}canary.apk"
            self.assertEqual(matrix.validate_release_artifact(safe_artifact), [])
        unsafe_suffix = artifact_fixture()
        unsafe_suffix["apk"]["filename"] = f"hermes-android-{pinned}+123456789012.apk"
        unsafe_errors = matrix.validate_release_artifact(unsafe_suffix)
        self.assertTrue(unsafe_errors)
        self.assertNotIn("123456789012", "\n".join(unsafe_errors))

    def test_repository_canonical_value_is_whole_value_serial_scanned(self):
            for unsafe_repository in ("owner/R58M1234567", "owner/password=secret", "abcdefghijkl/hermes-android", "Abcdefghi/hermes-android", "abc-defghi/hermes-android", "abc_defghi/hermes-android", "abc\u200bdefghijk/hermes-android"):
                with self.subTest(repository=unsafe_repository):
                    artifact = artifact_fixture()
                    artifact["build"]["repository"] = unsafe_repository
                    errors = matrix.validate_artifact(artifact)
                    rendered = "\n".join(errors)
                    self.assertTrue(errors)
                    self.assertNotIn(unsafe_repository, rendered)
                    self.assertTrue(any("serial" in error.lower() or "secret" in error.lower() or "redaction" in error.lower() for error in errors), errors)

    def test_blocked_json_fails_closed_and_rejects_undeclared_aliases(self):
            cases = (
                ("{", "valid UTF-8 JSON"),
                (json.dumps({"device-id": "safe"}), "declared BLOCKED evidence field"),
                (json.dumps({"serial-sha256": "safe"}), "declared BLOCKED evidence field"),
            )
            for payload, expected in cases:
                with self.subTest(payload=payload), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    receipt = receipt_fixture()
                    target = receipt["tests"][0]
                    target.update(status="BLOCKED", observed="Blocked", reason="Evidence rejected", failure_class="device")
                    evidence_path = root / "blocked.json"
                    evidence_path.write_text(payload, encoding="utf-8")
                    target["evidence"] = [{
                        "path": evidence_path.name,
                        "sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest(),
                        "kind": "json",
                    }]
                    receipt["aggregate_status"] = "BLOCKED"
                    errors = matrix.validate_receipt(receipt, receipt_root=root, check_evidence=True)
                    rendered = "\n".join(errors)
                    self.assertTrue(errors)
                    self.assertIn(expected, rendered)
                    if "device-id" in payload or "serial-sha256" in payload:
                        self.assertNotIn("device-id", rendered)
                        self.assertNotIn("serial-sha256", rendered)
                    receipt_path = root / "receipt.json"
                    receipt_path.write_text(json.dumps(receipt_fixture()), encoding="utf-8")
                    with self.assertRaises(matrix.HarnessError):
                        matrix.record_test(
                            receipt_path,
                            "RD-ID-01",
                            status="BLOCKED",
                            observed="Blocked",
                            reason="Evidence rejected",
                            failure_class="device",
                            evidence_paths=[evidence_path],
                            evidence_kinds=["json"],
                        )

    def test_public_receipt_id_binding_rejects_fixture_and_foreign_identities(self):
            invalid_ids = (
                "fixture-receipt",
                "A14-Samsung-111111111111-20261126T000000Z",
                "A13-Google-222222222222-20261126T000000Z",
                "A13-Google-111111111111-20261127T000000Z",
            )
            for invalid_id in invalid_ids:
                with self.subTest(receipt_id=invalid_id):
                    receipt = receipt_fixture()
                    receipt["receipt_id"] = invalid_id
                    errors = matrix.validate_receipt(receipt)
                    self.assertTrue(errors)
                    self.assertNotIn(invalid_id, "\n".join(errors))
                    gate = matrix.evaluate_gate(
                        [receipt],
                        matrix.load_matrix(matrix.DEFAULT_MATRIX_PATH),
                        expected_artifact=artifact_fixture(),
                        expected_run_id="12345",
                    )
                    self.assertEqual(gate["status"], "BLOCKED")
                    with tempfile.TemporaryDirectory() as tmp:
                        root = Path(tmp)
                        receipt_path = root / "receipt.json"
                        receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
                        evidence_path = root / "safe.txt"
                        evidence_path.write_text("safe evidence\n", encoding="utf-8")
                        with self.assertRaises(matrix.HarnessError):
                            matrix.record_test(
                                receipt_path,
                                "RD-ID-01",
                                status="FAIL",
                                observed="Identity rejected",
                                reason="Receipt identity rejected",
                                failure_class="device",
                                evidence_paths=[evidence_path],
                                evidence_kinds=["device-metadata"],
                            )

    def test_record_test_hashes_relative_evidence_and_updates_aggregate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt_path = root / "receipt.json"
            receipt_path.write_text(json.dumps(receipt_fixture()), encoding="utf-8")
            evidence = root / "status.json"
            fixture = receipt_fixture()
            evidence.write_text(json.dumps(proof_fixture(fixture, fixture["tests"][0])), encoding="utf-8")
            updated = matrix.record_test(
                receipt_path,
                "RD-ID-01",
                status="PASS",
                observed=matrix.TEST_CONTRACT["RD-ID-01"]["expected"],
                reason="Artifact identity matched.",
                failure_class=None,
                evidence_paths=[evidence],
            )
            self.assertEqual(updated["tests"][0]["status"], "PASS")
            self.assertEqual(updated["aggregate_status"], "NOT RUN")
            self.assertEqual(updated["tests"][0]["evidence"][0]["sha256"], hashlib.sha256(evidence.read_bytes()).hexdigest())
            self.assertEqual(matrix.validate_receipt(updated), [])

    def test_record_test_revalidates_against_canonical_matrix_slot_identity(self):
        cases = (
            ("unknown-slot", {"slot_id": "unknown-slot"}),
            ("mismatched-slot", {"slot_id": "A14-Samsung"}),
        )
        for label, updates in cases:
            with self.subTest(slot=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                receipt = receipt_fixture()
                receipt["device"].update(updates)
                receipt_path = root / "receipt.json"
                receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
                evidence = root / "status.json"
                evidence.write_text("safe device metadata\n", encoding="utf-8")
                original = receipt_path.read_text(encoding="utf-8")
                observed = matrix.TEST_CONTRACT["RD-ID-01"]["expected"]
                with self.assertRaisesRegex(matrix.HarnessError, "matrix|slot|identity"):
                    matrix.record_test(
                        receipt_path,
                        "RD-ID-01",
                        status="FAIL",
                        observed=observed,
                        reason="The assigned slot identity was rejected.",
                        failure_class="device",
                        evidence_paths=[evidence],
                        evidence_kinds=["device-metadata"],
                    )
                self.assertEqual(receipt_path.read_text(encoding="utf-8"), original)

    def test_record_test_preserves_actual_installed_apk_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            receipt_path = root / "receipt.json"
            receipt = receipt_fixture()
            original = copy.deepcopy(receipt["tests"][0]["installed_apk"])
            receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
            evidence = root / "status.json"
            evidence.write_text(json.dumps(proof_fixture(receipt, receipt["tests"][0])), encoding="utf-8")
            updated = matrix.record_test(
                receipt_path,
                "RD-ID-01",
                status="PASS",
                observed=matrix.TEST_CONTRACT["RD-ID-01"]["expected"],
                reason="Installed package metadata matched the artifact.",
                failure_class=None,
                evidence_paths=[evidence],
                evidence_kinds=["json"],
            )
            self.assertEqual(updated["tests"][0]["installed_apk"], original)
            self.assertNotIn("filename", updated["tests"][0]["installed_apk"])


if __name__ == "__main__":
    unittest.main()
