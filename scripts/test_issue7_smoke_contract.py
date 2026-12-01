"""Contract/fixture checks for the versioned payload smoke installer."""
from pathlib import Path
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import patch

import install_payload

ROOT = Path(__file__).resolve().parents[1]


class PayloadSmokeContractTests(unittest.TestCase):
    def test_remove_tree_unlinks_regular_state_and_receipt_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "hermes-agent.active.json"
            receipt = root / "payload.receipt.json"
            directory = root / "slot"
            directory.mkdir()
            (directory / "payload").write_bytes(b"payload")
            state.write_text("{\"pending\":true}\n", encoding="utf-8")
            receipt.write_text("{\"status\":\"backup-cleanup-pending\"}\n", encoding="utf-8")

            install_payload.remove_tree(state)
            install_payload.remove_tree(receipt)
            install_payload.remove_tree(directory)

            self.assertFalse(state.exists())
            self.assertFalse(receipt.exists())
            self.assertFalse(directory.exists())

    def test_first_install_rollback_preserves_original_state_write_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "payload.zip"
            manifest = root / "payload.json"
            dest = root / "files" / "hermes-agent-slots" / "payload-a"
            state = root / "files" / "hermes-agent.active.json"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("bin/hermes", "first-install")
            manifest.write_text(json.dumps({
                "format": 2,
                "payload_id": "payload-a",
                "placeholders": {"root": "@@ROOT@@", "prefix": "@@PREFIX@@"},
                "rewrite": [], "symlinks": [], "executables": [],
            }), encoding="utf-8")
            original_write_state = install_payload.write_state
            calls = 0

            def fail_final_state(*args, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise OSError("original final state failure")
                return original_write_state(*args, **kwargs)

            argv = [
                "install_payload.py", "--zip", str(archive), "--manifest", str(manifest),
                "--dest", str(dest), "--final-root", "/files/hermes-agent-slots/payload-a",
                "--slot-root", str(root / "files" / "hermes-agent-slots"), "--state", str(state),
            ]
            with patch.object(sys, "argv", argv), patch.object(install_payload, "write_state", side_effect=fail_final_state):
                with self.assertRaisesRegex(OSError, "original final state failure"):
                    install_payload.main()
            self.assertFalse(dest.exists())
            self.assertFalse(state.exists())

    def test_installer_fixture_writes_versioned_slot_and_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "payload.zip"
            manifest = root / "payload.json"
            dest = root / "files" / "hermes-agent-slots" / "payload-a"
            state = root / "files" / "hermes-agent.active.json"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("bin/hermes", "#!/system/bin/sh\n")
            manifest.write_text(json.dumps({
                "format": 2,
                "payload_id": "payload-a",
                "placeholders": {"root": "@@ROOT@@", "prefix": "@@PREFIX@@"},
                "rewrite": [],
                "symlinks": [],
                "executables": ["bin/hermes"],
            }), encoding="utf-8")
            subprocess.run([
                "python3", str(ROOT / "scripts/install_payload.py"),
                "--zip", str(archive),
                "--manifest", str(manifest),
                "--dest", str(dest),
                "--final-root", "/files/hermes-agent-slots/payload-a",
                "--slot-root", str(root / "files" / "hermes-agent-slots"),
                "--state", str(state),
            ], check=True, capture_output=True)
            data = json.loads(state.read_text(encoding="utf-8"))
            self.assertEqual(data["active"], "payload-a")
            self.assertFalse(data["pending"])
            self.assertFalse(data["reused_previous_good"])
            self.assertTrue((dest / ".payload_manifest.json").is_file())
            integrity = json.loads((dest / ".payload_integrity.json").read_text(encoding="utf-8"))
            self.assertEqual(integrity["format"], 1)
            self.assertEqual(integrity["payload_id"], "payload-a")
            expected_manifest_sha256 = hashlib.sha256(
                json.dumps(
                    json.loads(manifest.read_text(encoding="utf-8")),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            self.assertEqual(integrity["manifest_sha256"], expected_manifest_sha256)
            self.assertRegex(integrity["manifest_sha256"], r"^[0-9a-f]{64}$")
            self.assertRegex(integrity["content_sha256"], r"^[0-9a-f]{64}$")

    def test_smoke_uses_versioned_slot_not_legacy_root(self):
        installer = (ROOT / "scripts/install_payload.py").read_text(encoding="utf-8")
        workflow = (ROOT / ".github/workflows/build-apk.yml").read_text(encoding="utf-8")
        smoke = (ROOT / "scripts/smoke.sh").read_text(encoding="utf-8")
        for needle in ("--slot-root", "--state", "hermes-agent.active.json", "hermes-agent-slots"):
            self.assertIn(needle, installer + workflow + smoke)
        self.assertIn("--simulate-health-failure", workflow)
        self.assertIn('s["rejected"]', workflow)
        self.assertIn('sed -n', smoke)
        self.assertIn("hermes-agent-slots/$SLOT", smoke)
        for needle in (
            ".payload_integrity.json",
            "manifest_sha256",
            "content_sha256",
            "canonical_json",
            "current.lstat()",
            "stat.S_IMODE",
            "slot_content_digest",
        ):
            self.assertIn(needle, installer)
        self.assertIn("tempfile.mkdtemp", installer)
        self.assertIn("replace_staged(staging, dest)", installer)
        self.assertIn("restore_replaced(dest, backup)", installer)
        self.assertIn("reused_previous_good", installer)
        self.assertIn("reused_previous_good = (", installer)
        self.assertIn("reused_previous_good=reused_previous_good", installer)
        self.assertIn("rollback_previous_good = payload_id if reused_previous_good else None", installer)
        self.assertIn("previous_good=rollback_previous_good", installer)
        self.assertIn("reused_previous_good=bool(prior_state.get", installer)
        self.assertNotIn("remove_tree(dest)\n        dest.mkdir(parents=True)", installer)

    def test_versioned_smoke_state_rejects_failed_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            slot_root = root / "files" / "hermes-agent-slots"
            state = root / "files" / "hermes-agent.active.json"

            def make_payload(payload_id: str, invalid: bool = False):
                archive = root / f"{payload_id}.zip"
                manifest = root / f"{payload_id}.json"
                with zipfile.ZipFile(archive, "w") as zf:
                    zf.writestr("../escape" if invalid else "bin/hermes", "payload")
                manifest.write_text(json.dumps({
                    "format": 2,
                    "payload_id": payload_id,
                    "placeholders": {"root": "@@ROOT@@", "prefix": "@@PREFIX@@"},
                    "rewrite": [],
                    "symlinks": [],
                    "executables": [],
                }), encoding="utf-8")
                return archive, manifest

            def install(payload_id: str, invalid: bool = False):
                archive, manifest = make_payload(payload_id, invalid)
                return subprocess.run([
                    "python3", str(ROOT / "scripts/install_payload.py"),
                    "--zip", str(archive), "--manifest", str(manifest),
                    "--dest", str(slot_root / payload_id),
                    "--final-root", f"/files/hermes-agent-slots/{payload_id}",
                    "--slot-root", str(slot_root), "--state", str(state),
                ], capture_output=True, text=True)

            self.assertEqual(install("payload-a").returncode, 0)
            self.assertEqual(install("payload-b").returncode, 0)
            failed = install("payload-c", invalid=True)
            self.assertNotEqual(failed.returncode, 0)
            data = json.loads(state.read_text(encoding="utf-8"))
            self.assertEqual(data["active"], "payload-b")
            self.assertEqual(data["previous_good"], "payload-a")
            self.assertIsNone(data["rejected"])
            self.assertFalse((slot_root / "payload-c").exists())

    def test_versioned_smoke_can_probe_health_failure_and_restore_active_slot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            slot_root = root / "files" / "hermes-agent-slots"
            state = root / "files" / "hermes-agent.active.json"
            archive = root / "payload.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("bin/hermes", "payload")

            def manifest(payload_id: str) -> Path:
                path = root / f"{payload_id}.json"
                path.write_text(json.dumps({
                    "format": 2,
                    "payload_id": payload_id,
                    "placeholders": {"root": "@@ROOT@@", "prefix": "@@PREFIX@@"},
                    "rewrite": [], "symlinks": [], "executables": [],
                }), encoding="utf-8")
                return path

            def run(payload_id: str, *extra: str):
                return subprocess.run([
                    "python3", str(ROOT / "scripts/install_payload.py"),
                    "--zip", str(archive), "--manifest", str(manifest(payload_id)),
                    "--dest", str(slot_root / payload_id),
                    "--final-root", f"/files/hermes-agent-slots/{payload_id}",
                    "--slot-root", str(slot_root), "--state", str(state), *extra,
                ], capture_output=True, text=True)

            self.assertEqual(run("payload-good").returncode, 0)
            self.assertEqual(run("payload-probe", "--simulate-health-failure").returncode, 0)
            data = json.loads(state.read_text(encoding="utf-8"))
            self.assertEqual(data["active"], "payload-good")
            self.assertEqual(data["rejected"], "payload-probe")
            self.assertFalse(data["pending"])
            self.assertFalse((slot_root / "payload-probe").exists())

    def test_rejected_payload_id_cannot_be_reactivated(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            slot_root = root / "files" / "hermes-agent-slots"
            state = root / "files" / "hermes-agent.active.json"
            archive = root / "payload.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("bin/hermes", "payload")

            def manifest(payload_id: str) -> Path:
                path = root / f"{payload_id}.json"
                path.write_text(json.dumps({
                    "format": 2,
                    "payload_id": payload_id,
                    "placeholders": {"root": "@@ROOT@@", "prefix": "@@PREFIX@@"},
                    "rewrite": [], "symlinks": [], "executables": [],
                }), encoding="utf-8")
                return path

            def run(payload_id: str, *extra: str):
                return subprocess.run([
                    "python3", str(ROOT / "scripts/install_payload.py"),
                    "--zip", str(archive), "--manifest", str(manifest(payload_id)),
                    "--dest", str(slot_root / payload_id),
                    "--final-root", f"/files/hermes-agent-slots/{payload_id}",
                    "--slot-root", str(slot_root), "--state", str(state), *extra,
                ], capture_output=True, text=True)

            self.assertEqual(run("payload-good").returncode, 0)
            self.assertEqual(run("payload-probe", "--simulate-health-failure").returncode, 0)
            before = json.loads(state.read_text(encoding="utf-8"))
            retry = run("payload-probe")
            self.assertNotEqual(retry.returncode, 0)
            self.assertIn("rejected", retry.stderr + retry.stdout)
            self.assertEqual(json.loads(state.read_text(encoding="utf-8")), before)
            self.assertEqual(json.loads(state.read_text(encoding="utf-8"))["active"], "payload-good")
            self.assertFalse((slot_root / "payload-probe").exists())
            self.assertEqual(run("payload-probe-v2").returncode, 0)

    def test_partial_backup_cleanup_keeps_state_on_intact_active_slot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            slot_root = root / "files" / "hermes-agent-slots"
            state = root / "files" / "hermes-agent.active.json"

            def make_payload(payload_id: str, content: str) -> tuple[Path, Path]:
                archive = root / f"{payload_id}.zip"
                manifest = root / f"{payload_id}.json"
                with zipfile.ZipFile(archive, "w") as zf:
                    zf.writestr("bin/hermes", content)
                manifest.write_text(json.dumps({
                    "format": 2,
                    "payload_id": payload_id,
                    "placeholders": {"root": "@@ROOT@@", "prefix": "@@PREFIX@@"},
                    "rewrite": [], "symlinks": [], "executables": [],
                }), encoding="utf-8")
                return archive, manifest

            def invoke(payload_id: str, content: str) -> int:
                archive, manifest = make_payload(payload_id, content)
                argv = [
                    "install_payload.py", "--zip", str(archive), "--manifest", str(manifest),
                    "--dest", str(slot_root / payload_id),
                    "--final-root", f"/files/hermes-agent-slots/{payload_id}",
                    "--slot-root", str(slot_root), "--state", str(state),
                ]
                with patch.object(sys, "argv", argv):
                    return install_payload.main()

            self.assertEqual(invoke("payload-a", "old bytes"), 0)
            before = json.loads(state.read_text(encoding="utf-8"))
            original_remove_tree = install_payload.remove_tree
            touched = []

            def partially_delete_backup(path: Path) -> None:
                if path.name.startswith(".backup-"):
                    payload_file = path / "bin" / "hermes"
                    payload_file.unlink()
                    touched.append(path)
                    raise OSError("simulated partial backup cleanup failure")
                original_remove_tree(path)

            with patch.object(install_payload, "remove_tree", side_effect=partially_delete_backup):
                with self.assertRaisesRegex(OSError, "simulated partial backup cleanup failure"):
                    invoke("payload-a", "new bytes")

            self.assertEqual(len(touched), 1)
            after = json.loads(state.read_text(encoding="utf-8"))
            self.assertFalse(after["pending"])
            self.assertEqual(after["active"], "payload-a")
            self.assertEqual(after["previous_good"], before["previous_good"])
            self.assertEqual((slot_root / "payload-a" / "bin" / "hermes").read_bytes(), b"new bytes")
            receipts = list(slot_root.glob("*.receipt.json"))
            self.assertEqual(len(receipts), 1)
            receipt = json.loads(receipts[0].read_text(encoding="utf-8"))
            self.assertEqual(receipt["status"], "backup-cleanup-pending")
            self.assertEqual(receipt["payload_id"], "payload-a")

    def test_failed_retry_preserves_existing_active_and_previous_good_slots(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            slot_root = root / "files" / "hermes-agent-slots"
            state = root / "files" / "hermes-agent.active.json"

            def make_payload(payload_id: str, invalid: bool = False):
                archive = root / f"{payload_id}-{int(invalid)}.zip"
                manifest = root / f"{payload_id}-{int(invalid)}.json"
                with zipfile.ZipFile(archive, "w") as zf:
                    zf.writestr("../escape" if invalid else "bin/hermes", f"{payload_id}-bytes")
                manifest.write_text(json.dumps({
                    "format": 2,
                    "payload_id": payload_id,
                    "placeholders": {"root": "@@ROOT@@", "prefix": "@@PREFIX@@"},
                    "rewrite": [], "symlinks": [], "executables": [],
                }), encoding="utf-8")
                return archive, manifest

            def install(payload_id: str, invalid: bool = False):
                archive, manifest = make_payload(payload_id, invalid)
                return subprocess.run([
                    "python3", str(ROOT / "scripts/install_payload.py"),
                    "--zip", str(archive), "--manifest", str(manifest),
                    "--dest", str(slot_root / payload_id),
                    "--final-root", f"/files/hermes-agent-slots/{payload_id}",
                    "--slot-root", str(slot_root), "--state", str(state),
                ], capture_output=True, text=True)

            self.assertEqual(install("payload-a").returncode, 0)
            self.assertEqual(install("payload-b").returncode, 0)
            before = json.loads(state.read_text(encoding="utf-8"))
            active_bytes = (slot_root / "payload-b" / "bin" / "hermes").read_bytes()
            previous_bytes = (slot_root / "payload-a" / "bin" / "hermes").read_bytes()

            failed_active = install("payload-b", invalid=True)
            self.assertNotEqual(failed_active.returncode, 0)
            self.assertEqual(json.loads(state.read_text(encoding="utf-8")), before)
            self.assertEqual((slot_root / "payload-b" / "bin" / "hermes").read_bytes(), active_bytes)
            self.assertEqual((slot_root / "payload-a" / "bin" / "hermes").read_bytes(), previous_bytes)

            failed_previous = install("payload-a", invalid=True)
            self.assertNotEqual(failed_previous.returncode, 0)
            self.assertEqual(json.loads(state.read_text(encoding="utf-8")), before)
            self.assertEqual((slot_root / "payload-b" / "bin" / "hermes").read_bytes(), active_bytes)
            self.assertEqual((slot_root / "payload-a" / "bin" / "hermes").read_bytes(), previous_bytes)

            self.assertEqual(install("payload-b").returncode, 0)
            self.assertEqual(json.loads(state.read_text(encoding="utf-8"))["active"], "payload-b")
            self.assertEqual(json.loads(state.read_text(encoding="utf-8"))["previous_good"], "payload-a")
            self.assertEqual(install("payload-a").returncode, 0)
            final = json.loads(state.read_text(encoding="utf-8"))
            self.assertEqual(final["active"], "payload-a")
            self.assertEqual(final["previous_good"], "payload-b")
    def test_backup_cleanup_failure_rolls_back_state_and_preserves_all_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            slot_root = root / "files" / "hermes-agent-slots"
            state = root / "files" / "hermes-agent.active.json"

            def make_payload(payload_id: str, content: str | None = None):
                archive = root / f"{payload_id}.zip"
                manifest = root / f"{payload_id}.json"
                with zipfile.ZipFile(archive, "w") as zf:
                    zf.writestr("bin/hermes", content or payload_id)
                manifest.write_text(json.dumps({
                    "format": 2,
                    "payload_id": payload_id,
                    "placeholders": {"root": "@@ROOT@@", "prefix": "@@PREFIX@@"},
                    "rewrite": [], "symlinks": [], "executables": [],
                }), encoding="utf-8")
                return archive, manifest

            def run_install(payload_id: str):
                archive, manifest = make_payload(payload_id)
                return subprocess.run([
                    "python3", str(ROOT / "scripts/install_payload.py"),
                    "--zip", str(archive), "--manifest", str(manifest),
                    "--dest", str(slot_root / payload_id),
                    "--final-root", f"/files/hermes-agent-slots/{payload_id}",
                    "--slot-root", str(slot_root), "--state", str(state),
                ], capture_output=True, text=True)

            self.assertEqual(run_install("payload-old").returncode, 0)
            prior = json.loads(state.read_text(encoding="utf-8"))
            prior["rejected"] = "prior-rejected"
            prior["reused_previous_good"] = True
            state.write_text(json.dumps(prior, separators=(",", ":")) + "\n", encoding="utf-8")
            prior = json.loads(state.read_text(encoding="utf-8"))
            old_bytes = (slot_root / "payload-old" / "bin" / "hermes").read_bytes()
            archive, manifest = make_payload("payload-old", "replacement-bytes")

            original_remove_tree = install_payload.remove_tree

            def fail_backup_cleanup(path: Path) -> None:
                if path.name.startswith(".backup-"):
                    raise OSError("simulated helper backup cleanup failure")
                original_remove_tree(path)

            argv = [
                "install_payload.py", "--zip", str(archive), "--manifest", str(manifest),
                "--dest", str(slot_root / "payload-old"),
                "--final-root", "/files/hermes-agent-slots/payload-old",
                "--slot-root", str(slot_root), "--state", str(state),
            ]
            with patch.object(sys, "argv", argv), \
                    patch.object(install_payload, "remove_tree", side_effect=fail_backup_cleanup):
                with self.assertRaisesRegex(OSError, "simulated helper backup cleanup failure"):
                    install_payload.main()

            self.assertEqual(json.loads(state.read_text(encoding="utf-8")), prior)
            self.assertEqual((slot_root / "payload-old" / "bin" / "hermes").read_bytes(), old_bytes)
            self.assertEqual(
                {child.name for child in slot_root.iterdir()},
                {"payload-old"},
            )

    def test_health_rollback_of_retained_previous_good_preserves_its_slot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            slot_root = root / "files" / "hermes-agent-slots"
            state = root / "files" / "hermes-agent.active.json"

            def make_payload(payload_id: str):
                archive = root / f"{payload_id}.zip"
                manifest = root / f"{payload_id}.json"
                with zipfile.ZipFile(archive, "w") as zf:
                    zf.writestr("bin/hermes", payload_id)
                manifest.write_text(json.dumps({
                    "format": 2,
                    "payload_id": payload_id,
                    "placeholders": {"root": "@@ROOT@@", "prefix": "@@PREFIX@@"},
                    "rewrite": [], "symlinks": [], "executables": [],
                }), encoding="utf-8")
                return archive, manifest

            def run_install(payload_id: str, *extra: str):
                archive, manifest = make_payload(payload_id)
                return subprocess.run([
                    "python3", str(ROOT / "scripts/install_payload.py"),
                    "--zip", str(archive), "--manifest", str(manifest),
                    "--dest", str(slot_root / payload_id),
                    "--final-root", f"/files/hermes-agent-slots/{payload_id}",
                    "--slot-root", str(slot_root), "--state", str(state), *extra,
                ], capture_output=True, text=True)

            self.assertEqual(run_install("payload-a").returncode, 0)
            self.assertEqual(run_install("payload-b").returncode, 0)
            self.assertEqual(run_install("payload-a").returncode, 0)
            before = json.loads(state.read_text(encoding="utf-8"))
            self.assertEqual(before["active"], "payload-a")
            self.assertEqual(before["previous_good"], "payload-b")

            failed = run_install("payload-b", "--simulate-health-failure")
            self.assertEqual(failed.returncode, 0, failed.stderr)
            after = json.loads(state.read_text(encoding="utf-8"))
            self.assertEqual(after["active"], "payload-a")
            self.assertEqual(after["previous_good"], "payload-b")
            self.assertEqual(after["rejected"], "payload-b")
            self.assertFalse(after["reused_previous_good"])
            self.assertTrue((slot_root / "payload-b").is_dir())

    def test_retained_previous_good_survives_failed_rollback_state_commit(self):
        for publish_before_error in (False, True):
            with self.subTest(publish_before_error=publish_before_error), \
                    tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                slot_root = root / "files" / "hermes-agent-slots"
                state = root / "files" / "hermes-agent.active.json"

                def invoke(payload_id: str, content: str, *extra: str):
                    archive = root / f"{payload_id}.zip"
                    manifest = root / f"{payload_id}.json"
                    with zipfile.ZipFile(archive, "w") as zf:
                        zf.writestr("bin/hermes", content)
                    manifest.write_text(json.dumps({
                        "format": 2, "payload_id": payload_id,
                        "placeholders": {"root": "@@ROOT@@", "prefix": "@@PREFIX@@"},
                        "rewrite": [], "symlinks": [], "executables": [],
                    }), encoding="utf-8")
                    argv = [
                        "install_payload.py", "--zip", str(archive), "--manifest", str(manifest),
                        "--dest", str(slot_root / payload_id),
                        "--final-root", f"/files/hermes-agent-slots/{payload_id}",
                        "--slot-root", str(slot_root), "--state", str(state), *extra,
                    ]
                    with patch.object(sys, "argv", argv):
                        return install_payload.main()

                def slot_snapshot():
                    return {
                        path.relative_to(slot_root).as_posix():
                            ("directory", None) if path.is_dir() else ("file", path.read_bytes())
                        for path in slot_root.rglob("*")
                    }

                self.assertEqual(invoke("payload-a", "original previous-good bytes"), 0)
                self.assertEqual(invoke("payload-b", "original active bytes"), 0)
                before_state = state.read_bytes()
                before_slots = slot_snapshot()
                self.assertEqual(json.loads(before_state)["previous_good"], "payload-a")
                original_replace = install_payload.os.replace
                observations = []

                def fail_rollback_commit(source, destination):
                    if Path(destination) == state:
                        value = json.loads(Path(source).read_text(encoding="utf-8"))
                        if value.get("rejected") == "payload-a" and not value["pending"] and not observations:
                            observations.append((value, slot_snapshot()))
                            if publish_before_error:
                                original_replace(source, destination)
                            raise OSError("simulated rollback state commit failure")
                    return original_replace(source, destination)

                with patch.object(install_payload.os, "replace", side_effect=fail_rollback_commit):
                    with self.assertRaisesRegex(OSError, "simulated rollback state commit failure"):
                        invoke("payload-a", "failed replacement bytes", "--simulate-health-failure")

                # The fault is after the original previous-good tree has been
                # restored, not during extraction or pending-state activation.
                self.assertEqual(len(observations), 1)
                attempted_state, slots_at_commit = observations[0]
                self.assertEqual(attempted_state["active"], "payload-b")
                self.assertEqual(attempted_state["previous_good"], "payload-a")
                self.assertFalse(attempted_state["reused_previous_good"])
                self.assertEqual(slots_at_commit, before_slots)
                self.assertEqual(state.read_bytes(), before_state)
                self.assertEqual(slot_snapshot(), before_slots)
                self.assertEqual({child.name for child in slot_root.iterdir()}, {"payload-a", "payload-b"})


if __name__ == "__main__":
    unittest.main()
