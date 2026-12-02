#!/usr/bin/env python3
"""Create the Actions APK artifact identity receipt from verified build outputs."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from android_device_matrix import EXIT_USAGE, HarnessError, _ArgumentUsageError, _SafeArgumentParser, _safe_diagnostic_value, _safe_path_diagnostic, _write_json_atomic, build_artifact_manifest, load_json
from verify_android_artifact_manifest import derive_payload_id, read_apk_metadata, validate_payload_sources


def _read_text(path: Path, name: str) -> str:
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise HarnessError(f"cannot read {name}: {_safe_path_diagnostic(path)}: {type(exc).__name__}") from exc
    if not value:
        raise HarnessError(f"{name} is empty: {_safe_path_diagnostic(path)}")
    return value


def create_manifest(args: argparse.Namespace) -> dict:
    runtime_meta = load_json(args.runtime_meta)
    install_stamp = load_json(args.install_stamp)
    payload = load_json(args.payload_manifest)
    apk_metadata = read_apk_metadata(args.aapt, args.apk)
    runtime_version = runtime_meta.get("version")
    runtime_sha256 = runtime_meta.get("sha256")
    runtime_source_commit = install_stamp.get("commit")
    if not isinstance(runtime_version, str) or not runtime_version:
        raise HarnessError("runtime meta is missing version")
    if not isinstance(runtime_sha256, str) or not runtime_sha256:
        raise HarnessError("runtime meta is missing sha256")
    if not isinstance(runtime_source_commit, str) or not runtime_source_commit:
        raise HarnessError("install stamp is missing commit")
    for field in ("application_id", "version_name", "version_code"):
        supplied = getattr(args, field)
        if supplied != apk_metadata[field]:
            raise HarnessError(f"APK {field} differs from authoritative aapt badging")
    validate_payload_sources(
        payload,
        runtime_version=runtime_version,
        runtime_sha256=runtime_sha256,
        runtime_source_commit=runtime_source_commit,
    )
    try:
        payload_zip_size = args.payload_zip.stat().st_size
    except OSError as exc:
        raise HarnessError(f"cannot stat payload zip: {_safe_path_diagnostic(args.payload_zip)}: {type(exc).__name__}") from exc
    if type(payload.get("zip_bytes")) is not int or payload["zip_bytes"] <= 0:
        raise HarnessError("payload manifest is missing a positive integer zip_bytes")
    if payload_zip_size != payload.get("zip_bytes"):
        raise HarnessError("payload zip size differs from payload manifest")
    payload_id = derive_payload_id(runtime_version, runtime_sha256, args.payload_zip)
    if payload.get("payload_id") != payload_id:
        raise HarnessError("payload_id differs from the payload ZIP and runtime metadata")

    return build_artifact_manifest(
        args.apk,
        application_id=apk_metadata["application_id"],
        version_name=apk_metadata["version_name"],
        version_code=apk_metadata["version_code"],
        signer_sha256=_read_text(args.signer_file, "signer SHA-256"),
        build_run_id=args.run_id,
        head_sha=args.head_sha,
        runtime_version=runtime_version,
        runtime_sha256=runtime_sha256,
        runtime_source_commit=runtime_source_commit,
        payload_id=payload_id,
        webui_revision=_read_text(args.webui_revision_file, "WebUI revision"),
        repository=args.repository,
        artifact_name=args.artifact_name,
        workflow=args.workflow,
    )


def main(argv: list[str] | None = None) -> int:
    parser = _SafeArgumentParser(description=__doc__)
    parser.add_argument("--apk", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--runtime-meta", type=Path, required=True)
    parser.add_argument("--install-stamp", type=Path, required=True)
    parser.add_argument("--payload-manifest", type=Path, required=True)
    parser.add_argument("--payload-zip", type=Path, required=True)
    parser.add_argument("--aapt", type=Path, required=True)
    parser.add_argument("--webui-revision-file", type=Path, required=True)
    parser.add_argument("--signer-file", type=Path, required=True)
    parser.add_argument("--application-id", required=True)
    parser.add_argument("--version-name", required=True)
    parser.add_argument("--version-code", type=int, required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--workflow", required=True)
    parser.add_argument("--artifact-name", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--head-sha", required=True)
    try:
        args = parser.parse_args(argv)
        manifest = create_manifest(args)
        _write_json_atomic(args.output, manifest)
        print(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True))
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
