"""Offline tests for the signed Termux ARM64 catalog builder."""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fetch_termux_catalog import (
    CatalogBuildError,
    _verify_bytes,
    build_catalog,
    dependency_names,
    parse_packages,
    resolve_dependency_closure,
    unconditional_names,
    validate_source_lock,
    verify_source,
)

PACKAGES = """\
Package: bash
Version: 5.3.20
Architecture: aarch64
Filename: pool/main/b/bash/bash_5.3.20_aarch64.deb
Size: 100
Installed-Size: 300
SHA256: {bash_hash}
Depends: libandroid-support, termux-tools\n
Package: libandroid-support
Version: 29-1
Architecture: aarch64
Filename: pool/main/liba/libandroid-support/libandroid-support_29-1_aarch64.deb
Size: 50
Installed-Size: 120
SHA256: {lib_hash}\n
Package: termux-tools
Version: 1.0
Architecture: aarch64
Filename: pool/main/t/termux-tools/termux-tools_1.0_aarch64.deb
Size: 80
Installed-Size: 180
SHA256: {tools_hash}
Depends: libandroid-support\n
"""


class TermuxCatalogTests(unittest.TestCase):
    def setUp(self):
        self.hashes = {
            "bash": "1" * 64,
            "lib": "2" * 64,
            "tools": "3" * 64,
        }
        self.packages = parse_packages(PACKAGES.format(
            bash_hash=self.hashes["bash"],
            lib_hash=self.hashes["lib"],
            tools_hash=self.hashes["tools"],
        ))
        self.lock = {
            "schema_version": 1,
            "repository": {
                "name": "termux-main",
                "base_url": "https://packages.termux.dev/apt/termux-main/",
                "suite": "stable",
                "component": "main",
                "architecture": "aarch64",
                "inrelease_sha256": "a" * 64,
                "packages_index_sha256": "b" * 64,
                "key_fingerprint": "c" * 40,
            },
            "roots": ["bash"],
        }

    def test_dependency_parser_strips_versions_and_alternatives(self):
        self.assertEqual(
            dependency_names("libfoo (>= 1), bar | baz, qux:any"),
            ["libfoo", "bar", "qux"],
        )

    def test_conflict_parser_does_not_turn_versioned_conflicts_into_unconditional_blocks(self):
        self.assertEqual(unconditional_names("foo (<< 3), bar"), ["bar"])

    def test_closure_is_deterministic_and_rejects_missing_dependency(self):
        closure = resolve_dependency_closure(self.packages, ["bash"])
        self.assertEqual(closure, ["bash", "libandroid-support", "termux-tools"])
        with self.assertRaisesRegex(CatalogBuildError, "missing"):
            resolve_dependency_closure(self.packages, ["missing"])

    def test_source_lock_requires_verified_signature_and_exact_digests(self):
        validate_source_lock(self.lock, self.lock["repository"] | {"signature_verified": True})
        with self.assertRaisesRegex(CatalogBuildError, "signature"):
            validate_source_lock(self.lock, self.lock["repository"] | {"signature_verified": False})
        bad = dict(self.lock["repository"], packages_index_sha256="0" * 64)
        with self.assertRaisesRegex(CatalogBuildError, "Packages"):
            validate_source_lock(self.lock, bad | {"signature_verified": True})

    def test_source_mismatch_diagnostic_reports_locked_and_observed_values(self):
        with self.assertRaises(CatalogBuildError) as raised:
            _verify_bytes(
                "InRelease",
                b"live-bytes",
                "a" * 64,
                len(b"live-bytes"),
                "https://example.invalid/InRelease",
            )
        self.assertIn("locked=aaaaaaaa", str(raised.exception))
        self.assertIn("observed=", str(raised.exception))
        self.assertIn("https://example.invalid/InRelease", str(raised.exception))

    def test_unavailable_live_snapshot_is_documented_and_lock_remains_fail_closed(self):
        root = Path(__file__).resolve().parents[1]
        blocker = (root / "docs/termux-catalog-blocker.md").read_text(encoding="utf-8")
        lock = json.loads((root / "toolchain/termux-catalog.lock.json").read_text(encoding="utf-8"))
        self.assertIn("fail-closed", blocker)
        self.assertIn("HTTP 404", blocker)
        self.assertIn("libffi_3.8.1_aarch64.deb", blocker)
        self.assertIn("game-music-emu_0.6.5_aarch64.deb", blocker)
        self.assertEqual(lock["repository"]["inrelease_sha256"], "d8493ce8d4d7212718dbbfffecd9069561397a9f804245fdecd2f75961df5198")
        self.assertEqual(lock["repository"]["packages_index_sha256"], "b4aaef0793c95ceec55c043495e4f4fcf25a8aaa86ddd2cef6a8bf8eaba70c42")

    def test_build_catalog_records_signature_source_and_exact_artifacts(self):
        source = self.lock["repository"] | {
            "signature_verified": True,
            "inrelease_sha256": self.lock["repository"]["inrelease_sha256"],
            "packages_index_sha256": self.lock["repository"]["packages_index_sha256"],
        }
        catalog = build_catalog(self.packages, source, self.lock["roots"])
        self.assertEqual(catalog["schema_version"], 1)
        self.assertEqual(catalog["target"]["abi"], "arm64-v8a")
        self.assertEqual(catalog["repository"]["signature"]["status"], "verified")
        names = [item["name"] for item in catalog["packages"]]
        self.assertEqual(names, ["bash", "libandroid-support", "termux-tools"])
        bash = catalog["packages"][0]
        self.assertEqual(bash["artifact"]["sha256"], self.hashes["bash"])
        self.assertEqual(bash["artifact"]["size"], 100)
        self.assertEqual(bash["install_bytes"], 300 * 1024)
        json.dumps(catalog)

    def _signature_fixture(self):
        primary = "C" * 40
        subkey = "D" * 40
        other = "E" * 40
        packages_data = b"Package: bash\n"
        packages_gz = gzip.compress(packages_data)
        packages_hash = hashlib.sha256(packages_gz).hexdigest()
        inrelease = (
            f"SHA256:\n {packages_hash}  {len(packages_gz)}  main/binary-aarch64/Packages.gz\n"
        ).encode("ascii")
        keyring_deb = b"keyring-bytes"
        repository = dict(self.lock["repository"])
        repository.update({
            "inrelease_url": "https://packages.invalid/InRelease",
            "packages_index_url": "https://packages.invalid/Packages.gz",
            "inrelease_sha256": hashlib.sha256(inrelease).hexdigest(),
            "inrelease_size": len(inrelease),
            "packages_index_sha256": packages_hash,
            "packages_index_size": len(packages_gz),
            "key_fingerprint": primary,
            "keyring_artifact": {
                "url": "https://packages.invalid/keyring.deb",
                "filename": "keyring.deb",
                "sha256": hashlib.sha256(keyring_deb).hexdigest(),
                "size": len(keyring_deb),
            },
        })
        lock = dict(self.lock, repository=repository)
        keyring_listing = "\n".join([
            "pub:::::::::",
            f"fpr:::::::::{primary}:",
            "sub:::::::::",
            f"fpr:::::::::{subkey}:",
            "pub:::::::::",
            f"fpr:::::::::{other}:",
            "",
        ])
        return lock, inrelease, packages_gz, keyring_deb, keyring_listing, primary, subkey, other

    def test_verify_source_requires_the_exact_pinned_signer(self):
        lock, inrelease, packages_gz, keyring_deb, keyring_listing, primary, subkey, other = self._signature_fixture()

        def fetch(url):
            return {
                lock["repository"]["inrelease_url"]: inrelease,
                lock["repository"]["packages_index_url"]: packages_gz,
                lock["repository"]["keyring_artifact"]["url"]: keyring_deb,
            }[url]

        def verify_with(signer):
            with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as directory:
                with patch("fetch_termux_catalog._fetch", side_effect=fetch), patch(
                    "fetch_termux_catalog._extract_termux_keyring",
                    return_value=Path(directory) / "termux-autobuilds.gpg",
                ), patch(
                    "fetch_termux_catalog.subprocess.run",
                    side_effect=[
                        SimpleNamespace(stdout=keyring_listing),
                        SimpleNamespace(stdout=f"[GNUPG:] VALIDSIG {signer}\n"),
                    ],
                ) as run:
                    result = verify_source(lock, Path(directory), "gpgv", "gpg")
                    self.assertIn("--status-fd", run.call_args_list[1].args[0])
                    return result

        self.assertEqual(verify_with(subkey)[1], b"Package: bash\n")
        with self.assertRaisesRegex(CatalogBuildError, "exact locked key"):
            verify_with(other)
        self.assertNotEqual(primary, subkey)


if __name__ == "__main__":
    unittest.main()
