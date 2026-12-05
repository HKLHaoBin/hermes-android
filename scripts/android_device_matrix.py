#!/usr/bin/env python3
"""Issue #14 Android device matrix and release-gate harness.

This module is deliberately read-only with respect to Android devices.  The
capture command only reads ADB metadata; it never installs an APK, changes
package-verifier settings, changes permissions, or changes battery policy.

A receipt is valid evidence only when it contains exact device, WebView, APK,
runtime, WebUI, and test identity.  The gate command never creates missing
receipts or devices: absent/blocked/not-run rows keep the release blocked.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import unicodedata
import zlib
from collections import OrderedDict
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, NoReturn

SCHEMA_VERSION = 1
RECEIPT_KIND = "android-device-acceptance"
ARTIFACT_KIND = "android-build-artifact"
REDACTION_POLICY_VERSION = "1"
EVIDENCE_SCHEMA_VERSION = 1
EXPECTED_REPOSITORY = "HKLHaoBin/hermes-android"
EXPECTED_WORKFLOW = "Build APK"
EXPECTED_ARTIFACT_NAME = "apk"
EXPECTED_APPLICATION_ID = "io.github.hkhaobin.hermeswebui"
STATUSES = ("PASS", "FAIL", "BLOCKED", "NOT RUN")
FAILURE_CLASSES = (
    "app",
    "service",
    "job",
    "notification",
    "webview",
    "network",
    "oem",
    "artifact",
    "device",
    "operator",
    "unknown",
)

TEST_IDS = (
    "RD-ID-01",
    "RD-INSTALL-01",
    "RD-INSTALL-02",
    "RD-COLD-01",
    "RD-UPGRADE-01",
    "RD-MIGRATION-01",
    "RD-ROLLBACK-01",
    "RD-RUNTIME-01",
    "RD-RUNTIME-02",
    "RD-RUNTIME-03",
    "RD-RUNTIME-04",
    "RD-RUNTIME-05",
    "RD-JOB-01",
    "RD-JOB-02",
    "RD-WEB-01",
    "RD-WEB-02",
    "RD-STREAM-01",
    "RD-STREAM-02",
    "RD-TERM-01",
    "RD-SAF-01",
    "RD-SAF-02",
    "RD-SAF-03",
    "RD-SAF-04",
    "RD-SAF-05",
    "RD-BG-01",
    "RD-BG-02",
    "RD-BG-03",
    "RD-BG-04",
    "RD-MEMORY-01",
    "RD-PROCESS-01",
    "RD-LARGE-01",
    "RD-UX-01",
    "RD-UX-02",
    "RD-UX-03",
    "RD-UX-04",
)


def _test_contract(expected: str, *evidence_kinds: str) -> dict[str, Any]:
    return {"expected": expected, "evidence_kinds": tuple(dict.fromkeys((*evidence_kinds, "json")))}


TEST_CONTRACT = {
    "RD-ID-01": _test_contract("Authorized physical device identity matches the assigned matrix slot.", "device-metadata", "json"),
    "RD-INSTALL-01": _test_contract("Exact signed APK installs without clearing application data.", "apk-install", "log"),
    "RD-INSTALL-02": _test_contract("Installed package reports the exact artifact application and version identity.", "apk-install", "json"),
    "RD-COLD-01": _test_contract("Cold start reaches the expected ready state.", "runtime-status", "log"),
    "RD-UPGRADE-01": _test_contract("Same-signer upgrade preserves application data and starts.", "apk-upgrade", "log"),
    "RD-MIGRATION-01": _test_contract("Existing application data migrates to the expected current schema without loss.", "migration", "json", "log"),
    "RD-ROLLBACK-01": _test_contract("Declared rollback path restores the previous known-good application state.", "rollback", "log"),
    "RD-RUNTIME-01": _test_contract("Runtime launches with the manifest payload and reaches ready state.", "runtime-status", "log"),
    "RD-RUNTIME-02": _test_contract("Hermes runtime and WebUI report the expected pinned revisions.", "runtime-status", "json"),
    "RD-RUNTIME-03": _test_contract("Capability diagnostics report the expected Android API and ABI.", "capabilities", "json"),
    "RD-RUNTIME-04": _test_contract("Runtime restart preserves the expected session and service state.", "runtime-status", "log"),
    "RD-RUNTIME-05": _test_contract("Unsupported capability is reported with an explicit bounded state.", "capabilities", "json"),
    "RD-JOB-01": _test_contract("An actual integrated Agent job completes with durable ledger state.", "job-ledger", "notification", "log"),
    "RD-JOB-02": _test_contract("A recovered job resumes or fails with bounded retry and notification state.", "job-ledger", "notification", "log"),
    "RD-WEB-01": _test_contract("WebView origin and feature isolation remain within the expected boundary.", "webview", "screenshot", "log"),
    "RD-WEB-02": _test_contract("WebView authentication and CSRF behavior match the expected policy.", "webview", "network", "log"),
    "RD-STREAM-01": _test_contract("Streaming response reaches the expected terminal state.", "stream", "log"),
    "RD-STREAM-02": _test_contract("Network loss and reconnect preserve the expected stream and session state.", "stream", "network", "log"),
    "RD-TERM-01": _test_contract("Terminal authentication and transport controls enforce the expected policy.", "terminal", "log"),
    "RD-SAF-01": _test_contract("Scoped-storage picker imports the selected file with an exact receipt.", "file-import", "json"),
    "RD-SAF-02": _test_contract("Unsupported or failed picker input produces the expected visible failure.", "file-import", "log"),
    "RD-SAF-03": _test_contract("Duplicate import handling preserves the expected file identity.", "file-import", "json"),
    "RD-SAF-04": _test_contract("Image import preserves the expected metadata and ownership.", "file-import", "json"),
    "RD-SAF-05": _test_contract("Large or non-image import remains within the expected storage boundary.", "file-import", "log"),
    "RD-BG-01": _test_contract("Locked-screen foreground operation preserves the expected job state.", "job-ledger", "notification", "log"),
    "RD-BG-02": _test_contract("Backgrounding preserves the expected service and job state.", "job-ledger", "notification", "log"),
    "RD-BG-03": _test_contract("Process death recovery produces the expected durable job state.", "job-ledger", "log"),
    "RD-BG-04": _test_contract("OEM battery policy and task removal produce the expected explicit outcome.", "job-ledger", "notification", "log"),
    "RD-MEMORY-01": _test_contract("Memory pressure preserves or recovers the expected runtime and job state.", "memory-pressure", "job-ledger", "log"),
    "RD-PROCESS-01": _test_contract("System process recreation restores the expected service and session state.", "process-recreation", "job-ledger", "log"),
    "RD-LARGE-01": _test_contract("Large-screen or foldable layout exposes every required surface at the expected usable size.", "large-screen", "layout", "screenshot"),
    "RD-UX-01": _test_contract("TalkBack exposes the expected labels and focus order.", "accessibility", "screenshot"),
    "RD-UX-02": _test_contract("The selected IME produces the expected input and focus behavior.", "ime", "screenshot"),
    "RD-UX-03": _test_contract("Rotation and font scale preserve the expected layout and interaction state.", "layout", "screenshot"),
    "RD-UX-04": _test_contract("Large-screen or split-screen layout preserves the expected usable surfaces.", "layout", "screenshot"),
}

SCENARIO_CONTRACT = {
    test_id: {
        "name": f"issue14:{test_id}",
        "assertions": (f"{test_id}:expected-state",),
    }
    for test_id in TEST_IDS
}
SCENARIO_CONTRACT.update(
    {
        "RD-MIGRATION-01": {"name": "migration", "assertions": ("data_migration", "schema_version")},
        "RD-JOB-01": {"name": "agent-job-completion", "assertions": ("job_started", "job_ledger", "notification")},
        "RD-JOB-02": {"name": "agent-job-recovery", "assertions": ("recovery_observed", "retry_bound", "notification")},
        "RD-MEMORY-01": {"name": "memory-pressure", "assertions": ("memory_pressure", "job_state")},
        "RD-PROCESS-01": {"name": "process-recreation", "assertions": ("process_recreation", "service_state")},
        "RD-LARGE-01": {"name": "large-screen", "assertions": ("capability_identity", "minimum_dimension_dp", "layout_surface")},
    }
)

# These are capability slots, not devices.  No model, serial, or result is
# stored here; an authorized run must provide those values in a receipt.
REQUIRED_SLOTS = (
    {"slot_id": "A13-Google", "api_level": 33, "oem": "Google", "abi": "arm64-v8a", "required": True, "tier": "M0"},
    {"slot_id": "A14-Samsung", "api_level": 34, "oem": "Samsung", "abi": "arm64-v8a", "required": True, "tier": "M0"},
    {"slot_id": "A15-Xiaomi", "api_level": 35, "oem": "Xiaomi", "abi": "arm64-v8a", "required": True, "tier": "M0"},
    {"slot_id": "A16-Google", "api_level": 36, "oem": "Google", "abi": "arm64-v8a", "required": True, "tier": "M0"},
    {"slot_id": "Large-screen", "api_level": 0, "oem": "any", "abi": "arm64-v8a", "required": True, "tier": "M1"},
    {"slot_id": "OEM-stress", "api_level": 0, "oem": "any", "abi": "arm64-v8a", "required": False, "tier": "M1"},
)

DEFAULT_MATRIX_PATH = Path(__file__).resolve().parents[1] / "docs" / "android-device-matrix.json"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SHA1 = re.compile(r"^[0-9a-f]{40}$")
_RUN_ID = re.compile(r"^[0-9]+$")
_RFC3339 = re.compile(
    r"^(?P<year>\d{4})-(?P<month>0[1-9]|1[0-2])-(?P<day>0[1-9]|[12]\d|3[01])T"
    r"(?P<hour>[01]\d|2[0-3]):(?P<minute>[0-5]\d):(?P<second>[0-5]\d)(?:\.\d+)?Z$"
)
_ANDROID_RELEASE_BY_API = {33: "13", 34: "14", 35: "15", 36: "16"}
_FINGERPRINT = re.compile(
    r"^(?P<brand>[^/:\s]+)/(?P<product>[^/:\s]+)/(?P<device>[^/:\s]+):"
    r"(?P<release>[0-9]+(?:\.[0-9]+)*)/(?P<build>[^/:\s]+)/(?P<incremental>[^/:\s]+):"
    r"(?P<variant>[^/:\s]+)/(?P<tags>[^/:\s]+)$"
)
_MAX_SERIAL_LENGTH = 256
_SERIAL_SCAN_CANDIDATE_MAX = 1024
_SERIAL_SCAN_TOKEN_MAX = 4096
_SERIAL_SCAN_INPUT_MAX = 64 * 1024
_SERIAL_SCAN_HASH_BUDGET = 1_000_000
_SERIAL_SCAN_CACHE_MAX = 4096
_MAX_EVIDENCE_FILES = 256
_MAX_EVIDENCE_BYTES = 64 * 1024 * 1024
_MAX_GATE_RECEIPTS = 64
_MAX_JSON_INPUT_BYTES = 4 * 1024 * 1024
_MAX_PNG_METADATA_BYTES = _MAX_JSON_INPUT_BYTES
_MAX_JSON_DEPTH = 64
_MAX_JSON_INTEGER_DIGITS = 1024
_MAX_IMAGE_DECODE_BYTES = 64 * 1024 * 1024
_MAX_DISPLAY_DIMENSION = 10_000
_MAX_DISPLAY_DENSITY = 1_000
_MAX_JPEG_RESTART_SEGMENTS = 4_096
_ADB_TIMEOUT_SECONDS = 30
_MAX_ADB_OUTPUT_BYTES = 4 * 1024 * 1024
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_JPEG_SIGNATURE = b"\xff\xd8\xff"
_SERIAL_SUFFIX_PATTERN = r"^[^\s\x00-\x1f\x7f-\x9f]{1,8}(?![\s\S])"
_SERIAL_SUFFIX = re.compile(_SERIAL_SUFFIX_PATTERN)
_DEVICE_IDLE_POLICY = re.compile(r"device(?:[^\w]|_)*idle", re.IGNORECASE)
_REPOSITORY_PATTERN = r"^[^/\s\x00-\x1f\x7f]+/[^/\s\x00-\x1f\x7f]+(?![\s\S])"
_REPOSITORY = re.compile(_REPOSITORY_PATTERN)
_OEM_POLICY_SOURCE_PATTERN = (
    r"^adb:oem-policy:"
    r"(?![uU][nN][kK][nN][oO][wW][nN](?:$|[-_.]))"
    r"(?![oO][pP][eE][rR][aA][tT][oO][rR](?:$|[-_.]))"
    r"(?![A-Za-z0-9_.-]*[dD][eE][vV][iI][cC][eE](?:[^\w]|_)*[iI][dD][lL][eE])"
    r"[A-Za-z0-9_.-]+(?![\s\S])"
)
_OEM_POLICY_EVIDENCE_PATTERN = r"^sha256:[0-9a-f]{64}(?![\s\S])"
_OEM_POLICY_SOURCE = re.compile(_OEM_POLICY_SOURCE_PATTERN)
_OEM_POLICY_EVIDENCE = re.compile(_OEM_POLICY_EVIDENCE_PATTERN)
_SECRET_KEY = re.compile(
    r"(?:^|_)(?:api[_-]?key|password|secret|token|cookie|authorization|"
    r"private[_-]?key|access[_-]?token|refresh[_-]?token)(?:_|$)",
    re.IGNORECASE,
)
_SECRET_ASSIGNMENT_NAME = (
    r"(?:api|password|secret|token|cookie|authorization|private|access|refresh)"
    r"(?:[\s._-]*(?:key|token|header|value|secret|password))*"
)
_SECRET_VALUE = re.compile(
    rf"(?:bearer\s+[A-Za-z0-9._~+/=-]+|"
    rf"(?<![A-Za-z0-9])[\"']?{_SECRET_ASSIGNMENT_NAME}[\"']?\s*[:=]\s*[\"']?[^\"'\s,}}]+)|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    re.IGNORECASE,
)
_SAFE_REDACTION_KEYS = {
    "authorization_ref",
    "raw_serial_stored",
    "secrets_stored",
    "patterns_checked",
    "policy_version",
}
_UNKNOWN_LITERALS = {
    "",
    "unknown",
    "n/a",
    "na",
    "none",
    "null",
    "<unknown>",
    "unset",
    "not available",
    "test-only",
    "fixture",
    "mock",
}
_EMULATOR_TRANSPORTS = {"emulator", "test", "mock", "fixture"}
_PRECONDITION_ENUMS = {
    "install_mode": ("installed",),
    "notification_permission": ("allow", "deny", "default"),
    "battery_optimization": ("optimized", "exempt"),
    "network_mode": ("connected", "disconnected", "airplane"),
    "screen_state": ("interactive", "non-interactive"),
}
_PRECONDITION_SOURCES = {
    "install_mode": "adb:pm-path",
    "notification_permission": "adb:appops",
    "battery_optimization": "adb:deviceidle",
    "network_mode": "adb:connectivity",
    "screen_state": "adb:power",
    "backend_id": "operator-authorization",
}
_BATTERY_OPTIMIZATION_EVIDENCE = re.compile(r"^reported-by-deviceidle(?:-whitelist(?:-absent)?)?$")
_RAW_SERIAL_VALUE = re.compile(
    r"(?<![A-Za-z0-9_])(?:raw[_ .-]?)?(?:device[_ .-]?)?serial(?:[_ .-]?(?:number|no))?[\"']?\s*[:=]\s*[\"']?[^\"'\s,}]+"
    r"|\badb\s+-s\s+\S+|^\s*\S+\s+(?:device|unauthorized|offline)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_SERIAL_LIKE_DIAGNOSTIC_FIELD = re.compile(r"^[A-Za-z0-9._:-]{9,}$")
_LOWERCASE_SERIAL_SHAPED_FIELD = re.compile(r"^[a-z][a-z0-9._]{8,}$")
_LOWERCASE_SERIAL_PREFIXED = re.compile(r"^[a-z][a-z0-9]{2,15}-[a-z]{1,6}[0-9]{6,}$")
_SAFE_PACKAGE_PREFIXES = ("com.", "org.", "net.", "io.", "android.", "androidx.")
_CANONICAL_PACKAGE_IDENTIFIER = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+$")
_CANONICAL_IME_COMPONENT_PATTERN = r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*/[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)*(?![\s\S])"
_CANONICAL_IME_COMPONENT = re.compile(_CANONICAL_IME_COMPONENT_PATTERN)
_CANONICAL_APK_FILENAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+~\-]*\.apk$")
_CANONICAL_PAYLOAD_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._~+-]*-[0-9a-f]{12}-webui-[0-9a-f]{16}(?![\s\S])"
_CANONICAL_PAYLOAD_ID = re.compile(_CANONICAL_PAYLOAD_ID_PATTERN)
_PINNED_RUNTIME_VERSION = "0.23.2~canary.20261118T064620Z-1"
_CANONICAL_WEBVIEW_VERSION = re.compile(r"^[0-9]+(?:\.[0-9]+)+$")
_CANONICAL_WEBVIEW_SEMANTIC_VERSION = re.compile(r"^[0-9]{2,3}\.0\.[0-9]{3,5}\.[0-9]{2,4}$")
_SAFE_REPOSITORY_IDENTITIES = frozenset({
    EXPECTED_REPOSITORY,
    "ExampleOwner/example-repo",
    "OtherOwner/other-repo",
    "Cloudflare/workers",
    "owner/repo",
})
_SAFE_REPOSITORY_OWNERS = frozenset({"hklhaobin", "exampleowner", "otherowner", "cloudflare", "owner"})
_SAFE_SERIAL_METADATA_FIELDS = frozenset({"serial_sha256", "serial_suffix", "serial_length", "identity_sha256", "preconditions_sha256", "data_before_sha256", "data_after_sha256"})
_SAFE_DIAGNOSTIC_PATH_ROOTS = frozenset({"receipt", "operator", "device", "artifact", "preconditions", "tests", "evidence", "payload", "runtime", "build", "apk"})
_SAFE_DIAGNOSTIC_PATH_FIELDS = frozenset({
    "slot_id", "device_id", "manufacturer", "model", "oem", "oem_skin", "abi", "android_release",
    "api_level", "build_fingerprint", "security_patch_level", "serial_sha256", "serial_suffix", "serial_length",
    "authorized", "authorization_ref", "is_emulator", "transport", "webview", "display", "input", "battery",
    "notification_permission", "network", "package", "package_name", "application_id", "ime", "provider", "value", "source",
    "observed_at", "evidence", "status", "expected", "observed", "reason", "failure_class", "installed_apk",
    "redaction", "artifact", "runtime", "build", "apk", "preconditions", "measurements", "assertions", "scenario", "bytes", "metadata",
    "name", "kind", "test_id", "receipt_id", "passed", "evidence_schema_version", "started_at", "finished_at", "preconditions_sha256",
    "capability", "identity_sha256", "sha256", "filename", "version", "version_name", "version_code", "size_bytes",
    "device", "operator", "tests", "test", "receipt", "webview", "input", "screen_capability", "display", "network", "structured_evidence", "proof",
    "aggregate_status", "receipt_kind", "schema_version", "redaction_checked", "raw_serial_stored", "secrets_stored", "patterns_checked",
    "install_mode", "screen_state", "network_mode", "battery_optimization", "backend_id", "notification_permission",
})
_POLICY_KEY_CANONICAL_NAMES = frozenset(_SAFE_REDACTION_KEYS) | _SAFE_DIAGNOSTIC_PATH_FIELDS | frozenset({
    "api_key", "password", "secret", "token", "cookie", "authorization", "private_key",
    "access_token", "refresh_token", "serial", "raw_serial", "device_serial", "serial_number",
    "serialno", "ro_serialno", "ro_boot_serialno",
})
_SAFE_EVIDENCE_SUFFIXES = frozenset({"log", "json", "txt", "bin", "png", "jpg", "jpeg"})
_FAILURE_DETAIL_FIELDS = frozenset({"context", "expected", "actual", "source", "error_code"})
_SAFE_DIAGNOSTIC_TOKENS = (
    frozenset(TEST_IDS)
    | frozenset(STATUSES)
    | frozenset(FAILURE_CLASSES)
    | frozenset(item["slot_id"] for item in REQUIRED_SLOTS)
    | frozenset(kind for contract in TEST_CONTRACT.values() for kind in contract["evidence_kinds"])
    | frozenset(value for values in _PRECONDITION_ENUMS.values() for value in values)
    | frozenset({"<redacted-serial>", "<unknown-serial>", "<redacted-secret>", "<redacted-serial-evidence>", "<redacted-evidence-path>", "redacted-evidence-path"})
)
_SAFE_DIAGNOSTIC_WORDS = frozenset({
    "aggregate", "alphabetic", "application", "assigned", "authorized", "authorization",
    "capability", "coherence", "compressed", "concrete", "decodable", "decompressed",
    "dimension", "directory", "fingerprint", "installed", "identifier", "integrated",
    "lowercase", "malformed", "manufacturer", "notification", "optimization", "payload",
    "permission", "placeholder", "precondition", "provenance", "redaction", "repository",
    "screenshot", "structured", "transport", "unredacted", "undeclared", "unsupported", "validation",
    "acceptance", "authentication", "behavior", "boundary", "completes", "controlled", "diagnostics", "identity",
    "interaction", "interactive", "isolation", "operation", "optimized", "ownership", "preserves", "reconnect", "recovered",
    "revisions", "surfaces", "deviceidle", "mwakefulness", "asleep", "awake", "dozing", "dreaming",
    "connectivity", "foreground", "background", "backgrounding", "recreation", "restores", "selected",
    "streaming", "duplicate", "permitted", "succeeded", "completion", "observation", "diagnostic", "candidate",
    "whitelist",
})
_SAFE_DIAGNOSTIC_TOKENS = _SAFE_DIAGNOSTIC_TOKENS | frozenset({
    "data_migration", "job_state", "schema_before", "schema_after", "records_before", "records_after",
    "serial-like",
    "pressure_event", "pressure_at", "ledger_preserved", "terminal_state", "pid_before", "pid_after",
    "recreated_at", "session_before", "session_after", "service_state", "minimum_dimension_dp",
    "capability_identity", "layout_surface", "notification_id", "notification_state", "retry_count",
    "retry_limit", "profile_id", "ledger_state", "ledger_rows", "recovery_state", "observed_state",
})
_SAFE_STABLE_DIAGNOSTIC_TOKENS = frozenset({
    "operator-01", "unit-test-authorization", "pixel-serial-redacted",
    "runtime-test", "controlled-lab", "arm64-v8a", "aosp-2026", "release-keys",
    "reported-by-deviceidle", "reported-by-deviceidle-whitelist", "reported-by-deviceidle-whitelist-absent",
    "mWakefulness=Awake", "mWakefulness=Dreaming", "mWakefulness=Asleep", "mWakefulness=Dozing",
    "adb:wm", "adb:pm-path", "adb:appops", "adb:deviceidle", "adb:connectivity", "adb:power",
    "adb:oem-policy:vendor-settings", "operator-authorization", EXPECTED_REPOSITORY,
}) | frozenset(_PRECONDITION_SOURCES.values())
_SAFE_STABLE_NUMERIC_ID = re.compile(r"^(?:job|profile|notification|session)-[0-9]{1,6}$")
_CANONICAL_RECEIPT_ID = re.compile(
    r"^(?P<slot>A13-Google|A14-Samsung|A15-Xiaomi|A16-Google|Large-screen|OEM-stress)-"
    r"(?P<digest>[0-9a-f]{12})-(?P<timestamp>[0-9]{8}T[0-9]{6}Z)$"
)
_SAFE_RECEIPT_DIAGNOSTIC_PATHS = frozenset({
    ("device", "slot_id"), ("device", "device_id"), ("device", "manufacturer"), ("device", "model"),
    ("device", "oem"), ("device", "oem_skin"), ("device", "abi"), ("device", "android_release"),
    ("device", "api_level"), ("device", "build_fingerprint"), ("device", "security_patch_level"),
    ("device", "serial_sha256"), ("device", "serial_suffix"), ("device", "serial_length"),
    ("device", "authorized"), ("device", "authorization_ref"), ("device", "is_emulator"), ("device", "transport"),
    ("device", "notification_permission"), ("device", "battery"), ("device", "screen_capability"),
    ("device", "webview", "package"), ("device", "webview", "provider"), ("device", "input", "ime"),
    ("device", "display", "width"), ("device", "display", "height"), ("device", "display", "density"),
    ("device", "network", "mode"), ("device", "network", "backend_id"),
    ("artifact", "apk", "filename"), ("artifact", "apk", "sha256"), ("artifact", "apk", "application_id"),
    ("artifact", "apk", "version_name"), ("artifact", "apk", "version_code"),
    ("artifact", "build", "repository"), ("artifact", "build", "workflow"), ("artifact", "build", "artifact_name"),
    ("artifact", "build", "run_id"), ("artifact", "build", "head_sha"),
    ("artifact", "runtime", "version"), ("artifact", "runtime", "sha256"), ("artifact", "runtime", "source_commit"),
    ("artifact", "runtime", "payload_id"), ("preconditions", "install_mode", "value"),
    ("preconditions", "install_mode", "source"), ("preconditions", "install_mode", "evidence"),
    ("preconditions", "notification_permission", "value"), ("preconditions", "network_mode", "value"),
    ("tests", "evidence", "path"), ("tests", "evidence", "sha256"), ("tests", "evidence", "kind"),
    ("tests", "installed_apk", "package_path"), ("tests", "installed_apk", "sha256"),
    ("tests", "installed_apk", "size_bytes"), ("tests", "installed_apk", "application_id"),
    ("tests", "installed_apk", "version_name"), ("tests", "installed_apk", "version_code"),
    ("tests", "id"), ("tests", "status"), ("tests", "expected"), ("tests", "observed"),
    ("tests", "reason"), ("tests", "failure_class"), ("tests", "redaction_checked"),
    ("preconditions", "install_mode"), ("preconditions", "notification_permission"),
    ("preconditions", "battery_optimization"), ("preconditions", "network_mode"),
    ("preconditions", "screen_state"), ("preconditions", "backend_id"),
    ("operator", "id"), ("operator", "authorization_ref"),
})
_SAFE_PROOF_DIAGNOSTIC_PATHS = frozenset({
    ("test_id",), ("receipt_id",), ("expected",), ("observed",), ("started_at",), ("finished_at",),
    ("status",), ("reason",), ("failure_class",), ("redaction_checked",),
    ("preconditions_sha256",), ("device", "slot_id"), ("device", "device_id"), ("device", "serial_sha256"),
    ("device", "identity_sha256"), ("artifact", "filename"), ("artifact", "sha256"), ("artifact", "identity_sha256"),
    ("installed_apk", "package_path"), ("installed_apk", "sha256"), ("installed_apk", "size_bytes"),
    ("installed_apk", "application_id"), ("installed_apk", "version_name"), ("installed_apk", "version_code"),
    ("scenario", "name"), ("capability", "kind"), ("capability", "minimum_dimension_dp"), ("capability", "source"),
    ("assertions", "name"), ("assertions", "expected"), ("assertions", "observed"), ("assertions", "passed"),
    ("measurements", "schema_before"), ("measurements", "schema_after"), ("measurements", "records_before"),
    ("measurements", "records_after"), ("measurements", "data_before_sha256"), ("measurements", "data_after_sha256"),
    ("measurements", "job_id"), ("measurements", "profile_id"), ("measurements", "ledger_state"),
    ("measurements", "ledger_rows"), ("measurements", "notification_id"), ("measurements", "notification_state"),
    ("measurements", "retry_count"), ("measurements", "retry_limit"), ("measurements", "terminal_state"),
    ("measurements", "recovery_state"), ("measurements", "pressure_event"), ("measurements", "pressure_at"),
    ("measurements", "ledger_preserved"), ("measurements", "pid_before"), ("measurements", "pid_after"),
    ("measurements", "recreated_at"), ("measurements", "session_before"), ("measurements", "session_after"),
    ("measurements", "service_state"), ("measurements", "minimum_dimension_dp"), ("measurements", "surfaces"),
    ("measurements", "observed_state"),
})
_INSTALLED_PATH = re.compile(r"^(?!.*(?:^|/)\.\.(?:/|$))/(?:data/app|product/app|system/app|system/priv-app)/[^\\\x00-\x1f\x7f-\x9f]+\.apk(?![\s\S])")
_EVIDENCE_PATH = re.compile(r"^(?!/)(?![A-Za-z]:)(?!.*(?:^|/)\.\.(?:/|$))[^\\\x00-\x1f\x7f-\x9f]+(?![\s\S])")
_KNOWN_PRECONDITION_PATTERN = (
    r"^(?!.*[\x00-\x1f\x7f-\x9f])"
    r"(?!.*[uU][nN][kK][nN][oO][wW][nN])"
    r"(?!.*(?:^|[^A-Za-z0-9])[aA][nN][yY](?:$|[^A-Za-z0-9]))"
    r"(?!.*(?:^|[-_\s])(?:[nN]/?[aA]|[nN][oO][nN][eE]|[nN][uU][lL][lL]|[uU][nN][sS][eE][tT]|"
    r"[fF][iI][xX][tT][uU][rR][eE]|[mM][oO][cC][kK]|[tT][eE][sS][tT][-_ ]?[oO][nN][lL][yY]|"
    r"[nN][oO][tT][-_ ]+[aA][vV][aA][iI][lL][aA][bB][lL][eE]|"
    r"[oO][pP][eE][rR][aA][tT][oO][rR]-[sS][eE][tT]-[bB][eE][fF][oO][rR][eE]-[rR][uU][nN])(?:$|[-_\s]))"
    r"(?=\S)(?=.*\S$).+(?![\s\S])"
)
_KNOWN_IDENTITY_PATTERN = _KNOWN_PRECONDITION_PATTERN
_RELEASE_APK_FILENAME_PATTERN = r"^(?:hermes-android-[A-Za-z0-9._+~\-]+|Hermes-Android)\.apk(?![\s\S])"
_RELEASE_APK_FILENAME = re.compile(_RELEASE_APK_FILENAME_PATTERN)
_DIAGNOSTIC_ALIGNMENT_SEPARATOR = r"[\u00a0\u061c\u1680\u1800-\u180a\u180e\u2000-\u200f\u2028\u2029\u202f\u205f\u2060-\u2064\u2066-\u206f\u3000\ufeff]"

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_BLOCKED = 2
EXIT_USAGE = 64


class _ArgumentUsageError(Exception):
    pass


class _SafeArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise _ArgumentUsageError(_safe_diagnostic_value(message))


class HarnessError(Exception):
    """Invalid input or an unusable evidence artifact."""


class BlockedError(HarnessError):
    """A required authorized prerequisite is absent."""


class _SerialScanBudget:
    """Bound serial-digest work across one public validation operation."""

    __slots__ = ("limit", "attempts", "exhausted", "cache", "shared", "aggregate")

    def __init__(self, limit: int | None = None, *, shared: bool = False, aggregate: bool = False) -> None:
        self.limit = _SERIAL_SCAN_HASH_BUDGET if limit is None else max(0, limit)
        self.attempts = 0
        self.exhausted = False
        self.cache: OrderedDict[tuple[str, str | None, str | None, int | None, bool], bool] = OrderedDict()
        self.shared = shared
        self.aggregate = aggregate

    def take(self) -> bool:
        if self.attempts >= self.limit:
            self.exhausted = True
            self.cache.clear()
            return False
        self.attempts += 1
        return True


class _EvidenceScanBudget:
    """Bound evidence-file count and bytes across one public operation."""

    __slots__ = ("max_files", "max_bytes", "files", "bytes", "cache")

    def __init__(self, max_files: int | None = None, max_bytes: int | None = None) -> None:
        self.max_files = _MAX_EVIDENCE_FILES if max_files is None else max(0, max_files)
        self.max_bytes = _MAX_EVIDENCE_BYTES if max_bytes is None else max(0, max_bytes)
        self.files = 0
        self.bytes = 0
        self.cache: dict[str, tuple[bytes, str | None, os.stat_result]] = {}

    @staticmethod
    def key(path: Path) -> str:
        try:
            return os.fspath(path.resolve(strict=False))
        except (OSError, RuntimeError, ValueError):
            return os.fspath(path)

    def has_cached(self, path: Path) -> bool:
        return self.key(path) in self.cache

    def cached(self, path: Path) -> tuple[tuple[bytes, str | None] | None, str | None]:
        entry = self.cache.get(self.key(path))
        if entry is None:
            return None, None
        try:
            current = path.stat()
        except (OSError, ValueError):
            return None, "evidence changed during the bounded read"
        if not stat.S_ISREG(getattr(current, "st_mode", 0)) or not _same_file_identity(entry[2], current):
            return None, "evidence changed during the bounded read"
        return (entry[0], entry[1]), None

    def cache_read(self, path: Path, data: bytes, identity: os.stat_result) -> None:
        self.cache[self.key(path)] = (data, None, identity)

    def cache_digest(self, path: Path, digest: str) -> None:
        key = self.key(path)
        entry = self.cache.get(key)
        if entry is not None:
            self.cache[key] = (entry[0], digest, entry[2])

    def cached_digest(self, path: Path) -> str | None:
        entry = self.cache.get(self.key(path))
        return entry[1] if entry is not None else None

    def reserve_file(self, path: Path | None = None) -> str | None:
        if path is not None and self.has_cached(path):
            return None
        if self.files >= self.max_files:
            return f"evidence exceeds aggregate file limit of {self.max_files}"
        self.files += 1
        return None

    def reserve_bytes(self, size: int, path: Path | None = None) -> str | None:
        if path is not None and self.has_cached(path):
            return None
        if size < 0 or self.bytes > self.max_bytes - size:
            return f"evidence exceeds aggregate byte limit of {self.max_bytes}"
        self.bytes += size
        return None


class _PngMetadataBudget:
    """Bound total decompressed textual metadata from one PNG."""

    __slots__ = ("limit", "used")

    def __init__(self, limit: int | None = None) -> None:
        self.limit = _MAX_PNG_METADATA_BYTES if limit is None else max(0, limit)
        self.used = 0

    def reserve(self, size: int) -> bool:
        if size < 0 or self.used > self.limit - size:
            return False
        self.used += size
        return True

    def error(self) -> str:
        return f"PNG screenshot metadata exceeds the aggregate decompressed text limit of {self.limit} bytes"


_SAFE_EVIDENCE_PATH = "<redacted-evidence-path>"
_SAFE_INPUT_PATH = "<redacted-input-path>"


def _safe_path_diagnostic(_path: Path | str) -> str:
    del _path
    return _SAFE_INPUT_PATH


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
    except OSError as exc:
        raise HarnessError(f"cannot read file: {_safe_path_diagnostic(path)}: {type(exc).__name__}") from exc
    return digest.hexdigest()


def _same_file_identity(first: os.stat_result, second: os.stat_result) -> bool:
    for field in ("st_dev", "st_ino", "st_size", "st_mtime_ns"):
        first_value = getattr(first, field, None)
        second_value = getattr(second, field, None)
        if first_value is not None and second_value is not None and first_value != second_value:
            return False
    return True


def _read_bounded_evidence(
    path: Path,
    *,
    root: Path | None = None,
    evidence_scan_budget: _EvidenceScanBudget | None = None,
) -> tuple[bytes | None, str | None]:
    """Read one descriptor and reject containment, size, and identity races."""
    root_real: Path | None = None
    root_path = root
    try:
        if root_path is not None:
            root_real = root_path.resolve(strict=True)
            if not path.resolve(strict=True).is_relative_to(root_real):
                return None, "evidence path escaped the receipt directory"
    except (OSError, RuntimeError, ValueError):
        return None, "evidence could not be read safely"

    if evidence_scan_budget is not None:
        cached, cache_error = evidence_scan_budget.cached(path)
        if cache_error is not None:
            return None, cache_error
        if cached is not None:
            return cached[0], None

    try:
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        descriptor = os.open(os.fspath(path), flags)
    except (OSError, RuntimeError, ValueError):
        return None, "evidence could not be read safely"

    def verify_location(observed: os.stat_result) -> str | None:
        if root_real is None or root_path is None:
            return None
        try:
            current_root = root_path.resolve(strict=True)
            current_path = path.resolve(strict=True)
            if current_root != root_real or not current_path.is_relative_to(root_real):
                return "evidence path escaped the receipt directory during the bounded read"
            current = path.stat()
        except (OSError, RuntimeError, ValueError):
            return "evidence changed during the bounded read"
        if not _same_file_identity(observed, current):
            return "evidence changed during the bounded read"
        return None

    try:
        before = os.fstat(descriptor)
        before_mode = getattr(before, "st_mode", None)
        if before_mode is not None and not stat.S_ISREG(before_mode):
            return None, "evidence is not a regular file"
        before_size = getattr(before, "st_size", None)
        if not isinstance(before_size, int) or before_size > _MAX_JSON_INPUT_BYTES:
            return None, "evidence exceeds the bounded JSON input limit"
        location_error = verify_location(before)
        if location_error is not None:
            return None, location_error
        if evidence_scan_budget is not None:
            evidence_limit_error = evidence_scan_budget.reserve_bytes(before_size, path)
            if evidence_limit_error is not None:
                return None, evidence_limit_error

        chunks: list[bytes] = []
        total = 0
        while total < before_size:
            chunk = os.read(descriptor, min(1024 * 1024, before_size - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)

        after = os.fstat(descriptor)
        after_mode = getattr(after, "st_mode", None)
        if after_mode is not None and not stat.S_ISREG(after_mode):
            return None, "evidence changed during the bounded read"
        after_size = getattr(after, "st_size", None)
        if not isinstance(after_size, int) or after_size > _MAX_JSON_INPUT_BYTES:
            return None, "evidence exceeds the bounded JSON input limit"
        if before_size != after_size or total != after_size:
            return None, "evidence changed during the bounded read"
        location_error = verify_location(after)
        if location_error is not None:
            return None, location_error
        data = b"".join(chunks)
        if evidence_scan_budget is not None:
            evidence_scan_budget.cache_read(path, data, after)
        return data, None
    except (OSError, ValueError):
        return None, "evidence could not be read safely"
    finally:
        try:
            os.close(descriptor)
        except OSError:
            pass


def _non_empty(value: Any, name: str, errors: list[str]) -> None:
    if not isinstance(value, str) or not value.strip():
        errors.append(f"{name} must be a non-empty string")


def _safe_identity_placeholder(value: str) -> str:
    if _SERIAL_LIKE_DIAGNOSTIC_FIELD.fullmatch(value.strip()):
        return "<unknown-serial>"
    return "<redacted-identity>"


def _known_identity(value: Any, name: str, errors: list[str]) -> None:
    _non_empty(value, name, errors)
    if isinstance(value, str) and not re.fullmatch(_KNOWN_IDENTITY_PATTERN, value):
        errors.append(f"{name} must contain a captured identity, not {_safe_identity_placeholder(value)}")


def _bounded_json_int(value: str) -> int:
    if len(value.lstrip("-")) > _MAX_JSON_INTEGER_DIGITS:
        raise ValueError("JSON integer exceeds the bounded digit limit")
    return int(value)


def _known_precondition(value: Any, name: str, errors: list[str]) -> None:
    _non_empty(value, name, errors)
    if isinstance(value, str) and not re.fullmatch(_KNOWN_PRECONDITION_PATTERN, value):
        errors.append(f"{name} must be known before a release PASS")


def _oem_policy_value(value: Any, name: str, errors: list[str]) -> None:
    if not isinstance(value, str) or value not in {"allowed", "restricted"}:
        errors.append(f"{name} must be an observed OEM policy state: allowed or restricted")


def _oem_policy_evidence(value: Any, name: str, errors: list[str]) -> None:
    if not _object_shape(
        value,
        name,
        required={"source", "observed_at", "evidence"},
        allowed={"source", "observed_at", "evidence"},
        errors=errors,
    ):
        return
    source = value.get("source")
    if not isinstance(source, str) or not _OEM_POLICY_SOURCE.fullmatch(source):
        errors.append(f"{name}.source must identify an authoritative OEM policy adb:oem-policy vendor observer")
    _timestamp(value.get("observed_at"), f"{name}.observed_at", errors)
    evidence = value.get("evidence")
    if not isinstance(evidence, str) or not _OEM_POLICY_EVIDENCE.fullmatch(evidence):
        errors.append(f"{name}.evidence must be a SHA-256 digest of captured OEM policy evidence")


def _battery_optimization_evidence(value: Any, name: str, errors: list[str]) -> None:
    if not isinstance(value, str) or not _BATTERY_OPTIMIZATION_EVIDENCE.fullmatch(value):
        errors.append(f"{name} must be the captured adb:deviceidle optimization provenance")


def _parse_installed_package_path(text: str) -> str:
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("package:"):
            path = line.removeprefix("package:").strip()
            if path and path.startswith("/") and ".." not in Path(path).parts:
                return path
    raise BlockedError("cannot capture the installed package APK path")


def _parse_installed_package_metadata(text: str, package: str) -> tuple[str, int]:
    if f"Package [{package}]" not in text:
        raise BlockedError(f"dumpsys package did not identify installed package {package}")
    version_code = re.search(r"\bversionCode=(\d+)\b", text)
    version_name = re.search(r"\bversionName=([^\s]+)", text)
    if not version_code or not version_name or not version_name.group(1).strip():
        raise BlockedError(f"dumpsys package did not expose exact version metadata for {package}")
    return version_name.group(1), int(version_code.group(1))


def _installed_apk_metadata(adb: str, serial: str, package: str) -> dict[str, Any]:
    package_path = _parse_installed_package_path(_run_adb(adb, serial, "shell", "pm", "path", package))
    package_dump = _run_adb(adb, serial, "shell", "dumpsys", "package", package)
    version_name, version_code = _parse_installed_package_metadata(package_dump, package)
    digest_output = _run_adb(adb, serial, "shell", "sha256sum", package_path)
    digest_match = re.search(r"\b([0-9a-fA-F]{64})\b", digest_output)
    if not digest_match:
        raise BlockedError("cannot capture the installed APK SHA-256")
    size_output = _run_adb(adb, serial, "shell", "stat", "-c", "%s", package_path)
    size_match = re.search(r"\b([0-9]+)\b", size_output)
    if not size_match or int(size_match.group(1)) <= 0:
        raise BlockedError("cannot capture the installed APK size")
    return {
        "package_path": package_path,
        "sha256": digest_match.group(1).lower(),
        "size_bytes": int(size_match.group(1)),
        "application_id": package,
        "version_name": version_name,
        "version_code": version_code,
    }


def _object_shape(
    value: Any,
    name: str,
    *,
    required: set[str],
    allowed: set[str],
    errors: list[str],
) -> bool:
    if not isinstance(value, dict):
        errors.append(f"{name} must be an object")
        return False
    errors.extend(f"{name} is missing required field {field}" for field in sorted(required - set(value)))
    errors.extend(
        f"{name} contains undeclared field {_diagnostic_field_name(field)}"
        for field in sorted(set(value) - allowed)
    )
    return True


def _secret_like_diagnostic_token(value: str) -> bool:
    token = value.strip("[](){}<>,\"'")
    if not token or token in _SAFE_DIAGNOSTIC_TOKENS or "." in token:
        return False
    lowered = token.lower()
    return len(token) >= 9 and any(
        marker in lowered
        for marker in ("bearer", "token", "secret", "password", "authorization", "cookie", "api_key", "access_token", "refresh_token")
    )


def _looks_like_lowercase_alpha_serial_component(token: str) -> bool:
    if not 9 <= len(token) <= _MAX_SERIAL_LENGTH or not token.isalpha() or not token.islower():
        return False
    return any(
        all(ord(token[index + offset + 1]) - ord(token[index + offset]) == 1 for offset in range(8))
        for index in range(len(token) - 8)
    )


def _looks_like_delimiter_mixed_serial_component(token: str) -> bool:
    match = re.fullmatch(r"(?P<letters>[A-Za-z]{8,12})(?P<digits>[0-9]{1,3})", token)
    if match is None:
        return False
    letters = match.group("letters")
    return len(set(letters.casefold())) * 10 >= len(letters) * 9


def _looks_like_lowercase_serial_token(
    value: str,
    *,
    allow_package_identifier: bool = False,
    allow_diagnostic_path: bool = False,
) -> bool:
    token = value.strip("[](){}<>,\"'")
    if re.fullmatch(r"[a-z]{1,6}[0-9]{6,}|[a-z][a-z0-9]{0,5}_(?:[a-z]{1,6})?[0-9]{6,}", token):
        return len(token) <= _MAX_SERIAL_LENGTH
    if not _LOWERCASE_SERIAL_SHAPED_FIELD.fullmatch(token):
        if not _LOWERCASE_SERIAL_PREFIXED.fullmatch(token):
            return False
    if token in _SAFE_DIAGNOSTIC_TOKENS or token in _SAFE_SERIAL_METADATA_FIELDS or token in _SAFE_DIAGNOSTIC_PATH_FIELDS:
        return False
    if allow_diagnostic_path and "." in token and token.split(".", 1)[0] in _SAFE_DIAGNOSTIC_PATH_ROOTS:
        return False
    if allow_package_identifier and _CANONICAL_PACKAGE_IDENTIFIER.fullmatch(token):
        return False
    if _LOWERCASE_SERIAL_PREFIXED.fullmatch(token):
        return len(token) <= _MAX_SERIAL_LENGTH
    if not any(separator in token for separator in "._"):
        if token.isalpha():
            return _looks_like_lowercase_alpha_serial_component(token)
        return bool(re.fullmatch(r"[a-z]{1,6}[0-9]{6,}", token))
    components = [part for part in re.split(r"[._]+", token) if part]
    if components and all(part.isalpha() for part in components):
        return any(_looks_like_lowercase_alpha_serial_component(part) for part in components)
    return len(components[0]) <= 6 and any(len(part) >= 9 for part in components) and any(separator in token for separator in "._")


def _looks_like_numeric_hyphenated_serial_token(value: str) -> bool:
    token = value.strip("[](){}<>,\"'")
    if not re.fullmatch(r"[0-9]+(?:-[0-9]+){2,}", token):
        return False
    return sum(len(part) for part in token.split("-")) >= 9


def _contains_public_serial_like_token(
    value: str,
    *,
    allow_package_identifier: bool = False,
    allow_stable_identifier: bool = False,
    allow_mixed_alphanumeric: bool = True,
    allow_grouped_mixed_serial: bool = True,
) -> bool:
    raw_value = value
    value = _normalize_serial_scan_text(value)
    grouped_candidates: list[str] = []
    if len(raw_value) <= _SERIAL_SCAN_INPUT_MAX:
        for match in re.finditer(
            r"(?<![A-Za-z0-9])([A-Za-z0-9]+(?:\s+[A-Za-z0-9]+){1,3})(?![A-Za-z0-9])",
            raw_value,
        ):
            parts = re.findall(r"[A-Za-z0-9]+", match.group(1))
            candidate = "".join(parts)
            if not 9 <= len(candidate) <= _MAX_SERIAL_LENGTH:
                continue
            mixed_parts = [
                part for part in parts
                if any(char.isalpha() for char in part) and any(char.isdigit() for char in part)
            ]
            digit_count = sum(char.isdigit() for char in candidate)
            mixed_shape = (
                digit_count >= 6
                and any(len(part) <= 4 for part in mixed_parts)
                and any(len(part) >= 6 for part in parts)
            )
            uppercase_alpha_shape = (
                all(part.isalpha() and part.isupper() for part in parts)
                and sum(len(part) for part in parts) >= 9
                and any(len(part) <= 6 for part in parts)
                and any(len(part) >= 8 for part in parts)
            )
            if mixed_shape or uppercase_alpha_shape:
                grouped_candidates.append(candidate)
    base_candidates = (
        *((candidate, True) for candidate in grouped_candidates),
        *((candidate, False) for candidate in re.findall(r"(?<![A-Za-z0-9])[A-Za-z0-9._~/+:;|-]{9,}(?![A-Za-z0-9])", value)),
        *((candidate, False) for candidate in re.findall(r"(?<![A-Za-z0-9])[a-z][a-z0-9]*(?:[._][a-z0-9._]*)+(?![A-Za-z0-9])", value)),
    )
    component_candidates: list[tuple[str, bool]] = []
    if len(raw_value) <= _SERIAL_SCAN_INPUT_MAX:
        for candidate, whitespace_grouped in base_candidates:
            if (
                _known_safe_stable_identifier(candidate, allow_receipt_id=allow_stable_identifier)
                or _RFC3339.fullmatch(candidate)
            ):
                continue
            if not re.search(r"[-:;/~+;|]", candidate):
                continue
            for component in re.split(r"[-:;/~+;|]+", candidate):
                if _looks_like_delimiter_mixed_serial_component(component):
                    return True
                mixed_component = (
                    any(char.isalpha() for char in component)
                    and any(char.isdigit() for char in component)
                )
                numeric_component = component.isdigit() and len(component) >= 9
                if 9 <= len(component) <= _MAX_SERIAL_LENGTH and (mixed_component or numeric_component):
                    component_candidates.append((component, whitespace_grouped))
    candidates = (*base_candidates, *component_candidates)
    return any(
        candidate.casefold() not in _SAFE_SERIAL_METADATA_FIELDS
        and _public_serial_like_token(
            candidate,
            allow_package_identifier=allow_package_identifier,
            allow_stable_identifier=allow_stable_identifier,
            allow_mixed_alphanumeric=(True if whitespace_grouped else allow_mixed_alphanumeric),
            allow_grouped_mixed_serial=(True if whitespace_grouped else allow_grouped_mixed_serial),
        )
        for candidate, whitespace_grouped in candidates
    )


def _diagnostic_path_segments(path: str) -> tuple[str, ...]:
    return tuple(re.findall(r"[A-Za-z_][A-Za-z0-9_-]*", path))


def _is_package_identifier_field(path: str) -> bool:
    return _diagnostic_path_segments(path) in {
        ("device", "webview", "package"),
        ("device", "webview", "provider"),
        ("artifact", "apk", "application_id"),
        ("tests", "installed_apk", "application_id"),
    }


def _is_ime_identifier_field(path: str) -> bool:
    return _diagnostic_path_segments(path) == ("device", "input", "ime")


def _package_components_have_unsafe_serial(value: str) -> bool:
    scan_values = [value, *(side for side in value.split("/") if side)]
    scan_values.extend(component for side in value.split("/") for component in side.split(".") if component)
    return any(
        _public_serial_like_token(
            candidate,
            allow_package_identifier=False,
            allow_stable_identifier=False,
            allow_mixed_alphanumeric=True,
            allow_grouped_mixed_serial=True,
        )
        for candidate in scan_values
    )


def _field_allows_package_identifier(path: str, key: str, value: Any = None) -> bool:
    normalized = key.casefold().replace("-", "_").replace(".", "_")
    segments = _diagnostic_path_segments(path)
    if normalized == "application_id":
        allowed_path = segments in {("artifact", "apk"), ("tests", "installed_apk")}
    elif normalized in {"package", "provider"}:
        allowed_path = segments == ("device", "webview")
    elif normalized == "ime":
        allowed_path = segments == ("device", "input")
    else:
        return False
    return allowed_path and (
        value is None
        or (
            isinstance(value, str)
            and (
                (_is_ime_identifier_field(f"{path}.{key}") and _CANONICAL_IME_COMPONENT.fullmatch(value) is not None)
                or (not _is_ime_identifier_field(f"{path}.{key}") and _CANONICAL_PACKAGE_IDENTIFIER.fullmatch(value) is not None)
            )
        )
    )


def _field_allows_generic_mixed_identifier(path: str) -> bool:
    """Allow mixed identifiers only at exact canonical identity paths."""
    segments = _diagnostic_path_segments(path)
    safe_paths = {
        ("device", "abi"), ("device", "device_id"), ("device", "manufacturer"), ("device", "model"),
        ("device", "oem"), ("device", "oem_skin"), ("device", "network", "backend_id"),
        ("device", "webview", "package"), ("device", "webview", "provider"), ("device", "input", "ime"),
        ("operator", "id"), ("operator", "authorization_ref"),
        ("artifact", "apk", "application_id"),
        ("artifact", "build", "repository"), ("artifact", "build", "workflow"),
        ("artifact", "build", "artifact_name"), ("artifact", "build", "run_id"),
        ("artifact", "runtime", "version"), ("artifact", "runtime", "payload_id"),
        ("preconditions", "backend_id", "value"), ("preconditions", "backend_id", "evidence"),
        ("preconditions", "install_mode", "observed_at"), ("preconditions", "notification_permission", "observed_at"),
        ("preconditions", "battery_optimization", "observed_at"), ("preconditions", "network_mode", "observed_at"),
        ("preconditions", "screen_state", "observed_at"), ("preconditions", "backend_id", "observed_at"),
        ("device", "battery", "oem_policy_evidence", "observed_at"), ("generated_at",),
        ("tests", "installed_apk", "application_id"), ("tests", "installed_apk", "version_name"),
        ("tests", "installed_apk", "version_code"),
    }
    return tuple(segments) not in safe_paths


def _field_allows_grouped_mixed_serial(path: str) -> bool:
    """Keep punctuation-based grouped serial rejection off ordinary identifiers."""
    segments = _diagnostic_path_segments(path)
    return not segments or segments[-1] not in {
        "abi", "backend_id", "device_id", "id", "manufacturer", "model", "oem", "oem_skin", "operator_id",
    }


def _canonical_artifact_identifier_allowed(path: str, value: Any) -> bool:
    segments = _diagnostic_path_segments(path)
    if segments == ("artifact", "artifact_kind"):
        return value == ARTIFACT_KIND
    if segments == ("artifact", "apk", "filename") or (
        len(segments) >= 4
        and segments[0] in TEST_IDS
        and segments[-2:] == ("artifact", "filename")
        and (
            (len(segments) == 5 and segments[1:3] == ("evidence", "bytes"))
            or (len(segments) == 4 and segments[1:2] == ("structured_evidence",))
        )
    ):
        return isinstance(value, str) and _CANONICAL_APK_FILENAME.fullmatch(value) is not None
    if segments == ("artifact", "build", "run_id"):
        return isinstance(value, str) and _RUN_ID.fullmatch(value) is not None
    if segments == ("artifact", "build", "artifact_name"):
        return value == EXPECTED_ARTIFACT_NAME
    if segments == ("artifact", "build", "repository"):
        return isinstance(value, str) and _REPOSITORY.fullmatch(value) is not None
    if segments == ("artifact", "runtime", "payload_id"):
        return isinstance(value, str) and _CANONICAL_PAYLOAD_ID.fullmatch(value) is not None
    return False


def _canonical_digest_value_allowed(path: str, value: Any) -> bool:
    if not isinstance(value, str):
        return False
    segments = _diagnostic_path_segments(path)
    if segments == ("device", "battery", "oem_policy_evidence", "evidence"):
        return re.fullmatch(r"sha256:[0-9a-f]{64}", value) is not None
    digest_fields = {
        ("artifact", "apk", "sha256"), ("artifact", "apk", "signer_sha256"),
        ("artifact", "build", "head_sha"), ("artifact", "runtime", "sha256"),
        ("artifact", "runtime", "source_commit"), ("artifact", "webui_revision"),
        ("device", "serial_sha256"), ("device", "identity_sha256"),
        ("preconditions_sha256",),
    }
    if segments in digest_fields or segments in {
        ("tests", "installed_apk", "sha256"), ("tests", "evidence", "sha256"),
    }:
        return bool(_SHA1.fullmatch(value) or _SHA256.fullmatch(value))
    if segments and segments[0] in TEST_IDS:
        exact_tails = (
            ("evidence", "bytes", "device", "serial_sha256"),
            ("evidence", "bytes", "device", "identity_sha256"),
            ("evidence", "bytes", "artifact", "sha256"),
            ("evidence", "bytes", "artifact", "identity_sha256"),
            ("evidence", "bytes", "preconditions_sha256"),
            ("evidence", "bytes", "measurements", "data_before_sha256"),
            ("evidence", "bytes", "measurements", "data_after_sha256"),
            ("structured_evidence", "device", "serial_sha256"),
            ("structured_evidence", "device", "identity_sha256"),
            ("structured_evidence", "artifact", "sha256"),
            ("structured_evidence", "artifact", "identity_sha256"),
            ("structured_evidence", "preconditions_sha256"),
        )
        return segments[1:] in exact_tails and bool(_SHA1.fullmatch(value) or _SHA256.fullmatch(value))
    return False


def _canonical_stable_value_allowed(path: str, value: Any) -> bool:
    if not isinstance(value, str):
        return False
    segments = _diagnostic_path_segments(path)
    if segments == ("artifact", "apk", "version_name") or segments == ("artifact", "runtime", "version"):
        return (
            _known_safe_stable_identifier(value, allow_receipt_id=False)
            or re.fullmatch(r"[0-9]+\.[0-9]+(?:\.[0-9]+)*(?:~[A-Za-z0-9._-]+)?", value) is not None
        )
    if segments == ("device", "android_release"):
        return re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", value) is not None
    if segments == ("device", "webview", "version"):
        return _CANONICAL_WEBVIEW_VERSION.fullmatch(value) is not None
    if segments == ("device", "build_fingerprint"):
        return _FINGERPRINT.fullmatch(value) is not None
    if segments == ("receipt_kind",):
        return value == RECEIPT_KIND
    if segments and segments[0] in TEST_IDS and segments[-2:] == ("scenario", "name"):
        return value == SCENARIO_CONTRACT[segments[0]]["name"]
    return False


def _contains_numeric_hyphenated_serial_fragment(value: str) -> bool:
    for match in re.finditer(r"(?<![A-Za-z0-9])[0-9]+(?:-[0-9]+){2,}(?![A-Za-z0-9])", value):
        if _looks_like_numeric_hyphenated_serial_token(match.group(0)):
            return True
    return False


def _contains_alphanumeric_hyphenated_serial_fragment(value: str) -> bool:
    pattern = r"(?<![A-Za-z0-9])[A-Za-z][A-Za-z0-9]{2,}(?:[-_.][0-9]{3,})+(?![A-Za-z0-9])"
    for match in re.finditer(pattern, value):
        parts = re.split(r"[-_.]+", match.group(0))
        first = parts[0]
        numeric_parts = [part for part in parts[1:] if part.isdigit()]
        if sum(len(part) for part in numeric_parts) < 6:
            continue
        if any(char.isupper() or char.isdigit() for char in first) or len(first) <= 4:
            return True
    return False


def _contains_numeric_dotted_serial_fragment(
    value: str,
    *,
    allow_canonical_webview_version: bool = False,
) -> bool:
    for match in re.finditer(r"(?<![A-Za-z0-9])[0-9]+(?:\.[0-9]+){2,}(?![A-Za-z0-9])", value):
        parts = match.group(0).split(".")
        if sum(len(part) for part in parts) >= 9:
            if allow_canonical_webview_version and _CANONICAL_WEBVIEW_SEMANTIC_VERSION.fullmatch(match.group(0)):
                continue
            return True
    return False


def _contains_long_numeric_serial_fragment(value: str) -> bool:
    return re.search(r"(?<![A-Za-z0-9])[0-9]{9,}(?![A-Za-z0-9])", value) is not None


def _contains_serial_shaped_digest_component(value: str) -> bool:
    return re.fullmatch(r"[A-Za-z]{3,}[0-9]{3,}", value) is not None


def _contains_alpha_only_repository_serial_fragment(value: str) -> bool:
    value = _normalize_serial_scan_text(value)
    if value in _SAFE_REPOSITORY_IDENTITIES:
        return False
    owner = value.split("/", 1)[0]
    if owner.casefold() in _SAFE_REPOSITORY_OWNERS:
        return False
    letters = re.sub(r"[^A-Za-z]", "", owner)
    if not letters:
        return False
    diversity = len(set(letters.casefold())) * 10 >= len(letters) * 9
    if re.fullmatch(r"[A-Za-z]{9,11}", owner) and diversity:
        return True
    if re.fullmatch(r"[A-Za-z]+(?:[._-][A-Za-z]+)+", owner) and 9 <= len(letters) <= 11 and diversity:
        return True
    for component in value.split("/"):
        if not re.fullmatch(r"[A-Za-z]{12,}", component):
            continue
        if component.casefold() in _SAFE_DIAGNOSTIC_WORDS:
            continue
        if len(set(component.casefold())) * 10 >= len(component) * 9:
            return True
    return False


def _canonical_composite_value_has_unsafe_serial(
    value: str,
    *,
    split_pattern: str,
    allow_numeric_components: bool = False,
    allow_canonical_webview_version: bool = False,
    serial_sha256: str | None = None,
    serial_suffix: str | None = None,
    serial_length: int | None = None,
    serial_scan_budget: _SerialScanBudget | None = None,
) -> bool:
    if serial_sha256 and _serial_digest_matches_uncached(
        value,
        serial_sha256,
        serial_suffix,
        serial_length,
        serial_scan_budget=serial_scan_budget,
        force_fallback=True,
    ):
        return True
    if _contains_numeric_hyphenated_serial_fragment(value):
        return True
    if _contains_alphanumeric_hyphenated_serial_fragment(value):
        return True
    normalized_value = _normalize_serial_scan_text(value)
    if _contains_numeric_dotted_serial_fragment(
        normalized_value,
        allow_canonical_webview_version=allow_canonical_webview_version,
    ):
        return True
    whole_candidates = re.findall(r"(?<![A-Za-z0-9])[A-Za-z0-9._~+:-]{9,}(?![A-Za-z0-9])", normalized_value)
    for candidate in whole_candidates:
        candidate_parts = [part for part in re.split(r"[-_.:]+", candidate) if part]
        numeric_parts = [part for part in candidate_parts if part.isdigit()]
        if allow_numeric_components and len(numeric_parts) == 1 and len(numeric_parts[0]) >= 9 and all(
            part.isalpha() for part in candidate_parts if not part.isdigit()
        ):
            continue
        if _looks_like_grouped_mixed_serial_token(candidate):
            return True
    components = [component for component in re.split(split_pattern, value) if component]
    unsafe_group: list[str] = []
    group_has_serial_seed = False

    def flush_group() -> bool:
        return group_has_serial_seed and len(unsafe_group) > 1 and _public_serial_like_token(
            "-".join(unsafe_group),
            allow_package_identifier=False,
        )

    for component in components:
        safe_component = (
            (allow_numeric_components and component.isdigit())
            or component.casefold() in _SAFE_DIAGNOSTIC_WORDS
            or component in _SAFE_DIAGNOSTIC_TOKENS
        )
        if safe_component:
            if flush_group():
                return True
            unsafe_group = []
            group_has_serial_seed = False
            continue
        if _public_serial_like_token(component, allow_package_identifier=False):
            return True
        if (
            (len(component) >= 4 and any(char.isupper() for char in component) and any(char.isdigit() for char in component))
            or (component.isalpha() and component.isupper() and len(component) >= 3)
        ):
            group_has_serial_seed = True
        unsafe_group.append(component)
    return flush_group()


def _canonical_value_has_unsafe_serial(
    path: str,
    value: str,
    *,
    serial_sha256: str | None = None,
    serial_suffix: str | None = None,
    serial_length: int | None = None,
    serial_scan_budget: _SerialScanBudget | None = None,
) -> bool:
    segments = _diagnostic_path_segments(path)
    is_artifact_filename = segments == ("artifact", "apk", "filename") or (
        len(segments) >= 4
        and segments[0] in TEST_IDS
        and segments[-2:] == ("artifact", "filename")
        and (
            (len(segments) == 5 and segments[1:3] == ("evidence", "bytes"))
            or (len(segments) == 4 and segments[1:2] == ("structured_evidence",))
        )
    )
    if is_artifact_filename:
        normalized_value = _normalize_serial_scan_text(value)
        if serial_sha256 and _serial_digest_matches_uncached(
            normalized_value,
            serial_sha256,
            serial_suffix,
            serial_length,
            serial_scan_budget=serial_scan_budget,
            force_fallback=True,
        ):
            return True
        if _contains_numeric_dotted_serial_fragment(normalized_value):
            return True
        filename_scan_value = normalized_value.replace(_PINNED_RUNTIME_VERSION, "")
        if _contains_numeric_dotted_serial_fragment(filename_scan_value):
            return True
        if _PINNED_RUNTIME_VERSION in normalized_value and re.search(r"[+~][0-9]{9,}(?:\.\d+)*\.apk$", normalized_value):
            return True
        return _canonical_composite_value_has_unsafe_serial(
            filename_scan_value,
            split_pattern=r"[._~-]+",
            allow_numeric_components=True,
            serial_sha256=serial_sha256,
            serial_suffix=serial_suffix,
            serial_length=serial_length,
            serial_scan_budget=serial_scan_budget,
        )
    if segments == ("artifact", "build", "repository"):
        if serial_sha256 and _serial_digest_matches_uncached(
            value,
            serial_sha256,
            serial_suffix,
            serial_length,
            serial_scan_budget=serial_scan_budget,
            force_fallback=True,
        ):
            return True
        if _contains_public_serial_like_token(
            value,
            allow_package_identifier=False,
            allow_stable_identifier=False,
            allow_mixed_alphanumeric=True,
            allow_grouped_mixed_serial=True,
        ):
            return True
        if _contains_numeric_hyphenated_serial_fragment(value) or _contains_alphanumeric_hyphenated_serial_fragment(value):
            return True
        if _contains_alpha_only_repository_serial_fragment(value):
            return True
        return any(
            any(char.isdigit() for char in component)
            and _public_serial_like_token(
                component,
                allow_package_identifier=False,
                allow_mixed_alphanumeric=True,
            )
            for component in value.split("/")
        )
    if segments == ("artifact", "runtime", "payload_id"):
        if _CANONICAL_PAYLOAD_ID.fullmatch(value):
            payload_prefix, webui_digest = value.rsplit("-webui-", 1)
            version, runtime_digest = payload_prefix.rsplit("-", 1)
            if serial_sha256 and any(
                _serial_digest_matches_uncached(
                    component,
                    serial_sha256,
                    serial_suffix,
                    serial_length,
                    serial_scan_budget=serial_scan_budget,
                    force_fallback=True,
                )
                for component in (runtime_digest, webui_digest)
            ):
                return True
            if any(
                _contains_long_numeric_serial_fragment(component)
                or _contains_serial_shaped_digest_component(component)
                for component in (runtime_digest, webui_digest)
            ):
                return True
            if version == _PINNED_RUNTIME_VERSION:
                return False
            value = version
        return _canonical_composite_value_has_unsafe_serial(
            value,
            split_pattern=r"[._~-]+",
            serial_sha256=serial_sha256,
            serial_suffix=serial_suffix,
            serial_length=serial_length,
            serial_scan_budget=serial_scan_budget,
        )
    if segments == ("artifact", "apk", "version_name") or segments == ("artifact", "runtime", "version"):
        if segments == ("artifact", "runtime", "version") and value == _PINNED_RUNTIME_VERSION:
            return False
        return _canonical_composite_value_has_unsafe_serial(
            value,
            split_pattern=r"[._~-]+",
            serial_sha256=serial_sha256,
            serial_suffix=serial_suffix,
            serial_length=serial_length,
            serial_scan_budget=serial_scan_budget,
        )
    if segments == ("device", "build_fingerprint"):
        return _canonical_composite_value_has_unsafe_serial(
            value,
            split_pattern=r"[/ :.]+",
            serial_sha256=serial_sha256,
            serial_suffix=serial_suffix,
            serial_length=serial_length,
            serial_scan_budget=serial_scan_budget,
        )
    if segments == ("device", "webview", "version"):
        return _canonical_composite_value_has_unsafe_serial(
            value,
            split_pattern=r"[.~-]+",
            allow_numeric_components=True,
            allow_canonical_webview_version=True,
            serial_sha256=serial_sha256,
            serial_suffix=serial_suffix,
            serial_length=serial_length,
            serial_scan_budget=serial_scan_budget,
        )
    return False


def _known_safe_stable_identifier(token: str, *, allow_receipt_id: bool) -> bool:
    if token in _SAFE_STABLE_DIAGNOSTIC_TOKENS or _SAFE_STABLE_NUMERIC_ID.fullmatch(token):
        return True
    if token in {
        *(f"issue14:{known}" for known in TEST_IDS),
        *(f"{known}:expected-state" for known in TEST_IDS),
    }:
        return True
    if re.fullmatch(
        rf"(?:evidence/)?(?:{'|'.join(re.escape(test_id) for test_id in TEST_IDS)})\.(?:log|json|txt|bin|png|jpg|jpeg)",
        token,
    ):
        return True
    if _FINGERPRINT.fullmatch(token):
        components = re.split(r"[/ :]+", token)
        return not any(_public_serial_like_token(component, allow_package_identifier=False) for component in components if component)
    return allow_receipt_id and _CANONICAL_RECEIPT_ID.fullmatch(token) is not None


def _normalize_serial_scan_text(value: str) -> str:
    """Remove non-ASCII Unicode format/spacing separators for bounded scans."""
    if len(value) > _SERIAL_SCAN_INPUT_MAX:
        return value
    return "".join(
        character
        for character in value
        if not (
            ord(character) > 0x7F
            and (
                unicodedata.category(character) == "Cf"
                or unicodedata.category(character) in {"Zs", "Zl", "Zp"}
            )
        )
    )


def _looks_like_uppercase_alpha_separator_serial(token: str) -> bool:
    """Recognize bounded uppercase alpha serials split by visible punctuation."""
    if len(token) > _MAX_SERIAL_LENGTH:
        return False
    parts = [part for part in re.split(r"[-_:]+", token) if part]
    if len(parts) < 2 or not all(part.isalpha() and part.isupper() for part in parts):
        return False
    if (
        sum(len(part) for part in parts) < 9
        or not any(len(part) <= 6 for part in parts)
        or not any(len(part) >= 8 for part in parts)
    ):
        return False
    return not all(part.casefold() in _SAFE_DIAGNOSTIC_WORDS for part in parts)


def _looks_like_grouped_mixed_serial_token(token: str) -> bool:
    if _RFC3339.fullmatch(token):
        return False
    components = [part for part in re.split(r"[-_.:]+", token) if part]
    if len(components) < 2:
        return False
    if any(part.isdigit() and len(part) >= 9 for part in components) and any(part.isalpha() for part in components):
        return True
    total_letters = sum(char.isalpha() for char in token)
    total_digits = sum(char.isdigit() for char in token)
    if len(token) >= 9 and total_letters >= 2 and total_digits >= 4 and any(char.isupper() for char in token):
        return True
    return any(
        len(part) >= 9
        and sum(char.isalpha() for char in part) >= 2
        and sum(char.isdigit() for char in part) >= 4
        and (any(char.isupper() for char in part) or len(part) <= 4)
        for part in components
    )


def _looks_like_demonstrated_mixed_serial_token(token: str, *, allow_grouped: bool = True) -> bool:
    """Recognize bounded mixed tokens with serial-shaped structure."""
    if len(token) > _MAX_SERIAL_LENGTH or len(token) < 9:
        return False
    if _looks_like_grouped_mixed_serial_token(token):
        return allow_grouped
    components = [part for part in re.split(r"[-_.:]+", token) if part]
    if len(components) > 1:
        return False
    letters = sum(char.isalpha() for char in token)
    digits = sum(char.isdigit() for char in token)
    if not letters or not digits:
        return False
    if letters >= 8 and digits <= 2 and token[:1].isupper() and sum(char.isupper() for char in token) == 1:
        return True
    return token.isupper() and letters >= 2 and digits >= 3


def _public_serial_like_token(
    value: str,
    *,
    allow_package_identifier: bool,
    allow_stable_identifier: bool = False,
    allow_mixed_alphanumeric: bool = True,
    allow_grouped_mixed_serial: bool = True,
) -> bool:
    token = _normalize_serial_scan_text(value).strip("[](){}<>,\"':;")
    if not token or token in _SAFE_DIAGNOSTIC_TOKENS or token in _SAFE_SERIAL_METADATA_FIELDS or token in _SAFE_DIAGNOSTIC_PATH_FIELDS:
        return False
    if _known_safe_stable_identifier(token, allow_receipt_id=allow_stable_identifier):
        return False
    if re.fullmatch(r"[A-Z]{1,6}[0-9]{6,}|[a-z]{2,8}[0-9]{3,}", token):
        return len(token) <= _MAX_SERIAL_LENGTH
    if re.fullmatch(r"[0-9]+(?:\.[0-9]+){2,}", token):
        return True
    if _looks_like_numeric_hyphenated_serial_token(token):
        return True
    if _looks_like_uppercase_alpha_separator_serial(token):
        return True
    if len(token) <= _MAX_SERIAL_LENGTH and re.fullmatch(r"[a-z][a-z0-9]{3,}-[a-z0-9]{3,}-[a-z0-9]{4,}", token) and sum(len(part) for part in token.split("-")) >= 13:
        parts = token.split("-")
        normal_numeric_id = parts[-1].isdigit() and all(
            part.casefold() in _SAFE_DIAGNOSTIC_WORDS or part.casefold() in {"backend", "lab", "operator"}
            for part in parts[:-1]
        )
        if not normal_numeric_id:
            return True
    if "." in token and token.split(".", 1)[0] in _SAFE_DIAGNOSTIC_PATH_ROOTS:
        field = token.split(".", 1)[1].casefold()
        if not field:
            return False
        if field in _SAFE_DIAGNOSTIC_PATH_FIELDS or field in _SAFE_EVIDENCE_SUFFIXES:
            return False
        return True
    if allow_package_identifier and _CANONICAL_PACKAGE_IDENTIFIER.fullmatch(token):
        return False
    if _looks_like_lowercase_serial_token(token, allow_package_identifier=allow_package_identifier):
        return True
    if len(token) > _MAX_SERIAL_LENGTH:
        return False
    if token.isdigit() and len(token) >= 9:
        return True
    if token.isalpha() and len(token) >= 9 and not allow_package_identifier:
        return token.isupper() and token.casefold() not in _SAFE_DIAGNOSTIC_WORDS
    if allow_grouped_mixed_serial and _looks_like_grouped_mixed_serial_token(token):
        return True
    if allow_mixed_alphanumeric and _looks_like_demonstrated_mixed_serial_token(token, allow_grouped=allow_grouped_mixed_serial):
        return True
    if any(
        part.isalpha() and part.isupper() and len(part) >= 9 and part.casefold() not in _SAFE_DIAGNOSTIC_WORDS
        for part in re.split(r"[^A-Za-z0-9]+", token)
    ):
        return True
    return False


def _is_safe_diagnostic_path_token(value: str) -> bool:
    token = value.strip("[](){}<>,\"'").rstrip(":,;")
    if not token:
        return False
    if token.startswith("$."):
        token = token[2:]
    segments = _diagnostic_path_segments(token)
    if len(segments) < 2:
        return False
    root = segments[0]
    suffix = segments[1:]
    if root in TEST_IDS:
        if len(suffix) >= 2 and tuple(suffix[:2]) == ("evidence", "bytes"):
            return len(suffix) == 2 or tuple(suffix[2:]) in _SAFE_PROOF_DIAGNOSTIC_PATHS
        if suffix[:1] == ("structured_evidence",):
            tail = tuple(suffix[1:])
            return not tail or tail in _SAFE_PROOF_DIAGNOSTIC_PATHS or any(
                path[:len(tail)] == tail for path in _SAFE_PROOF_DIAGNOSTIC_PATHS
            )
        if suffix[:1] == ("measurements",):
            tail = tuple(suffix[1:])
            return not tail or tail in _SAFE_PROOF_DIAGNOSTIC_PATHS or tail in {
                ("schema_before",), ("schema_after",), ("records_before",), ("records_after",),
                ("data_before_sha256",), ("data_after_sha256",), ("job_id",), ("profile_id",),
                ("ledger_state",), ("ledger_rows",), ("notification_id",), ("notification_state",),
                ("retry_count",), ("retry_limit",), ("terminal_state",), ("recovery_state",),
                ("pressure_event",), ("pressure_at",), ("ledger_preserved",), ("pid_before",),
                ("pid_after",), ("recreated_at",), ("session_before",), ("session_after",),
                ("service_state",), ("minimum_dimension_dp",), ("surfaces",), ("observed_state",),
            }
        return tuple(suffix) in _SAFE_PROOF_DIAGNOSTIC_PATHS
    if root in {"receipt", "operator", "payload", "runtime", "build", "apk"}:
        return tuple(segments) in _SAFE_RECEIPT_DIAGNOSTIC_PATHS or any(
            safe_path[:len(segments)] == tuple(segments) for safe_path in _SAFE_RECEIPT_DIAGNOSTIC_PATHS
        )
    return tuple(segments) in _SAFE_RECEIPT_DIAGNOSTIC_PATHS or any(
        safe_path[:len(segments)] == tuple(segments) for safe_path in _SAFE_RECEIPT_DIAGNOSTIC_PATHS
    )


def _unknown_sensitive_diagnostic_token(value: str) -> bool:
    token = _normalize_serial_scan_text(value).strip("[](){}<>,\"':;").rstrip(".,;!?")
    if not token or token in _SAFE_DIAGNOSTIC_TOKENS or token in _SAFE_DIAGNOSTIC_PATH_FIELDS:
        return False
    normalized = token.casefold()
    if normalized in {"redacted-serial", "unknown-serial", "redacted-secret", "redacted-serial-evidence"}:
        return False
    if token in _SAFE_SERIAL_METADATA_FIELDS:
        return False
    if any(marker in token for marker in ("<redacted-serial>", "<unknown-serial>", "<redacted-secret>")):
        return False
    if _is_safe_diagnostic_path_token(token):
        return False
    filename_match = re.fullmatch(r"(?:evidence/)?(?P<basename>[A-Za-z0-9_-]+)\.(?:log|json|txt|bin|png|jpg|jpeg)", token)
    if filename_match:
        basename = filename_match.group("basename")
        if _looks_like_lowercase_serial_token(basename, allow_package_identifier=False):
            return True
        if _public_serial_like_token(basename, allow_package_identifier=False):
            return True
        return False
    lowered = token.lower()
    if re.fullmatch(r"(?:\d{1,3}\.){3}\d{1,3}:\d{1,5}", token):
        return True
    if re.fullmatch(r"[0-9]+(?:\.[0-9]+){2,}", token):
        return True
    if _looks_like_numeric_hyphenated_serial_token(token):
        return True
    if _looks_like_uppercase_alpha_separator_serial(token):
        return True
    if "." in token and not any(char.isalpha() for char in token) and ":" not in token:
        return True
    if "serial" in lowered:
        return True
    if re.fullmatch(r"[A-Z]{1,6}[0-9]{6,}|[a-z]{2,8}[0-9]{3,}", token):
        return True
    if _looks_like_lowercase_serial_token(token, allow_package_identifier=False, allow_diagnostic_path=False):
        return True
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+", token) and _is_safe_diagnostic_path_token(token):
        return False
    if token.isdigit() and len(token) >= 9:
        return True
    if _looks_like_demonstrated_mixed_serial_token(token):
        return True
    if token.isalpha() and len(token) >= 9:
        diversity = len(set(token.casefold())) * 10 >= len(token) * 9
        return diversity and token.casefold() not in _SAFE_DIAGNOSTIC_WORDS
    if len(token) <= _MAX_SERIAL_LENGTH and re.fullmatch(r"[a-z][a-z0-9]{3,}-[a-z0-9]{3,}-[a-z0-9]{4,}", token) and sum(len(part) for part in token.split("-")) >= 13:
        parts = token.split("-")
        normal_numeric_id = parts[-1].isdigit() and all(
            part.casefold() in _SAFE_DIAGNOSTIC_WORDS or part.casefold() in {"backend", "lab", "operator"}
            for part in parts[:-1]
        )
        if not normal_numeric_id:
            return True
    if "." in token and not _known_safe_stable_identifier(token, allow_receipt_id=False):
        return True
    if "_" in token and not _known_safe_stable_identifier(token, allow_receipt_id=False) and _looks_like_lowercase_serial_token(token, allow_package_identifier=False, allow_diagnostic_path=False):
        return True
    if not _SERIAL_LIKE_DIAGNOSTIC_FIELD.fullmatch(token):
        return False
    if token.isalpha() and len(token) >= 9:
        return token.casefold() not in _SAFE_DIAGNOSTIC_WORDS
    components = [part for part in re.split(r"[^A-Za-z0-9]+", token) if part]
    if any(
        part.isalpha() and part.isupper() and len(part) >= 9 and part.casefold() not in _SAFE_DIAGNOSTIC_WORDS
        for part in components
    ):
        return True
    return False


def _redact_unknown_diagnostic_text(text: str) -> str:
    sanitized = _SECRET_VALUE.sub("<redacted-secret>", text)

    def replace_grouped_token(match: re.Match[str]) -> str:
        raw = match.group(0)
        compact = "".join(re.findall(r"[A-Za-z0-9]+", raw))
        if _public_serial_like_token(compact, allow_package_identifier=False) or (
            any(char.isdigit() for char in compact) and _unknown_sensitive_diagnostic_token(compact)
        ):
            return "<unknown-serial>"
        return raw

    sanitized = re.sub(
        rf"(?<![A-Za-z0-9])(?=[A-Za-z0-9]{{1,16}}\d|[A-Z]{{2,16}}(?:\s|{_DIAGNOSTIC_ALIGNMENT_SEPARATOR}))[A-Za-z0-9]{{1,16}}(?:(?:\s|{_DIAGNOSTIC_ALIGNMENT_SEPARATOR})+[A-Za-z0-9]{{1,16}}){{1,3}}(?![A-Za-z0-9])",
        replace_grouped_token,
        sanitized,
    )
    alignment_marker = "\ue000"
    sanitized = re.sub(_DIAGNOSTIC_ALIGNMENT_SEPARATOR, alignment_marker, sanitized)

    def replace_aligned_token(match: re.Match[str]) -> str:
        raw = match.group(0)
        parts = raw.split(alignment_marker)
        compact = "".join(parts)
        if _unknown_sensitive_diagnostic_token(compact) or _public_serial_like_token(compact, allow_package_identifier=False):
            return "<unknown-serial>"
        return raw

    sanitized = re.sub(
        rf"(?<![A-Za-z0-9])(?:[A-Za-z0-9]{{1,16}}(?:{re.escape(alignment_marker)}+[A-Za-z0-9]{{1,16}})+)(?![A-Za-z0-9])",
        replace_aligned_token,
        sanitized,
    )
    sanitized = sanitized.replace(alignment_marker, " ")
    unknown_id_context = re.search(r"\b(?:unknown|invalid)\s+(?:test\s+)?id\b", sanitized, re.IGNORECASE)
    identity_context = re.search(r"\b(?:abi|oem)\s*=", sanitized, re.IGNORECASE)

    def replace_token(match: re.Match[str]) -> str:
        token = match.group(0)
        if _secret_like_diagnostic_token(token):
            return "<redacted-secret>"
        if unknown_id_context and token.strip("[](){}<>,\"'").isalpha() and len(token.strip("[](){}<>,\"'")) >= 9:
            return "<unknown-serial>"
        if identity_context and any(
            _unknown_sensitive_diagnostic_token(part)
            for part in re.split(r"[^A-Za-z0-9]+", token)
            if part
        ):
            return "<unknown-serial>"
        return "<unknown-serial>" if _unknown_sensitive_diagnostic_token(token) else token

    sanitized = re.sub(r"\S+", replace_token, sanitized)
    def replace_uppercase_serial(match: re.Match[str]) -> str:
        start = sanitized.rfind(" ", 0, match.start()) + 1
        newline = sanitized.rfind("\n", 0, match.start()) + 1
        start = max(start, newline)
        end_candidates = [index for index in (sanitized.find(" ", match.end()), sanitized.find("\n", match.end())) if index >= 0]
        end = min(end_candidates) if end_candidates else len(sanitized)
        token = sanitized[start:end].strip("[](){}<>,\"'")
        if (
            token in _SAFE_DIAGNOSTIC_TOKENS
            or _is_safe_diagnostic_path_token(token)
            or (
                not _unknown_sensitive_diagnostic_token(token)
                and not _public_serial_like_token(token, allow_package_identifier=False)
            )
        ):
            return match.group(0)
        return "<unknown-serial>"

    sanitized = re.sub(r"(?<![A-Za-z0-9])[A-Z]{9,}(?![A-Za-z0-9])", replace_uppercase_serial, sanitized)

    def replace_serial_fragment(match: re.Match[str]) -> str:
        token = match.group(0)
        return (
            "<unknown-serial>"
            if _unknown_sensitive_diagnostic_token(token)
            or (
                not _is_safe_diagnostic_path_token(token)
                and _contains_public_serial_like_token(token, allow_package_identifier=False)
            )
            else token
        )

    return re.sub(r"(?<![A-Za-z0-9])[A-Za-z0-9._:/;~+|\-\[\]]{9,}(?![A-Za-z0-9])", replace_serial_fragment, sanitized)


def _diagnostic_field_name(value: Any) -> str:
    text = str(value)
    if _is_safe_diagnostic_path_token(text):
        return text
    normalized = _normalize_json_policy_key(text)
    if normalized in _SAFE_REDACTION_KEYS or normalized in _SAFE_DIAGNOSTIC_PATH_FIELDS:
        return normalized
    if normalized in {
        "serial",
        "raw_serial",
        "device_serial",
        "serial_number",
        "serialno",
        "ro_serialno",
        "ro_boot_serialno",
    } or _unknown_sensitive_diagnostic_token(text) or _contains_public_serial_like_token(
        _normalize_serial_scan_text(text),
        allow_package_identifier=False,
        allow_mixed_alphanumeric=True,
        allow_grouped_mixed_serial=True,
    ):
        return "<redacted-serial>"
    if _SECRET_KEY.search(normalized):
        return "<redacted-secret-field>"
    if normalized.isalpha() and len(normalized) >= 9:
        return "<redacted-serial>"
    return normalized


def _sha(value: Any, name: str, errors: list[str], *, length: int = 64) -> None:
    pattern = _SHA256 if length == 64 else _SHA1
    if not isinstance(value, str) or not pattern.fullmatch(value):
        errors.append(f"{name} must be lowercase hexadecimal SHA-{length * 4}")


def _timestamp(value: Any, name: str, errors: list[str]) -> None:
    if not isinstance(value, str) or not _RFC3339.fullmatch(value):
        errors.append(f"{name} must be an RFC3339 UTC timestamp ending in Z")
        return
    try:
        datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        errors.append(f"{name} is not a valid timestamp")


def _json_structure_error(value: Any, name: str) -> str | None:
    """Return a bounded-depth error without recursively walking untrusted data."""
    pending: list[tuple[Any, int]] = [(value, 1)]
    seen: set[int] = set()
    while pending:
        current, depth = pending.pop()
        if depth > _MAX_JSON_DEPTH:
            return f"{name} exceeds the maximum JSON nesting depth of {_MAX_JSON_DEPTH}"
        if not isinstance(current, (dict, list)):
            continue
        marker = id(current)
        if marker in seen:
            return f"{name} contains cyclic data, which is not valid JSON"
        seen.add(marker)
        children = current.values() if isinstance(current, dict) else current
        pending.extend((child, depth + 1) for child in children)
    return None


def _serial_candidate_has_declared_suffix(
    value: str,
    serial_suffix: str | None,
    serial_length: int | None,
) -> bool:
    """Find a bounded, delimiter-bounded serial candidate for fail-closed checks."""
    value = _normalize_serial_scan_text(value)
    if (
        not isinstance(serial_suffix, str)
        or not _SERIAL_SUFFIX.fullmatch(serial_suffix)
        or type(serial_length) is not int
        or not 9 <= serial_length <= _MAX_SERIAL_LENGTH
        or len(value) > _SERIAL_SCAN_INPUT_MAX
    ):
        return False
    tokens = [value] if not any(char.isspace() for char in value) else _SERIAL_TOKEN.findall(value)
    for token in tokens:
        if len(token) > _SERIAL_SCAN_TOKEN_MAX:
            continue
        search_from = 0
        while True:
            suffix_start = token.find(serial_suffix, search_from)
            if suffix_start < 0:
                break
            end = suffix_start + len(serial_suffix)
            start = end - serial_length
            if start >= 0:
                before = token[start - 1] if start else ""
                after = token[end] if end < len(token) else ""
                if (not before or not (before.isalnum() or before == "_")) and (
                    not after or not (after.isalnum() or after == "_")
                ):
                    return True
            search_from = suffix_start + 1
    return False


def _redaction_findings(
    value: Any,
    path: str = "$",
    *,
    serial_sha256: str | None = None,
    serial_suffix: str | None = None,
    serial_length: int | None = None,
    serial_scan_budget: _SerialScanBudget | None = None,
    allow_package_identifier: bool = False,
    allow_stable_identifier: bool = False,
    allow_mixed_alphanumeric: bool = True,
    allow_grouped_mixed_serial: bool = True,
    _depth: int = 0,
    _schema_path: str | None = None,
) -> list[str]:
    budget = serial_scan_budget or _SerialScanBudget()
    schema_path = path if _schema_path is None else _schema_path
    if _depth > _MAX_JSON_DEPTH:
        return [f"redaction: {path}: JSON exceeds the maximum nesting depth of {_MAX_JSON_DEPTH}"]
    findings: list[str] = []
    if isinstance(value, dict):
        for key, child in value.items():
            key_text = str(key)
            key_lower = _normalize_json_policy_key(key_text)
            normalized_key = re.sub(r"[\s.-]+", "_", key_lower)
            child_schema_path = f"{schema_path}.{normalized_key}"
            child_allows_package = _field_allows_package_identifier(schema_path, normalized_key, child)
            child_allows_mixed_alphanumeric = _field_allows_generic_mixed_identifier(child_schema_path)
            child_allows_grouped_mixed_serial = _field_allows_grouped_mixed_serial(child_schema_path)
            child_allows_stable_identifier = (
                normalized_key == "receipt_id"
                and (schema_path == "$" or schema_path.endswith(".bytes"))
            )
            child_path = _serial_path(
                path,
                normalized_key,
                serial_sha256,
                serial_suffix,
                serial_length,
                serial_scan_budget=budget,
            )
            declared_safe_key = normalized_key in _SAFE_REDACTION_KEYS or normalized_key in _SAFE_DIAGNOSTIC_PATH_FIELDS
            if normalized_key in {"serial", "raw_serial", "device_serial", "serial_number", "serialno", "ro_serialno", "ro_boot_serialno"}:
                findings.append(f"redaction: {child_path}: raw serial is forbidden; store serial_sha256 and serial_suffix")
            elif normalized_key not in _SAFE_REDACTION_KEYS and _SECRET_KEY.search(normalized_key):
                findings.append(f"redaction: {child_path}: secret-like field name is forbidden")
            elif not declared_safe_key and _contains_public_serial_like_token(
                _normalize_serial_scan_text(key_text),
                allow_package_identifier=False,
                allow_mixed_alphanumeric=True,
                allow_grouped_mixed_serial=True,
            ):
                findings.append(f"redaction: {child_path}: serial-like object key is forbidden in public evidence")
            findings.extend(
                _redaction_findings(
                    child,
                    child_path,
                    serial_sha256=serial_sha256,
                    serial_suffix=serial_suffix,
                    serial_length=serial_length,
                    serial_scan_budget=budget,
                    allow_package_identifier=child_allows_package,
                    allow_stable_identifier=child_allows_stable_identifier,
                    allow_mixed_alphanumeric=child_allows_mixed_alphanumeric,
                    allow_grouped_mixed_serial=child_allows_grouped_mixed_serial,
                    _depth=_depth + 1,
                    _schema_path=child_schema_path,
                )
            )
    elif isinstance(value, list):
        for index, child in enumerate(value):
            findings.extend(
                _redaction_findings(
                    child,
                    f"{path}[{index}]",
                    serial_sha256=serial_sha256,
                    serial_suffix=serial_suffix,
                    serial_length=serial_length,
                    serial_scan_budget=budget,
                    allow_package_identifier=allow_package_identifier,
                    allow_stable_identifier=allow_stable_identifier,
                    allow_mixed_alphanumeric=allow_mixed_alphanumeric,
                    allow_grouped_mixed_serial=allow_grouped_mixed_serial,
                    _depth=_depth + 1,
                    _schema_path=f"{schema_path}[{index}]",
                )
            )
    elif isinstance(value, str):
        normalized_value = _normalize_serial_scan_text(value)
        if _is_ime_identifier_field(schema_path):
            if _CANONICAL_IME_COMPONENT.fullmatch(value) is None:
                findings.append(f"redaction: {path}: IME identifier must use canonical package/class component format")
        elif _is_package_identifier_field(schema_path) and _CANONICAL_PACKAGE_IDENTIFIER.fullmatch(value) is None:
            findings.append(f"redaction: {path}: package/application identifier must use canonical package format")
        if _SECRET_VALUE.search(normalized_value):
            findings.append(f"redaction: {path}: secret-like value is forbidden")
        if _RAW_SERIAL_VALUE.search(normalized_value):
            findings.append(f"redaction: {path}: raw serial assignment/ADB output is forbidden")
        canonical_segments = _diagnostic_path_segments(schema_path)
        if canonical_segments in {
            ("artifact", "apk", "version_name"),
            ("artifact", "runtime", "version"),
        } and not _canonical_stable_value_allowed(schema_path, value):
            findings.append(f"redaction: {path}: canonical artifact identity is not a permitted version value")
        canonical_package = _is_package_identifier_field(schema_path) and _CANONICAL_PACKAGE_IDENTIFIER.fullmatch(value) is not None
        canonical_ime = _is_ime_identifier_field(schema_path) and _CANONICAL_IME_COMPONENT.fullmatch(value) is not None
        canonical_exemption = (
            _canonical_artifact_identifier_allowed(schema_path, value)
            or _canonical_digest_value_allowed(schema_path, value)
            or _canonical_stable_value_allowed(schema_path, value)
            or canonical_package
            or canonical_ime
        )
        unsafe_canonical_value = (
            (canonical_package or canonical_ime) and _package_components_have_unsafe_serial(value)
        ) or (
            canonical_exemption and _canonical_value_has_unsafe_serial(
                schema_path,
                value,
                serial_sha256=serial_sha256,
                serial_suffix=serial_suffix,
                serial_length=serial_length,
                serial_scan_budget=budget,
            )
        )
        if unsafe_canonical_value or (
            not canonical_exemption
            and _contains_public_serial_like_token(
                value,
                allow_package_identifier=allow_package_identifier,
                allow_stable_identifier=allow_stable_identifier,
                allow_mixed_alphanumeric=allow_mixed_alphanumeric,
                allow_grouped_mixed_serial=allow_grouped_mixed_serial,
            )
        ):
            findings.append(f"redaction: {path}: serial-like identifier is forbidden in public evidence")
    return findings


def _png_screenshot_error(data: bytes) -> str | None:
    if not data.startswith(_PNG_SIGNATURE):
        return "screenshot must be PNG or JPEG binary data"
    if len(data) < len(_PNG_SIGNATURE) + 12:
        return "PNG screenshot is truncated before its first chunk"
    offset = len(_PNG_SIGNATURE)
    saw_ihdr = False
    saw_idat = False
    idat_bytes = 0
    saw_iend = False
    idat_parts: list[bytes] = []
    last_was_idat = False
    palette: bytes | None = None
    transparency: bytes | None = None
    width = height = bit_depth = color_type = interlace = 0
    while offset < len(data):
        if len(data) - offset < 12:
            return "PNG screenshot is truncated inside a chunk"
        length = int.from_bytes(data[offset:offset + 4], "big")
        chunk_type = data[offset + 4:offset + 8]
        if any(byte < 65 or byte > 122 or 90 < byte < 97 for byte in chunk_type):
            return "PNG screenshot contains an invalid chunk type"
        if chunk_type in {b"acTL", b"fcTL", b"fdAT"}:
            return "PNG screenshot APNG animation chunks are not supported by the bounded decoder"
        chunk_end = offset + 12 + length
        if chunk_end > len(data):
            return "PNG screenshot is truncated inside a chunk"
        payload = data[offset + 8:offset + 8 + length]
        expected_crc = int.from_bytes(data[offset + 8 + length:chunk_end], "big")
        if zlib.crc32(chunk_type + payload) & 0xFFFFFFFF != expected_crc:
            return "PNG screenshot contains an invalid chunk checksum"
        if chunk_type == b"IHDR":
            if saw_ihdr or offset != len(_PNG_SIGNATURE) or length != 13:
                return "PNG screenshot has an invalid image header"
            width, height, bit_depth, color_type, compression, filter_method, interlace = struct.unpack(
                ">IIBBBBB", payload
            )
            valid_depths = {
                0: {1, 2, 4, 8, 16},
                2: {8, 16},
                3: {1, 2, 4, 8},
                4: {8, 16},
                6: {8, 16},
            }
            if width <= 0 or height <= 0 or bit_depth not in valid_depths.get(color_type, set()):
                return "PNG screenshot must declare positive dimensions and a valid color format"
            if compression != 0 or filter_method != 0 or interlace not in {0, 1}:
                return "PNG screenshot has an unsupported image encoding"
            saw_ihdr = True
        elif not saw_ihdr:
            return "PNG screenshot is missing its image header"
        elif chunk_type == b"PLTE":
            if saw_idat or length == 0 or length > 768 or length % 3:
                return "PNG screenshot has an invalid palette"
            palette = payload
        elif chunk_type == b"tRNS":
            if saw_idat:
                return "PNG screenshot has transparency metadata after image data"
            transparency = payload
        if chunk_type == b"IDAT":
            if saw_iend or (saw_idat and not last_was_idat):
                return "PNG screenshot contains non-consecutive image data chunks"
            saw_idat = True
            idat_bytes += length
            idat_parts.append(payload)
            last_was_idat = True
        elif saw_idat and chunk_type != b"IEND":
            last_was_idat = False
        if chunk_type == b"IEND":
            if length != 0:
                return "PNG screenshot has an invalid end marker"
            saw_iend = True
            if chunk_end != len(data):
                return "PNG screenshot contains trailing bytes after IEND"
            break
        offset = chunk_end
    if not saw_ihdr or not saw_idat or idat_bytes == 0 or not saw_iend:
        return "PNG screenshot is missing image data or a complete IEND marker"
    if interlace != 0:
        return "PNG screenshot interlace mode is not supported by the bounded decoder"
    if color_type == 3:
        if palette is None or not 1 <= len(palette) // 3 <= min(256, 1 << bit_depth):
            return "PNG screenshot palette is missing or inconsistent with its color depth"
    elif palette is not None and not 1 <= len(palette) // 3 <= 256:
        return "PNG screenshot contains an invalid palette"
    if transparency is not None:
        if color_type == 3 and len(transparency) > len(palette or b"") // 3:
            return "PNG screenshot transparency table exceeds its palette"
        if color_type == 0 and len(transparency) != 2:
            return "PNG screenshot grayscale transparency metadata is malformed"
        if color_type == 2 and len(transparency) != 6:
            return "PNG screenshot RGB transparency metadata is malformed"
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color_type)
    if channels is None:
        return "PNG screenshot has an unsupported color type"
    row_bytes = (width * channels * bit_depth + 7) // 8
    decoded_size = (row_bytes + 1) * height
    if decoded_size <= 0 or decoded_size > _MAX_IMAGE_DECODE_BYTES:
        return "PNG screenshot decoded image exceeds the bounded size"
    try:
        inflater = zlib.decompressobj()
        decoded = inflater.decompress(b"".join(idat_parts), decoded_size + 1)
        if inflater.unconsumed_tail or not inflater.eof or inflater.unused_data:
            return "PNG screenshot image data is not one complete zlib stream"
        decoded += inflater.flush()
    except (MemoryError, OverflowError, zlib.error):
        return "PNG screenshot image data failed bounded zlib inflation"
    if len(decoded) != decoded_size:
        return "PNG screenshot inflated scanlines have an inconsistent size"
    for row in range(height):
        filter_type = decoded[row * (row_bytes + 1)]
        if filter_type > 4:
            return "PNG screenshot contains an invalid scanline filter"
    return None


def _inflate_png_text(
    payload: bytes,
    label: str,
    metadata_budget: _PngMetadataBudget | None = None,
) -> tuple[bytes | None, str | None]:
    budget = metadata_budget or _PngMetadataBudget()
    remaining = budget.limit - budget.used
    if remaining < 0:
        return None, budget.error()
    try:
        inflater = zlib.decompressobj()
        decoded = inflater.decompress(payload, remaining + 1)
    except (MemoryError, OverflowError, zlib.error):
        return None, f"PNG screenshot {label} metadata has malformed compressed text"
    if len(decoded) > remaining or inflater.unconsumed_tail:
        return None, budget.error()
    if not inflater.eof:
        return None, f"PNG screenshot {label} metadata has truncated or malformed compressed text"
    if inflater.unused_data:
        return None, f"PNG screenshot {label} metadata has trailing compressed bytes"
    try:
        decoded += inflater.flush()
    except (MemoryError, OverflowError, zlib.error):
        return None, f"PNG screenshot {label} metadata has malformed compressed text"
    if not budget.reserve(len(decoded)):
        return None, budget.error()
    return decoded, None


def _png_metadata_texts_checked(data: bytes) -> tuple[list[bytes], list[str]]:
    """Extract PNG textual metadata and reject malformed compressed chunks."""
    if not data.startswith(_PNG_SIGNATURE):
        return [], []
    texts: list[bytes] = []
    errors: list[str] = []
    metadata_budget = _PngMetadataBudget()

    def append_text(text: bytes) -> None:
        if metadata_budget.reserve(len(text)):
            texts.append(text)
        else:
            errors.append(metadata_budget.error())

    offset = len(_PNG_SIGNATURE)
    while offset + 12 <= len(data):
        length = int.from_bytes(data[offset:offset + 4], "big")
        chunk_type = data[offset + 4:offset + 8]
        chunk_end = offset + 12 + length
        if chunk_end > len(data):
            errors.append("PNG screenshot textual metadata is truncated inside a chunk")
            break
        payload = data[offset + 8:offset + 8 + length]
        if chunk_type == b"tEXt":
            separator = payload.find(b"\x00")
            if separator <= 0 or separator > 79:
                errors.append("PNG screenshot tEXt metadata has a malformed keyword")
            else:
                append_text(payload[separator + 1:])
        elif chunk_type == b"zTXt":
            separator = payload.find(b"\x00")
            if separator <= 0 or separator > 79 or separator + 2 >= len(payload):
                errors.append("PNG screenshot zTXt metadata has a malformed payload")
            elif payload[separator + 1] != 0:
                errors.append("PNG screenshot zTXt metadata uses an unsupported compression method")
            else:
                decoded, error = _inflate_png_text(
                    payload[separator + 2:],
                    "zTXt",
                    metadata_budget,
                )
                if error is not None:
                    errors.append(error)
                elif decoded is not None:
                    texts.append(decoded)
        elif chunk_type == b"iTXt":
            keyword_end = payload.find(b"\x00")
            if keyword_end <= 0 or keyword_end > 79 or keyword_end + 3 > len(payload):
                errors.append("PNG screenshot iTXt metadata has a malformed payload")
            else:
                keyword = payload[:keyword_end]
                flag = payload[keyword_end + 1:keyword_end + 2]
                method = payload[keyword_end + 2:keyword_end + 3]
                language_start = keyword_end + 3
                language_end = payload.find(b"\x00", language_start)
                if language_end < 0:
                    errors.append("PNG screenshot iTXt metadata has a malformed language tag")
                else:
                    translated_start = language_end + 1
                    translated_end = payload.find(b"\x00", translated_start)
                    if translated_end < 0:
                        errors.append("PNG screenshot iTXt metadata has a malformed translated keyword")
                    else:
                        text = payload[translated_end + 1:]
                        if not 1 <= len(keyword) <= 79:
                            errors.append("PNG screenshot iTXt metadata has a malformed keyword")
                        elif flag not in {b"\x00", b"\x01"}:
                            errors.append("PNG screenshot iTXt metadata has an invalid compression flag")
                        elif method != b"\x00":
                            errors.append("PNG screenshot iTXt metadata uses an unsupported compression method")
                        elif flag == b"\x00":
                            append_text(text)
                        else:
                            decoded, error = _inflate_png_text(
                                text,
                                "iTXt",
                                metadata_budget,
                            )
                            if error is not None:
                                errors.append(error)
                            elif decoded is not None:
                                texts.append(decoded)
        if chunk_type == b"IEND":
            break
        offset = chunk_end
    return texts, errors


def _png_metadata_texts(data: bytes) -> list[bytes]:
    """Extract bounded PNG textual metadata for the redaction pass."""
    return _png_metadata_texts_checked(data)[0]


def _binary_printable_runs(data: bytes) -> Iterable[bytes]:
    """Yield bounded candidate text runs from opaque image bytes."""
    start: int | None = None
    for index, byte in enumerate(data):
        if 0x20 <= byte <= 0x7E:
            if start is None:
                start = index
            continue
        if start is not None:
            if index - start >= 9:
                yield data[start:index]
            start = None
    if start is not None and len(data) - start >= 9:
        yield data[start:]


def _binary_utf8_text_runs(data: bytes) -> Iterable[str]:
    """Yield bounded UTF-8 windows with Unicode scan separators normalized."""
    window = _SERIAL_SCAN_INPUT_MAX
    step = max(1, window - _SERIAL_SCAN_CANDIDATE_MAX)
    for start in range(0, len(data), step):
        chunk = data[start:start + window]
        if not chunk:
            break
        text = chunk.decode("utf-8", errors="ignore")
        if text:
            yield _normalize_serial_scan_text(text)


def _binary_utf16_text_runs(data: bytes, byteorder: str) -> Iterable[str]:
    """Yield bounded printable UTF-16 text while preserving whitespace."""
    order = "little" if byteorder == "little" else "big"
    for alignment in (0, 1):
        chars: list[str] = []
        for offset in range(alignment, len(data) - 1, 2):
            codepoint = int.from_bytes(data[offset:offset + 2], order)
            character = chr(codepoint)
            if character.isprintable() or character.isspace() or unicodedata.category(character) in {"Cf", "Zs", "Zl", "Zp"}:
                chars.append(character)
                if len(chars) >= _MAX_PNG_METADATA_BYTES:
                    yield "".join(chars)
                    chars = []
                continue
            if len(chars) >= 9:
                yield "".join(chars)
            chars = []
        if len(chars) >= 9:
            yield "".join(chars)


def _normalize_binary_utf16_text(text: str) -> tuple[str, bool]:
    """Remove bounded UTF-16 alignment artifacts while retaining whitespace."""
    had_alignment_artifact = False
    normalized_chars: list[str] = []
    for character in text:
        if character == "\ufeff":
            had_alignment_artifact = True
            normalized_chars.append(" ")
        elif character.isascii() or character.isspace():
            normalized_chars.append(character)
        else:
            had_alignment_artifact = True
            normalized_chars.append(" ")
    normalized = re.sub(r"\s+", " ", "".join(normalized_chars)).strip()
    return normalized, had_alignment_artifact


def _binary_utf16_contains_secret(text: str) -> bool:
    normalized, had_alignment_artifact = _normalize_binary_utf16_text(text)
    if _SECRET_VALUE.search(normalized):
        return True
    if not had_alignment_artifact:
        return False
    for match in re.finditer(
        r"(?:bearer|api|password|secret|token|cookie|authorization|private|access|refresh|"
        r"-----begin [a-z ]*private key-----)",
        normalized,
        re.IGNORECASE,
    ):
        start = match.start()
        preceding = normalized[start - 1] if start else ""
        if preceding.isalnum() and not preceding.isupper():
            continue
        if _SECRET_VALUE.match(normalized[start:]):
            return True
    return False


def _binary_archive_serial_match(
    data: bytes,
    serial_sha256: str | None,
    serial_suffix: str | None,
    serial_length: int | None,
    budget: _SerialScanBudget,
) -> bool:
    if not isinstance(serial_sha256, str) or not _SHA256.fullmatch(serial_sha256):
        return False
    if isinstance(serial_suffix, str) and _SERIAL_SUFFIX.fullmatch(serial_suffix) and type(serial_length) is int and 9 <= serial_length <= _MAX_SERIAL_LENGTH:
        suffix = serial_suffix.encode("utf-8")
        search_from = 0
        while True:
            suffix_start = data.find(suffix, search_from)
            if suffix_start < 0:
                break
            end = suffix_start + len(suffix)
            start = end - serial_length
            if start >= 0:
                before = data[start - 1] if start > 0 else None
                after = data[end] if end < len(data) else None
                if (before is None or not (chr(before).isalnum() or before == ord("_"))) and (
                    after is None or not (chr(after).isalnum() or after == ord("_"))
                ):
                    candidate = data[start:end]
                    try:
                        candidate.decode("utf-8")
                    except UnicodeDecodeError:
                        pass
                    else:
                        if not budget.take():
                            return True
                        if hashlib.sha256(candidate).hexdigest() == serial_sha256:
                            return True
            search_from = suffix_start + 1
    if budget.exhausted:
        return True
    # Unknown PNG/JPEG chunks can carry text that is not exposed by the
    # format-specific metadata parser.  Scan printable runs with the same
    # bounded digest fallback used by structured evidence.
    for raw_run in _binary_printable_runs(data):
        try:
            run = raw_run.decode("ascii")
        except UnicodeDecodeError:
            continue
        if _contains_public_serial_like_token(run):
            return True
        if _serial_digest_matches_uncached(
            run,
            serial_sha256,
            serial_suffix,
            serial_length,
            serial_scan_budget=budget,
            force_fallback=True,
        ):
            return True
        if budget.exhausted:
            return True
    for normalized_utf8_text in _binary_utf8_text_runs(data):
        if _contains_public_serial_like_token(normalized_utf8_text):
            return True
        if _serial_digest_matches_uncached(
            normalized_utf8_text,
            serial_sha256,
            serial_suffix,
            serial_length,
            serial_scan_budget=budget,
            force_fallback=True,
        ):
            return True
        if budget.exhausted:
            return True
    # JPEG APP/COM and PNG ancillary chunks may carry UTF-16 metadata with
    # interleaved NUL bytes, so printable-byte runs do not cover them.
    for byteorder in ("little", "big"):
        for run in _binary_utf16_text_runs(data, byteorder):
            if _contains_public_serial_like_token(run):
                return True
            if _serial_digest_matches_uncached(
                run,
                serial_sha256,
                serial_suffix,
                serial_length,
                serial_scan_budget=budget,
                force_fallback=True,
            ):
                return True
            if budget.exhausted:
                return True
    return False


def _jpeg_screenshot_error(data: bytes) -> str | None:
    if not data.startswith(_JPEG_SIGNATURE[:2]):
        return "screenshot must be PNG or JPEG binary data"
    if len(data) < 4:
        return "JPEG screenshot is truncated before its first segment"
    quant_tables: dict[int, tuple[int, ...]] = {}
    huffman_tables: dict[tuple[int, int], dict[tuple[int, int], int]] = {}
    frame: dict[str, Any] | None = None
    restart_interval = 0
    offset = 2
    saw_scan = False

    def build_huffman(counts: bytes, symbols: bytes) -> dict[tuple[int, int], int] | None:
        if len(counts) != 16 or sum(counts) != len(symbols):
            return None
        table: dict[tuple[int, int], int] = {}
        code = 0
        symbol_offset = 0
        for bits in range(1, 17):
            count = counts[bits - 1]
            if code + count > (1 << bits):
                return None
            for symbol in symbols[symbol_offset:symbol_offset + count]:
                key = (bits, code)
                if key in table:
                    return None
                table[key] = symbol
                code += 1
            symbol_offset += count
            code <<= 1
        return table

    def split_entropy(start: int) -> tuple[list[bytearray], int | None, str | None]:
        segments: list[bytearray] = [bytearray()]
        position = start
        saw_data = False
        while position < len(data):
            value = data[position]
            if value != 0xFF:
                segments[-1].append(value)
                saw_data = True
                position += 1
                continue
            marker_position = position
            position += 1
            while position < len(data) and data[position] == 0xFF:
                position += 1
            if position >= len(data):
                return segments, None, "JPEG screenshot is truncated inside scan data"
            marker = data[position]
            position += 1
            if marker == 0x00:
                segments[-1].append(0xFF)
                saw_data = True
            elif 0xD0 <= marker <= 0xD7:
                if not segments[-1]:
                    return segments, None, "JPEG screenshot has an empty restart interval"
                if len(segments) >= _MAX_JPEG_RESTART_SEGMENTS:
                    return segments, None, "JPEG screenshot restart segment count exceeds the bounded limit"
                segments.append(bytearray())
            elif marker == 0xD9:
                if not saw_data or not segments[-1]:
                    return segments, None, "JPEG screenshot scan contains no entropy-coded data"
                return segments, marker_position, None
            else:
                return segments, None, "JPEG screenshot contains an invalid marker inside scan entropy"
        return segments, None, "JPEG screenshot is missing an EOI marker"

    class BitReader:
        def __init__(self, raw: bytes | bytearray):
            self.raw = raw
            self.position = 0
            self.buffer = 0
            self.bits = 0

        def read(self, count: int) -> int:
            value = 0
            for _ in range(count):
                if self.bits == 0:
                    if self.position >= len(self.raw):
                        raise ValueError("entropy stream ended")
                    self.buffer = self.raw[self.position]
                    self.position += 1
                    self.bits = 8
                self.bits -= 1
                value = (value << 1) | ((self.buffer >> self.bits) & 1)
            return value

        def decode(self, table: dict[tuple[int, int], int]) -> int:
            code = 0
            for bits in range(1, 17):
                code = (code << 1) | self.read(1)
                symbol = table.get((bits, code))
                if symbol is not None:
                    return symbol
            raise ValueError("invalid Huffman code")

        def only_one_padding_remains(self) -> bool:
            if self.position != len(self.raw):
                return False
            return self.bits == 0 or (self.buffer & ((1 << self.bits) - 1)) == (1 << self.bits) - 1

    def decode_block(reader: BitReader, dc_table: dict[tuple[int, int], int], ac_table: dict[tuple[int, int], int]) -> None:
        dc_size = reader.decode(dc_table)
        if dc_size > 11:
            raise ValueError("invalid JPEG DC category")
        reader.read(dc_size)
        coefficient = 0
        while coefficient < 63:
            symbol = reader.decode(ac_table)
            if symbol == 0:
                return
            if symbol == 0xF0:
                coefficient += 16
                if coefficient > 63:
                    raise ValueError("JPEG AC zero run exceeds block")
                continue
            run, size = symbol >> 4, symbol & 0x0F
            if size == 0 or size > 10 or coefficient + run >= 63:
                raise ValueError("invalid JPEG AC coefficient")
            reader.read(size)
            coefficient += run + 1

    def validate_scan(payload: bytes, segments: list[bytearray]) -> str | None:
        if frame is None:
            return "JPEG screenshot is missing an image frame before its scan"
        components = frame["components"]
        if not components or len(payload) < 6 or payload[0] != len(components):
            return "JPEG screenshot scan components do not match the frame"
        scan_ids: list[int] = []
        for index in range(payload[0]):
            component_id = payload[1 + index * 2]
            selectors = payload[2 + index * 2]
            if component_id in scan_ids or component_id not in frame["by_id"]:
                return "JPEG screenshot scan references an inconsistent component"
            scan_ids.append(component_id)
            dc_id, ac_id = selectors >> 4, selectors & 0x0F
            if (0, dc_id) not in huffman_tables or (1, ac_id) not in huffman_tables:
                return "JPEG screenshot scan references missing Huffman tables"
            frame["by_id"][component_id]["dc_id"] = dc_id
            frame["by_id"][component_id]["ac_id"] = ac_id
        if payload[-3:] != b"\x00\x3f\x00":
            return "JPEG screenshot uses an unsupported progressive scan"
        if set(scan_ids) != set(frame["by_id"]):
            return "JPEG screenshot must encode every frame component in one scan"
        max_h = max(component["h"] for component in components)
        max_v = max(component["v"] for component in components)
        mcu_columns = (frame["width"] + 8 * max_h - 1) // (8 * max_h)
        mcu_rows = (frame["height"] + 8 * max_v - 1) // (8 * max_v)
        blocks_per_mcu = sum(component["h"] * component["v"] for component in components)
        decoded_pixel_bytes = frame["width"] * frame["height"] * len(components)
        if decoded_pixel_bytes <= 0 or decoded_pixel_bytes > _MAX_IMAGE_DECODE_BYTES:
            return "JPEG screenshot decoded pixel data exceeds the bounded size"
        total_blocks = mcu_columns * mcu_rows * blocks_per_mcu
        block_components = [
            component
            for component in components
            for _ in range(component["h"] * component["v"])
        ]
        if total_blocks <= 0 or total_blocks > _MAX_IMAGE_DECODE_BYTES // 8:
            return "JPEG screenshot exceeds the bounded entropy work limit"
        if len(segments) > 1 and restart_interval <= 0:
            return "JPEG screenshot uses restart markers without a restart interval"
        remaining = total_blocks
        for segment_index, raw in enumerate(segments):
            target = remaining
            if restart_interval > 0 and segment_index < len(segments) - 1:
                target = restart_interval * blocks_per_mcu
            if target <= 0 or target > remaining:
                return "JPEG screenshot restart intervals are inconsistent with image components"
            reader = BitReader(raw)
            for block_index in range(target):
                component = block_components[block_index % blocks_per_mcu]
                dc_table = huffman_tables[(0, component["dc_id"])]
                ac_table = huffman_tables[(1, component["ac_id"])]
                try:
                    decode_block(reader, dc_table, ac_table)
                except (KeyError, ValueError):
                    return "JPEG screenshot contains invalid Huffman entropy data"
            if not reader.only_one_padding_remains():
                return "JPEG screenshot contains trailing entropy or invalid padding"
            remaining -= target
        if remaining:
            return "JPEG screenshot entropy did not cover every expected block"
        return None

    while offset < len(data):
        if data[offset] != 0xFF:
            return "JPEG screenshot contains bytes outside a segment"
        marker_position = offset
        while offset < len(data) and data[offset] == 0xFF:
            offset += 1
        if offset >= len(data):
            return "JPEG screenshot is truncated after a marker prefix"
        marker = data[offset]
        offset += 1
        if marker == 0x00:
            return "JPEG screenshot contains an invalid stuffed byte outside scan data"
        if marker == 0xD9:
            if not saw_scan or offset != len(data):
                return "JPEG screenshot contains a truncated or trailing EOI marker"
            return None
        if marker == 0xD8:
            return "JPEG screenshot contains a duplicate SOI marker"
        if marker == 0xDD:
            if offset + 4 > len(data) or int.from_bytes(data[offset:offset + 2], "big") != 4:
                return "JPEG screenshot has a malformed restart interval"
            restart_interval = int.from_bytes(data[offset + 2:offset + 4], "big")
            if restart_interval <= 0:
                return "JPEG screenshot has an invalid restart interval"
            offset += 4
            continue
        if marker in (0x01,) or 0xD0 <= marker <= 0xD7:
            return "JPEG screenshot contains a misplaced standalone marker"
        if offset + 2 > len(data):
            return "JPEG screenshot is truncated before a segment length"
        segment_length = int.from_bytes(data[offset:offset + 2], "big")
        if segment_length < 2 or offset + segment_length > len(data):
            return "JPEG screenshot is truncated inside a segment"
        payload_start = offset + 2
        payload = data[payload_start:offset + segment_length]
        offset += segment_length
        if marker == 0xDB:
            cursor = 0
            while cursor < len(payload):
                if cursor >= len(payload):
                    return "JPEG screenshot has an incomplete quantization table"
                precision_and_id = payload[cursor]
                cursor += 1
                precision, table_id = precision_and_id >> 4, precision_and_id & 0x0F
                if precision not in (0, 1) or table_id > 3:
                    return "JPEG screenshot has an invalid quantization table"
                value_size = 2 if precision else 1
                if cursor + 64 * value_size > len(payload):
                    return "JPEG screenshot has an incomplete quantization table"
                values = []
                for _ in range(64):
                    value = int.from_bytes(payload[cursor:cursor + value_size], "big")
                    cursor += value_size
                    if value == 0:
                        return "JPEG screenshot quantization tables cannot contain zero values"
                    values.append(value)
                quant_tables[table_id] = tuple(values)
            continue
        if marker == 0xC4:
            cursor = 0
            while cursor < len(payload):
                if cursor + 17 > len(payload):
                    return "JPEG screenshot has an incomplete Huffman table"
                table_class_and_id = payload[cursor]
                cursor += 1
                table_class, table_id = table_class_and_id >> 4, table_class_and_id & 0x0F
                if table_class not in (0, 1) or table_id > 3:
                    return "JPEG screenshot has an invalid Huffman table"
                counts = payload[cursor:cursor + 16]
                cursor += 16
                symbol_count = sum(counts)
                if symbol_count == 0 or cursor + symbol_count > len(payload):
                    return "JPEG screenshot Huffman table has an invalid symbol count"
                table = build_huffman(counts, payload[cursor:cursor + symbol_count])
                if table is None:
                    return "JPEG screenshot Huffman table is oversubscribed or malformed"
                huffman_tables[(table_class, table_id)] = table
                cursor += symbol_count
            continue
        if marker == 0xC0:
            if frame is not None:
                return "JPEG screenshot contains multiple baseline frame headers"
            if len(payload) < 6 or payload[0] != 8:
                return "JPEG screenshot supports only 8-bit baseline frames"
            height, width = struct.unpack(">HH", payload[1:5])
            component_count = payload[5]
            if width <= 0 or height <= 0 or component_count <= 0 or len(payload) != 6 + 3 * component_count:
                return "JPEG screenshot has inconsistent frame dimensions or components"
            if width * height * component_count > _MAX_IMAGE_DECODE_BYTES:
                return "JPEG screenshot decoded pixel data exceeds the bounded size"
            components = []
            by_id: dict[int, dict[str, Any]] = {}
            cursor = 6
            for _ in range(component_count):
                component_id = payload[cursor]
                sampling = payload[cursor + 1]
                quant_id = payload[cursor + 2]
                cursor += 3
                horizontal, vertical = sampling >> 4, sampling & 0x0F
                if component_id in by_id or horizontal == 0 or vertical == 0 or quant_id > 3:
                    return "JPEG screenshot has inconsistent frame component tables"
                component = {"id": component_id, "h": horizontal, "v": vertical, "quant_id": quant_id}
                components.append(component)
                by_id[component_id] = component
            frame = {"width": width, "height": height, "components": components, "by_id": by_id}
            continue
        if marker == 0xDA:
            if saw_scan or frame is None or len(payload) < 6:
                return "JPEG screenshot has an invalid or repeated scan header"
            component_count = payload[0]
            if len(payload) != 4 + 2 * component_count or component_count == 0:
                return "JPEG screenshot has an inconsistent scan header"
            for component in frame["components"]:
                if component["quant_id"] not in quant_tables:
                    return "JPEG screenshot references a missing quantization table"
            segments, next_marker, split_error = split_entropy(offset)
            if split_error is not None or next_marker is None:
                return split_error or "JPEG screenshot scan is incomplete"
            scan_error = validate_scan(payload, segments)
            if scan_error is not None:
                return scan_error
            saw_scan = True
            offset = next_marker
            continue
        # APPn, COM, and other non-progressive metadata segments are bounded by
        # the segment length and do not affect baseline entropy validation.
        if 0xC1 <= marker <= 0xCF and marker not in (0xC4,):
            return "JPEG screenshot uses an unsupported progressive or arithmetic frame"
        del marker_position
    return "JPEG screenshot is missing a complete baseline frame, scan, or EOI marker"


def _screenshot_structure_error(data: bytes) -> str | None:
    if data.startswith(_PNG_SIGNATURE):
        return _png_screenshot_error(data)
    if data.startswith(_JPEG_SIGNATURE):
        return _jpeg_screenshot_error(data)
    return "screenshot must be PNG or JPEG binary data"


def _evidence_content_findings(
    data: bytes,
    path: str,
    serial_sha256: str | None = None,
    serial_suffix: str | None = None,
    serial_length: int | None = None,
    *,
    kind: str | None = None,
    serial_scan_budget: _SerialScanBudget | None = None,
) -> list[str]:
    budget = serial_scan_budget or _SerialScanBudget()
    if len(data) > _MAX_JSON_INPUT_BYTES:
        return [f"redaction: {path}: evidence exceeds the bounded JSON input limit"]
    if kind == "screenshot":
        screenshot_error = _screenshot_structure_error(data)
        if screenshot_error is not None:
            return [f"evidence: {path}: {screenshot_error}"]
        findings: list[str] = []
        metadata: list[bytes] = []
        if data.startswith(_PNG_SIGNATURE):
            metadata, metadata_errors = _png_metadata_texts_checked(data)
            if metadata_errors:
                return [f"evidence: {path}: {error}" for error in metadata_errors]
        for index, raw_text in enumerate(metadata):
            text = raw_text.decode("utf-8", errors="replace")
            metadata_path = f"{path}.metadata[{index}]"
            findings.extend(
                _redaction_findings(
                    text,
                    metadata_path,
                    serial_sha256=serial_sha256,
                    serial_suffix=serial_suffix,
                    serial_length=serial_length,
                    serial_scan_budget=budget,
                )
            )
            if serial_sha256 and _serial_digest_matches(
                text,
                serial_sha256,
                serial_suffix,
                serial_length,
                serial_scan_budget=budget,
            ):
                findings.append(f"redaction: {metadata_path}: unredacted device serial matches receipt identity")
        if _binary_archive_serial_match(data, serial_sha256, serial_suffix, serial_length, budget):
            findings.append(f"redaction: {path}: binary archive contains the unredacted device serial")
        for byteorder in ("little", "big"):
            for run in _binary_utf16_text_runs(data, byteorder):
                normalized_run, _ = _normalize_binary_utf16_text(run)
                if _binary_utf16_contains_secret(run):
                    findings.append(f"redaction: {path}: binary archive contains a secret-like value")
                if _RAW_SERIAL_VALUE.search(normalized_run):
                    findings.append(f"redaction: {path}: binary archive contains a raw serial assignment or ADB output")
        archive_text = data.decode("latin-1")
        if _SECRET_VALUE.search(archive_text):
            findings.append(f"redaction: {path}: binary archive contains a secret-like value")
        if _RAW_SERIAL_VALUE.search(archive_text):
            findings.append(f"redaction: {path}: binary archive contains a raw serial assignment or ADB output")
        if any(_SECRET_VALUE.search(text) for text in _binary_utf8_text_runs(data)):
            findings.append(f"redaction: {path}: binary archive contains a secret-like value")
        return findings
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return [f"redaction: {path}: evidence is not safely decodable as UTF-8; serial redaction cannot be verified"]
    if "\x00" in text:
        return [f"redaction: {path}: evidence contains NUL bytes or an unsupported encoding; serial redaction cannot be verified"]
    findings: list[str] = []
    if kind != "json":
        findings.extend(
            _redaction_findings(
                text,
                path,
                serial_sha256=serial_sha256,
                serial_suffix=serial_suffix,
                serial_length=serial_length,
                serial_scan_budget=budget,
            )
        )
    if serial_sha256 and kind != "json" and _serial_digest_matches(
        text,
        serial_sha256,
        serial_suffix,
        serial_length,
        serial_scan_budget=budget,
    ):
        findings.append(f"redaction: {path}: unredacted device serial matches receipt identity")
    elif serial_sha256 and _serial_candidate_has_declared_suffix(text, serial_suffix, serial_length):
        findings.append(f"redaction: {path}: serial evidence could not be verified against serial_sha256")
    duplicate_keys: list[str] = []

    def object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, child in pairs:
            if key in result:
                duplicate_keys.append(key)
            result[key] = child
        return result

    try:
        parsed = json.loads(text, object_pairs_hook=object_pairs, parse_int=_bounded_json_int)
    except RecursionError:
        findings.append(f"redaction: {path}: JSON exceeds the maximum nesting depth of {_MAX_JSON_DEPTH}")
        return findings
    except json.JSONDecodeError:
        if kind == "json":
            findings.extend(
                _redaction_findings(
                    text,
                    path,
                    serial_sha256=serial_sha256,
                    serial_suffix=serial_suffix,
                    serial_length=serial_length,
                    serial_scan_budget=budget,
                )
            )
            if serial_sha256 and _serial_digest_matches(
                text,
                serial_sha256,
                serial_suffix,
                serial_length,
                serial_scan_budget=budget,
            ):
                findings.append(f"redaction: {path}: unredacted device serial matches receipt identity")
        return findings
    except ValueError:
        findings.append(f"redaction: {path}: JSON contains an oversized integer")
        return findings
    structure_error = _json_structure_error(parsed, path)
    if structure_error:
        findings.append(f"redaction: {path}: {structure_error}")
        return findings
    findings.extend(f"redaction: {path}: JSON contains duplicate key" for _ in duplicate_keys)
    findings.extend(
        _redaction_findings(
            parsed,
            path,
            serial_sha256=serial_sha256,
            serial_suffix=serial_suffix,
            serial_length=serial_length,
            serial_scan_budget=budget,
        )
    )
    if serial_sha256:
        findings.extend(
            _serial_value_findings(
                parsed,
                path,
                serial_sha256,
                serial_suffix,
                serial_length,
                serial_scan_budget=budget,
            )
        )
    return findings


_SERIAL_TOKEN = re.compile(r"\S+")


def _serial_value_findings(
    value: Any,
    path: str,
    serial_sha256: str,
    serial_suffix: str | None = None,
    serial_length: int | None = None,
    *,
    _depth: int = 0,
    serial_scan_budget: _SerialScanBudget | None = None,
    _schema_path: str | None = None,
) -> list[str]:
    budget = serial_scan_budget or _SerialScanBudget()
    schema_path = path if _schema_path is None else _schema_path
    findings: list[str] = []
    if _depth > _MAX_JSON_DEPTH:
        return [f"redaction: {path}: JSON exceeds the maximum nesting depth of {_MAX_JSON_DEPTH}"]
    if isinstance(value, dict):
        for key, child in value.items():
            key_text = str(key)
            child_schema_path = f"{schema_path}.{key_text}"
            child_path = _serial_path(
                path,
                key_text,
                serial_sha256,
                serial_suffix,
                serial_length,
                serial_scan_budget=budget,
            )
            if _serial_digest_matches(
                key_text,
                serial_sha256,
                serial_suffix,
                serial_length,
                serial_scan_budget=budget,
            ):
                findings.append(f"redaction: {child_path}: decoded JSON key contains the raw device serial represented by serial_sha256")
            elif _serial_candidate_has_declared_suffix(key_text, serial_suffix, serial_length):
                findings.append(f"redaction: {child_path}: serial evidence could not be verified against serial_sha256")
            findings.extend(
                _serial_value_findings(
                    child,
                    child_path,
                    serial_sha256,
                    serial_suffix,
                    serial_length,
                    _depth=_depth + 1,
                    serial_scan_budget=budget,
                    _schema_path=child_schema_path,
                )
            )
    elif isinstance(value, list):
        for index, child in enumerate(value):
            findings.extend(
                _serial_value_findings(
                    child,
                    f"{path}[{index}]",
                    serial_sha256,
                    serial_suffix,
                    serial_length,
                    _depth=_depth + 1,
                    serial_scan_budget=budget,
                    _schema_path=f"{schema_path}[{index}]",
                )
            )
    elif isinstance(value, str):
        if _canonical_artifact_identifier_allowed(schema_path, value) and not serial_sha256:
            return findings
        if _serial_digest_matches(
            value,
            serial_sha256,
            serial_suffix,
            serial_length,
            serial_scan_budget=budget,
        ):
            findings.append(f"redaction: {path}: decoded JSON value contains the raw device serial represented by serial_sha256")
        elif _serial_candidate_has_declared_suffix(value, serial_suffix, serial_length):
            findings.append(f"redaction: {path}: serial evidence could not be verified against serial_sha256")
    return findings


def _serial_digest_matches_uncached(
    value: str,
    serial_sha256: str | None,
    serial_suffix: str | None = None,
    serial_length: int | None = None,
    *,
    serial_scan_budget: _SerialScanBudget | None = None,
    force_fallback: bool = False,
) -> bool:
    # Receipt metadata is an optimization hint, not proof. Bound both the
    # input and the substring work, and reject oversized material closed so an
    # attacker cannot turn validation into an unbounded hash scan.
    if len(value) > _SERIAL_SCAN_INPUT_MAX:
        return True
    value = _normalize_serial_scan_text(value)
    declared_length = serial_length if type(serial_length) is int and 9 <= serial_length <= _MAX_SERIAL_LENGTH else None
    budget = serial_scan_budget or _SerialScanBudget()
    budget_exhausted = False

    def matches(candidate: str) -> bool:
        nonlocal budget_exhausted
        if not 9 <= len(candidate) <= _SERIAL_SCAN_CANDIDATE_MAX:
            return False
        if not budget.take():
            budget_exhausted = True
            return False
        return hashlib.sha256(candidate.encode("utf-8")).hexdigest() == serial_sha256

    def scan_fixed_length(token: str, length: int) -> bool:
        return any(
            matches(token[start:start + length])
            for start in range(len(token) - length + 1)
        )

    def scan_suffix_anchored(token: str, suffix: str, max_length: int) -> bool:
        search_from = 0
        while True:
            suffix_start = token.find(suffix, search_from)
            if suffix_start < 0:
                return False
            end = suffix_start + len(suffix)
            for start in range(max(0, end - max_length), end - 8):
                if matches(token[start:end]) and end - start <= max_length:
                    return True
                if budget_exhausted:
                    return True
            search_from = suffix_start + 1

    def scan_declared_suffix(token: str, suffix: str, length: int) -> bool:
        search_from = 0
        while True:
            suffix_start = token.find(suffix, search_from)
            if suffix_start < 0:
                return False
            end = suffix_start + len(suffix)
            start = end - length
            if start >= 0:
                before = token[start - 1] if start else ""
                after = token[end] if end < len(token) else ""
                if (not before or not (before.isalnum() or before == "_")) and (
                    not after or not (after.isalnum() or after == "_")
                ) and matches(token[start:end]):
                    return True
                if budget_exhausted:
                    return True
            search_from = suffix_start + 1

    def scan_all(token: str, max_length: int) -> bool:
        for start in range(len(token)):
            for end in range(start + 9, min(len(token), start + max_length) + 1):
                if matches(token[start:end]):
                    return True
                if budget_exhausted:
                    return True
        return False

    def aggregate_fallback_candidate(token: str) -> bool:
        if token in _SAFE_DIAGNOSTIC_TOKENS or _SHA256.fullmatch(token) or _SHA1.fullmatch(token):
            return False
        if not 9 <= len(token) <= _SERIAL_SCAN_TOKEN_MAX or "/" in token:
            return False
        letters = sum(char.isalpha() for char in token)
        digits = sum(char.isdigit() for char in token)
        if letters >= 2 and digits >= 2:
            return True
        if digits == 0 and token.isalpha():
            return True
        components = [part for part in re.split(r"[^A-Za-z0-9]+", token) if part]
        return any(part.isalpha() and len(part) >= 9 for part in components)

    def scan_token(token: str) -> bool:
        if len(token) > _SERIAL_SCAN_TOKEN_MAX:
            return True
        suffix = serial_suffix if isinstance(serial_suffix, str) and _SERIAL_SUFFIX.fullmatch(serial_suffix) else None
        if budget.aggregate and declared_length is not None and suffix is not None:
            # Gate validation may use the declared suffix as a bounded fast path,
            # but receipt metadata is not proof.  A stale or malicious suffix
            # must fall through to the bounded digest search below.
            if scan_declared_suffix(token, suffix, declared_length):
                return True
            if budget_exhausted:
                return True
        # serial_length is receipt metadata, not proof. Use it as a fast path,
        # then derive candidate lengths from the observed digest if it misses.
        if declared_length is not None and scan_fixed_length(token, declared_length):
            return True
        if budget_exhausted:
            return True
        if matches(token):
            return True
        if suffix and scan_suffix_anchored(token, suffix, _SERIAL_SCAN_CANDIDATE_MAX):
            return True
        if budget_exhausted:
            return True
        if budget.aggregate and declared_length is not None and not force_fallback and not aggregate_fallback_candidate(token):
            # Aggregate gate validation only spends the all-length fallback on
            # bounded serial-like tokens; arbitrary receipt identifiers keep
            # the aggregate scan within its shared work budget.
            return False
        # Never trust a stale suffix or an incorrect declared length: the
        # bounded digest search remains the final source of truth.
        return scan_all(token, _MAX_SERIAL_LENGTH if declared_length is not None else _SERIAL_SCAN_CANDIDATE_MAX)

    grouped_value = re.sub(r"(?<=[A-Za-z0-9])(?:[\s._:-]+)(?=[A-Za-z0-9])", "", value)
    scan_values = [grouped_value] if grouped_value != value else []
    scan_values.append(value)
    tokens: list[str] = []
    for scan_value in scan_values:
        tokens.extend([scan_value] if not any(char.isspace() for char in scan_value) else _SERIAL_TOKEN.findall(scan_value))
    return any(scan_token(token) for token in tokens)


@lru_cache(maxsize=4096)
def _serial_digest_matches_cached(
    value: str,
    serial_sha256: str,
    serial_suffix: str | None = None,
    serial_length: int | None = None,
) -> bool:
    return _serial_digest_matches_uncached(value, serial_sha256, serial_suffix, serial_length)


def _serial_digest_matches(
    value: str,
    serial_sha256: str,
    serial_suffix: str | None = None,
    serial_length: int | None = None,
    *,
    serial_scan_budget: _SerialScanBudget | None = None,
) -> bool:
    if len(value) > _SERIAL_SCAN_INPUT_MAX:
        return True
    cache_sha256 = serial_sha256 if isinstance(serial_sha256, str) else None
    cache_suffix = serial_suffix if isinstance(serial_suffix, str) else None
    cache_length = serial_length if type(serial_length) is int else None
    if serial_scan_budget is not None:
        cache_key = (value, cache_sha256, cache_suffix, cache_length, serial_scan_budget.shared)
        if cache_key in serial_scan_budget.cache:
            result = serial_scan_budget.cache.pop(cache_key)
            serial_scan_budget.cache[cache_key] = result
            return result
        result = _serial_digest_matches_uncached(
            value,
            cache_sha256,
            cache_suffix,
            cache_length,
            serial_scan_budget=serial_scan_budget,
        )
        if not serial_scan_budget.exhausted and _SERIAL_SCAN_CACHE_MAX > 0:
            while len(serial_scan_budget.cache) >= _SERIAL_SCAN_CACHE_MAX:
                serial_scan_budget.cache.popitem(last=False)
            serial_scan_budget.cache[cache_key] = result
        return result
    if (
        not isinstance(serial_sha256, str)
        or not isinstance(serial_suffix, (str, type(None)))
        or (serial_length is not None and type(serial_length) is not int)
    ):
        return _serial_digest_matches_uncached(value, cache_sha256, cache_suffix, cache_length)
    if len(value) > _SERIAL_SCAN_TOKEN_MAX:
        return _serial_digest_matches_uncached(value, cache_sha256, cache_suffix, cache_length)
    return _serial_digest_matches_cached(value, cache_sha256, cache_suffix, cache_length)


def _redact_serial_diagnostic(
    text: str,
    serial_sha256: str | None,
    serial_suffix: str | None = None,
    serial_length: int | None = None,
    *,
    serial_scan_budget: _SerialScanBudget | None = None,
) -> str:
    def replace_grouped_token(match: re.Match[str]) -> str:
        raw = match.group(0)
        compact = _normalize_serial_scan_text(raw)
        if isinstance(serial_sha256, str) and _SHA256.fullmatch(serial_sha256) and _serial_digest_matches(
            compact,
            serial_sha256,
            serial_suffix,
            serial_length,
            serial_scan_budget=serial_scan_budget,
        ):
            return "<redacted-serial>"
        if _public_serial_like_token(compact, allow_package_identifier=False):
            return "<unknown-serial>"
        return raw

    text = re.sub(
        rf"(?<![A-Za-z0-9])[A-Za-z0-9]+(?:{_DIAGNOSTIC_ALIGNMENT_SEPARATOR}+[A-Za-z0-9]+)+(?![A-Za-z0-9])",
        replace_grouped_token,
        text,
    )

    def replace_token(match: re.Match[str]) -> str:
        token = match.group(0)
        if isinstance(serial_sha256, str) and _SHA256.fullmatch(serial_sha256):
            if _serial_digest_matches(
                token,
                serial_sha256,
                serial_suffix,
                serial_length,
                serial_scan_budget=serial_scan_budget,
            ):
                return "<redacted-serial>"
        if _serial_candidate_has_declared_suffix(token, serial_suffix, serial_length):
            return "<unknown-serial>"
        return token

    rendered = re.sub(r"\$\.tests\[\d+\]\.evidence\[\d+\]\.path", "<redacted-evidence-path>", text)
    rendered = re.sub(r"\S+", replace_token, rendered)
    return _redact_unknown_diagnostic_text(rendered)


def _redact_diagnostics(
    errors: Iterable[str],
    receipt: Any,
    *,
    serial_scan_budget: _SerialScanBudget | None = None,
) -> list[str]:
    serial_sha256 = None
    serial_suffix = None
    serial_length = None
    if isinstance(receipt, dict) and isinstance(receipt.get("device"), dict):
        device = receipt["device"]
        serial_sha256 = device.get("serial_sha256")
        serial_suffix = device.get("serial_suffix")
        serial_length = device.get("serial_length")
    return [
        _redact_serial_diagnostic(
            error,
            serial_sha256,
            serial_suffix,
            serial_length,
            serial_scan_budget=serial_scan_budget,
        )
        for error in errors
    ]


def _sanitize_public_validation_errors(errors: Iterable[str]) -> list[str]:
    return [_redact_unknown_diagnostic_text(error) for error in errors]


def _safe_diagnostic_value(value: Any) -> str:
    text = str(value)
    normalized_policy_key = _normalize_json_policy_key(text)
    if normalized_policy_key in {
        "serial",
        "raw_serial",
        "device_serial",
        "serial_number",
        "serialno",
        "ro_serialno",
        "ro_boot_serialno",
    }:
        return "<redacted-serial>"
    if _SECRET_KEY.search(normalized_policy_key):
        return "<redacted-secret-field>"
    if _unknown_sensitive_diagnostic_token(text) or (text.isalpha() and len(text) >= 9 and text.islower()):
        return "<unknown-serial>"
    return _redact_unknown_diagnostic_text(text)


def _serial_path(
    path: str,
    key: str,
    serial_sha256: str | None,
    serial_suffix: str | None,
    serial_length: int | None,
    *,
    serial_scan_budget: _SerialScanBudget | None = None,
) -> str:
    if (
        isinstance(serial_sha256, str)
        and _SHA256.fullmatch(serial_sha256)
        and _serial_digest_matches(
            key,
            serial_sha256,
            serial_suffix,
            serial_length,
            serial_scan_budget=serial_scan_budget,
        )
    ):
        return f"{path}.<redacted-serial>"
    if _serial_candidate_has_declared_suffix(key, serial_suffix, serial_length):
        return f"{path}.<unknown-serial>"
    return f"{path}.{_diagnostic_field_name(key)}"


def _receipt_serial_findings(
    receipt: Any,
    *,
    serial_scan_budget: _SerialScanBudget | None = None,
) -> list[str]:
    if not isinstance(receipt, dict):
        return []
    device = receipt.get("device")
    if not isinstance(device, dict):
        return []
    serial_sha256 = device.get("serial_sha256")
    if not isinstance(serial_sha256, str) or not _SHA256.fullmatch(serial_sha256):
        return []
    serial_suffix = device.get("serial_suffix") if isinstance(device.get("serial_suffix"), str) else None
    serial_length = device.get("serial_length") if type(device.get("serial_length")) is int else None
    return _serial_value_findings(
        receipt,
        "$",
        serial_sha256,
        serial_suffix,
        serial_length,
        serial_scan_budget=serial_scan_budget,
    )


def _receipt_id_binding_errors(receipt: dict[str, Any]) -> list[str]:
    receipt_id = receipt.get("receipt_id")
    if not isinstance(receipt_id, str):
        return []
    match = _CANONICAL_RECEIPT_ID.fullmatch(receipt_id)
    if match is None:
        return ["receipt_id must use the canonical slot-digest-timestamp format"]
    errors: list[str] = []
    device = receipt.get("device")
    if not isinstance(device, dict):
        return errors
    if match.group("slot") != device.get("slot_id"):
        errors.append("receipt_id slot must match device.slot_id")
    serial_sha256 = device.get("serial_sha256")
    if isinstance(serial_sha256, str) and _SHA256.fullmatch(serial_sha256):
        if match.group("digest") != serial_sha256[:12]:
            errors.append("receipt_id digest must match the device serial digest prefix")
    generated_at = receipt.get("generated_at")
    if isinstance(generated_at, str):
        timestamp_match = re.fullmatch(
            r"(?P<date>[0-9]{4}-[0-9]{2}-[0-9]{2})T(?P<time>[0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.[0-9]+)?Z",
            generated_at,
        )
        if timestamp_match is not None:
            expected_timestamp = (
                f"{timestamp_match.group('date').replace('-', '')}T"
                f"{timestamp_match.group('time').replace(':', '')}Z"
            )
            if match.group("timestamp") != expected_timestamp:
                errors.append("receipt_id timestamp must match generated_at")
    return errors


def _relative_evidence_path(path: str) -> bool:
    return _EVIDENCE_PATH.fullmatch(path) is not None


def _evidence_errors(
    test: dict[str, Any],
    *,
    allowed_kinds: tuple[str, ...],
    receipt_root: Path | None = None,
    receipt: dict[str, Any] | None = None,
    serial_scan_budget: _SerialScanBudget | None = None,
    evidence_scan_budget: _EvidenceScanBudget | None = None,
) -> list[str]:
    budget = serial_scan_budget or _SerialScanBudget()
    evidence_budget = evidence_scan_budget or _EvidenceScanBudget()
    errors: list[str] = []
    evidence = test.get("evidence")
    if not isinstance(evidence, list):
        return [f"{test.get('id', '<unknown>')}.evidence must be an array"]
    for index, item in enumerate(evidence):
        prefix = f"{test.get('id', '<unknown>')}.evidence[{index}]"
        if not _object_shape(
            item,
            prefix,
            required={"path", "sha256", "kind"},
            allowed={"path", "sha256", "kind"},
            errors=errors,
        ):
            continue
        item_path = item.get("path")
        _non_empty(item_path, f"{prefix}.path", errors)
        if isinstance(item_path, str) and not _relative_evidence_path(item_path):
            errors.append(f"{prefix}.path must be relative and cannot contain ..")
        _sha(item.get("sha256"), f"{prefix}.sha256", errors)
        _non_empty(item.get("kind"), f"{prefix}.kind", errors)
        if item.get("kind") not in allowed_kinds:
            errors.append(f"{prefix}.kind must be one of {allowed_kinds} for {test.get('id')}")
        if receipt_root is not None and isinstance(item_path, str) and _relative_evidence_path(item_path):
            evidence_path = receipt_root / item_path
            try:
                if not evidence_path.resolve().is_relative_to(receipt_root.resolve()):
                    errors.append(f"{prefix}.path must stay under the receipt directory after resolving links")
                    continue
            except (OSError, RuntimeError):
                errors.append(f"{prefix}.path could not be resolved safely")
                continue
            if not evidence_path.is_file():
                errors.append(f"{prefix}.path does not exist: {_SAFE_EVIDENCE_PATH}")
                continue
            evidence_limit_error = evidence_budget.reserve_file(evidence_path)
            if evidence_limit_error is not None:
                errors.append(f"{test.get('id', '<unknown>')}.evidence {evidence_limit_error}")
                return errors
            data, read_error = _read_bounded_evidence(
                evidence_path,
                root=receipt_root,
                evidence_scan_budget=evidence_budget,
            )
            if read_error is not None or data is None:
                errors.append(f"{prefix}.bytes {read_error or 'could not be read safely'}")
                continue
            if not data:
                errors.append(f"{prefix}.path must reference non-empty evidence: {_SAFE_EVIDENCE_PATH}")
            evidence_digest = evidence_budget.cached_digest(evidence_path)
            if evidence_digest is None:
                evidence_digest = hashlib.sha256(data).hexdigest()
                evidence_budget.cache_digest(evidence_path, evidence_digest)
            if evidence_digest != item.get("sha256"):
                errors.append(f"{prefix}.sha256 does not match file: {_SAFE_EVIDENCE_PATH}")
            device = receipt.get("device") if isinstance(receipt, dict) else None
            serial_sha256 = device.get("serial_sha256") if isinstance(device, dict) else None
            serial_suffix = device.get("serial_suffix") if isinstance(device, dict) else None
            serial_length = device.get("serial_length") if isinstance(device, dict) else None
            errors.extend(
                _evidence_content_findings(
                    data,
                    f"{prefix}.bytes",
                    serial_sha256,
                    serial_suffix,
                    serial_length,
                    kind=item.get("kind"),
                    serial_scan_budget=budget,
                )
            )
            if item.get("kind") == "json" and receipt is not None and test.get("status") == "PASS":
                errors.extend(_structured_evidence_errors(data, f"{prefix}.bytes", item=item, test=test, receipt=receipt))
            elif item.get("kind") == "json" and receipt is not None and test.get("status") == "FAIL":
                errors.extend(_failure_evidence_errors(data, f"{prefix}.bytes", test=test))
            elif item.get("kind") == "json" and receipt is not None and test.get("status") == "BLOCKED":
                errors.extend(_blocked_evidence_numeric_errors(data, f"{prefix}.bytes"))
    if test.get("status") == "PASS" and not any(isinstance(item, dict) and item.get("kind") == "json" for item in evidence):
        errors.append(f"{test.get('id', '<unknown>')}.PASS requires a structured JSON evidence proof")
    return errors


def _failure_evidence_errors(
    data: bytes,
    path: str,
    *,
    test: dict[str, Any],
) -> list[str]:
    errors: list[str] = []
    if len(data) > _MAX_JSON_INPUT_BYTES:
        return [f"{path} exceeds the bounded JSON input limit"]
    try:
        envelope = json.loads(data.decode("utf-8"), parse_int=_bounded_json_int)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError):
        return [f"{test.get('id')}.FAIL evidence must contain a failure JSON object: {path}"]
    structure_error = _json_structure_error(envelope, f"{test.get('id')}.failure_evidence")
    if structure_error:
        return [f"{structure_error}: {path}"]
    if not isinstance(envelope, dict):
        return [f"{test.get('id')}.FAIL evidence must contain a failure JSON object: {path}"]
    required = {"failure_class", "message"}
    allowed = required | {"observed", "reason", "details"}
    errors.extend(f"{test.get('id')}.failure_evidence missing field {field}" for field in sorted(required - set(envelope)))
    errors.extend(
        f"{test.get('id')}.failure_evidence contains undeclared field {_diagnostic_field_name(field)}"
        for field in sorted(set(envelope) - allowed)
    )
    if errors:
        return errors
    if envelope.get("failure_class") != test.get("failure_class"):
        errors.append(f"{test.get('id')}.failure_evidence.failure_class must match the FAIL receipt row")
    if not isinstance(envelope.get("message"), str) or not envelope["message"].strip():
        errors.append(f"{test.get('id')}.failure_evidence.message must be non-empty text")
    for field in ("observed", "reason"):
        if field in envelope and envelope[field] != test.get(field):
            errors.append(f"{test.get('id')}.failure_evidence.{field} must match the FAIL receipt row")
    if "details" in envelope:
        details = envelope["details"]
        if not isinstance(details, dict):
            errors.append(f"{test.get('id')}.failure_evidence.details must be an object when present")
        else:
            errors.extend(_failure_detail_errors(details, f"{test.get('id')}.failure_evidence.details"))
    return errors


def _blocked_evidence_numeric_errors(data: bytes, path: str) -> list[str]:
    if len(data) > _MAX_JSON_INPUT_BYTES:
        return [f"{path} exceeds the bounded JSON input limit"]
    try:
        value = json.loads(data.decode("utf-8"), parse_int=_bounded_json_int)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError):
        return [f"{path} must contain valid UTF-8 JSON"]
    structure_error = _json_structure_error(value, path)
    if structure_error:
        return [f"{structure_error}: {path}"]
    errors: list[str] = []
    allowed_fields = {
        *(_SAFE_DIAGNOSTIC_PATH_FIELDS),
        *(_FAILURE_DETAIL_FIELDS),
        *(segment for diagnostic_path in _SAFE_PROOF_DIAGNOSTIC_PATHS for segment in diagnostic_path),
    }

    def walk(child: Any, child_path: str) -> None:
        if isinstance(child, dict):
            for key, nested in child.items():
                key_text = str(key)
                safe_key_path = f"{child_path}.{_diagnostic_field_name(key_text)}"
                if key_text not in allowed_fields:
                    normalized_key = _normalize_json_policy_key(key_text)
                    if _SECRET_KEY.search(normalized_key):
                        errors.append(f"{safe_key_path} contains a secret-like field name")
                    else:
                        errors.append(f"{safe_key_path} is not a declared BLOCKED evidence field")
                walk(nested, safe_key_path)
        elif isinstance(child, list):
            for index, nested in enumerate(child):
                walk(nested, f"{child_path}[{index}]")
        elif not isinstance(child, bool) and isinstance(child, (int, float)) and _numeric_scalar_has_serial_shape(child):
            errors.append(f"{child_path} contains serial-like numeric content")

    walk(value, path)
    return errors


def _numeric_scalar_has_serial_shape(value: int | float) -> bool:
    try:
        decimal_value = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return True
    if not decimal_value.is_finite():
        return True
    normalized = format(abs(decimal_value), "f").replace(".", "").lstrip("0")
    return len(normalized) >= 9


def _numeric_scalar_serial_errors(value: Any, path: str) -> list[str]:
    errors: list[str] = []
    if isinstance(value, dict):
        for key, child in value.items():
            errors.extend(_numeric_scalar_serial_errors(child, f"{path}.{_diagnostic_field_name(str(key))}"))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            errors.extend(_numeric_scalar_serial_errors(child, f"{path}[{index}]"))
    elif not isinstance(value, bool) and isinstance(value, (int, float)) and _numeric_scalar_has_serial_shape(value):
        errors.append(f"{path} contains serial-like numeric content")
    return errors


def _failure_detail_errors(value: Any, path: str) -> list[str]:
    errors: list[str] = []
    if not isinstance(value, dict):
        return [f"{path} must be an object"]
    for key, child in value.items():
        key_text = str(key)
        child_path = f"{path}.{_diagnostic_field_name(key_text)}"
        if key_text not in _FAILURE_DETAIL_FIELDS:
            errors.append(f"{path} contains undeclared field {_diagnostic_field_name(key_text)}")
            continue
        if isinstance(child, (dict, list)) or child is None:
            errors.append(f"{child_path} must be a scalar string, number or boolean")
        elif isinstance(child, str):
            if not child.strip():
                errors.append(f"{child_path} must be non-empty text")
            if _SECRET_VALUE.search(child) or _contains_public_serial_like_token(child):
                errors.append(f"{child_path} contains secret-like or serial-like content")
        elif not isinstance(child, bool) and isinstance(child, (int, float)) and _numeric_scalar_has_serial_shape(child):
            errors.append(f"{child_path} contains serial-like numeric content")
    return errors


def aggregate_status(statuses: Iterable[str]) -> str:
    values = list(statuses)
    if any(status == "FAIL" for status in values):
        return "FAIL"
    if any(status == "BLOCKED" for status in values):
        return "BLOCKED"
    if not values or any(status != "PASS" for status in values):
        return "NOT RUN"
    return "PASS"


def artifact_identity(artifact: dict[str, Any]) -> tuple[Any, ...]:
    apk = artifact["apk"]
    build = artifact["build"]
    runtime = artifact["runtime"]
    return (
        apk["filename"],
        apk["sha256"],
        apk["size_bytes"],
        apk["application_id"],
        apk["signer_sha256"],
        apk["version_name"],
        apk["version_code"],
        build["repository"],
        build["workflow"],
        build["artifact_name"],
        build["run_id"],
        build["head_sha"],
        runtime["version"],
        runtime["sha256"],
        runtime["source_commit"],
        runtime["payload_id"],
        artifact["webui_revision"],
    )


def _validate_apk(value: Any, name: str, errors: list[str]) -> bool:
    if not _object_shape(
        value,
        name,
        required={"filename", "sha256", "size_bytes", "application_id", "version_name", "version_code", "signer_sha256"},
        allowed={"filename", "sha256", "size_bytes", "application_id", "version_name", "version_code", "signer_sha256"},
        errors=errors,
    ):
        return False
    for field in ("filename", "application_id", "version_name"):
        _known_identity(value.get(field), f"{name}.{field}", errors)
    _sha(value.get("sha256"), f"{name}.sha256", errors)
    _sha(value.get("signer_sha256"), f"{name}.signer_sha256", errors)
    if type(value.get("size_bytes")) is not int or value["size_bytes"] <= 0:
        errors.append(f"{name}.size_bytes must be a positive integer")
    if type(value.get("version_code")) is not int or value["version_code"] <= 0:
        errors.append(f"{name}.version_code must be a positive integer")
    return True


def _validate_installed_apk(value: Any, name: str, errors: list[str]) -> bool:
    if not _object_shape(
        value,
        name,
        required={"package_path", "sha256", "size_bytes", "application_id", "version_name", "version_code"},
        allowed={"package_path", "sha256", "size_bytes", "application_id", "version_name", "version_code"},
        errors=errors,
    ):
        return False
    package_path = value.get("package_path")
    _non_empty(package_path, f"{name}.package_path", errors)
    if isinstance(package_path, str):
        if ".." in package_path.split("/") or not _INSTALLED_PATH.fullmatch(package_path):
            errors.append(f"{name}.package_path must be an installed Android package APK path")
    _sha(value.get("sha256"), f"{name}.sha256", errors)
    for field in ("application_id", "version_name"):
        _known_identity(value.get(field), f"{name}.{field}", errors)
    if type(value.get("size_bytes")) is not int or value["size_bytes"] <= 0:
        errors.append(f"{name}.size_bytes must be a positive integer")
    if type(value.get("version_code")) is not int or value["version_code"] <= 0:
        errors.append(f"{name}.version_code must be a positive integer")
    return True


def _stable_digest(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _device_identity_digest(device: dict[str, Any]) -> str:
    return _stable_digest(device)


def _artifact_identity_digest(artifact: dict[str, Any]) -> str:
    return _stable_digest(artifact_identity(artifact))


def _is_large_screen_capability(capability: Any) -> bool:
    if not isinstance(capability, dict):
        return False
    minimum = capability.get("minimum_dimension_dp")
    return (
        type(minimum) is int and 600 <= minimum <= _MAX_DISPLAY_DIMENSION
        and capability.get("kind") == "large-screen"
        and capability.get("source") == "adb:wm"
    )


def _validate_screen_capability(value: Any, display: dict[str, Any], name: str, errors: list[str]) -> bool:
    required = {"kind", "minimum_dimension_dp", "source"}
    if not _object_shape(value, name, required=required, allowed=required, errors=errors):
        return False
    if value.get("kind") not in ("phone", "large-screen"):
        errors.append(f"{name}.kind must be phone or large-screen")
    minimum = value.get("minimum_dimension_dp")
    if type(minimum) is not int or not 1 <= minimum <= _MAX_DISPLAY_DIMENSION:
        errors.append(f"{name}.minimum_dimension_dp must be an integer from 1 through {_MAX_DISPLAY_DIMENSION}")
    dimensions = [display.get(field) for field in ("width", "height", "density")]
    if all(
        type(number) is int
        and 1 <= number <= (_MAX_DISPLAY_DENSITY if field == "density" else _MAX_DISPLAY_DIMENSION)
        for field, number in zip(("width", "height", "density"), dimensions)
    ):
        measured = min(display["width"], display["height"]) * 160 // display["density"]
        if minimum != measured:
            errors.append(f"{name}.minimum_dimension_dp does not match the measured display/density")
        if value.get("kind") != ("large-screen" if measured >= 600 else "phone"):
            errors.append(f"{name}.kind does not match the measured 600dp large-screen predicate")
    if value.get("source") != "adb:wm":
        errors.append(f"{name}.source must be adb:wm")
    return True


def _validate_precondition_record(value: Any, name: str, field: str, errors: list[str]) -> bool:
    required = {"value", "source", "observed_at", "evidence"}
    if not _object_shape(value, name, required=required, allowed=required, errors=errors):
        return False
    allowed_values = _PRECONDITION_ENUMS.get(field)
    if allowed_values is not None:
        if value.get("value") not in allowed_values:
            errors.append(f"{name}.value must be one of {allowed_values}")
    else:
        _known_precondition(value.get("value"), f"{name}.value", errors)
    if value.get("source") != _PRECONDITION_SOURCES[field]:
        errors.append(f"{name}.source must be {_PRECONDITION_SOURCES[field]}")
    _timestamp(value.get("observed_at"), f"{name}.observed_at", errors)
    _non_empty(value.get("evidence"), f"{name}.evidence", errors)
    if field == "install_mode":
        if not isinstance(value.get("evidence"), str) or not _INSTALLED_PATH.fullmatch(value["evidence"]):
            errors.append(f"{name}.evidence must be an observed installed APK path")
    elif field == "screen_state":
        states = {"mWakefulness=Awake": "interactive", "mWakefulness=Asleep": "non-interactive",
                  "mWakefulness=Dozing": "non-interactive", "mWakefulness=Dreaming": "interactive"}
        if not isinstance(value.get("evidence"), str) or states.get(value["evidence"]) != value.get("value"):
            errors.append(f"{name}.evidence must substantiate the observed screen state")
    elif field == "battery_optimization":
        _battery_optimization_evidence(value.get("evidence"), f"{name}.evidence", errors)
    elif value.get("evidence") != value.get("value"):
        errors.append(f"{name}.evidence must match the captured value")
    return True


def _scenario_measurement_errors(test_id: str, measurements: Any, receipt: dict[str, Any], started: Any, finished: Any) -> list[str]:
    errors: list[str] = []
    required_by_test = {
        "RD-MIGRATION-01": {"schema_before", "schema_after", "records_before", "records_after", "data_before_sha256", "data_after_sha256"},
        "RD-JOB-01": {"job_id", "profile_id", "ledger_state", "ledger_rows", "notification_id", "notification_state", "retry_count", "terminal_state"},
        "RD-JOB-02": {"job_id", "profile_id", "recovery_state", "ledger_state", "retry_count", "retry_limit", "notification_id", "notification_state", "terminal_state"},
        "RD-MEMORY-01": {"pressure_event", "pressure_at", "job_id", "ledger_preserved", "terminal_state"},
        "RD-PROCESS-01": {"pid_before", "pid_after", "recreated_at", "session_before", "session_after", "service_state"},
        "RD-LARGE-01": {"minimum_dimension_dp", "surfaces"},
    }
    required = required_by_test.get(test_id, {"observed_state"})
    if not _object_shape(measurements, f"{test_id}.measurements", required=required, allowed=required, errors=errors):
        return errors
    if set(measurements) != required:
        return errors
    if test_id == "RD-MIGRATION-01":
        for field in ("schema_before", "schema_after", "records_before", "records_after"):
            if type(measurements[field]) is not int or measurements[field] <= 0:
                errors.append(f"{test_id}.measurements.{field} must be a positive integer")
        if not errors and (measurements["schema_after"] <= measurements["schema_before"] or measurements["records_before"] != measurements["records_after"]):
            errors.append(f"{test_id}.measurements must show a schema advance and preserved records")
        for field in ("data_before_sha256", "data_after_sha256"):
            _sha(measurements[field], f"{test_id}.measurements.{field}", errors)
        if measurements["data_before_sha256"] != measurements["data_after_sha256"]:
            errors.append(f"{test_id}.measurements must preserve the migrated data digest")
    elif test_id == "RD-JOB-01":
        _known_precondition(measurements["job_id"], f"{test_id}.measurements.job_id", errors)
        _known_precondition(measurements["profile_id"], f"{test_id}.measurements.profile_id", errors)
        _known_precondition(measurements["notification_id"], f"{test_id}.measurements.notification_id", errors)
        if measurements["ledger_state"] != "succeeded" or measurements["terminal_state"] != "succeeded":
            errors.append(f"{test_id}.measurements must show a completed durable ledger job")
        if type(measurements["ledger_rows"]) is not int or measurements["ledger_rows"] <= 0:
            errors.append(f"{test_id}.measurements.ledger_rows must be a positive durable row count")
        if measurements["notification_state"] != "posted":
            errors.append(f"{test_id}.measurements.notification_state must show a posted job notification")
        if type(measurements["retry_count"]) is not int or not 0 <= measurements["retry_count"] <= 3:
            errors.append(f"{test_id}.measurements.retry_count must be bounded from 0 through 3")
    elif test_id == "RD-JOB-02":
        _known_precondition(measurements["job_id"], f"{test_id}.measurements.job_id", errors)
        _known_precondition(measurements["profile_id"], f"{test_id}.measurements.profile_id", errors)
        _known_precondition(measurements["notification_id"], f"{test_id}.measurements.notification_id", errors)
        if measurements["recovery_state"] not in {"resumed", "failed"}:
            errors.append(f"{test_id}.measurements.recovery_state must show an observed recovery outcome")
        if measurements["ledger_state"] not in {"succeeded", "failed"} or measurements["terminal_state"] not in {"succeeded", "failed"}:
            errors.append(f"{test_id}.measurements must show a durable recovered terminal outcome")
        if type(measurements["retry_count"]) is not int or not 1 <= measurements["retry_count"] <= 3:
            errors.append(f"{test_id}.measurements.retry_count must show a bounded recovery retry")
        if measurements["retry_limit"] != 3:
            errors.append(f"{test_id}.measurements.retry_limit must equal the documented limit of 3")
        if measurements["notification_state"] not in {"posted", "updated"}:
            errors.append(f"{test_id}.measurements.notification_state must show recovery notification state")
    elif test_id == "RD-MEMORY-01":
        if measurements["pressure_event"] not in ("trim-memory-running-critical", "low-memory-kill"):
            errors.append(f"{test_id}.measurements requires an actual memory-pressure event")
        _known_precondition(measurements["job_id"], f"{test_id}.measurements.job_id", errors)
        if measurements["ledger_preserved"] is not True or measurements["terminal_state"] not in ("running", "succeeded"):
            errors.append(f"{test_id}.measurements must show preserved ledger/job state")
    elif test_id == "RD-PROCESS-01":
        for field in ("pid_before", "pid_after"):
            if type(measurements[field]) is not int or measurements[field] <= 0:
                errors.append(f"{test_id}.measurements.{field} must be a positive integer")
        if measurements["pid_before"] == measurements["pid_after"]:
            errors.append(f"{test_id}.measurements must show different process identities")
        for field in ("session_before", "session_after"):
            _known_precondition(measurements[field], f"{test_id}.measurements.{field}", errors)
        if measurements["session_before"] != measurements["session_after"] or measurements["service_state"] != "ready":
            errors.append(f"{test_id}.measurements must show restored session/service state")
    elif test_id == "RD-LARGE-01":
        device = receipt.get("device") if isinstance(receipt, dict) else None
        capability = device.get("screen_capability") if isinstance(device, dict) else None
        if not _is_large_screen_capability(capability):
            errors.append("RD-LARGE-01 requires measured large-screen capability in the tested posture")
        if type(measurements["minimum_dimension_dp"]) is not int or not isinstance(capability, dict) or measurements["minimum_dimension_dp"] != capability.get("minimum_dimension_dp"):
            errors.append("RD-LARGE-01 measurements must bind the exact measured capability dimension")
        if not isinstance(measurements["surfaces"], dict) or set(measurements["surfaces"]) != {"messages", "composer", "tabs", "console-frame"} or any(value is not True for value in measurements["surfaces"].values()):
            errors.append("RD-LARGE-01 measurements must show all required usable layout surfaces")
    elif measurements["observed_state"] != TEST_CONTRACT[test_id]["expected"]:
        errors.append(f"{test_id}.measurements.observed_state must match the test-specific expected state")
    for field in ("pressure_at", "recreated_at"):
        if field in measurements:
            _timestamp(measurements[field], f"{test_id}.measurements.{field}", errors)
            if isinstance(measurements[field], str) and isinstance(started, str) and isinstance(finished, str):
                try:
                    if not datetime.fromisoformat(started.replace("Z", "+00:00")) <= datetime.fromisoformat(measurements[field].replace("Z", "+00:00")) <= datetime.fromisoformat(finished.replace("Z", "+00:00")):
                        errors.append(f"{test_id}.measurements.{field} must be inside the test interval")
                except (ValueError, TypeError):
                    pass
    return errors


def _structured_evidence_errors(
    data: bytes,
    path: str,
    *,
    item: dict[str, Any],
    test: dict[str, Any],
    receipt: dict[str, Any],
) -> list[str]:
    errors: list[str] = []
    if len(data) > _MAX_JSON_INPUT_BYTES:
        return [f"{test.get('id')}.evidence JSON exceeds the bounded input limit: {path}"]
    try:
        envelope = json.loads(data.decode("utf-8"), parse_int=_bounded_json_int)
    except RecursionError:
        return [f"{test.get('id')}.evidence JSON exceeds the maximum nesting depth of {_MAX_JSON_DEPTH}: {path}"]
    except (UnicodeDecodeError, json.JSONDecodeError):
        return [f"{test.get('id')}.evidence must contain a structured JSON proof envelope: {path}"]
    except ValueError:
        return [f"{test.get('id')}.evidence JSON contains an oversized integer: {path}"]
    structure_error = _json_structure_error(envelope, f"{test.get('id')}.structured_evidence")
    if structure_error:
        return [f"{structure_error}: {path}"]
    if not isinstance(envelope, dict):
        return [f"{test.get('id')}.evidence JSON proof envelope must be an object: {path}"]
    errors.extend(_numeric_scalar_serial_errors(envelope, f"{test.get('id')}.structured_evidence"))
    required = {
        "evidence_schema_version",
        "kind",
        "test_id",
        "receipt_id",
        "expected",
        "observed",
        "device",
        "artifact",
        "scenario",
        "assertions",
        "measurements",
        "preconditions_sha256",
        "started_at",
        "finished_at",
    }
    if test.get("id") == "RD-LARGE-01":
        required.add("capability")
    allowed = required
    errors.extend(f"{test.get('id')}.structured_evidence missing field {field}" for field in sorted(required - set(envelope)))
    errors.extend(
        f"{test.get('id')}.structured_evidence contains undeclared field {_diagnostic_field_name(field)}"
        for field in sorted(set(envelope) - allowed)
    )
    if errors:
        return errors
    if type(envelope.get("evidence_schema_version")) is not int or envelope.get("evidence_schema_version") != EVIDENCE_SCHEMA_VERSION:
        errors.append(f"{test.get('id')}.structured_evidence.evidence_schema_version is invalid")
    if envelope.get("kind") != item.get("kind") or envelope.get("kind") != "json":
        errors.append(f"{test.get('id')}.structured_evidence.kind must be json and match the receipt evidence item")
    if envelope.get("test_id") != test.get("id"):
        errors.append(f"{test.get('id')}.structured_evidence.test_id must match the receipt test")
    if envelope.get("receipt_id") != receipt.get("receipt_id"):
        errors.append(f"{test.get('id')}.structured_evidence.receipt_id must match the receipt")
    if envelope.get("expected") != test.get("expected") or envelope.get("observed") != test.get("observed"):
        errors.append(f"{test.get('id')}.structured_evidence expected/observed must match the receipt test")
    for field in ("started_at", "finished_at"):
        _timestamp(envelope.get(field), f"{test.get('id')}.structured_evidence.{field}", errors)
        if envelope.get(field) != test.get(field):
            errors.append(f"{test.get('id')}.structured_evidence.{field} must match the receipt test")
    if envelope.get("preconditions_sha256") != _stable_digest(receipt.get("preconditions")):
        errors.append(f"{test.get('id')}.structured_evidence.preconditions_sha256 is not bound to the captured preconditions")
    device = receipt.get("device")
    evidence_device = envelope.get("device")
    if not isinstance(device, dict) or not isinstance(evidence_device, dict):
        errors.append(f"{test.get('id')}.structured_evidence.device must be an object")
    else:
        expected_device = {
            "slot_id": device.get("slot_id"),
            "device_id": device.get("device_id"),
            "serial_sha256": device.get("serial_sha256"),
            "identity_sha256": _device_identity_digest(device),
        }
        if evidence_device != expected_device:
            errors.append(f"{test.get('id')}.structured_evidence.device is not bound to the receipt device")
    artifact = receipt.get("artifact")
    evidence_artifact = envelope.get("artifact")
    if not isinstance(artifact, dict) or not isinstance(evidence_artifact, dict):
        errors.append(f"{test.get('id')}.structured_evidence.artifact must be an object")
    elif not _validate_artifact_structure(artifact):
        expected_artifact = {
            "filename": artifact.get("apk", {}).get("filename"),
            "sha256": artifact.get("apk", {}).get("sha256"),
            "identity_sha256": _artifact_identity_digest(artifact),
        }
        if evidence_artifact != expected_artifact:
            errors.append(f"{test.get('id')}.structured_evidence.artifact is not bound to the receipt artifact")
    scenario_contract = SCENARIO_CONTRACT[test["id"]]
    scenario = envelope.get("scenario")
    if not isinstance(scenario, dict) or set(scenario) != {"name"}:
        errors.append(f"{test.get('id')}.structured_evidence.scenario must contain only name")
    elif scenario.get("name") != scenario_contract["name"]:
        errors.append(f"{test.get('id')}.structured_evidence.scenario.name is not test-specific")
    assertions = envelope.get("assertions")
    if not isinstance(assertions, list):
        errors.append(f"{test.get('id')}.structured_evidence.assertions must be an array")
    else:
        expected_names = set(scenario_contract["assertions"])
        actual_names = [entry.get("name") for entry in assertions if isinstance(entry, dict)]
        if not all(isinstance(name, str) for name in actual_names) or sorted(str(name) for name in actual_names) != sorted(expected_names):
            errors.append(f"{test.get('id')}.structured_evidence.assertions must equal the scenario contract")
        for entry in assertions:
            if not isinstance(entry, dict) or set(entry) != {"name", "expected", "observed", "passed"}:
                errors.append(f"{test.get('id')}.structured_evidence assertions have an invalid shape")
                continue
            if entry["expected"] != TEST_CONTRACT[test["id"]]["expected"] or (test.get("status") == "PASS" and entry["observed"] != entry["expected"]):
                errors.append(f"{test.get('id')}.structured_evidence assertion values must substantiate the fixed test contract")
            if not isinstance(entry["passed"], bool):
                errors.append(f"{test.get('id')}.structured_evidence assertion passed must be boolean")
            elif test.get("status") == "PASS" and entry["passed"] is not True:
                errors.append(f"{test.get('id')}.structured_evidence PASS assertions must pass")
    if test.get("status") == "PASS":
        errors.extend(_scenario_measurement_errors(test["id"], envelope.get("measurements"), receipt, envelope.get("started_at"), envelope.get("finished_at")))
    if test.get("id") == "RD-LARGE-01":
        if not isinstance(device, dict) or envelope.get("capability") != device.get("screen_capability"):
            errors.append("RD-LARGE-01 structured evidence capability does not match the receipt device")
    return errors


def _artifact_redaction_errors(
    artifact: dict[str, Any],
    *,
    serial_scan_budget: _SerialScanBudget | None = None,
) -> list[str]:
    return _redaction_findings(
        artifact,
        path="artifact",
        serial_scan_budget=serial_scan_budget or _SerialScanBudget(shared=True, aggregate=True),
        allow_stable_identifier=True,
    )


def _validate_artifact_structure(artifact: Any) -> list[str]:
    errors: list[str] = []
    if not _object_shape(
        artifact,
        "artifact",
        required={"artifact_kind", "schema_version", "apk", "build", "runtime", "webui_revision"},
        allowed={"artifact_kind", "schema_version", "apk", "build", "runtime", "webui_revision"},
        errors=errors,
    ):
        return errors
    if artifact.get("artifact_kind") != ARTIFACT_KIND:
        errors.append(f"artifact_kind must be {ARTIFACT_KIND}")
    if type(artifact.get("schema_version")) is not int or artifact.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"artifact schema_version must be {SCHEMA_VERSION}")
    apk = artifact.get("apk")
    build = artifact.get("build")
    runtime = artifact.get("runtime")
    _validate_apk(apk, "artifact.apk", errors)
    if _object_shape(
        build,
        "artifact.build",
        required={"repository", "workflow", "artifact_name", "run_id", "head_sha"},
        allowed={"repository", "workflow", "artifact_name", "run_id", "head_sha"},
        errors=errors,
    ):
        for field in ("repository", "workflow", "artifact_name"):
            _known_identity(build.get(field), f"artifact.build.{field}", errors)
        if isinstance(build.get("repository"), str) and not _REPOSITORY.fullmatch(build["repository"]):
            errors.append("artifact.build.repository must be an owner/repository value")
        if not isinstance(build.get("run_id"), str) or not _RUN_ID.fullmatch(build["run_id"]):
            errors.append("artifact.build.run_id must contain only digits")
        _sha(build.get("head_sha"), "artifact.build.head_sha", errors, length=40)
    if _object_shape(
        runtime,
        "artifact.runtime",
        required={"version", "sha256", "source_commit", "payload_id"},
        allowed={"version", "sha256", "source_commit", "payload_id"},
        errors=errors,
    ):
        for field in ("version", "payload_id"):
            _known_identity(runtime.get(field), f"artifact.runtime.{field}", errors)
        if not isinstance(runtime.get("payload_id"), str) or _CANONICAL_PAYLOAD_ID.fullmatch(runtime["payload_id"]) is None:
            errors.append("artifact.runtime.payload_id must use the canonical runtime-digest-webui-digest format")
        _sha(runtime.get("sha256"), "artifact.runtime.sha256", errors)
        _sha(runtime.get("source_commit"), "artifact.runtime.source_commit", errors, length=40)
    _sha(artifact.get("webui_revision"), "artifact.webui_revision", errors, length=40)
    return errors


def validate_artifact(
    artifact: Any,
    *,
    serial_scan_budget: _SerialScanBudget | None = None,
) -> list[str]:
    errors = _validate_artifact_structure(artifact)
    if isinstance(artifact, dict):
        errors.extend(_artifact_redaction_errors(artifact, serial_scan_budget=serial_scan_budget))
    return _sanitize_public_validation_errors(errors)


def _validate_release_artifact_structure(artifact: Any) -> list[str]:
    errors = _validate_artifact_structure(artifact)
    if errors or not isinstance(artifact, dict):
        return errors
    build = artifact.get("build")
    apk = artifact.get("apk")
    if isinstance(build, dict):
        if build.get("repository") != EXPECTED_REPOSITORY:
            errors.append(f"artifact.build.repository must be {EXPECTED_REPOSITORY}")
        if build.get("workflow") != EXPECTED_WORKFLOW:
            errors.append(f"artifact.build.workflow must be {EXPECTED_WORKFLOW}")
        if build.get("artifact_name") != EXPECTED_ARTIFACT_NAME:
            errors.append(f"artifact.build.artifact_name must be {EXPECTED_ARTIFACT_NAME}")
    if isinstance(apk, dict):
        filename = apk.get("filename")
        if not isinstance(filename, str) or not _RELEASE_APK_FILENAME.fullmatch(filename):
            errors.append("artifact.apk.filename must be the expected hermes-android APK file")
        if apk.get("application_id") != EXPECTED_APPLICATION_ID:
            errors.append(f"artifact.apk.application_id must be {EXPECTED_APPLICATION_ID}")
    return errors


def validate_release_artifact(
    artifact: Any,
    *,
    serial_scan_budget: _SerialScanBudget | None = None,
) -> list[str]:
    errors = _validate_release_artifact_structure(artifact)
    if isinstance(artifact, dict):
        errors.extend(_artifact_redaction_errors(artifact, serial_scan_budget=serial_scan_budget))
    return _sanitize_public_validation_errors(errors)


def validate_device(
    device: Any,
    *,
    serial_scan_budget: _SerialScanBudget | None = None,
) -> list[str]:
    budget = serial_scan_budget or _SerialScanBudget()
    errors: list[str] = []
    required = {
        "slot_id",
        "device_id",
        "manufacturer",
        "model",
        "oem",
        "oem_skin",
        "abi",
        "android_release",
        "api_level",
        "build_fingerprint",
        "security_patch_level",
        "serial_sha256",
        "serial_suffix",
        "serial_length",
        "authorized",
        "authorization_ref",
        "is_emulator",
        "transport",
        "webview",
        "display",
        "screen_capability",
        "input",
        "battery",
        "notification_permission",
        "network",
    }
    if not _object_shape(device, "device", required=required, allowed=required, errors=errors):
        return errors
    for field in (
        "slot_id",
        "device_id",
        "manufacturer",
        "model",
        "oem",
        "oem_skin",
        "abi",
        "android_release",
        "build_fingerprint",
        "security_patch_level",
        "authorization_ref",
    ):
        _known_identity(device.get(field), f"device.{field}", errors)
    if device.get("abi") != "arm64-v8a":
        errors.append("device.abi must be arm64-v8a")
    if type(device.get("api_level")) is not int or device["api_level"] not in {33, 34, 35, 36}:
        errors.append("device.api_level must be one of 33, 34, 35, 36")
    _sha(device.get("serial_sha256"), "device.serial_sha256", errors)
    serial_suffix = device.get("serial_suffix")
    if not isinstance(serial_suffix, str) or not _SERIAL_SUFFIX.fullmatch(serial_suffix):
        errors.append("device.serial_suffix must be 1 through 8 printable non-whitespace characters")
    if type(device.get("serial_length")) is not int or not 9 <= device["serial_length"] <= _MAX_SERIAL_LENGTH:
        errors.append(f"device.serial_length must be an integer from 9 through {_MAX_SERIAL_LENGTH}")
    if isinstance(serial_suffix, str):
        serial_sha256 = device.get("serial_sha256")
        if isinstance(serial_sha256, str) and _SHA256.fullmatch(serial_sha256) and _serial_digest_matches(
            serial_suffix,
            serial_sha256,
            serial_length=device.get("serial_length"),
            serial_scan_budget=budget,
        ):
            errors.append("device.serial_suffix must not contain the complete raw device serial")
    if not isinstance(device.get("authorized"), bool) or not device.get("authorized"):
        errors.append("device.authorized must be true for a hardware receipt")
    if device.get("is_emulator") is not False:
        errors.append("device.is_emulator must be false for real hardware")
    transport = device.get("transport")
    if not isinstance(transport, str) or transport not in {"usb", "tcpip"}:
        errors.append("device.transport must be usb or tcpip")
    elif transport.lower() in _EMULATOR_TRANSPORTS or "emulator" in transport.lower():
        errors.append("device.transport identifies an emulator/test endpoint")
    webview = device.get("webview")
    if _object_shape(
        webview,
        "device.webview",
        required={"package", "version", "provider"},
        allowed={"package", "version", "provider"},
        errors=errors,
    ):
        for field in ("package", "version", "provider"):
            _known_identity(webview.get(field), f"device.webview.{field}", errors)
    display = device.get("display")
    if _object_shape(
        display,
        "device.display",
        required={"width", "height", "density"},
        allowed={"width", "height", "density"},
        errors=errors,
    ):
        for field in ("width", "height"):
            if type(display.get(field)) is not int or not 1 <= display[field] <= _MAX_DISPLAY_DIMENSION:
                errors.append(f"device.display.{field} must be an integer from 1 through {_MAX_DISPLAY_DIMENSION}")
        if type(display.get("density")) is not int or not 1 <= display["density"] <= _MAX_DISPLAY_DENSITY:
            errors.append(f"device.display.density must be an integer from 1 through {_MAX_DISPLAY_DENSITY}")
    if isinstance(display, dict):
        capability = device.get("screen_capability")
        _validate_screen_capability(capability, display, "device.screen_capability", errors)
        if device.get("slot_id") == "Large-screen" and not _is_large_screen_capability(capability):
            errors.append("device assigned to Large-screen must satisfy the measurable large-screen/foldable predicate")
    input_info = device.get("input")
    if _object_shape(
        input_info,
        "device.input",
        required={"ime", "talkback"},
        allowed={"ime", "talkback"},
        errors=errors,
    ):
        _known_identity(input_info.get("ime"), "device.input.ime", errors)
        if not isinstance(input_info.get("talkback"), bool):
            errors.append("device.input.talkback must be boolean")
    battery = device.get("battery")
    if _object_shape(
        battery,
        "device.battery",
        required={"optimization", "optimization_evidence", "oem_policy", "oem_policy_evidence"},
        allowed={"optimization", "optimization_evidence", "oem_policy", "oem_policy_evidence"},
        errors=errors,
    ):
        optimization = battery.get("optimization")
        if not isinstance(optimization, str) or optimization not in {"optimized", "exempt"}:
            errors.append("device.battery.optimization must be optimized or exempt; unknown blocks release")
        optimization_evidence = battery.get("optimization_evidence")
        _battery_optimization_evidence(optimization_evidence, "device.battery.optimization_evidence", errors)
        if optimization == "optimized" and optimization_evidence != "reported-by-deviceidle-whitelist-absent":
            errors.append("device.battery.optimization_evidence must prove an authoritative whitelist absence")
        if optimization == "exempt" and optimization_evidence not in {"reported-by-deviceidle", "reported-by-deviceidle-whitelist"}:
            errors.append("device.battery.optimization_evidence must prove an authoritative whitelist exemption")
        _oem_policy_value(battery.get("oem_policy"), "device.battery.oem_policy", errors)
        _oem_policy_evidence(battery.get("oem_policy_evidence"), "device.battery.oem_policy_evidence", errors)
    if not isinstance(device.get("notification_permission"), str) or device.get("notification_permission") not in {"allow", "deny", "default"}:
        errors.append("device.notification_permission has an invalid value")
    network = device.get("network")
    if _object_shape(
        network,
        "device.network",
        required={"mode", "backend_id"},
        allowed={"mode", "backend_id"},
        errors=errors,
    ):
        if network.get("mode") not in _PRECONDITION_ENUMS["network_mode"]:
            errors.append("device.network.mode must be connected, disconnected or airplane")
        _known_precondition(network.get("backend_id"), "device.network.backend_id", errors)
    errors.extend(_device_identity_coherence_errors(device))
    return errors


def _validate_test(
    test: Any,
    expected_id: str,
    *,
    artifact_apk: dict[str, Any] | None,
    receipt_root: Path | None = None,
    receipt: dict[str, Any] | None = None,
    serial_scan_budget: _SerialScanBudget | None = None,
    evidence_scan_budget: _EvidenceScanBudget | None = None,
) -> list[str]:
    errors: list[str] = []
    required = {
        "id",
        "status",
        "expected",
        "observed",
        "reason",
        "failure_class",
        "installed_apk",
        "evidence",
        "redaction_checked",
    }
    if not _object_shape(test, f"tests[{expected_id}]", required=required, allowed=required | {"started_at", "finished_at"}, errors=errors):
        return errors
    if test.get("id") != expected_id:
        errors.append(f"test id mismatch: expected {expected_id}")
    contract = TEST_CONTRACT[expected_id]
    if test.get("expected") != contract["expected"]:
        errors.append(f"{expected_id}.expected must match the fixed test contract")
    status = test.get("status")
    if status not in STATUSES:
        errors.append(f"{expected_id}.status must be one of {STATUSES}")
        return errors
    if not isinstance(test.get("observed"), str):
        errors.append(f"{expected_id}.observed must be a string")
    if test.get("status") == "NOT RUN" and test.get("observed") != "":
        errors.append(f"{expected_id}.observed must be empty for NOT RUN")
    if status in {"PASS", "FAIL"}:
        _non_empty(test.get("observed"), f"{expected_id}.observed", errors)
    if status == "PASS" and test.get("observed") != contract["expected"]:
        errors.append(f"{expected_id}.observed must equal the fixed expected state for PASS")
    _non_empty(test.get("reason"), f"{expected_id}.reason", errors)
    failure_class = test.get("failure_class")
    if failure_class is not None and not isinstance(failure_class, str):
        errors.append(f"{expected_id}.failure_class must be a string or null")
    if failure_class is not None and failure_class not in FAILURE_CLASSES:
        errors.append(f"{expected_id}.failure_class has an invalid value")
    if status in {"FAIL", "BLOCKED"} and failure_class not in FAILURE_CLASSES:
        errors.append(f"{expected_id}.failure_class is required for {status}")
    if status == "PASS" and failure_class is not None:
        errors.append(f"{expected_id}.failure_class must be empty for PASS")
    installed_apk = test.get("installed_apk")
    _validate_installed_apk(installed_apk, f"{expected_id}.installed_apk", errors)
    if artifact_apk is not None and isinstance(installed_apk, dict):
        for field in ("sha256", "size_bytes", "application_id", "version_name", "version_code"):
            if installed_apk.get(field) != artifact_apk.get(field):
                errors.append(f"{expected_id}.installed_apk.{field} must match receipt.artifact.apk")
    if not isinstance(test.get("redaction_checked"), bool) or test.get("redaction_checked") is not True:
        errors.append(f"{expected_id}.redaction_checked must be true")
    errors.extend(
        _evidence_errors(
            test,
            allowed_kinds=contract["evidence_kinds"],
            receipt_root=receipt_root,
            receipt=receipt,
            serial_scan_budget=serial_scan_budget,
            evidence_scan_budget=evidence_scan_budget,
        )
    )
    if status in {"PASS", "FAIL"} and not test.get("evidence"):
        errors.append(f"{expected_id}.evidence is required for {status}")
    if status == "NOT RUN" and test.get("evidence"):
        errors.append(f"{expected_id}.evidence must be empty for NOT RUN")
    for field in ("started_at", "finished_at"):
        if field in test:
            _timestamp(test.get(field), f"{expected_id}.{field}", errors)
        elif status in {"PASS", "FAIL"}:
            _timestamp(test.get(field), f"{expected_id}.{field}", errors)
    if status in {"PASS", "FAIL"} and isinstance(test.get("started_at"), str) and isinstance(test.get("finished_at"), str):
        try:
            if datetime.fromisoformat(test["started_at"].replace("Z", "+00:00")) > datetime.fromisoformat(test["finished_at"].replace("Z", "+00:00")):
                errors.append(f"{expected_id} test timestamps must be in chronological order")
        except (ValueError, TypeError):
            pass
    return errors


def _assigned_slot_errors(receipt: Any, matrix: dict[str, Any]) -> list[str]:
    if not isinstance(receipt, dict) or not isinstance(receipt.get("device"), dict):
        return []
    device = receipt["device"]
    slot_id = device.get("slot_id")
    slot = next((item for item in matrix.get("slots", []) if isinstance(item, dict) and item.get("slot_id") == slot_id), None)
    if slot is None:
        return ["device.slot_id must identify a slot in the supplied acceptance matrix"]
    errors: list[str] = []
    if slot.get("api_level") and device.get("api_level") != slot["api_level"]:
        errors.append(f"device identity does not match assigned slot {slot_id}: api level")
    if slot.get("oem") != "any" and device.get("oem") != slot.get("oem"):
        errors.append(f"device identity does not match assigned slot {slot_id}: OEM")
    if device.get("abi") != slot.get("abi"):
        errors.append(f"device identity does not match assigned slot {slot_id}: ABI")
    return errors


def validate_receipt(
    receipt: Any,
    matrix: dict[str, Any] | None = None,
    *,
    receipt_root: Path | None = None,
    check_evidence: bool = False,
    serial_scan_budget: _SerialScanBudget | None = None,
    evidence_scan_budget: _EvidenceScanBudget | None = None,
) -> list[str]:
    budget = serial_scan_budget or _SerialScanBudget(shared=True)
    evidence_budget = evidence_scan_budget or _EvidenceScanBudget()
    structure_error = _json_structure_error(receipt, "receipt")
    if structure_error:
        return _redact_diagnostics([structure_error], receipt, serial_scan_budget=budget)
    serial_sha256 = None
    serial_suffix = None
    serial_length = None
    if isinstance(receipt, dict) and isinstance(receipt.get("device"), dict):
        device = receipt["device"]
        serial_sha256 = device.get("serial_sha256")
        serial_suffix = device.get("serial_suffix")
        serial_length = device.get("serial_length")
    structural_shared = budget.shared
    if not budget.aggregate:
        budget.shared = False
    try:
        errors = _redaction_findings(
            receipt,
            serial_sha256=serial_sha256,
            serial_suffix=serial_suffix,
            serial_length=serial_length,
            serial_scan_budget=budget,
        )
        errors.extend(_receipt_serial_findings(receipt, serial_scan_budget=budget))
    finally:
        if not budget.aggregate:
            budget.shared = structural_shared
    required = {
        "receipt_kind",
        "schema_version",
        "receipt_id",
        "generated_at",
        "aggregate_status",
        "operator",
        "device",
        "artifact",
        "preconditions",
        "tests",
        "redaction",
    }
    if not _object_shape(receipt, "receipt", required=required, allowed=required, errors=errors):
        return _redact_diagnostics(errors, receipt, serial_scan_budget=budget)
    if receipt.get("receipt_kind") != RECEIPT_KIND:
        errors.append(f"receipt_kind must be {RECEIPT_KIND}")
    if type(receipt.get("schema_version")) is not int or receipt.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must be {SCHEMA_VERSION}")
    for field in ("receipt_id",):
        _non_empty(receipt.get(field), field, errors)
    receipt_id = receipt.get("receipt_id")
    if isinstance(receipt_id, str):
        errors.extend(_receipt_id_binding_errors(receipt))
    _timestamp(receipt.get("generated_at"), "generated_at", errors)
    operator = receipt.get("operator")
    if _object_shape(
        operator,
        "operator",
        required={"id", "authorization_ref"},
        allowed={"id", "authorization_ref"},
        errors=errors,
    ):
        _known_identity(operator.get("id"), "operator.id", errors)
        _known_identity(operator.get("authorization_ref"), "operator.authorization_ref", errors)
    errors.extend(validate_device(receipt.get("device"), serial_scan_budget=budget))
    # The public receipt redaction pass above scanned the complete receipt,
    # including artifact identity, with this same bounded budget.  Keep this
    # second call structural-only so it does not create a fresh scan budget.
    errors.extend(
        _validate_release_artifact_structure(
            receipt.get("artifact"),
        )
    )
    preconditions = receipt.get("preconditions")
    if _object_shape(
        preconditions,
        "preconditions",
        required={"install_mode", "notification_permission", "battery_optimization", "network_mode", "screen_state", "backend_id"},
        allowed={"install_mode", "notification_permission", "battery_optimization", "network_mode", "screen_state", "backend_id"},
        errors=errors,
    ):
        for field in ("install_mode", "notification_permission", "battery_optimization", "network_mode", "screen_state", "backend_id"):
            _validate_precondition_record(preconditions.get(field), f"preconditions.{field}", field, errors)
        device = receipt.get("device")
        if isinstance(device, dict):
            captured_values = {
                "notification_permission": device.get("notification_permission"),
                "battery_optimization": device.get("battery", {}).get("optimization") if isinstance(device.get("battery"), dict) else None,
                "network_mode": device.get("network", {}).get("mode") if isinstance(device.get("network"), dict) else None,
                "backend_id": device.get("network", {}).get("backend_id") if isinstance(device.get("network"), dict) else None,
            }
            for field, captured_value in captured_values.items():
                record = preconditions.get(field)
                if isinstance(record, dict) and record.get("value") != captured_value:
                    errors.append(f"preconditions.{field}.value must match captured device metadata")
            battery = device.get("battery")
            battery_record = preconditions.get("battery_optimization")
            if isinstance(battery, dict) and isinstance(battery_record, dict) and battery_record.get("evidence") != battery.get("optimization_evidence"):
                errors.append("preconditions.battery_optimization.evidence must match captured device optimization provenance")
    redaction = receipt.get("redaction")
    if _object_shape(
        redaction,
        "redaction",
        required={"policy_version", "raw_serial_stored", "secrets_stored", "patterns_checked"},
        allowed={"policy_version", "raw_serial_stored", "secrets_stored", "patterns_checked"},
        errors=errors,
    ):
        if not isinstance(redaction.get("policy_version"), str) or redaction.get("policy_version") != REDACTION_POLICY_VERSION:
            errors.append(f"redaction.policy_version must be {REDACTION_POLICY_VERSION}")
        for field in ("raw_serial_stored", "secrets_stored", "patterns_checked"):
            if not isinstance(redaction.get(field), bool):
                errors.append(f"redaction.{field} must be boolean")
            elif redaction.get(field) is not False and field != "patterns_checked":
                errors.append(f"redaction.{field} must be false")
        if redaction.get("patterns_checked") is not True:
            errors.append("redaction.patterns_checked must be true")
    tests = receipt.get("tests")
    if not isinstance(tests, list):
        return _redact_diagnostics(errors + ["tests must be an array"], receipt, serial_scan_budget=budget)
    if matrix is not None:
        matrix_errors = validate_matrix(matrix)
        if matrix_errors:
            errors.append("matrix must satisfy the canonical acceptance contract")
        else:
            errors.extend(_assigned_slot_errors(receipt, matrix))
    expected_ids = TEST_IDS
    by_id: dict[str, Any] = {}
    for index, test in enumerate(tests):
        if not isinstance(test, dict):
            errors.append(f"tests[{index}] must be an object")
            continue
        test_id = test.get("id")
        if not isinstance(test_id, str):
            errors.append(f"tests[{index}].id must be a string")
            continue
        if test_id in by_id:
            errors.append(f"duplicate test id: {test_id}")
        by_id[test_id] = test
    missing = [test_id for test_id in expected_ids if test_id not in by_id]
    extra = [test_id for test_id in by_id if test_id not in expected_ids]
    errors.extend(f"missing test id: {test_id}" for test_id in missing)
    errors.extend(f"unknown test id: {test_id}" for test_id in extra)
    for test_id in expected_ids:
        if test_id in by_id:
            artifact_apk = None
            if isinstance(receipt.get("artifact"), dict) and isinstance(receipt["artifact"].get("apk"), dict):
                artifact_apk = receipt["artifact"]["apk"]
            errors.extend(
                _validate_test(
                    by_id[test_id],
                    test_id,
                    artifact_apk=artifact_apk,
                    receipt_root=receipt_root if check_evidence else None,
                    receipt=receipt,
                    serial_scan_budget=budget,
                    evidence_scan_budget=evidence_budget,
                )
            )
            installed = by_id[test_id].get("installed_apk")
            install_precondition = preconditions.get("install_mode") if isinstance(preconditions, dict) else None
            if isinstance(installed, dict) and isinstance(install_precondition, dict) and installed.get("package_path") != install_precondition.get("evidence"):
                errors.append(f"{test_id}.installed_apk.package_path must match the captured install precondition evidence")
    statuses = [by_id[test_id].get("status") for test_id in expected_ids if test_id in by_id]
    computed = aggregate_status(statuses)
    if receipt.get("aggregate_status") != computed:
        errors.append(f"aggregate_status must be {computed}, got {receipt.get('aggregate_status')}")
    if not isinstance(receipt.get("aggregate_status"), str) or receipt.get("aggregate_status") not in STATUSES:
        errors.append(f"aggregate_status must be one of {STATUSES}")
    return _redact_diagnostics(errors, receipt, serial_scan_budget=budget)


def validate_matrix(matrix: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(matrix, dict):
        return ["matrix must be an object"]
    if matrix.get("matrix_kind") != "android-device-acceptance-matrix":
        errors.append("matrix_kind is invalid")
    if type(matrix.get("schema_version")) is not int or matrix.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"matrix schema_version must be {SCHEMA_VERSION}")
    test_ids = matrix.get("test_ids")
    if test_ids != list(TEST_IDS):
        errors.append("matrix test_ids must exactly match the harness test catalog")
    slots = matrix.get("slots")
    if not isinstance(slots, list):
        return _redact_diagnostics(errors + ["matrix slots must be an array"], matrix)
    seen: set[str] = set()
    for index, slot in enumerate(slots):
        if not isinstance(slot, dict):
            errors.append(f"slots[{index}] must be an object")
            continue
        slot_id = slot.get("slot_id")
        if not isinstance(slot_id, str) or not slot_id:
            errors.append(f"slots[{index}].slot_id must be non-empty")
        elif slot_id in seen:
            errors.append(f"duplicate matrix slot: {slot_id}")
        else:
            seen.add(slot_id)
        if type(slot.get("api_level")) is not int or slot["api_level"] not in {0, 33, 34, 35, 36}:
            errors.append(f"slots[{index}].api_level must be 0 or 33..36")
        if slot.get("abi") != "arm64-v8a":
            errors.append(f"slots[{index}].abi must be arm64-v8a")
        if not isinstance(slot.get("oem"), str) or not slot["oem"]:
            errors.append(f"slots[{index}].oem must be non-empty")
        if not isinstance(slot.get("required"), bool):
            errors.append(f"slots[{index}].required must be boolean")
        tier = slot.get("tier")
        if not isinstance(tier, str) or tier not in {"M0", "M1"}:
            errors.append(f"slots[{index}].tier must be M0 or M1")
        forbidden = {"model", "serial", "build_fingerprint", "result", "status"} & set(slot)
        errors.extend(f"slots[{index}] must not contain device/result field {field}" for field in sorted(forbidden))
    expected_slots = {slot["slot_id"] for slot in REQUIRED_SLOTS}
    if seen != expected_slots:
        errors.append(f"matrix slots must be exactly {sorted(expected_slots)}")
    expected_by_id = {slot["slot_id"]: slot for slot in REQUIRED_SLOTS}
    for slot in slots:
        if not isinstance(slot, dict):
            continue
        slot_id = slot.get("slot_id")
        if not isinstance(slot_id, str):
            continue
        expected = expected_by_id.get(slot_id)
        if expected is None:
            continue
        for field in ("api_level", "oem", "abi", "tier", "required"):
            if slot.get(field) != expected[field]:
                errors.append(
                    f"matrix slot {slot_id}.{field} must be {expected[field]!r}, got {_safe_diagnostic_value(slot.get(field))}"
                )
    required_api = {
        slot["api_level"]
        for slot in slots
        if isinstance(slot, dict) and slot.get("required") is True and type(slot.get("api_level")) is int and slot.get("api_level")
    }
    if required_api != {33, 34, 35, 36}:
        errors.append("required matrix slots must cover API 33, 34, 35, and 36")
    return _redact_diagnostics(errors, matrix)


def load_json(path: Path) -> dict[str, Any]:
    safe_path = _safe_path_diagnostic(path)
    duplicate_keys: list[str] = []

    def object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, child in pairs:
            if key in result:
                duplicate_keys.append(key)
            result[key] = child
        return result

    try:
        if path.stat().st_size > _MAX_JSON_INPUT_BYTES:
            raise HarnessError(f"cannot read JSON {safe_path}: input exceeds the bounded limit")
        raw = path.read_bytes()
    except HarnessError:
        raise
    except OSError as exc:
        raise HarnessError(f"cannot read JSON {safe_path}: {type(exc).__name__}") from exc
    if len(raw) > _MAX_JSON_INPUT_BYTES:
        raise HarnessError(f"cannot read JSON {safe_path}: input exceeds the bounded limit")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=object_pairs, parse_int=_bounded_json_int)
    except RecursionError as exc:
        raise HarnessError(f"cannot read JSON {safe_path}: nesting exceeds the maximum depth of {_MAX_JSON_DEPTH}") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HarnessError(f"cannot read JSON {safe_path}: {_redact_unknown_diagnostic_text(str(exc))}") from exc
    except ValueError as exc:
        raise HarnessError(f"cannot read JSON {safe_path}: integer exceeds the bounded digit limit") from exc
    structure_error = _json_structure_error(value, f"JSON {safe_path}")
    if structure_error:
        raise HarnessError(structure_error)
    if duplicate_keys:
        duplicate_count = len(set(duplicate_keys))
        raise HarnessError(f"JSON contains duplicate keys in {safe_path} ({duplicate_count} duplicate key(s))")
    if not isinstance(value, dict):
        raise HarnessError(f"JSON root must be an object: {safe_path}")
    return value


def load_matrix(path: Path = DEFAULT_MATRIX_PATH) -> dict[str, Any]:
    value = load_json(path)
    errors = validate_matrix(value)
    if errors:
        raise HarnessError("invalid matrix:\n- " + "\n- ".join(errors))
    return value


def _write_json_atomic(path: Path, value: dict[str, Any]) -> None:
    temporary: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
        os.replace(temporary, path)
        temporary = None
    except OSError as exc:
        raise HarnessError(f"cannot write JSON: {_safe_path_diagnostic(path)}: {type(exc).__name__}") from exc
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass


def _resolve_repository(
    repository: str | None,
    owner: str | None,
    repo: str | None,
) -> str:
    if repository and (owner or repo):
        raise ValueError("pass either --repository or --owner/--repo, not both")
    if repository:
        value = repository
    elif owner and repo:
        value = f"{owner}/{repo}"
    else:
        raise ValueError("explicit repository provenance is required")
    if not _REPOSITORY.fullmatch(value):
        raise ValueError("repository provenance must be an owner/repository value")
    return value


def build_artifact_manifest(
    apk_path: Path,
    *,
    application_id: str,
    version_name: str,
    version_code: int,
    signer_sha256: str,
    build_run_id: str,
    head_sha: str,
    runtime_version: str,
    runtime_sha256: str,
    runtime_source_commit: str,
    payload_id: str,
    webui_revision: str,
    repository: str | None = None,
    owner: str | None = None,
    repo: str | None = None,
    artifact_name: str = "apk",
    workflow: str = "Build APK",
) -> dict[str, Any]:
    if not apk_path.is_file():
        raise HarnessError(f"APK does not exist: {_safe_path_diagnostic(apk_path)}")
    digest = sha256_file(apk_path)
    try:
        apk_size = apk_path.stat().st_size
    except OSError as exc:
        raise HarnessError(f"cannot stat APK: {_safe_path_diagnostic(apk_path)}: {type(exc).__name__}") from exc
    sidecar = Path(str(apk_path) + ".sha256")
    if sidecar.is_file():
        try:
            sidecar_text = sidecar.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise HarnessError(f"cannot read APK SHA-256 sidecar: {_safe_path_diagnostic(sidecar)}: {type(exc).__name__}") from exc
        expected = sidecar_text.split()[0] if sidecar_text else ""
        if expected.lower() != digest:
            raise ValueError(f"APK SHA-256 sidecar does not match {_safe_path_diagnostic(apk_path)}")
    manifest = {
        "artifact_kind": ARTIFACT_KIND,
        "schema_version": SCHEMA_VERSION,
        "apk": {
            "filename": apk_path.name,
            "sha256": digest,
            "size_bytes": apk_size,
            "application_id": application_id,
            "version_name": version_name,
            "version_code": version_code,
            "signer_sha256": signer_sha256,
        },
        "build": {
            "repository": _resolve_repository(repository, owner, repo),
            "workflow": workflow,
            "artifact_name": artifact_name,
            "run_id": build_run_id,
            "head_sha": head_sha,
        },
        "runtime": {
            "version": runtime_version,
            "sha256": runtime_sha256,
            "source_commit": runtime_source_commit,
            "payload_id": payload_id,
        },
        "webui_revision": webui_revision,
    }
    errors = validate_artifact(manifest)
    if errors:
        raise HarnessError("invalid artifact manifest:\n- " + "\n- ".join(errors))
    return manifest


def _adb_command(adb: str, serial: str | None, *args: str) -> list[str]:
    command = [adb]
    if serial:
        command.extend(["-s", serial])
    command.extend(args)
    return command


def _redact_known_serial_variants(text: str, serial: str | None) -> str:
    if not isinstance(serial, str) or not serial:
        return text
    sanitized = re.sub(re.escape(serial), "<redacted-serial>", text, flags=re.IGNORECASE)
    if len(serial) > _MAX_SERIAL_LENGTH:
        return sanitized
    compact = re.sub(r"[^A-Za-z0-9]", "", serial)
    if len(compact) < 9:
        return sanitized
    separator = r"[-_.:/\\\s]*"
    pattern = separator.join(re.escape(character) for character in compact)
    return re.sub(pattern, "<redacted-serial>", sanitized, flags=re.IGNORECASE)


def _redact_adb_alpha_serials(text: str) -> str:
    pattern = re.compile(r"(?<![A-Za-z0-9])(?:[A-Za-z]+(?:[-_.:][A-Za-z]+)+|[A-Za-z]{9,})(?![A-Za-z0-9])")

    def replace(match: re.Match[str]) -> str:
        token = match.group(0)
        if token.casefold() in {
            "redacted-serial",
            "unknown-serial",
            "redacted-secret",
            "redacted-serial-evidence",
            "redacted-input-path",
            "redacted-evidence-path",
        }:
            return token
        if not token.isalpha():
            parts = re.split(r"[-_.:]", token)
            if sum(len(part) for part in parts) < 9 or any(len(part) > 4 for part in parts):
                return token
        elif len(token) < 9:
            return token
        elif token.casefold() in _SAFE_DIAGNOSTIC_WORDS or not (
            _unknown_sensitive_diagnostic_token(token)
            or _public_serial_like_token(token, allow_package_identifier=False)
        ):
            return token
        return "<unknown-serial>"

    return pattern.sub(replace, text)


def _sanitize_adb_diagnostic(text: str, serial: str | None = None) -> str:
    redacted = _redact_unknown_diagnostic_text(_redact_known_serial_variants(text, serial))
    return _redact_adb_alpha_serials(redacted)


def _run_bounded_subprocess(command: list[str]) -> tuple[int, str, str]:
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    stdout = bytearray()
    stderr = bytearray()
    output_exceeded = threading.Event()

    def drain(stream: Any, target: bytearray) -> None:
        try:
            while True:
                chunk = stream.read(8192)
                if not chunk:
                    return
                remaining = _MAX_ADB_OUTPUT_BYTES - len(target)
                if len(chunk) > remaining:
                    target.extend(chunk[:max(0, remaining)])
                    output_exceeded.set()
                    try:
                        process.kill()
                    except OSError:
                        pass
                    return
                target.extend(chunk)
        finally:
            stream.close()

    readers = (
        threading.Thread(target=drain, args=(process.stdout, stdout), daemon=True),
        threading.Thread(target=drain, args=(process.stderr, stderr), daemon=True),
    )
    for reader in readers:
        reader.start()
    timed_out = False
    try:
        process.wait(timeout=_ADB_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            process.kill()
        except OSError:
            pass
        process.wait()
    for reader in readers:
        reader.join(timeout=2)
    if timed_out:
        raise BlockedError("ADB command timed out")
    if output_exceeded.is_set():
        raise BlockedError("ADB command output exceeded the bounded limit")
    return (
        process.returncode,
        bytes(stdout).decode("utf-8", errors="replace"),
        bytes(stderr).decode("utf-8", errors="replace"),
    )


def _run_adb(adb: str, serial: str | None, *args: str) -> str:
    command = _adb_command(adb, serial, *args)
    try:
        returncode, stdout, stderr = _run_bounded_subprocess(command)
    except BlockedError as exc:
        raise BlockedError(_sanitize_adb_diagnostic(str(exc), serial)) from exc
    except OSError as exc:
        raise BlockedError(f"cannot execute ADB: {_sanitize_adb_diagnostic(str(exc), serial)}") from exc
    if returncode != 0:
        source = stderr or stdout
        detail = [_sanitize_adb_diagnostic(line, serial) for line in source.strip().splitlines()]
        safe_args = " ".join(_sanitize_adb_diagnostic(arg, serial) for arg in args)
        raise BlockedError(f"ADB command failed ({safe_args}): {detail[-1] if detail else returncode}")
    return stdout


def list_adb_devices(adb: str = "adb") -> list[dict[str, str]]:
    try:
        returncode, stdout, _stderr = _run_bounded_subprocess([adb, "devices"])
    except BlockedError as exc:
        raise BlockedError(_sanitize_adb_diagnostic(str(exc), None)) from exc
    except OSError as exc:
        raise BlockedError(f"cannot execute ADB: {_sanitize_adb_diagnostic(str(exc), None)}") from exc
    if returncode != 0:
        raise BlockedError(f"adb devices failed with exit status {returncode}; daemon diagnostics suppressed")
    devices: list[dict[str, str]] = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices"):
            continue
        parts = re.split(r"\s+", line)
        if len(parts) >= 2:
            devices.append({"serial": parts[0], "state": parts[1]})
    return devices


def _parse_getprop(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        match = re.match(r"\[([^]]+)\]: \[([^]]*)\]", line.strip())
        if match:
            values[match.group(1)] = match.group(2)
    return values


def _first_abi(value: str) -> str:
    return value.split(",", 1)[0].strip()


def _parse_display(text: str) -> tuple[int, int]:
    matches = re.findall(r"(?:Physical|Override) size:\s*(\d+)x(\d+)", text)
    if not matches:
        raise BlockedError("cannot capture exact device display size")
    width, height = (int(value) for value in matches[-1])
    if not 1 <= width <= _MAX_DISPLAY_DIMENSION or not 1 <= height <= _MAX_DISPLAY_DIMENSION:
        raise BlockedError("captured device display dimensions exceed the bounded contract")
    return width, height


def _parse_density(text: str) -> int:
    matches = re.findall(r"(?:Physical|Override) density:\s*(\d+)", text)
    if not matches or not 1 <= int(matches[-1]) <= _MAX_DISPLAY_DENSITY:
        raise BlockedError("cannot capture exact device density")
    return int(matches[-1])


def _parse_webview(text: str) -> dict[str, str]:
    packages = re.findall(r"\b[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+\b", text, re.IGNORECASE)
    versions = re.findall(r"\b\d+(?:\.\d+){2,}(?:[-+][A-Za-z0-9._-]+)?\b", text)
    package = next((item for item in packages if item.startswith(("com.", "org.", "io."))), "")
    version = versions[0] if versions else ""
    if not package or not version:
        raise BlockedError("cannot capture exact Android System WebView package and version")
    return {"package": package, "version": version, "provider": package}


def _normalize_oem(manufacturer: str) -> str:
    lower = manufacturer.strip().lower()
    if re.search(r"(?:^|[\s._-])samsung(?:$|[\s._-])", lower):
        return "Samsung"
    if any(re.search(rf"(?:^|[\s._-]){name}(?:$|[\s._-])", lower) for name in ("xiaomi", "redmi", "poco")):
        return "Xiaomi"
    if re.search(r"(?:^|[\s._-])google(?:$|[\s._-])", lower):
        return "Google"
    return manufacturer.strip() or "unknown"


def _release_identity(value: str) -> tuple[int, ...] | None:
    text_parts = value.split(".")
    if any(not part.isdigit() or len(part) > 18 for part in text_parts):
        return None
    parts = tuple(int(part) for part in text_parts)
    while len(parts) > 1 and parts[-1] == 0:
        parts = parts[:-1]
    return parts


def _normalize_json_policy_key(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value.casefold())
    normalized = "".join(
        character
        for character in normalized
        if unicodedata.category(character) != "Cf"
        and not character.isspace()
        and unicodedata.category(character) not in {"Zs", "Zl", "Zp"}
    )
    normalized = re.sub(r"[.-]+", "_", normalized)
    compact = re.sub(r"[^a-z0-9]+", "", normalized)
    for canonical in _POLICY_KEY_CANONICAL_NAMES:
        if compact == re.sub(r"[^a-z0-9]+", "", canonical):
            return canonical
    return normalized


def _device_identity_coherence_errors(device: Any) -> list[str]:
    if not isinstance(device, dict):
        return []
    errors: list[str] = []
    manufacturer = device.get("manufacturer")
    oem = device.get("oem")
    for field in ("device_id", "manufacturer", "model", "oem"):
        value = device.get(field)
        if isinstance(value, str) and value.strip().casefold() == "any":
            errors.append(f"device {field} must contain a concrete captured identity, not 'any'")
    if isinstance(manufacturer, str) and isinstance(oem, str) and _normalize_oem(manufacturer).casefold() != oem.casefold():
        errors.append("device manufacturer/OEM identity is incoherent")
    api_level = device.get("api_level")
    expected_release = _ANDROID_RELEASE_BY_API.get(api_level) if type(api_level) is int else None
    release = device.get("android_release")
    release_match = re.fullmatch(r"(\d+)(?:\.\d+)*", release) if isinstance(release, str) else None
    if expected_release and (release_match is None or release_match.group(1) != expected_release):
        errors.append("device android release does not match API-level identity")
    fingerprint = device.get("build_fingerprint")
    fingerprint_parts = _FINGERPRINT.fullmatch(fingerprint) if isinstance(fingerprint, str) else None
    if fingerprint_parts is None:
        errors.append("device build fingerprint is malformed")
    else:
        for field in ("brand", "product", "device", "build", "incremental", "variant", "tags"):
            if not re.fullmatch(_KNOWN_IDENTITY_PATTERN, fingerprint_parts.group(field)):
                errors.append(f"device build fingerprint {field} is an unknown placeholder")
            if fingerprint_parts.group(field).casefold() == "any":
                errors.append(f"device build fingerprint {field} must contain a concrete captured identity, not 'any'")
    fingerprint_release = fingerprint_parts.group("release") if fingerprint_parts is not None else None
    if isinstance(release, str) and release_match and fingerprint_release:
        release_identity = _release_identity(release)
        fingerprint_identity = _release_identity(fingerprint_release)
        if release_identity is None or fingerprint_identity is None:
            errors.append("device release identity contains an oversized numeric component")
        elif fingerprint_identity != release_identity:
            errors.append("device build fingerprint release does not match Android release identity")
    fingerprint_vendor = fingerprint.split("/", 1)[0] if isinstance(fingerprint, str) and "/" in fingerprint else ""
    if isinstance(oem, str) and fingerprint_vendor and _normalize_oem(fingerprint_vendor).casefold() != oem.casefold():
        errors.append("device build fingerprint vendor does not match manufacturer/OEM identity")
    return errors


def _is_emulator_serial(serial: str) -> bool:
    lower = serial.lower()
    return lower.startswith(("emulator-", "test-", "mock-", "fixture-"))


def _transport_for_serial(serial: str) -> str:
    if re.fullmatch(r"[^:]+:\d+", serial):
        return "tcpip"
    return "usb"


def _oem_skin(props: dict[str, str]) -> str:
    for key in (
        "ro.build.version.oneui",
        "ro.miui.ui.version.name",
        "ro.build.version.oplusrom",
        "ro.build.version.emui",
    ):
        value = props.get(key, "").strip()
        if value:
            return f"{key}={value}"
    return props.get("ro.build.display.id", "").strip() or props.get("ro.build.version.incremental", "unknown")


def _notification_permission(adb: str, serial: str, package: str) -> str:
    try:
        raw = _run_adb(adb, serial, "shell", "cmd", "appops", "get", package, "POST_NOTIFICATION").lower()
    except BlockedError:
        return "unknown"
    if "allow" in raw:
        return "allow"
    if "deny" in raw or "ignore" in raw:
        return "deny"
    if "default" in raw:
        return "default"
    return "unknown"


def _battery_optimization(adb: str, serial: str, package: str) -> tuple[str, str]:
    try:
        raw = _run_adb(adb, serial, "shell", "dumpsys", "deviceidle")
    except BlockedError:
        return "unknown", "unknown: deviceidle query failed"
    if not raw.strip():
        return "unknown", "unknown: deviceidle response was empty"
    try:
        whitelist = _run_adb(adb, serial, "shell", "dumpsys", "deviceidle", "whitelist")
    except BlockedError:
        return "unknown", "unknown: authoritative deviceidle whitelist query failed"
    if not whitelist.strip():
        return "unknown", "unknown: authoritative deviceidle whitelist response was empty"
    lines = [line.strip() for line in whitelist.splitlines() if line.strip()]
    package_name = r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+"
    entry_pattern = re.compile(rf"^(?:system-excidle|system|user),(?P<package>{package_name})(?:,[0-9]+)?$")
    package_line_pattern = re.compile(rf"^(?P<package>{package_name})$")
    header_pattern = re.compile(
        r"^whitelist(?:\s+(?:user apps|system apps|except idle|\(except idle\)(?:\s+(?:user apps|system apps))?))?\s*:$",
        re.IGNORECASE,
    )
    observed_packages: list[str] = []
    for line in lines:
        if header_pattern.fullmatch(line):
            continue
        entry_match = entry_pattern.fullmatch(line)
        package_match = package_line_pattern.fullmatch(line)
        if entry_match:
            observed_packages.append(entry_match.group("package"))
        elif package_match:
            observed_packages.append(package_match.group("package"))
        else:
            return "unknown", "unknown: authoritative deviceidle whitelist response was malformed"
    if not observed_packages:
        return "unknown", "unknown: authoritative deviceidle whitelist response was ambiguous or contained headers only"
    if package in observed_packages:
        return "exempt", "reported-by-deviceidle-whitelist"
    return "optimized", "reported-by-deviceidle-whitelist-absent"


def _oem_policy(adb: str, serial: str, package: str) -> tuple[str, dict[str, str]]:
    """Return only an authoritative OEM background-policy observation.

    Android's generic device-idle service does not expose vendor autostart or
    background-policy state.  Until a platform-specific authorized observer is
    supplied, fail closed rather than relabeling device-idle evidence.
    """
    del adb, serial, package
    return "unknown", {
        "source": "unknown",
        "observed_at": utc_now(),
        "evidence": "sha256:" + "0" * 64,
    }


def _network_mode(adb: str, serial: str) -> str:
    try:
        raw = _run_adb(adb, serial, "shell", "dumpsys", "connectivity")
    except BlockedError:
        return "unknown"
    active_ids: list[str] = []
    states_by_id: dict[str, set[str]] = {}
    direct_active_states: list[str] = []
    active_pattern = re.compile(
        r"(?:\b(?:active\s+default|default|active|current)\s+network\s*(?::|=)?\s*(-?\d+)|"
        r"\b(?:mActiveDefaultNetwork|mDefaultNetwork|activeDefaultNetwork|defaultNetwork)\s*[=:]\s*(-?\d+))",
        re.IGNORECASE,
    )
    state_pattern = re.compile(r"\b(CONNECTED|DISCONNECTED)\b", re.IGNORECASE)
    ambiguous_state_pattern = re.compile(r"\b(CONNECTING|DISCONNECTING|LINGERING|SUSPENDED|BLOCKED|VALIDATING|CAPTIVE_PORTAL|UNKNOWN)\b", re.IGNORECASE)
    id_pattern = re.compile(
        r"(?:\b(?:netId|networkId)\s*[=:]\s*(\d+)|\bnetwork\{(\d+)\}|\[[^\]]*[- ](\d+)\s*\])",
        re.IGNORECASE,
    )
    for line in raw.splitlines():
        active_match = active_pattern.search(line)
        if active_match:
            active_ids.append(next(group for group in active_match.groups() if group is not None))
        id_match = id_pattern.search(line)
        state_matches = state_pattern.findall(line)
        states = {state.lower() for state in state_matches}
        if ambiguous_state_pattern.search(line) and (id_match or active_match or re.search(r"\b(?:active|default|current)\b|m(?:active|default)", line, re.IGNORECASE)):
            states.add("unknown")
        if not states:
            continue
        if id_match:
            network_id = next(group for group in id_match.groups() if group is not None)
            states_by_id.setdefault(network_id, set()).update(states)
        elif re.search(r"\b(?:active|default|current)\b|m(?:active|default)", line, re.IGNORECASE):
            direct_active_states.extend(states)
    active_ids = list(dict.fromkeys(active_ids))
    if any(int(network_id) < 0 for network_id in active_ids):
        return "unknown"
    if len(active_ids) == 1:
        active_states = states_by_id.get(active_ids[0], set())
        direct_states = set(direct_active_states)
        if len(direct_states) > 1 or (active_states and direct_states and active_states != direct_states):
            return "unknown"
        if len(active_states) == 1:
            return next(iter(active_states))
        if not active_states and len(direct_active_states) == 1:
            return direct_active_states[0]
    if not active_ids and len(direct_active_states) == 1:
        return direct_active_states[0]
    return "unknown"


def _screen_state(adb: str, serial: str) -> tuple[str, str]:
    raw = _run_adb(adb, serial, "shell", "dumpsys", "power")
    match = re.search(r"\bmWakefulness=(Awake|Asleep|Dozing|Dreaming)\b", raw)
    if not match:
        raise BlockedError("cannot capture exact screen wakefulness")
    return ("interactive" if match.group(1) in ("Awake", "Dreaming") else "non-interactive", match.group(0))


def _screen_capability(width: int, height: int, density: int) -> dict[str, Any]:
    minimum_dp = min(width, height) * 160 // density
    return {
        "kind": "large-screen" if minimum_dp >= 600 else "phone",
        "minimum_dimension_dp": minimum_dp,
        "source": "adb:wm",
    }


def _precondition_record(value: str, field: str, evidence: str | None = None) -> dict[str, str]:
    return {"value": value, "source": _PRECONDITION_SOURCES[field], "observed_at": utc_now(), "evidence": value if evidence is None else evidence}


def capture_receipt(
    *,
    artifact: dict[str, Any],
    output: Path,
    slot_id: str,
    serial: str | None,
    adb: str,
    operator_id: str,
    authorization_ref: str,
    backend_id: str,
    matrix: dict[str, Any] | None = None,
) -> dict[str, Any]:
    artifact_errors = validate_release_artifact(artifact)
    if artifact_errors:
        raise HarnessError("invalid artifact manifest:\n- " + "\n- ".join(artifact_errors))
    if not operator_id.strip() or not authorization_ref.strip():
        raise HarnessError("operator_id and authorization_ref are required")
    devices = [device for device in list_adb_devices(adb) if device["state"] == "device"]
    if not devices:
        raise BlockedError("no authorized ADB device is connected; hardware execution remains blocked")
    if serial is None:
        if len(devices) != 1:
            raise BlockedError("multiple authorized ADB devices are connected; pass --serial explicitly")
        serial = devices[0]["serial"]
    elif not any(device["serial"] == serial for device in devices):
        raise BlockedError("requested serial is not an authorized online ADB device")
    assert serial is not None
    if _is_emulator_serial(serial):
        raise BlockedError("ADB serial identifies an emulator/test endpoint")
    if len(serial) <= 8:
        raise BlockedError("ADB serial is too short to store a non-identifying serial suffix")
    if len(serial) > _MAX_SERIAL_LENGTH:
        raise BlockedError("ADB serial is too long for bounded redaction scanning")

    props = _parse_getprop(_run_adb(adb, serial, "shell", "getprop"))
    qemu_values = [props.get(key, "").strip().lower() for key in ("ro.kernel.qemu", "ro.boot.qemu", "ro.boot.emulator")]
    if any(value in {"1", "true", "yes"} for value in qemu_values):
        raise BlockedError("device properties identify an emulator/test endpoint")
    abi = _first_abi(props.get("ro.product.cpu.abilist", ""))
    api_level_text = props.get("ro.build.version.sdk", "")
    if re.fullmatch(r"[0-9]{1,3}", api_level_text) is None:
        raise BlockedError("cannot capture exact ro.build.version.sdk")
    api_level = int(api_level_text)
    if abi != "arm64-v8a" or api_level not in {33, 34, 35, 36}:
        safe_abi = _redact_unknown_diagnostic_text(f"abi={abi}").removeprefix("abi=")
        raise BlockedError(f"device is outside Issue #14 M0 API/ABI scope: abi={safe_abi!r}, api=<out-of-scope>")
    manufacturer = props.get("ro.product.manufacturer", "")
    oem = _normalize_oem(manufacturer)
    matrix_data = matrix or load_matrix()
    slot = next((item for item in matrix_data["slots"] if item["slot_id"] == slot_id), None)
    if slot is None:
        raise HarnessError(f"unknown matrix slot: {_safe_diagnostic_value(slot_id)}")
    if slot["api_level"] not in {0, api_level} or slot["oem"] not in {"any", oem}:
        safe_oem = _redact_unknown_diagnostic_text(f"oem={oem}").removeprefix("oem=")
        raise BlockedError(f"device identity does not match slot {slot_id}: oem={safe_oem}, api={api_level}")
    captured_fields = {
        "manufacturer": manufacturer,
        "model": props.get("ro.product.model", ""),
        "android_release": props.get("ro.build.version.release", ""),
        "build_fingerprint": props.get("ro.build.fingerprint", ""),
        "security_patch_level": props.get("ro.build.version.security_patch", ""),
        "oem_skin": _oem_skin(props),
    }
    for field, value in captured_fields.items():
        if not isinstance(value, str) or value.strip().lower() in _UNKNOWN_LITERALS:
            raise BlockedError(f"cannot capture exact device identity field: {field}")

    width, height = _parse_display(_run_adb(adb, serial, "shell", "wm", "size"))
    density = _parse_density(_run_adb(adb, serial, "shell", "wm", "density"))
    try:
        webview_raw = _run_adb(adb, serial, "shell", "cmd", "webviewupdate", "get-current-webview-package")
        webview = _parse_webview(webview_raw)
    except BlockedError:
        webview_raw = _run_adb(adb, serial, "shell", "dumpsys", "webviewupdate")
        webview = _parse_webview(webview_raw)
    package = artifact["apk"]["application_id"]
    installed_apk = _installed_apk_metadata(adb, serial, package)
    serial_digest = hashlib.sha256(serial.encode("utf-8")).hexdigest()
    enabled_services = _run_adb(adb, serial, "shell", "settings", "get", "secure", "enabled_accessibility_services")
    default_ime = _run_adb(adb, serial, "shell", "settings", "get", "secure", "default_input_method").strip() or "unknown"
    battery_optimization, battery_optimization_evidence = _battery_optimization(adb, serial, package)
    oem_policy, oem_policy_evidence = _oem_policy(adb, serial, package)
    notification_permission = _notification_permission(adb, serial, package)
    airplane = _run_adb(adb, serial, "shell", "settings", "get", "global", "airplane_mode_on").strip()
    if airplane == "1":
        network_mode = "airplane"
    elif airplane == "0":
        network_mode = _network_mode(adb, serial)
    else:
        network_mode = "unknown"
    screen_state, screen_evidence = _screen_state(adb, serial)
    screen_capability = _screen_capability(width, height, density)
    if slot_id == "Large-screen" and not _is_large_screen_capability(screen_capability):
        raise BlockedError("Large-screen capture requires a measured minimum display dimension of at least 600dp")
    captured_at = datetime.now(timezone.utc).replace(microsecond=0)
    captured_at_text = captured_at.isoformat().replace("+00:00", "Z")
    receipt = {
        "receipt_kind": RECEIPT_KIND,
        "schema_version": SCHEMA_VERSION,
        "receipt_id": f"{slot_id}-{serial_digest[:12]}-{captured_at.strftime('%Y%m%dT%H%M%SZ')}",
        "generated_at": captured_at_text,
        "aggregate_status": "NOT RUN",
        "operator": {"id": operator_id, "authorization_ref": authorization_ref},
        "device": {
            "slot_id": slot_id,
            "device_id": f"{oem}-{props.get('ro.product.model', 'unknown')}",
            "manufacturer": manufacturer,
            "model": props.get("ro.product.model", "unknown"),
            "oem": oem,
            "oem_skin": _oem_skin(props),
            "abi": abi,
            "android_release": props.get("ro.build.version.release", "unknown"),
            "api_level": api_level,
            "build_fingerprint": props.get("ro.build.fingerprint", "unknown"),
            "security_patch_level": props.get("ro.build.version.security_patch", "unknown"),
            "serial_sha256": serial_digest,
            "serial_suffix": serial[-4:] if len(serial) >= 4 else serial,
            "serial_length": len(serial),
            "authorized": True,
            "authorization_ref": authorization_ref,
            "is_emulator": False,
            "transport": _transport_for_serial(serial),
            "webview": webview,
            "display": {"width": width, "height": height, "density": density},
            "screen_capability": screen_capability,
            "input": {
                "ime": default_ime,
                "talkback": "talkback" in enabled_services.lower(),
            },
            "battery": {
                "optimization": battery_optimization,
                "optimization_evidence": battery_optimization_evidence,
                "oem_policy": oem_policy,
                "oem_policy_evidence": oem_policy_evidence,
            },
            "notification_permission": notification_permission,
            "network": {"mode": network_mode, "backend_id": backend_id},
        },
        "artifact": artifact,
        "preconditions": {
            "install_mode": _precondition_record("installed", "install_mode", installed_apk["package_path"]),
            "notification_permission": _precondition_record(notification_permission, "notification_permission"),
            "battery_optimization": _precondition_record(battery_optimization, "battery_optimization", battery_optimization_evidence),
            "network_mode": _precondition_record(network_mode, "network_mode"),
            "screen_state": _precondition_record(screen_state, "screen_state", screen_evidence),
            "backend_id": _precondition_record(backend_id, "backend_id"),
        },
        "tests": [
            {
                "id": current_test_id,
                "status": "NOT RUN",
                "expected": TEST_CONTRACT[current_test_id]["expected"],
                "observed": "",
                "reason": "Not executed; record only after the authorized test step runs.",
                "failure_class": None,
                "installed_apk": dict(installed_apk),
                "evidence": [],
                "redaction_checked": True,
            }
            for current_test_id in TEST_IDS
        ],
        "redaction": {
            "policy_version": REDACTION_POLICY_VERSION,
            "raw_serial_stored": False,
            "secrets_stored": False,
            "patterns_checked": True,
        },
    }
    errors = validate_receipt(receipt, matrix_data)
    if errors:
        raise BlockedError("device capture has unknown or incomplete release preconditions:\n- " + "\n- ".join(errors))
    _write_json_atomic(output, receipt)
    return receipt


def record_test(
    receipt_path: Path,
    test_id: str,
    *,
    status: str,
    observed: str,
    reason: str,
    failure_class: str | None,
    evidence_paths: list[Path],
    evidence_kinds: list[str] | None = None,
) -> dict[str, Any]:
    if test_id not in TEST_IDS:
        raise HarnessError(f"unknown test id: {_safe_diagnostic_value(test_id)}")
    if status not in STATUSES:
        raise HarnessError(f"invalid status: {_safe_diagnostic_value(status)}")
    receipt = load_json(receipt_path)
    canonical_matrix = load_matrix()
    device = receipt.get("device")
    if not isinstance(device, dict) or device.get("authorized") is not True:
        raise BlockedError("cannot record a test without an authorized hardware receipt")
    try:
        root = receipt_path.parent.resolve()
    except (OSError, RuntimeError) as exc:
        raise HarnessError("receipt directory could not be resolved safely") from exc
    serial_scan_budget = _SerialScanBudget(shared=True)
    evidence_budget = _EvidenceScanBudget()
    evidence: list[dict[str, str]] = []
    proof_data: bytes | None = None
    evidence_redaction_errors: list[str] = []
    if len(evidence_paths) > evidence_budget.max_files:
        raise HarnessError(f"evidence exceeds aggregate file limit of {evidence_budget.max_files}")
    if evidence_kinds is not None and len(evidence_kinds) != len(evidence_paths):
        raise HarnessError("evidence-kind count must match evidence count")
    kinds = evidence_kinds or [path.suffix.lstrip(".") or "file" for path in evidence_paths]
    allowed_kinds = TEST_CONTRACT[test_id]["evidence_kinds"]
    invalid_kinds: list[Any] = []
    for index, (path, kind) in enumerate(zip(evidence_paths, kinds)):
        if kind not in allowed_kinds:
            invalid_kinds.append(kind)
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError) as exc:
            raise HarnessError("evidence path could not be resolved safely") from exc
        try:
            relative = resolved.relative_to(root)
        except ValueError as exc:
            raise HarnessError("evidence must be under the receipt directory") from exc
        if not resolved.is_file():
            raise HarnessError(f"evidence does not exist: {_SAFE_EVIDENCE_PATH}")
        evidence_limit_error = evidence_budget.reserve_file(resolved)
        if evidence_limit_error is not None:
            raise HarnessError(evidence_limit_error)
        data, read_error = _read_bounded_evidence(
            resolved,
            root=root,
            evidence_scan_budget=evidence_budget,
        )
        if read_error is not None or data is None:
            evidence_redaction_errors.append(f"redaction: {read_error or 'evidence could not be read safely'}")
            continue
        if kind == "json" and proof_data is None:
            proof_data = data
        evidence_redaction_errors.extend(
            _evidence_content_findings(
                data,
                f"{test_id}.evidence[{index}].bytes",
                device.get("serial_sha256"),
                device.get("serial_suffix"),
                device.get("serial_length"),
                kind=kind,
                serial_scan_budget=serial_scan_budget,
            )
        )
        evidence_digest = evidence_budget.cached_digest(resolved)
        if evidence_digest is None:
            evidence_digest = hashlib.sha256(data).hexdigest()
            evidence_budget.cache_digest(resolved, evidence_digest)
        evidence.append({
            "path": relative.as_posix(),
            "sha256": evidence_digest,
            "kind": kind,
        })
    if evidence_redaction_errors:
        safe_errors = _redact_diagnostics(
            evidence_redaction_errors,
            receipt,
            serial_scan_budget=serial_scan_budget,
        )
        raise HarnessError("redaction: evidence contains secret-like content:\n- " + "\n- ".join(safe_errors))
    if invalid_kinds:
        safe_kinds = [_safe_diagnostic_value(kind) for kind in invalid_kinds]
        raise HarnessError(
            f"evidence kinds {safe_kinds!r} are not allowed for {_safe_diagnostic_value(test_id)}; "
            f"expected one of {allowed_kinds}"
        )
    tests = receipt.get("tests")
    if not isinstance(tests, list):
        raise HarnessError("receipt tests must be an array")
    test = next((item for item in tests if isinstance(item, dict) and item.get("id") == test_id), None)
    if test is None:
        raise HarnessError(f"receipt has no test id: {_safe_diagnostic_value(test_id)}")
    test.update(
        {
            "status": status,
            "expected": TEST_CONTRACT[test_id]["expected"],
            "observed": observed,
            "reason": reason,
            "failure_class": failure_class,
            "evidence": evidence,
            "redaction_checked": not evidence_redaction_errors,
        }
    )
    if status == "PASS":
        if not any(kind == "json" for kind in kinds):
            raise HarnessError(f"{test_id}.PASS requires a structured JSON evidence proof")
        if proof_data is None:
            raise HarnessError(f"{test_id}.PASS proof could not be read safely")
        try:
            proof = json.loads(proof_data.decode("utf-8"), parse_int=_bounded_json_int)
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError) as exc:
            raise HarnessError(f"{test_id}.PASS requires a structured JSON evidence proof") from exc
        if not isinstance(proof, dict):
            raise HarnessError(f"{test_id}.PASS requires a structured JSON evidence proof")
        for field in ("started_at", "finished_at"):
            test[field] = proof.get(field)
    elif status == "FAIL":
        test["started_at"] = test.get("started_at", utc_now())
        test["finished_at"] = utc_now()
    else:
        test.pop("started_at", None)
        test.pop("finished_at", None)
    receipt["aggregate_status"] = aggregate_status(
        item["status"]
        for item in tests
        if isinstance(item, dict) and isinstance(item.get("status"), str)
    )
    errors = validate_receipt(
        receipt,
        canonical_matrix,
        receipt_root=root,
        check_evidence=True,
        serial_scan_budget=serial_scan_budget,
        evidence_scan_budget=evidence_budget,
    )
    if errors:
        raise HarnessError("updated receipt failed validation:\n- " + "\n- ".join(errors))
    _write_json_atomic(receipt_path, receipt)
    return receipt


def evaluate_gate(
    receipts: list[dict[str, Any]],
    matrix: dict[str, Any],
    *,
    receipt_roots: list[Path] | None = None,
    receipt_count_exceeded: bool = False,
    expected_artifact: dict[str, Any] | None = None,
    expected_run_id: str | None = None,
) -> dict[str, Any]:
    reasons: list[str] = []
    slot_reports: list[dict[str, Any]] = []
    optional_slots: list[dict[str, Any]] = []
    optional_failures: list[dict[str, Any]] = []
    valid_receipts: dict[str, dict[str, Any]] = {}
    required_has_fail = False
    matrix_errors = validate_matrix(matrix)
    if not matrix_errors and isinstance(matrix, dict):
        try:
            canonical_matrix = load_matrix(DEFAULT_MATRIX_PATH)
        except HarnessError:
            matrix_errors = ["canonical Android device matrix could not be loaded"]
        else:
            if matrix != canonical_matrix:
                matrix_errors = ["gate matrix must exactly match the canonical Android device matrix"]
    if matrix_errors:
        return {
            "gate_kind": "android-device-release-gate",
            "schema_version": SCHEMA_VERSION,
            "generated_at": utc_now(),
            "status": "BLOCKED",
            "eligible": False,
            "reasons": [f"matrix: {reason}" for reason in matrix_errors],
            "slots": [],
            "optional_slots": [],
            "optional_failures": [],
            "artifact": None,
            "artifact_identity_sha256": None,
            "expected_run_id": expected_run_id if isinstance(expected_run_id, str) and _RUN_ID.fullmatch(expected_run_id) else None,
        }
    if receipt_count_exceeded:
        reasons.append(f"gate receipt count exceeds aggregate limit of {_MAX_GATE_RECEIPTS}")
    if len(receipts) > _MAX_GATE_RECEIPTS:
        if not receipt_count_exceeded:
            reasons.append(f"gate receipt count exceeds aggregate limit of {_MAX_GATE_RECEIPTS}")
        receipts = receipts[:_MAX_GATE_RECEIPTS]
        if receipt_roots is not None:
            receipt_roots = receipt_roots[:_MAX_GATE_RECEIPTS]
    expected_identity: tuple[Any, ...] | None = None
    expected_artifact_errors: list[str] = []
    safe_expected_run_id = expected_run_id if isinstance(expected_run_id, str) and _RUN_ID.fullmatch(expected_run_id) else None
    if not isinstance(expected_artifact, dict):
        reasons.append("expected artifact manifest is required for release-gate validation")
    else:
        expected_artifact_errors = validate_release_artifact(expected_artifact)
        if expected_artifact_errors:
            reasons.extend(f"expected artifact: {error}" for error in expected_artifact_errors)
        else:
            expected_identity = artifact_identity(expected_artifact)
    if not isinstance(expected_run_id, str) or not _RUN_ID.fullmatch(expected_run_id):
        reasons.append("expected run identity is required and must contain only digits")
    elif isinstance(expected_artifact, dict) and expected_artifact_errors == []:
        expected_build = expected_artifact.get("build")
        if not isinstance(expected_build, dict) or expected_build.get("run_id") != expected_run_id:
            reasons.append("expected artifact run identity does not match expected run identity")
    slots_by_id = {slot["slot_id"]: slot for slot in matrix["slots"]}
    if receipt_roots is None or len(receipt_roots) != len(receipts):
        reasons.append("receipt evidence roots are required for release-gate validation")
        receipt_roots = [Path("")] * len(receipts)
    gate_serial_budget = _SerialScanBudget(shared=True, aggregate=True)
    gate_evidence_budget = _EvidenceScanBudget()
    for index, receipt in enumerate(receipts):
        root = receipt_roots[index]
        candidate_slot_id = receipt.get("device", {}).get("slot_id") if isinstance(receipt, dict) and isinstance(receipt.get("device"), dict) else None
        candidate_slot = slots_by_id.get(candidate_slot_id) if isinstance(candidate_slot_id, str) else None
        if not root or not root.is_dir():
            errors = ["receipt evidence root is missing or is not a directory"]
        else:
            errors = validate_receipt(
                receipt,
                matrix,
                receipt_root=root,
                check_evidence=True,
                serial_scan_budget=gate_serial_budget,
                evidence_scan_budget=gate_evidence_budget,
            )
            # validate_receipt is the gate's public redaction boundary and
            # already scanned this artifact with gate_serial_budget.
            errors.extend(_validate_release_artifact_structure(receipt.get("artifact")))
        if errors:
            if candidate_slot is not None and not candidate_slot["required"]:
                report = {"slot_id": candidate_slot_id, "status": "BLOCKED", "reasons": errors}
                optional_slots.append(report)
                optional_failures.append(report)
            else:
                reasons.extend(f"receipt[{index}]: {error}" for error in errors)
            continue
        slot_id = receipt["device"]["slot_id"]
        slot = slots_by_id.get(slot_id)
        if slot is None:
            reasons.append(f"receipt[{index}]: unknown matrix slot: {slot_id}")
            continue
        identity_errors: list[str] = []
        if expected_identity is not None and artifact_identity(receipt["artifact"]) != expected_identity:
            identity_errors.append("artifact identity does not match expected artifact manifest")
        if isinstance(expected_run_id, str) and receipt["artifact"]["build"]["run_id"] != expected_run_id:
            identity_errors.append("artifact run identity does not match expected run identity")
        if identity_errors:
            if slot["required"]:
                reasons.extend(f"receipt[{index}]: {error}" for error in identity_errors)
            else:
                report = {"slot_id": slot_id, "status": "BLOCKED", "reasons": identity_errors}
                optional_slots.append(report)
                optional_failures.append(report)
            continue
        if slot_id in valid_receipts:
            if slot["required"]:
                reasons.append(f"duplicate receipt for slot: {slot_id}")
            else:
                report = {"slot_id": slot_id, "status": "BLOCKED", "reasons": [f"duplicate receipt for slot: {slot_id}"]}
                optional_slots.append(report)
                optional_failures.append(report)
            continue
        valid_receipts[slot_id] = receipt
        if not slot["required"]:
            report = {"slot_id": slot_id, "status": receipt["aggregate_status"], "receipt_id": receipt["receipt_id"]}
            optional_slots.append(report)
            if receipt["aggregate_status"] != "PASS":
                optional_failures.append({**report, "reason": f"optional slot aggregate status is {receipt['aggregate_status']}"})
        elif receipt["aggregate_status"] == "FAIL":
            required_has_fail = True
    for slot in matrix["slots"]:
        if not slot["required"]:
            continue
        receipt = valid_receipts.get(slot["slot_id"])
        if receipt is None:
            reasons.append(f"missing required receipt: {slot['slot_id']}")
            slot_reports.append({"slot_id": slot["slot_id"], "status": "BLOCKED", "reason": "missing receipt"})
            continue
        device = receipt["device"]
        mismatch = []
        if slot["required"]:
            for field in ("manufacturer", "oem", "build_fingerprint"):
                value = device.get(field)
                if isinstance(value, str) and value.strip().casefold() == "any":
                    mismatch.append(f"{field} cannot be wildcard 'any' for a required slot")
        if slot["api_level"] and device["api_level"] != slot["api_level"]:
            mismatch.append(f"api {device['api_level']} != {slot['api_level']}")
        if slot["oem"] != "any" and device["oem"] != slot["oem"]:
            mismatch.append(f"oem {device['oem']} != {slot['oem']}")
        if device["abi"] != slot["abi"]:
            mismatch.append(f"abi {device['abi']} != {slot['abi']}")
        if mismatch:
            reasons.append(f"slot {slot['slot_id']} identity mismatch: {', '.join(mismatch)}")
        if receipt["aggregate_status"] != "PASS":
            reasons.append(f"slot {slot['slot_id']} aggregate status is {receipt['aggregate_status']}")
        slot_reports.append({"slot_id": slot["slot_id"], "status": receipt["aggregate_status"], "receipt_id": receipt["receipt_id"]})
    required_receipts = [
        valid_receipts[slot["slot_id"]]
        for slot in matrix["slots"]
        if slot["required"] and slot["slot_id"] in valid_receipts
    ]
    if required_receipts:
        baseline = artifact_identity(required_receipts[0]["artifact"])
        for receipt in required_receipts[1:]:
            if artifact_identity(receipt["artifact"]) != baseline:
                reasons.append(
                    "required device receipts have mixed artifact identity; "
                    f"slot {receipt['device']['slot_id']} does not match the first required receipt"
                )
    if required_has_fail:
        status = "FAIL"
    elif reasons:
        status = "BLOCKED"
    else:
        status = "PASS"
    return {
        "gate_kind": "android-device-release-gate",
        "schema_version": SCHEMA_VERSION,
        "generated_at": utc_now(),
        "status": status,
        "eligible": status == "PASS",
        "reasons": reasons,
        "slots": slot_reports,
        "optional_slots": optional_slots,
        "optional_failures": optional_failures,
        "artifact": expected_artifact if expected_identity is not None and not expected_artifact_errors else None,
        "artifact_identity_sha256": _artifact_identity_digest(expected_artifact) if expected_identity is not None and isinstance(expected_artifact, dict) else None,
        "expected_run_id": safe_expected_run_id,
    }


def _command_artifact(args: argparse.Namespace) -> int:
    manifest = build_artifact_manifest(
        Path(args.apk),
        application_id=args.application_id,
        version_name=args.version_name,
        version_code=args.version_code,
        signer_sha256=args.signer_sha256,
        build_run_id=args.build_run_id,
        head_sha=args.head_sha,
        runtime_version=args.runtime_version,
        runtime_sha256=args.runtime_sha256,
        runtime_source_commit=args.runtime_source_commit,
        payload_id=args.payload_id,
        webui_revision=args.webui_revision,
        repository=args.repository,
        owner=args.owner,
        repo=args.repo,
        artifact_name=args.artifact_name,
        workflow=args.workflow,
    )
    _write_json_atomic(Path(args.output), manifest)
    print(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True))
    return EXIT_PASS


def _command_validate_artifact(args: argparse.Namespace) -> int:
    path = Path(args.artifact)
    artifact = load_json(path)
    errors = validate_artifact(artifact)
    print(json.dumps({"valid": not errors, "errors": errors, "artifact": _safe_path_diagnostic(path)}, ensure_ascii=False, indent=2))
    return EXIT_PASS if not errors else EXIT_FAIL


def _command_validate_matrix(args: argparse.Namespace) -> int:
    value = load_json(Path(args.matrix))
    errors = validate_matrix(value)
    if errors:
        print(json.dumps({"valid": False, "errors": errors}, ensure_ascii=False, indent=2))
        return EXIT_FAIL
    print(json.dumps({"valid": True, "matrix": _SAFE_INPUT_PATH}, ensure_ascii=False, indent=2))
    return EXIT_PASS


def _command_validate_receipt(args: argparse.Namespace) -> int:
    path = Path(args.receipt)
    receipt = load_json(path)
    matrix = load_matrix(Path(args.matrix))
    errors = validate_receipt(receipt, matrix, receipt_root=path.parent, check_evidence=args.check_evidence)
    print(json.dumps({"valid": not errors, "errors": errors, "receipt": _safe_path_diagnostic(path)}, ensure_ascii=False, indent=2))
    return EXIT_PASS if not errors else EXIT_FAIL


def _command_capture(args: argparse.Namespace) -> int:
    artifact = load_json(Path(args.artifact_manifest))
    matrix = load_matrix(Path(args.matrix))
    capture_receipt(
        artifact=artifact,
        output=Path(args.output),
        slot_id=args.slot_id,
        serial=args.serial,
        adb=args.adb,
        operator_id=args.operator_id,
        authorization_ref=args.authorization_ref,
        backend_id=args.backend_id,
        matrix=matrix,
    )
    print(json.dumps({"created": _safe_path_diagnostic(args.output), "status": "NOT RUN"}, ensure_ascii=False, indent=2))
    return EXIT_PASS


def _command_record(args: argparse.Namespace) -> int:
    if args.test_id not in TEST_IDS:
        raise HarnessError(f"unknown test id: {_safe_diagnostic_value(args.test_id)}")
    if args.status not in STATUSES:
        raise HarnessError(f"invalid status: {_safe_diagnostic_value(args.status)}")
    if args.failure_class is not None and args.failure_class not in FAILURE_CLASSES:
        raise HarnessError(f"invalid failure class: {_safe_diagnostic_value(args.failure_class)}")
    receipt = record_test(
        Path(args.receipt),
        args.test_id,
        status=args.status,
        observed=args.observed,
        reason=args.reason,
        failure_class=args.failure_class,
        evidence_paths=[Path(item) for item in args.evidence],
        evidence_kinds=args.evidence_kind or None,
    )
    print(json.dumps({"updated": _safe_path_diagnostic(args.receipt), "aggregate_status": receipt["aggregate_status"]}, ensure_ascii=False, indent=2))
    return EXIT_PASS


def _bounded_gate_receipt_paths(root: Path) -> tuple[list[Path], bool]:
    """Enumerate at most one over-budget batch of gate receipt files."""
    paths: list[Path] = []
    try:
        for path in root.glob("*.json"):
            if not path.is_file():
                continue
            paths.append(path)
            if len(paths) > _MAX_GATE_RECEIPTS:
                return sorted(paths[:_MAX_GATE_RECEIPTS]), True
    except OSError as exc:
        raise HarnessError(f"cannot enumerate gate receipts: {type(exc).__name__}") from exc
    return sorted(paths), False


def _command_gate(args: argparse.Namespace) -> int:
    matrix = load_matrix(Path(args.matrix))
    expected_artifact = load_json(Path(args.artifact_manifest))
    root = Path(args.receipts_dir)
    receipts: list[dict[str, Any]] = []
    receipt_roots: list[Path] = []
    receipt_count_exceeded = False
    if root.is_dir():
        receipt_paths, receipt_count_exceeded = _bounded_gate_receipt_paths(root)
        for path in receipt_paths:
            value = load_json(path)
            if value.get("receipt_kind") == RECEIPT_KIND:
                receipts.append(value)
                receipt_roots.append(path.parent)
    result = evaluate_gate(
        receipts,
        matrix,
        receipt_roots=receipt_roots,
        receipt_count_exceeded=receipt_count_exceeded,
        expected_artifact=expected_artifact,
        expected_run_id=args.expected_run_id,
    )
    if args.output:
        _write_json_atomic(Path(args.output), result)
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    if result["status"] == "PASS":
        return EXIT_PASS
    if result["status"] == "FAIL":
        return EXIT_FAIL
    return EXIT_BLOCKED


def _build_parser() -> argparse.ArgumentParser:
    parser = _SafeArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    validate_matrix_parser = sub.add_parser("validate-matrix")
    validate_matrix_parser.add_argument("matrix")
    validate_matrix_parser.set_defaults(handler=_command_validate_matrix)

    validate_receipt_parser = sub.add_parser("validate-receipt")
    validate_receipt_parser.add_argument("--receipt", required=True)
    validate_receipt_parser.add_argument("--matrix", default=str(DEFAULT_MATRIX_PATH))
    validate_receipt_parser.add_argument("--check-evidence", action="store_true")
    validate_receipt_parser.set_defaults(handler=_command_validate_receipt)

    artifact_parser = sub.add_parser("artifact-manifest")
    artifact_parser.add_argument("--apk", required=True)
    artifact_parser.add_argument("--output", required=True)
    artifact_parser.add_argument("--application-id", required=True)
    artifact_parser.add_argument("--version-name", required=True)
    artifact_parser.add_argument("--version-code", required=True, type=int)
    artifact_parser.add_argument("--signer-sha256", required=True)
    artifact_parser.add_argument("--build-run-id", required=True)
    artifact_parser.add_argument("--head-sha", required=True)
    artifact_parser.add_argument("--runtime-version", required=True)
    artifact_parser.add_argument("--runtime-sha256", required=True)
    artifact_parser.add_argument("--runtime-source-commit", required=True)
    artifact_parser.add_argument("--payload-id", required=True)
    artifact_parser.add_argument("--webui-revision", required=True)
    artifact_parser.add_argument("--artifact-name", default="apk")
    artifact_parser.add_argument("--workflow", default="Build APK")
    provenance = artifact_parser.add_mutually_exclusive_group()
    provenance.add_argument("--repository", help="explicit owner/repository provenance")
    provenance.add_argument("--owner", help="repository owner; pair with --repo")
    artifact_parser.add_argument("--repo", help="repository name; pair with --owner")
    artifact_parser.set_defaults(handler=_command_artifact)

    validate_artifact_parser = sub.add_parser("validate-artifact")
    validate_artifact_parser.add_argument("--artifact", required=True)
    validate_artifact_parser.set_defaults(handler=_command_validate_artifact)

    capture_parser = sub.add_parser("capture", help="capture exact metadata from an authorized ADB device only")
    capture_parser.add_argument("--artifact-manifest", required=True)
    capture_parser.add_argument("--output", required=True)
    capture_parser.add_argument("--slot-id", required=True)
    capture_parser.add_argument("--operator-id", required=True)
    capture_parser.add_argument("--authorization-ref", required=True)
    capture_parser.add_argument("--backend-id", required=True)
    capture_parser.add_argument("--serial")
    capture_parser.add_argument("--adb", default="adb")
    capture_parser.add_argument("--matrix", default=str(DEFAULT_MATRIX_PATH))
    capture_parser.set_defaults(handler=_command_capture)

    record_parser = sub.add_parser("record", help="record one executed test and hash its evidence")
    record_parser.add_argument("--receipt", required=True)
    record_parser.add_argument("--test-id", required=True)
    record_parser.add_argument("--status", required=True)
    record_parser.add_argument("--observed", default="")
    record_parser.add_argument("--reason", default="")
    record_parser.add_argument("--failure-class")
    record_parser.add_argument("--evidence", action="append", default=[])
    record_parser.add_argument("--evidence-kind", action="append", default=[])
    record_parser.set_defaults(handler=_command_record)

    gate_parser = sub.add_parser("gate")
    gate_parser.add_argument("--receipts-dir", required=True)
    gate_parser.add_argument("--artifact-manifest", required=True)
    gate_parser.add_argument("--expected-run-id", required=True)
    gate_parser.add_argument("--matrix", default=str(DEFAULT_MATRIX_PATH))
    gate_parser.add_argument("--output")
    gate_parser.set_defaults(handler=_command_gate)

    list_parser = sub.add_parser("list-tests")
    list_parser.set_defaults(handler=lambda args: (print("\n".join(TEST_IDS)) or EXIT_PASS))
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
        return int(args.handler(args))
    except _ArgumentUsageError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except BlockedError as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return EXIT_BLOCKED
    except (HarnessError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_FAIL


if __name__ == "__main__":
    raise SystemExit(main())
