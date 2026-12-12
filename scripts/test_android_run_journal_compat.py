"""Focused Android run-journal archival compatibility checks.

The APK stages the pinned public WebUI and patches it at build time. These tests
therefore exercise the staged-source patch, not a copied or edited upstream
module. The filesystem fixture is synthetic and contains no user data.
"""
from __future__ import annotations

import importlib.util
import hashlib
import logging
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from android_runtime_fixes import patch_run_journal


ROOT = Path(__file__).resolve().parents[1]
PINNED_WEBUI = Path(os.environ.get("HERMES_WEBUI_SOURCE", ROOT / "build/pr15-static-inputs/webui"))
SOURCE = PINNED_WEBUI / "api/run_journal.py"
PINNED_RUN_JOURNAL_SHA256 = "80a1da9e222dbf61acaf9fdee72408a8826fcdcc7a27a24ee33f2002d74af14b"


class _DirFdFixtureOS:
    """Small dir_fd adapter for the synthetic fixture on Windows CI hosts."""

    def __init__(self, real_os, source_dir: Path, archive_dir: Path, source_fd: int, archive_fd: int):
        self._real_os = real_os
        self._source_dir = source_dir
        self._archive_dir = archive_dir
        self._source_fd = source_fd
        self._archive_fd = archive_fd
        for name in (
            "O_RDONLY", "O_WRONLY", "O_CREAT", "O_EXCL", "O_APPEND", "O_RDWR",
        ):
            setattr(self, name, getattr(real_os, name))

    def _resolve(self, name, dir_fd=None):
        if dir_fd == self._source_fd:
            return self._source_dir / name
        if dir_fd == self._archive_fd:
            return self._archive_dir / name
        return name

    def open(self, name, flags, mode=0o777, *, dir_fd=None):
        return self._real_os.open(self._resolve(name, dir_fd), flags, mode)

    def stat(self, name, *, dir_fd=None, follow_symlinks=True):
        return self._real_os.stat(self._resolve(name, dir_fd), follow_symlinks=follow_symlinks)

    def unlink(self, name, *, dir_fd=None):
        self._real_os.unlink(self._resolve(name, dir_fd))

    def fdopen(self, *args, **kwargs):
        return self._real_os.fdopen(*args, **kwargs)

    def fsync(self, fd):
        if fd in (self._source_fd, self._archive_fd):
            return None
        return self._real_os.fsync(fd)

    def close(self, fd):
        if fd in (self._source_fd, self._archive_fd):
            return None
        return self._real_os.close(fd)

    def getpid(self):
        return self._real_os.getpid()


class _MissingLinkOS(_DirFdFixtureOS):
    """Synthetic Android-like os module where os.link is absent."""

    def __getattr__(self, name):
        if name == "link":
            raise AttributeError(name)
        return getattr(self._real_os, name)


class AndroidRunJournalCompatibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not SOURCE.is_file():
            raise RuntimeError(f"Pinned WebUI source is required: {SOURCE}")
        actual = hashlib.sha256(SOURCE.read_bytes()).hexdigest()
        if actual != PINNED_RUN_JOURNAL_SHA256:
            raise RuntimeError(
                f"Unexpected pinned WebUI run_journal.py: {actual} (expected {PINNED_RUN_JOURNAL_SHA256})"
            )

    def stage(self, temp: str) -> Path:
        staged = Path(temp) / "webui/api/run_journal.py"
        staged.parent.mkdir(parents=True)
        shutil.copyfile(SOURCE, staged)
        patch_run_journal(Path(temp))
        return staged

    @staticmethod
    def load(path: Path):
        spec = importlib.util.spec_from_file_location("android_run_journal_fixture", path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_patch_targets_the_pinned_archive_publish_and_restore_boundaries(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as temp:
            path = self.stage(temp)
            text = path.read_text(encoding="utf-8")
            compile(text, str(path), "exec")
            self.assertIn('link = getattr(os, "link", None)', text)
            self.assertIn("atomic no-clobber publication unavailable", text)
            self.assertIn("_unlink_archive_entry(tmp_name, archive_fd)", text)
            archive_link = text.index(
                'link = getattr(os, "link", None)',
                text.index("def _archive_run_file_locked"),
            )
            archive_exists = text.index("except FileExistsError", archive_link)
            self.assertIn("return 0", text[archive_link:archive_exists])
            restore = text.index("def _restore_prune_claim")
            self.assertIn('link = getattr(os, "link", None)', text[restore:])
            self.assertNotIn(
                "os.replace(tmp_name, archive_path.name",
                text,
                "Android must not replace the existing archive as a fallback",
            )

    def test_missing_os_link_keeps_live_file_and_removes_only_verified_temp(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as temp:
            path = self.stage(temp)
            module = self.load(path)
            fixture = Path(temp)
            source_dir = fixture / "live"
            archive_dir = fixture / "archive"
            source_dir.mkdir()
            archive_dir.mkdir()
            source = source_dir / "run.jsonl"
            archive = archive_dir / "run.jsonl.gz"
            source_bytes = b"synthetic journal bytes\n"
            source.write_bytes(source_bytes)
            archive.write_bytes(b"already published archive")
            source_fd = 101
            archive_fd = 102
            expected = module._stat_signature(os.stat(source))
            module_os = _MissingLinkOS(os, source_dir, archive_dir, source_fd, archive_fd)
            original_os = module.os
            module.os = module_os
            logger = logging.getLogger(module.__name__)
            try:
                with self.assertLogs(logger, level="INFO") as captured:
                    archived_bytes = module._archive_run_file_locked(
                        source,
                        archive,
                        source_fd,
                        archive_fd,
                        expected,
                    )
            finally:
                module.os = original_os
            self.assertEqual(archived_bytes, 0)
            self.assertEqual(source.read_bytes(), source_bytes)
            self.assertEqual(archive.read_bytes(), b"already published archive")
            self.assertEqual([entry.name for entry in archive_dir.iterdir()], [archive.name])
            self.assertTrue(any("os.link unavailable" in line for line in captured.output))

    def test_missing_os_link_leaves_prune_claim_for_retry(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as temp:
            path = self.stage(temp)
            module = self.load(path)
            fixture = Path(temp)
            archive_dir = fixture / "archive"
            archive_dir.mkdir()
            canonical = archive_dir / "run.jsonl.gz"
            claim = archive_dir / ".run.jsonl.gz.prune-claim.123"
            canonical.write_bytes(b"new archive")
            claim.write_bytes(b"claimed archive")
            archive_fd = 102
            module_os = _MissingLinkOS(os, fixture / "live", archive_dir, 101, archive_fd)
            original_os = module.os
            module.os = module_os
            try:
                with self.assertLogs(logging.getLogger(module.__name__), level="INFO") as captured:
                    module._restore_prune_claim(claim.name, canonical.name, archive_fd)
            finally:
                module.os = original_os
            self.assertEqual(canonical.read_bytes(), b"new archive")
            self.assertEqual(claim.read_bytes(), b"claimed archive")
            self.assertTrue(any("restore deferred" in line for line in captured.output))

    def test_unsupported_os_link_leaves_prune_claim_for_retry(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as temp:
            path = self.stage(temp)
            module = self.load(path)
            fixture = Path(temp)
            archive_dir = fixture / "archive"
            archive_dir.mkdir()
            canonical = archive_dir / "run.jsonl.gz"
            claim = archive_dir / ".run.jsonl.gz.prune-claim.123"
            canonical.write_bytes(b"new archive")
            claim.write_bytes(b"claimed archive")
            archive_fd = 102

            class UnsupportedLinkOS(_DirFdFixtureOS):
                def link(self, *args, **kwargs):
                    raise NotImplementedError

            module_os = UnsupportedLinkOS(os, fixture / "live", archive_dir, 101, archive_fd)
            original_os = module.os
            module.os = module_os
            try:
                with self.assertLogs(logging.getLogger(module.__name__), level="INFO") as captured:
                    module._restore_prune_claim(claim.name, canonical.name, archive_fd)
            finally:
                module.os = original_os
            self.assertEqual(canonical.read_bytes(), b"new archive")
            self.assertEqual(claim.read_bytes(), b"claimed archive")
            self.assertTrue(any("os.link unsupported" in line for line in captured.output))

    def test_successful_os_link_does_not_swallow_unsupported_claim_cleanup(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as temp:
            path = self.stage(temp)
            module = self.load(path)
            fixture = Path(temp)
            archive_dir = fixture / "archive"
            archive_dir.mkdir()
            archive_fd = 102

            for cleanup_error in (AttributeError, NotImplementedError):
                with self.subTest(cleanup_error=cleanup_error.__name__):
                    stem = f"run-{cleanup_error.__name__}"
                    canonical = archive_dir / f"{stem}.jsonl.gz"
                    claim = archive_dir / f".{stem}.jsonl.gz.prune-claim.123"
                    claim_bytes = b"claimed archive"
                    claim.write_bytes(claim_bytes)

                    class LinkSucceedsCleanupFailsOS(_DirFdFixtureOS):
                        def link(self, source, destination, **kwargs):
                            self._real_os.link(
                                self._resolve(source, kwargs["src_dir_fd"]),
                                self._resolve(destination, kwargs["dst_dir_fd"]),
                            )

                        def unlink(self, name, *, dir_fd=None):
                            raise cleanup_error("synthetic claim cleanup failure")

                    module_os = LinkSucceedsCleanupFailsOS(
                        os, fixture / "live", archive_dir, 101, archive_fd,
                    )
                    original_os = module.os
                    module.os = module_os
                    try:
                        with self.assertRaises(cleanup_error):
                            module._restore_prune_claim(claim.name, canonical.name, archive_fd)
                    finally:
                        module.os = original_os

                    self.assertEqual(canonical.read_bytes(), claim_bytes)
                    self.assertEqual(claim.read_bytes(), claim_bytes)

    def test_os_link_not_implemented_keeps_live_file_and_existing_archive(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as temp:
            path = self.stage(temp)
            module = self.load(path)
            fixture = Path(temp)
            source_dir = fixture / "live"
            archive_dir = fixture / "archive"
            source_dir.mkdir()
            archive_dir.mkdir()
            source = source_dir / "run.jsonl"
            archive = archive_dir / "run.jsonl.gz"
            source_bytes = b"synthetic journal bytes\n"
            source.write_bytes(source_bytes)
            archive.write_bytes(b"already published archive")
            source_fd = 101
            archive_fd = 102
            expected = module._stat_signature(os.stat(source))

            class UnsupportedLinkOS(_DirFdFixtureOS):
                def link(self, *args, **kwargs):
                    raise NotImplementedError

            module_os = UnsupportedLinkOS(os, source_dir, archive_dir, source_fd, archive_fd)
            original_os = module.os
            module.os = module_os
            try:
                with self.assertLogs(logging.getLogger(module.__name__), level="INFO") as captured:
                    archived_bytes = module._archive_run_file_locked(
                        source, archive, source_fd, archive_fd, expected,
                    )
            finally:
                module.os = original_os
            self.assertEqual(archived_bytes, 0)
            self.assertEqual(source.read_bytes(), source_bytes)
            self.assertEqual(archive.read_bytes(), b"already published archive")
            self.assertTrue(any("os.link unsupported" in line for line in captured.output))


if __name__ == "__main__":
    unittest.main()
