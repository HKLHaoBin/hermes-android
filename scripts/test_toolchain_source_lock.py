"""Offline tests for the pure toolchain source-lock validator."""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from toolchain_source_lock import (
    SourceLockValidationError,
    dependency_names,
    validate_source_lock,
)


BASE_URL = "https://packages.example.invalid/termux-main/"


def make_lock() -> dict:
    return {
        "schema_version": "1",
        "repository": {
            "name": "termux-main",
            "base_url": BASE_URL,
            "suite": "stable",
            "component": "main",
            "architecture": "aarch64",
            "inrelease_url": BASE_URL + "dists/stable/InRelease",
            "packages_index_url": BASE_URL + "dists/stable/main/binary-aarch64/Packages.gz",
            "inrelease_sha256": "a" * 64,
            "inrelease_size": 123,
            "packages_index_sha256": "b" * 64,
            "packages_index_size": 456,
            "key_fingerprint": "C" * 40,
            "keyring_artifact": {
                "url": BASE_URL + "pool/main/t/termux-keyring/termux-keyring.deb",
                "filename": "termux-keyring.deb",
                "sha256": "d" * 64,
                "size": 789,
            },
        },
        "roots": ["bash"],
    }


def make_observed() -> dict:
    return {
        "repository": {
            "name": "termux-main",
            "base_url": BASE_URL,
            "suite": "stable",
            "component": "main",
            "architecture": "aarch64",
            "inrelease_url": BASE_URL + "dists/stable/InRelease",
            "packages_index_url": BASE_URL + "dists/stable/main/binary-aarch64/Packages.gz",
            "inrelease_sha256": "a" * 64,
            "inrelease_size": 123,
            "packages_index_sha256": "b" * 64,
            "packages_index_size": 456,
            "key_fingerprint": "c" * 40,
            "keyring_artifact": {
                "url": BASE_URL + "pool/main/t/termux-keyring/termux-keyring.deb",
                "filename": "termux-keyring.deb",
                "sha256": "d" * 64,
                "size": 789,
            },
            "signature_verified": True,
        },
        "packages": {
            "bash": {
                "name": "bash",
                "version": "5.3.0",
                "architecture": "aarch64",
                "filename": "pool/main/b/bash/bash_5.3.0_aarch64.deb",
                "url": BASE_URL + "pool/main/b/bash/bash_5.3.0_aarch64.deb",
                "size": 100,
                "sha256": "e" * 64,
                "depends": ["libfoo"],
            },
            "libfoo": {
                "name": "libfoo",
                "version": "1.0",
                "architecture": "aarch64",
                "filename": "pool/main/libf/libfoo/libfoo_1.0_aarch64.deb",
                "url": BASE_URL + "pool/main/libf/libfoo/libfoo_1.0_aarch64.deb",
                "size": 200,
                "sha256": "f" * 64,
                "depends": [],
            },
        },
    }


class SourceLockTests(unittest.TestCase):
    def test_valid_lock_returns_typed_closure(self):
        result = validate_source_lock(make_lock(), make_observed())
        self.assertTrue(result.valid)
        self.assertEqual(result.schema_version, "1")
        self.assertEqual(result.roots, ("bash",))
        self.assertEqual(result.closure, ("bash", "libfoo"))
        self.assertEqual(result.repository.name, "termux-main")
        self.assertEqual(result.packages[0].sha256, "e" * 64)

    def test_dependency_parser_is_deterministic_and_strips_constraints(self):
        self.assertEqual(
            dependency_names("libfoo (>= 1), bar | baz, qux:any"),
            ("libfoo", "bar", "qux"),
        )

    def test_empty_dependency_atoms_are_malformed_package_metadata(self):
        for value in ("bash,,", ",bash", "bash,", ["bash", ""]):
            with self.subTest(value=repr(value)):
                observed = make_observed()
                observed["packages"]["bash"]["depends"] = value
                with self.assertRaises(SourceLockValidationError) as raised:
                    validate_source_lock(make_lock(), observed)
                self.assertEqual(raised.exception.code, "malformed-package")
                self.assertEqual(raised.exception.path, "packages.bash.depends")

    def test_malformed_lock_rejects_boolean_schema_version(self):
        lock = make_lock()
        lock["schema_version"] = True
        with self.assertRaises(SourceLockValidationError) as raised:
            validate_source_lock(lock, make_observed())
        self.assertEqual(raised.exception.code, "malformed-lock")
        self.assertEqual(raised.exception.locked, "1")
        self.assertEqual(raised.exception.observed, True)
        self.assertEqual(raised.exception.path, "schema_version")

    def test_schema_version_rejects_numeric_float_boolean_and_other_values(self):
        for value in (1, 1.0, True, None, "1.0", "01", " 1", "1 "):
            with self.subTest(value=repr(value)):
                lock = make_lock()
                lock["schema_version"] = value
                with self.assertRaises(SourceLockValidationError) as raised:
                    validate_source_lock(lock, make_observed())
                self.assertEqual(raised.exception.code, "malformed-lock")
                self.assertEqual(raised.exception.locked, "1")
                self.assertEqual(raised.exception.observed, value)

    def test_signature_and_fingerprint_fail_closed(self):
        observed = make_observed()
        observed["repository"]["signature_verified"] = False
        with self.assertRaises(SourceLockValidationError) as raised:
            validate_source_lock(make_lock(), observed)
        self.assertEqual(raised.exception.code, "signature-unverified")

        observed = make_observed()
        observed["repository"]["key_fingerprint"] = "0" * 40
        with self.assertRaises(SourceLockValidationError) as raised:
            validate_source_lock(make_lock(), observed)
        self.assertEqual(raised.exception.code, "fingerprint-mismatch")
        self.assertEqual(raised.exception.locked, "C" * 40)
        self.assertEqual(raised.exception.observed, "0" * 40)

        observed = make_observed()
        observed["repository"]["key_fingerprint"] = "d" * 40
        with self.assertRaises(SourceLockValidationError) as raised:
            validate_source_lock(make_lock(), observed)
        self.assertEqual(raised.exception.observed, "d" * 40)

    def test_size_and_hash_mismatches_report_locked_and_observed(self):
        observed = make_observed()
        observed["repository"]["inrelease_size"] = 124
        with self.assertRaises(SourceLockValidationError) as raised:
            validate_source_lock(make_lock(), observed)
        self.assertEqual(raised.exception.code, "size-mismatch")
        self.assertEqual(raised.exception.locked, 123)
        self.assertEqual(raised.exception.observed, 124)

        observed = make_observed()
        observed["repository"]["packages_index_sha256"] = "0" * 64
        with self.assertRaises(SourceLockValidationError) as raised:
            validate_source_lock(make_lock(), observed)
        self.assertEqual(raised.exception.code, "hash-mismatch")
        self.assertEqual(raised.exception.locked, "b" * 64)
        self.assertEqual(raised.exception.observed, "0" * 64)

    def test_repository_identity_mismatch_is_not_normalized(self):
        observed = make_observed()
        observed["repository"]["suite"] = "stable "
        with self.assertRaises(SourceLockValidationError) as raised:
            validate_source_lock(make_lock(), observed)
        self.assertEqual(raised.exception.code, "repository-identity-mismatch")
        self.assertEqual(raised.exception.locked, "stable")
        self.assertEqual(raised.exception.observed, "stable ")

    def test_package_hash_and_size_are_validated(self):
        observed = make_observed()
        observed["packages"]["bash"]["sha256"] = "A" * 64
        with self.assertRaises(SourceLockValidationError) as raised:
            validate_source_lock(make_lock(), observed)
        self.assertEqual(raised.exception.code, "malformed-package")

        observed = make_observed()
        observed["packages"]["bash"]["size"] = True
        with self.assertRaises(SourceLockValidationError) as raised:
            validate_source_lock(make_lock(), observed)
        self.assertEqual(raised.exception.code, "malformed-package")

        observed = make_observed()
        observed["packages"]["bash"]["url"] = "http://packages.example.invalid/elsewhere"
        with self.assertRaises(SourceLockValidationError) as raised:
            validate_source_lock(make_lock(), observed)
        self.assertEqual(raised.exception.code, "malformed-package")

    def test_missing_dependency_and_cycle_are_distinct_errors(self):
        observed = make_observed()
        del observed["packages"]["libfoo"]
        with self.assertRaises(SourceLockValidationError) as raised:
            validate_source_lock(make_lock(), observed)
        self.assertEqual(raised.exception.code, "dependency-missing")
        self.assertEqual(raised.exception.observed, "libfoo")

        observed = make_observed()
        observed["packages"]["libfoo"]["depends"] = ["bash"]
        with self.assertRaises(SourceLockValidationError) as raised:
            validate_source_lock(make_lock(), observed)
        self.assertEqual(raised.exception.code, "dependency-cycle")
        self.assertEqual(raised.exception.observed, "bash")

    def test_diagnostics_are_stable_and_validation_does_not_replace_output(self):
        first = make_observed()
        second = make_observed()
        second["repository"] = dict(reversed(list(second["repository"].items())))
        first["repository"]["packages_index_size"] = 457
        second["repository"]["packages_index_size"] = 457
        with self.assertRaises(SourceLockValidationError) as first_error:
            validate_source_lock(make_lock(), first)
        with self.assertRaises(SourceLockValidationError) as second_error:
            validate_source_lock(make_lock(), second)
        self.assertEqual(str(first_error.exception), str(second_error.exception))

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "catalog.json"
            output.write_text("prior-output", encoding="utf-8")
            invalid = make_observed()
            invalid["repository"]["signature_verified"] = False
            with self.assertRaises(SourceLockValidationError):
                validate_source_lock(make_lock(), invalid)
            self.assertEqual(output.read_text(encoding="utf-8"), "prior-output")

    def test_inputs_are_not_mutated(self):
        lock = make_lock()
        observed = make_observed()
        lock_before = copy.deepcopy(lock)
        observed_before = copy.deepcopy(observed)
        validate_source_lock(lock, observed)
        self.assertEqual(lock, lock_before)
        self.assertEqual(observed, observed_before)
        json.dumps(lock)

    def test_malformed_urls_are_typed_failures(self):
        lock = make_lock()
        lock["repository"]["inrelease_url"] = "https://[broken"
        with self.assertRaises(SourceLockValidationError) as raised:
            validate_source_lock(lock, make_observed())
        self.assertEqual(raised.exception.code, "malformed-lock")

    def test_canonical_text_rejects_format_and_c1_controls(self):
        lock = make_lock()
        lock["repository"]["name"] = "termux\u200bmain"
        with self.assertRaises(SourceLockValidationError) as raised:
            validate_source_lock(lock, make_observed())
        self.assertEqual(raised.exception.code, "malformed-lock")

        lock = make_lock()
        lock["repository"]["name"] = "termux\u0085main"
        with self.assertRaises(SourceLockValidationError) as raised:
            validate_source_lock(lock, make_observed())
        self.assertEqual(raised.exception.code, "malformed-lock")

    def test_canonical_text_rejects_unicode_format_characters_and_accepts_ordinary_text(self):
        for marker in ("\u061c", "\u2060"):
            with self.subTest(marker=repr(marker)):
                lock = make_lock()
                lock["repository"]["name"] = f"termux{marker}main"
                with self.assertRaises(SourceLockValidationError) as raised:
                    validate_source_lock(lock, make_observed())
                self.assertEqual(raised.exception.code, "malformed-lock")
                self.assertEqual(raised.exception.path, "repository.name")

        lock = make_lock()
        observed = make_observed()
        lock["repository"]["name"] = "ordinary-text"
        observed["repository"]["name"] = "ordinary-text"
        result = validate_source_lock(lock, observed)
        self.assertTrue(result.valid)

        lock["repository"]["name"] = "termux\u0378main"
        observed["repository"]["name"] = "termux\u0378main"
        result = validate_source_lock(lock, observed)
        self.assertTrue(result.valid)

    def test_canonical_text_rejects_lone_surrogates_and_accepts_supplementary_scalar(self):
        for marker in ("\ud800", "\udfff"):
            with self.subTest(marker=repr(marker)):
                lock = make_lock()
                lock["repository"]["name"] = f"termux{marker}main"
                with self.assertRaises(SourceLockValidationError) as raised:
                    validate_source_lock(lock, make_observed())
                self.assertEqual(raised.exception.code, "malformed-lock")
                self.assertEqual(raised.exception.path, "repository.name")

        lock = make_lock()
        observed = make_observed()
        lock["repository"]["name"] = "termux\U0001f600main"
        observed["repository"]["name"] = "termux\U0001f600main"
        result = validate_source_lock(lock, observed)
        self.assertTrue(result.valid)

    def test_diagnostics_for_missing_nested_values_are_stable(self):
        observed = make_observed()
        del observed["repository"]["keyring_artifact"]["size"]
        with self.assertRaises(SourceLockValidationError) as raised:
            validate_source_lock(make_lock(), observed)
        self.assertNotIn("0x", str(raised.exception))

    def test_observed_keyring_values_are_type_checked(self):
        observed = make_observed()
        observed["repository"]["keyring_artifact"]["size"] = True
        with self.assertRaises(SourceLockValidationError) as raised:
            validate_source_lock(make_lock(), observed)
        self.assertEqual(raised.exception.code, "malformed-observation")

        observed = make_observed()
        observed["repository"]["keyring_artifact"]["sha256"] = "0" * 64
        with self.assertRaises(SourceLockValidationError) as raised:
            validate_source_lock(make_lock(), observed)
        self.assertEqual(raised.exception.code, "hash-mismatch")

    def test_non_text_package_keys_are_rejected_before_sorting(self):
        observed = make_observed()
        observed["packages"][1] = observed["packages"].pop("libfoo")
        with self.assertRaises(SourceLockValidationError) as raised:
            validate_source_lock(make_lock(), observed)
        self.assertEqual(raised.exception.code, "malformed-package")


if __name__ == "__main__":
    unittest.main()
