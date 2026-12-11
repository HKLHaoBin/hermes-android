#!/usr/bin/env python3
"""Static contract checks for Issue #14 integration preparation.

These tests inspect workflow/documentation seams only. They do not build an APK,
run Gradle, connect to ADB, or create a hardware receipt.
"""
from __future__ import annotations

import argparse
import io
import json
import re
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import android_device_matrix as matrix
import create_android_artifact_manifest as artifact_builder
import verify_android_artifact_manifest as artifact_verifier


BUILD_WORKFLOW = ROOT / ".github/workflows/build-apk.yml"
PUBLISH_WORKFLOW = ROOT / ".github/workflows/publish-apk.yml"
HARNESS = ROOT / "scripts/android_device_matrix.py"
MANIFEST_BUILDER = ROOT / "scripts/create_android_artifact_manifest.py"
MANIFEST_VERIFIER = ROOT / "scripts/verify_android_artifact_manifest.py"
JOB_LEDGER_SOURCE = ROOT / "android/app/src/main/java/io/github/hermesandroid/JobLedger.kt"
JOB_LEDGER_DOC = ROOT / "docs/job-ledger.md"
JOB_LEDGER_CONTRACT = ROOT / "scripts/test_job_ledger_contract.py"
JOB_LEDGER_SOURCE_TEST = ROOT / "scripts/test_job_ledger_source.py"
ACCEPTANCE = ROOT / "docs/android-device-acceptance.md"
README = ROOT / "README.md"


class AndroidIntegrationPreparationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.build = BUILD_WORKFLOW.read_text(encoding="utf-8")
        cls.publish = PUBLISH_WORKFLOW.read_text(encoding="utf-8")
        cls.harness = HARNESS.read_text(encoding="utf-8")
        cls.builder = MANIFEST_BUILDER.read_text(encoding="utf-8")
        cls.verifier = MANIFEST_VERIFIER.read_text(encoding="utf-8")
        cls.acceptance = ACCEPTANCE.read_text(encoding="utf-8")
        cls.readme = README.read_text(encoding="utf-8")

    def test_static_issue14_contract_runs_before_android_build(self):
        self.assertIn("python3 scripts/android_device_matrix.py validate-matrix docs/android-device-matrix.json", self.build)
        self.assertIn("python3 scripts/test_android_device_matrix.py", self.build)
        self.assertIn("python3 scripts/test_android_device_integration.py", self.build)
        static_step = self.build.index("Issue #14 device matrix static validation")
        gradle_step = self.build.index("gradle assembleRelease")
        self.assertLess(static_step, gradle_step)
        self.assertNotRegex(self.build, r"android_device_matrix\.py\s+(?:capture|record|gate)")

    def test_current_main_job_ledger_contract_is_preserved_in_the_pr_tree(self):
        for path in (JOB_LEDGER_SOURCE, JOB_LEDGER_DOC, JOB_LEDGER_CONTRACT, JOB_LEDGER_SOURCE_TEST):
            with self.subTest(path=path):
                self.assertTrue(path.is_file())
        for required in (
            "Job ledger contract regressions",
            "python3 scripts/test_job_ledger_contract.py",
            "Job ledger source contract regressions",
            "python3 scripts/test_job_ledger_source.py",
        ):
            with self.subTest(required=required):
                self.assertIn(required, self.build)

    def test_build_creates_and_validates_exact_actions_artifact_identity(self):
        for required in (
            "Create Actions artifact identity receipt",
            "scripts/create_android_artifact_manifest.py",
            "dist/artifact-manifest.json",
            "build/deb/meta.json",
            "build/deb/root/data/data/com.termux/files/usr/lib/hermes-agent/app/install-stamp.json",
            "build/payload/payload.json",
            "build/payload/payload.zip",
            "build/webui/ANDROID_WEBUI_REVISION",
            "cp build/deb/meta.json dist/runtime-meta.json",
            "cp build/deb/root/data/data/com.termux/files/usr/lib/hermes-agent/app/install-stamp.json dist/install-stamp.json",
            "cp build/webui/ANDROID_WEBUI_REVISION dist/webui-revision.txt",
            "android/release-cert.sha256",
            "APP_VERSION_NAME: '0.1.2'",
            "APP_VERSION_CODE: ${{ github.run_number }}",
            "HERMES_ANDROID_VERSION_NAME: ${{ env.APP_VERSION_NAME }}",
            "HERMES_ANDROID_VERSION_CODE: ${{ env.APP_VERSION_CODE }}",
            '--version-name "$APP_VERSION_NAME"',
            '--version-code "$APP_VERSION_CODE"',
            "--repository \"$GITHUB_REPOSITORY\"",
            "--payload-zip build/payload/payload.zip",
            "--aapt \"$AAPT\"",
            "--workflow \"$GITHUB_WORKFLOW\"",
            "--artifact-name apk",
            "--run-id \"$GITHUB_RUN_ID\"",
            "--head-sha \"$GITHUB_SHA\"",
            "validate-artifact",
            "name: apk",
            "path: dist/",
        ):
            with self.subTest(required=required):
                self.assertIn(required, self.build)
        self.assertLess(self.build.index("Verify APK signature"), self.build.index("Create Actions artifact identity receipt"))
        self.assertLess(self.build.index("Create Actions artifact identity receipt"), self.build.index("actions/upload-artifact@v5"))

    def test_manifest_builder_reconciles_runtime_payload_and_webui_identity(self):
        for required in (
            "build_artifact_manifest",
            "runtime_meta",
            "install_stamp",
            "payload_manifest",
            "payload_id",
            "aapt",
            "payload_zip",
            "authoritative aapt badging",
            "payload ZIP and runtime metadata",
            "upstream runtime SHA-256 differs from runtime meta",
            "upstream source commit differs from install stamp",
        ):
            with self.subTest(required=required):
                self.assertIn(required, self.builder + self.verifier)
        self.assertIn("ANDROID_WEBUI_REVISION", self.build)
        for required in ("artifact_name", "run_id", "head_sha", "payload_id", "webui_revision"):
            with self.subTest(required=required):
                self.assertIn(required, self.harness)

    def test_manifest_cli_boundaries_redact_missing_serial_like_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing = root / "missing-R58M1234567.json"
            builder_args = [
                sys.executable,
                str(MANIFEST_BUILDER),
                "--apk", str(missing),
                "--output", str(root / "artifact.json"),
                "--runtime-meta", str(missing),
                "--install-stamp", str(missing),
                "--payload-manifest", str(missing),
                "--payload-zip", str(missing),
                "--aapt", str(missing),
                "--webui-revision-file", str(missing),
                "--signer-file", str(missing),
                "--application-id", "io.github.hkhaobin.hermeswebui",
                "--version-name", "0.1.2",
                "--version-code", "99",
                "--repository", "ExampleOwner/example-repo",
                "--workflow", "Build APK",
                "--artifact-name", "apk",
                "--run-id", "12345",
                "--head-sha", "c" * 40,
            ]
            verifier_args = [
                sys.executable,
                str(MANIFEST_VERIFIER),
                "--manifest", str(missing),
                "--apk", str(missing),
                "--payload-manifest", str(missing),
                "--payload-artifact-manifest", str(missing),
                "--payload-zip", str(missing),
                "--runtime-meta", str(missing),
                "--install-stamp", str(missing),
                "--webui-revision-file", str(missing),
                "--release-cert-file", str(missing),
                "--aapt", str(missing),
                "--signer-sha256", "b" * 64,
                "--repository", "ExampleOwner/example-repo",
                "--workflow", "Build APK",
                "--artifact-name", "apk",
                "--run-id", "12345",
                "--head-sha", "c" * 40,
            ]
            for command in (builder_args, verifier_args):
                with self.subTest(script=Path(command[1]).name):
                    completed = subprocess.run(
                        command,
                        cwd=ROOT,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        check=False,
                    )
                    rendered = completed.stdout + completed.stderr
                    self.assertNotEqual(completed.returncode, 0)
                    self.assertNotIn("Traceback", rendered)
                    self.assertNotIn("R58M1234567", rendered)
                    self.assertNotIn(str(missing), rendered)
                    self.assertIn("ERROR:", completed.stderr)

    def test_manifest_verifier_rejects_non_object_upstream_sections(self):
        for required in (
            "payload upstream must be an object",
            "payload upstream.deb must be an object",
            "payload upstream.stamp must be an object",
        ):
            with self.subTest(required=required):
                self.assertIn(required, self.verifier)

    def test_manifest_verifier_binds_payload_to_the_exact_apk_asset(self):
        for required in (
            "import zipfile",
            'APK_PAYLOAD_MANIFEST = "assets/payload/payload.json"',
            "zipfile.ZipFile",
            "infolist()",
            "embedded APK payload manifest",
            "payload manifest in apk artifact differs from payload Actions artifact",
        ):
            with self.subTest(required=required):
                self.assertIn(required, self.verifier)

    def test_embedded_payload_manifest_requires_one_bounded_matching_entry(self):
        payload = b'{"payload_id":"embedded"}'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing = root / "missing.apk"
            with zipfile.ZipFile(missing, "w"):
                pass
            with self.assertRaisesRegex(matrix.HarnessError, "missing embedded payload manifest"):
                artifact_verifier._read_embedded_payload_manifest(missing)

            matching = root / "matching.apk"
            with zipfile.ZipFile(matching, "w") as archive:
                archive.writestr(artifact_verifier.APK_PAYLOAD_MANIFEST, payload)
            self.assertEqual(artifact_verifier._read_embedded_payload_manifest(matching), payload)

    def test_manifest_verifier_mismatch_diagnostics_redact_identity_values(self):
        errors = []
        for label, unsafe in (
            ("runtime.version", "Bearer api-key-secret"),
            ("runtime.payload_id", "Abcdefghi"),
            ("apk.filename", "hermes-android-Abcdefghi.apk"),
        ):
            artifact_verifier._compare(errors, label, unsafe, "safe-downloaded-value")
        rendered = "\n".join(errors)
        self.assertNotIn("Bearer api-key-secret", rendered)
        self.assertNotIn("Abcdefghi", rendered)
        self.assertNotIn("hermes-android-Abcdefghi.apk", rendered)
        self.assertTrue(all("mismatch" in error for error in errors), errors)

    def test_manifest_redaction_scan_rejects_schema_valid_unsafe_runtime_identity(self):
        manifest = {
            "artifact_kind": matrix.ARTIFACT_KIND,
            "schema_version": matrix.SCHEMA_VERSION,
            "apk": {
                "filename": "hermes-android-test.apk", "sha256": "a" * 64, "size_bytes": 1,
                "application_id": "io.github.hkhaobin.hermeswebui", "version_name": "0.1.2",
                "version_code": 99, "signer_sha256": "b" * 64,
            },
            "build": {
                "repository": "HKLHaoBin/hermes-android", "workflow": "Build APK",
                "artifact_name": "apk", "run_id": "12345", "head_sha": "c" * 40,
            },
            "runtime": {
                "version": "R58M1234567", "sha256": "d" * 64,
                "source_commit": "e" * 40, "payload_id": "runtime-test-0123456789ab-webui-0123456789abcdef",
            },
            "webui_revision": "f" * 40,
        }
        errors = artifact_verifier._manifest_redaction_errors(manifest)
        self.assertTrue(errors)
        self.assertNotIn("R58M1234567", "\n".join(errors))
        public_errors = matrix.validate_artifact(manifest)
        self.assertTrue(public_errors)
        self.assertNotIn("R58M1234567", "\n".join(public_errors))
        self.assertNotIn("check_redaction", self.harness)
        self.assertIn("def _validate_artifact_structure", self.harness)
        self.assertIn("def _validate_release_artifact_structure", self.harness)
        self.assertIn("_artifact_redaction_errors(artifact, serial_scan_budget=serial_scan_budget)", self.harness)
        self.assertLess(self.build.index("validate-artifact"), self.build.index("actions/upload-artifact@v5"))

    def test_manifest_cli_parse_errors_use_usage_exit_and_redact_values(self):
        raw = "R58M1234567"
        create_args = [
            "--apk", "candidate.apk", "--output", "artifact.json", "--runtime-meta", "meta.json",
            "--install-stamp", "stamp.json", "--payload-manifest", "payload.json", "--payload-zip", "payload.zip",
            "--aapt", "aapt", "--webui-revision-file", "revision.txt", "--signer-file", "signer.sha256",
            "--application-id", "io.github.hkhaobin.hermeswebui", "--version-name", "0.1.2",
            "--version-code", raw, "--repository", "ExampleOwner/example-repo", "--workflow", "Build APK",
            "--artifact-name", "apk", "--run-id", "12345", "--head-sha", "c" * 40,
        ]
        verify_args = [raw]
        for runner, args in ((artifact_builder.main, create_args), (artifact_verifier.main, verify_args)):
            stderr = io.StringIO()
            with patch("sys.stderr", stderr):
                exit_code = runner(args)
            self.assertEqual(exit_code, matrix.EXIT_USAGE)
            self.assertNotIn(raw, stderr.getvalue())

    def test_manifest_builder_reads_exact_sources_and_rejects_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            apk = root / "candidate.apk"
            apk.write_bytes(b"synthetic artifact bytes")
            runtime_meta = root / "meta.json"
            runtime_meta.write_text(json.dumps({"version": "runtime-test", "sha256": "d" * 64}), encoding="utf-8")
            install_stamp = root / "install-stamp.json"
            install_stamp.write_text(json.dumps({"commit": "e" * 40}), encoding="utf-8")
            payload_manifest = root / "payload.json"
            payload_zip = root / "payload.zip"
            payload_zip.write_bytes(b"synthetic payload zip")
            payload_id = f"runtime-test-{'d' * 12}-webui-{matrix.sha256_file(payload_zip)[:16]}"
            payload_manifest.write_text(json.dumps({
                "payload_id": payload_id,
                "zip_bytes": payload_zip.stat().st_size,
                "upstream": {"deb": {"version": "runtime-test", "sha256": "d" * 64}, "stamp": {"commit": "e" * 40}},
            }), encoding="utf-8")
            webui_revision = root / "ANDROID_WEBUI_REVISION"
            webui_revision.write_text("f" * 40, encoding="utf-8")
            signer = root / "release-cert.sha256"
            signer.write_text("b" * 64, encoding="utf-8")
            args = argparse.Namespace(
                apk=apk,
                output=root / "artifact-manifest.json",
                runtime_meta=runtime_meta,
                install_stamp=install_stamp,
                payload_manifest=payload_manifest,
                payload_zip=payload_zip,
                aapt=root / "aapt",
                webui_revision_file=webui_revision,
                signer_file=signer,
                application_id="io.github.hkhaobin.hermeswebui",
                version_name="0.1.2",
                version_code=99,
                repository="ExampleOwner/example-repo",
                workflow="Build APK",
                artifact_name="apk",
                run_id="12345",
                head_sha="c" * 40,
            )
            with patch.object(
                artifact_builder,
                "read_apk_metadata",
                return_value={"application_id": "io.github.hkhaobin.hermeswebui", "version_name": "0.1.2", "version_code": 99},
            ):
                manifest = artifact_builder.create_manifest(args)
            self.assertEqual(matrix.validate_artifact(manifest), [])
            self.assertEqual(manifest["runtime"]["payload_id"], payload_id)
            payload_manifest.write_text(json.dumps({
                "payload_id": payload_id,
                "zip_bytes": payload_zip.stat().st_size,
                "upstream": {"deb": {"version": "runtime-test", "sha256": "0" * 64}, "stamp": {"commit": "e" * 40}},
            }), encoding="utf-8")
            with self.assertRaisesRegex(matrix.HarnessError, "runtime SHA-256"):
                with patch.object(
                    artifact_builder,
                    "read_apk_metadata",
                    return_value={"application_id": "io.github.hkhaobin.hermeswebui", "version_name": "0.1.2", "version_code": 99},
                ):
                    artifact_builder.create_manifest(args)

    def test_manifest_builder_derives_apk_and_payload_identity_from_authoritative_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            apk = root / "hermes-android-runtime.apk"
            apk.write_bytes(b"synthetic APK bytes")
            payload_zip = root / "payload.zip"
            payload_zip.write_bytes(b"authoritative payload bytes")
            runtime_meta = root / "meta.json"
            runtime_meta.write_text(json.dumps({"version": "runtime-test", "sha256": "d" * 64}), encoding="utf-8")
            install_stamp = root / "install-stamp.json"
            install_stamp.write_text(json.dumps({"commit": "e" * 40}), encoding="utf-8")
            payload_id = f"runtime-test-{'d' * 12}-webui-{matrix.sha256_file(payload_zip)[:16]}"
            payload_manifest = root / "payload.json"
            payload_manifest.write_text(json.dumps({
                "payload_id": payload_id,
                "zip_bytes": payload_zip.stat().st_size,
                "upstream": {
                    "deb": {"version": "runtime-test", "sha256": "d" * 64},
                    "stamp": {"commit": "e" * 40},
                },
            }), encoding="utf-8")
            webui_revision = root / "ANDROID_WEBUI_REVISION"
            webui_revision.write_text("f" * 40, encoding="utf-8")
            signer = root / "release-cert.sha256"
            signer.write_text("b" * 64, encoding="utf-8")
            args = argparse.Namespace(
                apk=apk,
                output=root / "artifact-manifest.json",
                runtime_meta=runtime_meta,
                install_stamp=install_stamp,
                payload_manifest=payload_manifest,
                payload_zip=payload_zip,
                aapt=root / "aapt",
                webui_revision_file=webui_revision,
                signer_file=signer,
                application_id="caller.example.false",
                version_name="caller-version",
                version_code=1,
                repository=matrix.EXPECTED_REPOSITORY,
                workflow=matrix.EXPECTED_WORKFLOW,
                artifact_name=matrix.EXPECTED_ARTIFACT_NAME,
                run_id="12345",
                head_sha="c" * 40,
            )
            with patch.object(
                artifact_builder,
                "read_apk_metadata",
                return_value={
                    "application_id": matrix.EXPECTED_APPLICATION_ID,
                    "version_name": "0.1.2",
                    "version_code": 99,
                },
            ):
                with self.assertRaisesRegex(matrix.HarnessError, "APK application_id"):
                    artifact_builder.create_manifest(args)
                args.application_id = matrix.EXPECTED_APPLICATION_ID
                args.version_name = "0.1.2"
                args.version_code = 99
                payload_manifest.write_text(json.dumps({
                    "payload_id": "caller-supplied-payload-id",
                    "zip_bytes": payload_zip.stat().st_size,
                    "upstream": {
                        "deb": {"version": "runtime-test", "sha256": "d" * 64},
                        "stamp": {"commit": "e" * 40},
                    },
                }), encoding="utf-8")
                with self.assertRaisesRegex(matrix.HarnessError, "payload_id"):
                    artifact_builder.create_manifest(args)

    def test_public_file_diagnostics_redact_caller_paths(self):
        raw_token = "ABCDEFGHIJKL"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing = root / f"missing-{raw_token}.json"
            with self.assertRaises(matrix.HarnessError) as matrix_error:
                matrix.sha256_file(missing)
            self.assertNotIn(raw_token, str(matrix_error.exception))
            self.assertIn("<redacted-input-path>", str(matrix_error.exception))

            with self.assertRaises(matrix.HarnessError) as builder_error:
                artifact_builder._read_text(missing, "signer SHA-256")
            self.assertNotIn(raw_token, str(builder_error.exception))
            self.assertIn("<redacted-input-path>", str(builder_error.exception))

            with self.assertRaises(matrix.HarnessError) as verifier_error:
                artifact_verifier._read_text(missing, "release certificate")
            self.assertNotIn(raw_token, str(verifier_error.exception))
            self.assertIn("<redacted-input-path>", str(verifier_error.exception))

            with patch.object(
                artifact_verifier.subprocess,
                "Popen",
                side_effect=OSError(f"cannot execute {raw_token} for {missing}"),
            ):
                with self.assertRaises(matrix.HarnessError) as aapt_error:
                    artifact_verifier.read_apk_metadata(root / raw_token, missing)
            self.assertNotIn(raw_token, str(aapt_error.exception))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            apk = root / "hermes-android-test.apk"
            runtime_meta = root / "runtime-meta.json"
            runtime_meta.write_text(json.dumps({"version": "runtime-test", "sha256": "d" * 64}), encoding="utf-8")
            install_stamp = root / "install-stamp.json"
            install_stamp.write_text(json.dumps({"commit": "e" * 40}), encoding="utf-8")
            webui = root / "webui-revision.txt"
            webui.write_text("f" * 40, encoding="utf-8")
            cert = root / "release-cert.sha256"
            cert.write_text("b" * 64, encoding="utf-8")
            payload_zip = root / "payload.zip"
            payload_zip.write_bytes(b"synthetic payload zip")
            payload_id = f"runtime-test-{'d' * 12}-webui-{matrix.sha256_file(payload_zip)[:16]}"
            payload = {
                "payload_id": payload_id,
                "zip_bytes": payload_zip.stat().st_size,
                "upstream": {
                    "deb": {"version": "runtime-test", "sha256": "d" * 64},
                    "stamp": {"commit": "e" * 40},
                },
            }
            payload_manifest = root / "payload.json"
            payload_manifest.write_text(json.dumps(payload), encoding="utf-8")
            with zipfile.ZipFile(apk, "w") as archive:
                archive.writestr(artifact_verifier.APK_PAYLOAD_MANIFEST, payload_manifest.read_bytes())
            payload_artifact_manifest = root / "payload-artifact.json"
            payload_artifact_manifest.write_bytes(payload_manifest.read_bytes())
            artifact = matrix.build_artifact_manifest(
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
                payload_id=payload_id,
                webui_revision="f" * 40,
                repository=matrix.EXPECTED_REPOSITORY,
            )
            manifest = root / "artifact-manifest.json"
            manifest.write_text(json.dumps(artifact), encoding="utf-8")
            with patch.object(
                artifact_verifier,
                "read_apk_metadata",
                return_value={"application_id": "io.github.hkhaobin.hermeswebui", "version_name": "0.1.2", "version_code": 99},
            ):
                verified = artifact_verifier.verify_manifest(
                    manifest_path=manifest,
                    apk_path=apk,
                    payload_manifest_path=payload_manifest,
                    payload_artifact_manifest_path=payload_artifact_manifest,
                    payload_zip_path=payload_zip,
                    runtime_meta_path=runtime_meta,
                    install_stamp_path=install_stamp,
                    webui_revision_path=webui,
                    release_cert_path=cert,
                    aapt_path=root / "aapt",
                    signer_sha256="b" * 64,
                    repository=matrix.EXPECTED_REPOSITORY,
                    workflow="Build APK",
                    artifact_name="apk",
                    run_id="12345",
                    head_sha="c" * 40,
                )
                self.assertEqual(verified["runtime"]["payload_id"], payload_id)
                with self.assertRaisesRegex(matrix.HarnessError, "lowercase"):
                    artifact_verifier.verify_manifest(
                        manifest_path=manifest,
                        apk_path=apk,
                        payload_manifest_path=payload_manifest,
                        payload_artifact_manifest_path=payload_artifact_manifest,
                        payload_zip_path=payload_zip,
                        runtime_meta_path=runtime_meta,
                        install_stamp_path=install_stamp,
                        webui_revision_path=webui,
                        release_cert_path=cert,
                        aapt_path=root / "aapt",
                        signer_sha256="B" * 64,
                        repository=matrix.EXPECTED_REPOSITORY,
                        workflow="Build APK",
                        artifact_name="apk",
                        run_id="12345",
                        head_sha="c" * 40,
                    )
                cert.write_text("B" * 64, encoding="utf-8")
                with self.assertRaisesRegex(matrix.HarnessError, "lowercase"):
                    artifact_verifier.verify_manifest(
                        manifest_path=manifest,
                        apk_path=apk,
                        payload_manifest_path=payload_manifest,
                        payload_artifact_manifest_path=payload_artifact_manifest,
                        payload_zip_path=payload_zip,
                        runtime_meta_path=runtime_meta,
                        install_stamp_path=install_stamp,
                        webui_revision_path=webui,
                        release_cert_path=cert,
                        aapt_path=root / "aapt",
                        signer_sha256="b" * 64,
                        repository=matrix.EXPECTED_REPOSITORY,
                        workflow="Build APK",
                        artifact_name="apk",
                        run_id="12345",
                        head_sha="c" * 40,
                    )
                cert.write_text("b" * 64, encoding="utf-8")
                artifact["apk"]["version_code"] = 100
                manifest.write_text(json.dumps(artifact), encoding="utf-8")
                with self.assertRaisesRegex(matrix.HarnessError, "apk.version_code"):
                    artifact_verifier.verify_manifest(
                        manifest_path=manifest,
                        apk_path=apk,
                        payload_manifest_path=payload_manifest,
                        payload_artifact_manifest_path=payload_artifact_manifest,
                        payload_zip_path=payload_zip,
                        runtime_meta_path=runtime_meta,
                        install_stamp_path=install_stamp,
                        webui_revision_path=webui,
                        release_cert_path=cert,
                        aapt_path=root / "aapt",
                        signer_sha256="b" * 64,
                        repository=matrix.EXPECTED_REPOSITORY,
                        workflow="Build APK",
                        artifact_name="apk",
                        run_id="12345",
                        head_sha="c" * 40,
                    )

    def test_aapt_capture_is_bounded_and_timeout_is_sanitized(self):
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
                    raise subprocess.TimeoutExpired("aapt", timeout)
                self.returncode = -9 if self.killed else 0
                return self.returncode

            def kill(self):
                self.killed = True

        timed_out = FakeProcess(timeout=True)
        with patch.object(artifact_verifier.subprocess, "Popen", return_value=timed_out):
            with self.assertRaisesRegex(matrix.HarnessError, "timed out") as raised:
                artifact_verifier.read_apk_metadata(Path("aapt"), Path("candidate.apk"))
        self.assertEqual(timed_out.wait_calls[0], artifact_verifier._AAPT_TIMEOUT_SECONDS)
        self.assertNotIn("candidate.apk", str(raised.exception))

        oversized = FakeProcess(stderr=b"x" * (artifact_verifier._MAX_AAPT_OUTPUT_BYTES + 1))
        with patch.object(artifact_verifier.subprocess, "Popen", return_value=oversized):
            with self.assertRaisesRegex(matrix.HarnessError, "bounded limit"):
                artifact_verifier.read_apk_metadata(Path("aapt"), Path("candidate.apk"))

        normal = FakeProcess(stdout=b"package: name='io.github.hkhaobin.hermeswebui' versionCode='99' versionName='0.1.2'\n")
        with patch.object(artifact_verifier.subprocess, "Popen", return_value=normal):
            self.assertEqual(
                artifact_verifier.read_apk_metadata(Path("aapt"), Path("candidate.apk")),
                {"application_id": "io.github.hkhaobin.hermeswebui", "version_code": 99, "version_name": "0.1.2"},
            )

    def test_payload_manifest_sidecars_are_read_with_the_json_size_bound(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bounded = root / "payload.json"
            bounded.write_bytes(b"{}")
            self.assertEqual(artifact_verifier._read_bounded_file(bounded, "payload manifest"), b"{}")
            for name in ("payload.json", "payload-artifact.json"):
                path = root / name
                path.write_bytes(b"x" * (artifact_verifier._MAX_JSON_INPUT_BYTES + 1))
                with self.subTest(name=name):
                    with self.assertRaisesRegex(matrix.HarnessError, "bounded JSON input limit") as raised:
                        artifact_verifier._read_bounded_file(path, name)
                    self.assertNotIn("x" * 128, str(raised.exception))

    def test_publish_verifier_rejects_noncanonical_apk_filename_before_rebinding(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            apk = root / "other.apk"
            apk.write_bytes(b"synthetic APK bytes")
            artifact = matrix.build_artifact_manifest(
                apk,
                application_id=matrix.EXPECTED_APPLICATION_ID,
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
                repository=matrix.EXPECTED_REPOSITORY,
            )
            manifest = root / "artifact-manifest.json"
            manifest.write_text(json.dumps(artifact), encoding="utf-8")
            with self.assertRaisesRegex(matrix.HarnessError, "filename"):
                artifact_verifier.verify_manifest(
                    manifest_path=manifest,
                    apk_path=apk,
                    payload_manifest_path=root / "payload.json",
                    payload_artifact_manifest_path=root / "payload-artifact.json",
                    payload_zip_path=root / "payload.zip",
                    runtime_meta_path=root / "runtime-meta.json",
                    install_stamp_path=root / "install-stamp.json",
                    webui_revision_path=root / "webui-revision.txt",
                    release_cert_path=root / "release-cert.sha256",
                    aapt_path=root / "aapt",
                    signer_sha256="b" * 64,
                    repository=matrix.EXPECTED_REPOSITORY,
                    workflow=matrix.EXPECTED_WORKFLOW,
                    artifact_name=matrix.EXPECTED_ARTIFACT_NAME,
                    run_id="12345",
                    head_sha="c" * 40,
                )

    def test_publish_requires_the_same_actions_identity_and_releases_manifest(self):
        for required in (
            'run=$(gh api "repos/$GH_REPO/actions/runs/$RUN_ID")',
            'gh run download "$RUN_ID" --name apk --dir dist',
            "apks=(hermes-android-*.apk)",
            "artifact-manifest.json",
            'build.get("repository") == repository',
            'build.get("artifact_name") == "apk"',
            'build.get("run_id") == run_id',
            'build.get("head_sha") == head_sha',
            "manifest_apk",
            "manifest_digest",
            "artifact-manifest.json --clobber",
            'and .state=="uploaded"'):
            with self.subTest(required=required):
                self.assertIn(required, self.publish)

    def test_publish_pins_checkout_and_verifies_selected_build_head(self):
        resolve = self.publish.index("- name: Resolve selected build head")
        checkout = self.publish.index("- uses: actions/checkout@v5")
        verify = self.publish.index("- name: Verify build provenance and publish")
        self.assertLess(resolve, checkout)
        self.assertLess(checkout, verify)
        for required in (
            'run=$(gh api "repos/$GH_REPO/actions/runs/$RUN_ID")',
            'sha=$(jq -er --arg repo "$GH_REPO"',
            "printf 'head_sha=%s\\n' \"$sha\" >> \"$GITHUB_OUTPUT\"",
            "ref: ${{ steps.resolve_build.outputs.head_sha }}",
            "BUILD_HEAD_SHA: ${{ steps.resolve_build.outputs.head_sha }}",
            '[[ "$(git rev-parse HEAD)" == "$BUILD_HEAD_SHA" ]]',
            '[[ "$sha" == "$BUILD_HEAD_SHA" ]]',
        ):
            with self.subTest(required=required):
                self.assertIn(required, self.publish)
        self.assertNotIn("ref: main", self.publish)

    def test_publish_rebinds_every_manifest_component_to_downloaded_inputs(self):
        for required in (
            "scripts/verify_android_artifact_manifest.py",
            "validate_release_artifact",
            'gh run download "$RUN_ID" --name payload --dir payload-artifact',
            "--payload-manifest payload.json",
            "--payload-artifact-manifest ../payload-artifact/payload.json",
            "--payload-zip ../payload-artifact/payload.zip",
            "--runtime-meta runtime-meta.json",
            "--install-stamp install-stamp.json",
            "--webui-revision-file webui-revision.txt",
            '--signer-sha256 "$signer"',
            '--aapt "$aapt"',
            'apk_manifest["sha256"]',
            'apk_manifest["size_bytes"]',
            'for field in ("application_id", "version_name", "version_code")',
            'apk_manifest[field]',
            'apk_manifest["signer_sha256"]',
            'runtime["version"]',
            'runtime["sha256"]',
            'runtime["source_commit"]',
            'runtime["payload_id"]',
            '["webui_revision"]',
        ):
            with self.subTest(required=required):
                self.assertIn(required, self.publish + self.builder + self.verifier)

    def test_publish_binds_and_reads_back_all_release_sidecars(self):
        for required in (
            "Hermes-Android.apk.sha256",
            "release-cert.sha256",
            "existing_checksum",
            "existing_cert",
            "apk_checksum_sidecar_digest",
            "release_cert_sidecar_digest",
            "scripts/create_android_artifact_manifest.py",
            "--apk Hermes-Android.apk",
            "--output artifact-manifest.json",
            "--payload-zip ../payload-artifact/payload.zip",
            "--signer-file release-cert.sha256",
            "--manifest artifact-manifest.json",
            "--apk Hermes-Android.apk",
            'gh release upload "$TAG" Hermes-Android.apk Hermes-Android.apk.sha256 release-cert.sha256 artifact-manifest.json --clobber',
            'select(.name=="Hermes-Android.apk.sha256" and .state=="uploaded")',
            'select(.name=="release-cert.sha256" and .state=="uploaded")',
            'gh release download "$TAG" --pattern "Hermes-Android.apk" --pattern "Hermes-Android.apk.sha256" --pattern "release-cert.sha256" --pattern "artifact-manifest.json"',
            "cmp --silent Hermes-Android.apk release-readback/Hermes-Android.apk",
            "cmp --silent Hermes-Android.apk.sha256 release-readback/Hermes-Android.apk.sha256",
            "cmp --silent release-cert.sha256 release-readback/release-cert.sha256",
            "cmp --silent artifact-manifest.json release-readback/artifact-manifest.json",
        ):
            with self.subTest(required=required):
                self.assertIn(required, self.publish)
        self.assertIn('existing_checksum" != "sha256:$apk_checksum_sidecar_digest', self.publish)
        self.assertIn('existing_cert" != "sha256:$release_cert_sidecar_digest', self.publish)

    def test_staging_pr_seams_are_explicit_and_do_not_claim_hardware_results(self):
        for required in (
            "integration/issue-1-all-prs",
            "PR #2",
            "PR #3",
            "PR #4",
            "__android/status.json",
            "RD-JOB-01",
            "RD-JOB-02",
            "BLOCKED",
            "NOT RUN",
            "no real-device result",
        ):
            with self.subTest(required=required):
                self.assertIn(required, self.acceptance)
        self.assertIn("artifact-manifest.json", self.readme)
        self.assertIn("Actions artifact", self.readme)

    def test_acceptance_document_has_no_literal_diff_markers_and_separates_oem_policy(self):
        self.assertNotRegex(self.acceptance, r"(?m)^\s*\+-")
        self.assertIn("authoritative OEM", self.acceptance)
        self.assertIn("oem_policy", self.acceptance)

    def test_hardware_execution_remains_outside_build_and_publish_workflows(self):
        self.assertNotRegex(self.build, r"\b(?:adb|capture|record|gate)\b")
        self.assertNotRegex(self.publish, r"\b(?:adb|capture|record|gate)\b")
        self.assertRegex(self.acceptance, r"no authorized online device.*code `2`.*writes no receipt")


if __name__ == "__main__":
    unittest.main()
