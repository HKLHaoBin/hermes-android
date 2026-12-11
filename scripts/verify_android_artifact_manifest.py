#!/usr/bin/env python3
"""Verify every artifact-manifest field against downloaded build inputs."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import threading
import zipfile
import zlib
from pathlib import Path
from typing import Any

from android_device_matrix import EXIT_USAGE, HarnessError, _ArgumentUsageError, _MAX_JSON_INPUT_BYTES, _SafeArgumentParser, _artifact_redaction_errors, _safe_diagnostic_value, _safe_path_diagnostic, load_json, sha256_file, validate_release_artifact


_PACKAGE_BADGING = re.compile(
    r"^package:\s+name='(?P<application_id>[^']+)'\s+"
    r"versionCode='(?P<version_code>[0-9]+)'\s+"
    r"versionName='(?P<version_name>[^']*)'"
)
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_AAPT_TIMEOUT_SECONDS = 30
_MAX_AAPT_OUTPUT_BYTES = 4 * 1024 * 1024
APK_PAYLOAD_MANIFEST = "assets/payload/payload.json"


def _read_text(path: Path, label: str) -> str:
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise HarnessError(f"cannot read {label}: {_safe_path_diagnostic(path)}: {type(exc).__name__}") from exc
    if not value:
        raise HarnessError(f"{label} is empty: {_safe_path_diagnostic(path)}")
    return value


def _read_bounded_file(path: Path, label: str) -> bytes:
    try:
        with path.open("rb") as stream:
            data = stream.read(_MAX_JSON_INPUT_BYTES + 1)
    except OSError as exc:
        raise HarnessError(f"cannot read {label}: {_safe_path_diagnostic(path)}: {type(exc).__name__}") from exc
    if len(data) > _MAX_JSON_INPUT_BYTES:
        raise HarnessError(f"{label} exceeds the bounded JSON input limit: {_safe_path_diagnostic(path)}")
    return data


def _read_embedded_payload_manifest(apk_path: Path) -> bytes:
    try:
        with zipfile.ZipFile(apk_path, "r") as archive:
            entries = [
                entry for entry in archive.infolist()
                if entry.filename == APK_PAYLOAD_MANIFEST
            ]
            if not entries:
                raise HarnessError(
                    f"APK is missing embedded payload manifest: {APK_PAYLOAD_MANIFEST}"
                )
            if len(entries) > 1:
                raise HarnessError(
                    f"APK contains multiple embedded payload manifest entries: {APK_PAYLOAD_MANIFEST}"
                )
            entry = entries[0]
            if type(entry.file_size) is not int or entry.is_dir() or entry.file_size <= 0:
                raise HarnessError(
                    f"embedded APK payload manifest entry is malformed: {APK_PAYLOAD_MANIFEST}"
                )
            if entry.file_size > _MAX_JSON_INPUT_BYTES:
                raise HarnessError(
                    "embedded APK payload manifest exceeds the bounded JSON input limit"
                )
            with archive.open(entry, "r") as stream:
                data = stream.read(_MAX_JSON_INPUT_BYTES + 1)
            if len(data) > _MAX_JSON_INPUT_BYTES or len(data) != entry.file_size:
                raise HarnessError(
                    f"embedded APK payload manifest entry is malformed: {APK_PAYLOAD_MANIFEST}"
                )
            return data
    except HarnessError:
        raise
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        NotImplementedError,
        EOFError,
        zlib.error,
    ) as exc:
        raise HarnessError(
            f"embedded APK payload manifest entry is malformed: {APK_PAYLOAD_MANIFEST}"
        ) from exc


def parse_aapt_badging(output: str) -> dict[str, Any]:
    for line in output.splitlines():
        match = _PACKAGE_BADGING.match(line.strip())
        if match:
            return {
                "application_id": match.group("application_id"),
                "version_code": int(match.group("version_code")),
                "version_name": match.group("version_name"),
            }
    raise HarnessError("aapt dump badging did not expose package, versionCode and versionName")


def _run_bounded_aapt(command: list[str]) -> tuple[int, str, str]:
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
                remaining = _MAX_AAPT_OUTPUT_BYTES - len(target)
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
        process.wait(timeout=_AAPT_TIMEOUT_SECONDS)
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
        raise HarnessError("aapt dump badging timed out")
    if output_exceeded.is_set():
        raise HarnessError("aapt dump badging output exceeded the bounded limit")
    return (
        process.returncode,
        bytes(stdout).decode("utf-8", errors="replace"),
        bytes(stderr).decode("utf-8", errors="replace"),
    )


def read_apk_metadata(aapt: Path, apk: Path) -> dict[str, Any]:
    try:
        returncode, stdout, _stderr = _run_bounded_aapt([str(aapt), "dump", "badging", str(apk)])
    except HarnessError:
        raise
    except OSError as exc:
        raise HarnessError(f"cannot execute aapt: {type(exc).__name__}") from exc
    if returncode != 0:
        raise HarnessError("aapt dump badging failed; diagnostics suppressed")
    return parse_aapt_badging(stdout)


def validate_payload_sources(
    payload: dict[str, Any],
    *,
    runtime_version: Any,
    runtime_sha256: Any,
    runtime_source_commit: Any,
) -> None:
    upstream = payload.get("upstream") if isinstance(payload, dict) else None
    if not isinstance(upstream, dict):
        raise HarnessError("payload upstream must be an object")
    upstream_deb = upstream.get("deb")
    upstream_stamp = upstream.get("stamp")
    if not isinstance(upstream_deb, dict):
        raise HarnessError("payload upstream.deb must be an object")
    if not isinstance(upstream_stamp, dict):
        raise HarnessError("payload upstream.stamp must be an object")
    if upstream_deb.get("version") != runtime_version:
        raise HarnessError("payload upstream runtime version differs from runtime meta")
    if upstream_deb.get("sha256") != runtime_sha256:
        raise HarnessError("payload upstream runtime SHA-256 differs from runtime meta")
    if upstream_stamp.get("commit") != runtime_source_commit:
        raise HarnessError("payload upstream source commit differs from install stamp")


def derive_payload_id(runtime_version: str, runtime_sha256: str, payload_zip_path: Path) -> str:
    try:
        payload_zip_size = payload_zip_path.stat().st_size
    except OSError as exc:
        raise HarnessError(f"cannot stat payload zip: {_safe_path_diagnostic(payload_zip_path)}: {type(exc).__name__}") from exc
    if payload_zip_size <= 0:
        raise HarnessError("payload zip must be non-empty")
    return f"{runtime_version}-{runtime_sha256[:12]}-webui-{sha256_file(payload_zip_path)[:16]}"


def _compare(errors: list[str], label: str, expected: Any, actual: Any) -> None:
    if expected != actual:
        safe_expected = _safe_diagnostic_value(expected)
        safe_actual = _safe_diagnostic_value(actual)
        if label in {"runtime.version", "runtime.payload_id", "apk.filename"}:
            if isinstance(expected, str) and expected.isalpha() and len(expected) >= 9:
                safe_expected = "<unknown-serial>"
            if isinstance(actual, str) and actual.isalpha() and len(actual) >= 9:
                safe_actual = "<unknown-serial>"
        errors.append(
            f"{label} mismatch: manifest={safe_expected!r}, "
            f"downloaded={safe_actual!r}"
        )


def _manifest_redaction_errors(manifest: dict[str, Any]) -> list[str]:
    return _artifact_redaction_errors(manifest)


def verify_manifest(
    *,
    manifest_path: Path,
    apk_path: Path,
    payload_manifest_path: Path,
    payload_artifact_manifest_path: Path,
    payload_zip_path: Path,
    runtime_meta_path: Path,
    install_stamp_path: Path,
    webui_revision_path: Path,
    release_cert_path: Path,
    aapt_path: Path,
    signer_sha256: str,
    repository: str,
    workflow: str,
    artifact_name: str,
    run_id: str,
    head_sha: str,
) -> dict[str, Any]:
    manifest = load_json(manifest_path)
    errors = validate_release_artifact(manifest)
    if errors:
        raise HarnessError("invalid canonical release artifact manifest:\n- " + "\n- ".join(errors))

    build = manifest["build"]
    _compare(errors, "build.repository", build["repository"], repository)
    _compare(errors, "build.workflow", build["workflow"], workflow)
    _compare(errors, "build.artifact_name", build["artifact_name"], artifact_name)
    _compare(errors, "build.run_id", build["run_id"], run_id)
    _compare(errors, "build.head_sha", build["head_sha"], head_sha)

    apk_manifest = manifest["apk"]
    apk_digest = sha256_file(apk_path)
    try:
        apk_size = apk_path.stat().st_size
    except OSError as exc:
        raise HarnessError(f"cannot stat APK: {_safe_path_diagnostic(apk_path)}: {type(exc).__name__}") from exc
    _compare(errors, "apk.filename", apk_manifest["filename"], apk_path.name)
    _compare(errors, "apk.sha256", apk_manifest["sha256"], apk_digest)
    _compare(errors, "apk.size_bytes", apk_manifest["size_bytes"], apk_size)
    apk_metadata = read_apk_metadata(aapt_path, apk_path)
    for field in ("application_id", "version_name", "version_code"):
        _compare(errors, f"apk.{field}", apk_manifest[field], apk_metadata[field])
    signer = signer_sha256
    if not isinstance(signer, str) or not _SHA256.fullmatch(signer):
        errors.append("downloaded APK signer SHA-256 is not a 64-character lowercase hex digest")
    _compare(errors, "apk.signer_sha256", apk_manifest["signer_sha256"], signer)
    release_certificate = _read_text(release_cert_path, "release certificate")
    if not _SHA256.fullmatch(release_certificate):
        errors.append("release certificate is not a 64-character lowercase hex digest")
    _compare(errors, "release certificate", release_certificate, signer)

    runtime_meta = load_json(runtime_meta_path)
    install_stamp = load_json(install_stamp_path)
    payload = load_json(payload_manifest_path)
    validate_payload_sources(
        payload,
        runtime_version=runtime_meta.get("version"),
        runtime_sha256=runtime_meta.get("sha256"),
        runtime_source_commit=install_stamp.get("commit"),
    )
    payload_manifest_bytes = _read_bounded_file(payload_manifest_path, "payload manifest")
    embedded_payload_manifest = _read_embedded_payload_manifest(apk_path)
    payload_digest = hashlib.sha256(payload_manifest_bytes).hexdigest()
    embedded_payload_digest = hashlib.sha256(embedded_payload_manifest).hexdigest()
    if (
        embedded_payload_manifest != payload_manifest_bytes
        or embedded_payload_digest != payload_digest
    ):
        errors.append("embedded APK payload manifest bytes/digest differ from payload manifest")
    payload_artifact_digest = hashlib.sha256(
        _read_bounded_file(payload_artifact_manifest_path, "payload artifact manifest")
    ).hexdigest()
    if payload_digest != payload_artifact_digest:
        errors.append("payload manifest in apk artifact differs from payload Actions artifact")
    runtime = manifest["runtime"]
    _compare(errors, "runtime.version", runtime["version"], runtime_meta.get("version"))
    _compare(errors, "runtime.sha256", runtime["sha256"], runtime_meta.get("sha256"))
    _compare(errors, "runtime.source_commit", runtime["source_commit"], install_stamp.get("commit"))
    _compare(errors, "runtime.payload_id", runtime["payload_id"], payload.get("payload_id"))

    webui_revision = _read_text(webui_revision_path, "WebUI revision")
    _compare(errors, "webui_revision", manifest["webui_revision"], webui_revision)

    try:
        payload_zip_size = payload_zip_path.stat().st_size
    except OSError as exc:
        raise HarnessError(f"cannot stat payload zip: {_safe_path_diagnostic(payload_zip_path)}: {type(exc).__name__}") from exc
    if type(payload.get("zip_bytes")) is not int or payload["zip_bytes"] <= 0:
        errors.append("payload manifest zip_bytes must be a positive integer")
    if payload_zip_size != payload.get("zip_bytes"):
        errors.append("payload zip size differs from payload manifest")
    if isinstance(runtime_meta.get("version"), str) and isinstance(runtime_meta.get("sha256"), str):
        expected_payload_id = derive_payload_id(runtime_meta["version"], runtime_meta["sha256"], payload_zip_path)
        _compare(errors, "payload_id derived from runtime/WebUI payload", payload.get("payload_id"), expected_payload_id)

    if errors:
        raise HarnessError("artifact provenance mismatch:\n- " + "\n- ".join(errors))
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = _SafeArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--apk", type=Path, required=True)
    parser.add_argument("--payload-manifest", type=Path, required=True)
    parser.add_argument("--payload-artifact-manifest", type=Path, required=True)
    parser.add_argument("--payload-zip", type=Path, required=True)
    parser.add_argument("--runtime-meta", type=Path, required=True)
    parser.add_argument("--install-stamp", type=Path, required=True)
    parser.add_argument("--webui-revision-file", type=Path, required=True)
    parser.add_argument("--release-cert-file", type=Path, required=True)
    parser.add_argument("--aapt", type=Path, required=True)
    parser.add_argument("--signer-sha256", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--workflow", required=True)
    parser.add_argument("--artifact-name", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--head-sha", required=True)
    try:
        args = parser.parse_args(argv)
        verify_manifest(
            manifest_path=args.manifest,
            apk_path=args.apk,
            payload_manifest_path=args.payload_manifest,
            payload_artifact_manifest_path=args.payload_artifact_manifest,
            payload_zip_path=args.payload_zip,
            runtime_meta_path=args.runtime_meta,
            install_stamp_path=args.install_stamp,
            webui_revision_path=args.webui_revision_file,
            release_cert_path=args.release_cert_file,
            aapt_path=args.aapt,
            signer_sha256=args.signer_sha256,
            repository=args.repository,
            workflow=args.workflow,
            artifact_name=args.artifact_name,
            run_id=args.run_id,
            head_sha=args.head_sha,
        )
        print(json.dumps({"verified": True, "manifest": _safe_path_diagnostic(args.manifest), "apk": _safe_path_diagnostic(args.apk)}, indent=2))
        return 0
    except _ArgumentUsageError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except HarnessError as exc:
        print(f"ERROR: {_safe_diagnostic_value(exc)}", file=sys.stderr)
        return 1
    except (OSError, ValueError):
        print("ERROR: artifact manifest input validation failed; diagnostics suppressed", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
