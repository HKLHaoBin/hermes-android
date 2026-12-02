"""Contract and transaction tests for the Android app-private tool store."""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import struct
import tarfile
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from android_toolchain import (
    TERMUX_PREFIX,
    Catalog,
    CatalogError,
    HostFacts,
    PreflightError,
    ToolchainStore,
    TransactionError,
    _probe_executable,
)
from fetch_toolchain_artifacts import ArtifactFetchError, _fetch, main as fetch_main, storage_filename


class AndroidToolchainTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR"))
        self.root = Path(self.temp.name)
        self.user = self.root / "home"
        self.user.mkdir()
        self.user_state = self.user / "profile.json"
        self.user_state.write_text('{"keep": true}\n', encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def archive(self, name: str, version: str, body: str = "ok") -> tuple[Path, str, int]:
        path = self.root / f"{name}-{version}.zip"
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("bin/" + name, f"#!/system/bin/sh\necho {body}\n")
            archive.writestr("share/" + name + ".txt", body)
        data = path.read_bytes()
        return path, hashlib.sha256(data).hexdigest(), len(data)

    @staticmethod
    def elf_with_runpath(runpath: bytes, extra: bytes = b"") -> bytes:
        phoff = 64
        phentsize = 56
        phnum = 2
        dynamic_offset = 0x100
        string_offset = 0x200
        strings = b"\0" + runpath + b"\0libfoo.so\0" + extra + b"\0"
        dynamic = b"".join([
            struct.pack("<qQ", 5, string_offset),
            struct.pack("<qQ", 10, len(strings)),
            struct.pack("<qQ", 29, 1),
            struct.pack("<qQ", 1, 1),
            struct.pack("<qQ", 0, 0),
        ])
        total = string_offset + len(strings)
        header = bytearray(64)
        header[:16] = b"\x7fELF" + bytes([2, 1, 1, 0]) + b"\0" * 8
        struct.pack_into("<HHIQQQIHHHHHH", header, 16, 3, 183, 1, 0, phoff, 0, 0, 64, phentsize, phnum, 0, 0, 0)
        load = struct.pack("<IIQQQQQQ", 1, 6, 0, 0, 0, total, total, 0x1000)
        dynamic_header = struct.pack("<IIQQQQQQ", 2, 6, dynamic_offset, dynamic_offset, dynamic_offset, len(dynamic), len(dynamic), 8)
        data = bytearray(total)
        data[:64] = header
        data[phoff:phoff + 56] = load
        data[phoff + 56:phoff + 112] = dynamic_header
        data[dynamic_offset:dynamic_offset + len(dynamic)] = dynamic
        data[string_offset:string_offset + len(strings)] = strings
        return bytes(data)

    class Response:
        def __init__(self, data: bytes, url: str):
            self.stream = __import__("io").BytesIO(data)
            self.url = url

        def __enter__(self):
            return self

        def __exit__(self, *_):
            self.stream.close()

        def geturl(self):
            return self.url

        def read(self, size=-1):
            return self.stream.read(size)

    def catalog(self, tool_artifacts: dict[str, tuple[str, int]], *, tool_version="1.0.0") -> Catalog:
        packages = [
            {
                "name": "libfoo",
                "version": "1.0.0",
                "architecture": "aarch64",
                "min_sdk": 24,
                "dependencies": [],
                "source": {"package": "libfoo", "homepage": "https://packages.invalid/libfoo"},
                "license": "MIT",
                "entrypoints": [],
                "exports": {"path": ["lib"], "ld_library_path": ["lib"]},
                "install_bytes": 80,
                "artifact": {
                    "url": "https://packages.invalid/libfoo_1.0.0.zip",
                    "filename": "libfoo_1.0.0.zip",
                    "sha256": tool_artifacts["libfoo"][0],
                    "size": tool_artifacts["libfoo"][1],
                },
            },
            {
                "name": "tool",
                "version": tool_version,
                "architecture": "aarch64",
                "min_sdk": 24,
                "dependencies": ["libfoo"],
                "source": {"package": "tool", "homepage": "https://packages.invalid/tool"},
                "license": "MIT",
                "entrypoints": ["bin/tool"],
                "exports": {"path": ["bin"], "ld_library_path": ["lib"]},
                "install_bytes": 120,
                "artifact": {
                    "url": f"https://packages.invalid/tool_{tool_version}.zip",
                    "filename": f"tool_{tool_version}.zip",
                    "sha256": tool_artifacts["tool"][0],
                    "size": tool_artifacts["tool"][1],
                },
            },
        ]
        return Catalog.from_dict({
            "schema_version": 1,
            "catalog_id": "test-catalog",
            "target": {
                "triple": "linux-arm64-bionic",
                "abi": "arm64-v8a",
                "min_sdk": 24,
                "libc": "bionic",
            },
            "repository": {
                "name": "termux-main",
                "base_url": "https://packages.invalid/",
                "suite": "stable",
                "component": "main",
                "architecture": "aarch64",
                "inrelease_sha256": "a" * 64,
                "inrelease_size": 1,
                "packages_index_sha256": "b" * 64,
                "packages_index_size": 1,
                "key_fingerprint": "c" * 40,
                "keyring_artifact": {
                    "url": "https://packages.invalid/keyring.deb",
                    "filename": "keyring.deb",
                    "sha256": "d" * 64,
                    "size": 1,
                },
                "signature": {
                    "type": "openpgp-inrelease",
                    "status": "verified",
                    "verified_by": "gpgv",
                },
            },
            "packages": packages,
        })

    def single_package_catalog(self, name: str, artifact_hash: str, artifact_size: int, entrypoint: str) -> Catalog:
        base = self.catalog({"libfoo": ("a" * 64, 1), "tool": ("b" * 64, 1)}).to_dict()
        base["catalog_id"] = f"test-{name}"
        base["packages"] = [{
            "name": name,
            "version": "1.0.0",
            "architecture": "aarch64",
            "min_sdk": 24,
            "dependencies": [],
            "conflicts": [],
            "source": {"package": name, "homepage": f"https://packages.invalid/{name}"},
            "license": "MIT",
            "entrypoints": [entrypoint],
            "exports": {"path": ["lib"], "ld_library_path": ["lib"]},
            "install_bytes": 128,
            "artifact": {
                "url": f"https://packages.invalid/{name}_1.0.0.zip",
                "filename": f"{name}_1.0.0.zip",
                "sha256": artifact_hash,
                "size": artifact_size,
            },
        }]
        return Catalog.from_dict(base)

    @staticmethod
    def materialize_selection_entry(store: ToolchainStore, name: str, entry: Path) -> None:
        spec = store.catalog.package(name)
        entry.mkdir(parents=True, exist_ok=True)
        for relative in spec.entrypoints:
            path = entry / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("#!/system/bin/sh\\n", encoding="utf-8")
            if os.name != "nt":
                path.chmod(path.stat().st_mode | 0o100)
        store._write_manifest(spec, entry)

    def host(self, free_bytes=100_000_000) -> HostFacts:
        return HostFacts(
            abi="arm64-v8a",
            api=35,
            libc="bionic",
            root=self.root / "tools",
            free_bytes=free_bytes,
            exec_probe=True,
        )

    def test_catalog_rejects_unsigned_or_wrong_target(self):
        _lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        doc = catalog.to_dict()
        doc["repository"]["signature"]["status"] = "missing"
        with self.assertRaisesRegex(CatalogError, "signature"):
            Catalog.from_dict(doc)

        doc = catalog.to_dict()
        doc["target"]["abi"] = "armeabi-v7a"
        with self.assertRaisesRegex(CatalogError, "ABI"):
            Catalog.from_dict(doc)

        doc = catalog.to_dict()
        doc["packages"][0]["artifact"]["url"] = "https://packages.invalid.evil/libfoo_1.0.0.zip"
        with self.assertRaisesRegex(CatalogError, "outside"):
            Catalog.from_dict(doc)

        doc = catalog.to_dict()
        doc["packages"][0].pop("source")
        with self.assertRaisesRegex(CatalogError, "source"):
            Catalog.from_dict(doc)

        doc = catalog.to_dict()
        doc["repository"].pop("keyring_artifact")
        with self.assertRaisesRegex(CatalogError, "keyring"):
            Catalog.from_dict(doc)

    def test_catalog_artifact_url_is_canonical_and_traversal_free(self):
        _lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        valid = catalog.to_dict()
        valid["packages"][0]["artifact"]["url"] = "https://packages.invalid/pool/main/libfoo_1.0.0.zip"
        self.assertEqual(Catalog.from_dict(valid).package("libfoo").artifact.filename, "libfoo_1.0.0.zip")
        invalid_urls = (
            "https://packages.invalid/../libfoo_1.0.0.zip",
            "https://packages.invalid/%2e%2e/libfoo_1.0.0.zip",
            "https://packages.invalid/libfoo_1.0.0.zip?download=1",
            "https://packages.invalid/libfoo_1.0.0.zip#fragment",
            "https://packages.invalid/..\\libfoo_1.0.0.zip",
        )
        for invalid_url in invalid_urls:
            doc = catalog.to_dict()
            doc["packages"][0]["artifact"]["url"] = invalid_url
            with self.assertRaisesRegex(CatalogError, "locked repository|traversal|separator"):
                Catalog.from_dict(doc)

    def test_artifact_fetch_main_validates_catalog_before_network(self):
        _lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        doc = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        }).to_dict()
        doc["packages"][0]["artifact"]["url"] = "https://packages.invalid/../libfoo_1.0.0.zip"
        catalog_path = self.root / "catalog.json"
        catalog_path.write_text(json.dumps(doc), encoding="utf-8")
        with patch("fetch_toolchain_artifacts._fetch") as fetch:
            result = fetch_main([
                "--catalog", str(catalog_path),
                "--out", str(self.root / "artifacts"),
                "libfoo",
            ])
        self.assertEqual(result, 2)

    def test_artifact_fetch_rejects_linked_existing_destinations(self):
        _archive, digest, size = self.archive("libfoo", "1.0.0")
        doc = self.single_package_catalog("libfoo", digest, size, "bin/libfoo").to_dict()
        catalog_path = self.root / "catalog.json"
        catalog_path.write_text(json.dumps(doc), encoding="utf-8")
        output = self.root / "artifacts"
        output.mkdir()
        destination = output / doc["packages"][0]["artifact"]["filename"]
        outside = self.root / "outside-artifact"
        outside.write_bytes(b"not-locked")
        linked = []
        try:
            destination.symlink_to(outside)
            linked.append("symlink")
        except OSError:
            pass
        if linked:
            with patch("fetch_toolchain_artifacts._fetch") as fetch:
                self.assertEqual(fetch_main(["--catalog", str(catalog_path), "--out", str(output), "libfoo"]), 2)
                fetch.assert_not_called()
            destination.unlink()
        try:
            os.link(outside, destination)
        except OSError as exc:
            if not linked:
                self.skipTest(f"artifact link test unavailable: {exc}")
            return
        with patch("fetch_toolchain_artifacts._fetch") as fetch:
            self.assertEqual(fetch_main(["--catalog", str(catalog_path), "--out", str(output), "libfoo"]), 2)
            fetch.assert_not_called()

    def test_preflight_rejects_abi_dependency_and_space_before_write(self):
        _lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        with self.assertRaisesRegex(PreflightError, "ABI"):
            store.preflight("tool", self.host(), abi="armeabi-v7a")
        with self.assertRaisesRegex(PreflightError, "dependency"):
            store.preflight("tool", self.host())
        with self.assertRaisesRegex(PreflightError, "space"):
            store.preflight("libfoo", self.host(free_bytes=1))
        self.assertTrue((self.root / "tools" / ".transaction.lock").is_file())

    def test_executable_probe_writes_real_posix_script_newlines(self):
        module = __import__("android_toolchain")
        captured: dict[str, bytes] = {}

        def run_probe(command, **_kwargs):
            captured["payload"] = Path(command[0]).read_bytes()
            return type("Result", (), {"returncode": 0})()

        executable_bit = module.stat.S_IRUSR
        with patch("android_toolchain._probe_is_windows", return_value=False), patch.object(
            module.stat, "S_IXUSR", executable_bit
        ), patch(
            "android_toolchain.subprocess.run", side_effect=run_probe
        ):
            self.assertTrue(_probe_executable(self.root / "probe-root"))

        self.assertEqual(
            captured["payload"].split(bytes((10,)), 1)[1],
            b"exit 0" + bytes((10,)),
        )
        self.assertNotIn(bytes((92, 110)), captured["payload"])

    def test_windows_executable_probe_writes_real_crlf_script(self):
        captured: dict[str, bytes] = {}

        def run_probe(command, **_kwargs):
            captured["payload"] = Path(command[-1]).read_bytes()
            return type("Result", (), {"returncode": 0})()

        with patch("android_toolchain._probe_is_windows", return_value=True), patch(
            "android_toolchain.subprocess.run", side_effect=run_probe
        ):
            self.assertTrue(_probe_executable(self.root / "windows-probe-root"))

        newline = bytes((13, 10))
        self.assertEqual(captured["payload"], b"@echo off" + newline + b"exit /b 0" + newline)

    def test_archive_output_rejects_hard_link_before_truncating_external_target(self):
        module = __import__("android_toolchain")
        destination = self.root / "staging"
        destination.mkdir()
        outside = self.root / "outside-owner.bin"
        outside.write_bytes(b"must remain intact")
        target = destination / "member.bin"
        try:
            os.link(outside, target)
        except OSError as exc:
            self.skipTest(f"hard-link test unavailable: {exc}")

        with self.assertRaisesRegex(TransactionError, "hard link"):
            module.ToolchainStore._open_archive_output(target)
        self.assertEqual(outside.read_bytes(), b"must remain intact")

    def test_committed_history_prevents_generation_reuse_after_alias_recovery(self):
        archive, digest, size = self.archive("gawk", "1.0.0")
        catalog = self.single_package_catalog("gawk", digest, size, "bin/gawk")
        store = ToolchainStore(self.root / "tools", catalog)
        try:
            first = store.install("gawk", archive, self.host())["active"]["gawk"]["entry"]
            generations = {first}
            for _ in range(4):
                generations.add(store.install("gawk", archive, self.host())["active"]["gawk"]["entry"])
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")

        state = json.loads((self.root / "tools" / "state.json").read_text(encoding="utf-8"))
        self.assertIn(first, json.dumps(state.get("history", []), sort_keys=True))
        self.assertGreaterEqual(len(generations), 5)
        self.assertTrue((self.root / "tools" / first).is_dir())
        historical_alias = self.root / ".t" / store._resource_alias_name("gawk", self.root / "tools" / first)
        self.assertTrue(historical_alias.is_symlink())
        self.assertEqual(historical_alias.resolve(), (self.root / "tools" / first).resolve())

    def test_consumer_lease_keeps_generation_reserved_during_recovery(self):
        archive, digest, size = self.archive("gawk", "1.0.0")
        catalog = self.single_package_catalog("gawk", digest, size, "bin/gawk")
        store = ToolchainStore(self.root / "tools", catalog)
        try:
            first = store.install("gawk", archive, self.host())["active"]["gawk"]["entry"]
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")
        state_path = self.root / "tools" / "state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["leases"] = {"consumer-1": {"entry": first, "kind": "runtime"}}
        state_path.write_text(json.dumps(state), encoding="utf-8")

        generations = {first}
        try:
            for _ in range(4):
                generations.add(store.install("gawk", archive, self.host())["active"]["gawk"]["entry"])
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")

        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["leases"]["consumer-1"]["entry"], first)
        self.assertGreaterEqual(len(generations), 5)
        self.assertTrue((self.root / "tools" / first).is_dir())

    def test_alias_assignment_survives_alias_loss_and_recovery(self):
        archive, digest, size = self.archive("gawk", "1.0.0")
        catalog = self.single_package_catalog("gawk", digest, size, "bin/gawk")
        store = ToolchainStore(self.root / "tools", catalog)
        try:
            first = store.install("gawk", archive, self.host())["active"]["gawk"]["entry"]
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")
        state_path = self.root / "tools" / "state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        assignments = state.get("resource_aliases", {})
        alias = next(name for name, entry in assignments.items() if entry == first)
        state["history"] = [{"entry": first, "version": "1.0.0"}]
        state["leases"] = {"consumer-1": {"entry": first, "kind": "runtime"}}
        state_path.write_text(json.dumps(state), encoding="utf-8")
        alias_path = self.root / ".t" / alias
        self.assertTrue(alias_path.is_symlink())
        alias_path.unlink()
        recovered = store._state()
        self.assertTrue((self.root / ".t" / alias).is_symlink())
        self.assertEqual(recovered["resource_aliases"][alias], first)
        self.assertEqual(recovered["leases"]["consumer-1"]["entry"], first)

    def test_persisted_resource_aliases_reject_traversal_and_malformed_generations(self):
        archive, digest, size = self.archive("gawk", "1.0.0")
        catalog = self.single_package_catalog("gawk", digest, size, "bin/gawk")
        store = ToolchainStore(self.root / "tools", catalog)
        store.install("gawk", archive, self.host())
        state_path = self.root / "tools" / "state.json"
        original = json.loads(state_path.read_text(encoding="utf-8"))
        for alias, entry in (
            ("gawk@12xz", "entries/gawk/1.0.0"),
            ("gawk@1234", "entries/../../outside"),
            ("gawk@1234", str((self.root / "outside").resolve())),
        ):
            state = json.loads(json.dumps(original))
            state["resource_aliases"] = {alias: entry}
            state_path.write_text(json.dumps(state), encoding="utf-8")
            with self.assertRaisesRegex(TransactionError, "persisted resource alias"):
                store._state()
            self.assertFalse((self.root / ".t" / alias).exists())
        state_path.write_text(json.dumps(original), encoding="utf-8")

    def test_linked_state_cannot_reconcile_or_delete_internal_entries(self):
        archive, digest, size = self.archive("gawk", "1.0.0")
        catalog = self.single_package_catalog("gawk", digest, size, "bin/gawk")
        store = ToolchainStore(self.root / "tools", catalog)
        store.install("gawk", archive, self.host())
        entry = self.root / "tools" / "entries" / "gawk" / "1.0.0"
        state_path = self.root / "tools" / "state.json"
        outside_state = self.root / "outside-state.json"
        outside_state.write_text(json.dumps({
            "schema_version": 1,
            "catalog_id": catalog.catalog_id,
            "active": {},
            "previous": {},
        }), encoding="utf-8")
        linked = False
        try:
            state_path.unlink()
            state_path.symlink_to(outside_state)
            linked = True
        except OSError:
            pass
        if linked:
            with self.assertRaises(TransactionError):
                store.inventory(self.host())
            self.assertTrue(entry.is_dir())
            state_path.unlink()
        try:
            os.link(outside_state, state_path)
        except OSError as exc:
            if not linked:
                self.skipTest(f"linked state test unavailable: {exc}")
            return
        with self.assertRaises(TransactionError):
            store.inventory(self.host())
        self.assertTrue(entry.is_dir())

    def test_missing_authoritative_state_preserves_installed_generations_and_aliases(self):
        archive, digest, size = self.archive("gawk", "1.0.0")
        catalog = self.single_package_catalog("gawk", digest, size, "bin/gawk")
        store = ToolchainStore(self.root / "tools", catalog)
        try:
            installed = store.install("gawk", archive, self.host())
        except OSError as exc:
            self.skipTest(f"alias test unavailable: {exc}")
        entry = self.root / "tools" / installed["active"]["gawk"]["entry"]
        aliases = list((self.root / ".t").iterdir()) if (self.root / ".t").is_dir() else []
        state_path = self.root / "tools" / "state.json"
        state_path.unlink()
        with self.assertRaisesRegex(TransactionError, "authoritative toolchain state is missing"):
            store._state()
        self.assertTrue(entry.is_dir())
        self.assertEqual(
            sorted(path.name for path in aliases),
            sorted(path.name for path in (self.root / ".t").iterdir()) if (self.root / ".t").is_dir() else [],
        )

    def test_missing_authoritative_state_preserves_projection_and_staging_markers(self):
        catalog = Catalog.load(Path(__file__).resolve().parents[1] / "android/app/src/main/assets/toolchain/catalog.json")
        store = ToolchainStore(self.root / "tools", catalog)
        store.root.mkdir(parents=True, exist_ok=True)
        markers = [
            store.facts_path,
            store.root / "active.json",
            store.root / "previous.json",
        ]
        for marker in markers:
            marker.write_text("{}", encoding="utf-8")
        staging_marker = store.staging / "pending"
        staging_marker.mkdir(parents=True)
        with self.assertRaisesRegex(TransactionError, "authoritative toolchain state is missing"):
            store._state()
        for marker in markers:
            self.assertTrue(marker.is_file())
        self.assertTrue(staging_marker.is_dir())

    def test_missing_authoritative_state_rejects_directory_projection_markers(self):
        catalog = Catalog.load(Path(__file__).resolve().parents[1] / "android/app/src/main/assets/toolchain/catalog.json")
        store = ToolchainStore(self.root / "tools", catalog)
        store.root.mkdir(parents=True, exist_ok=True)
        for name in ("facts.json", "active.json", "previous.json"):
            (store.root / name).mkdir()
            with self.assertRaisesRegex(TransactionError, "recovery marker is unsafe"):
                store._state()
            (store.root / name).rmdir()

    def test_malformed_selection_state_fails_closed_before_generation_gc(self):
        catalog = Catalog.load(Path(__file__).resolve().parents[1] / "android/app/src/main/assets/toolchain/catalog.json")
        store = ToolchainStore(self.root / "tools", catalog)
        store.root.mkdir(parents=True, exist_ok=True)
        generation = store.entries / "gawk" / "1.0.0"
        generation.mkdir(parents=True)
        for malformed in (
            {},
            "bad",
            {"entry": "entries/gawk/1.0.0"},
            {"version": "1.0.0", "entry": "entries/gawk/1.0.0"},
            {"version": 30, "entry": "entries/gawk/1.0.0", "entrypoint_sha256": {}},
            {"version": True, "entry": "entries/gawk/1.0.0", "entrypoint_sha256": {}},
            {"version": "1.0.0", "entry": 7, "entrypoint_sha256": {}},
            {"version": " 1.0.0", "entry": "entries/gawk/1.0.0", "entrypoint_sha256": {}},
            {"version": "1.0.0", "entry": "entries/gawk/1.0.0", "entrypoint_sha256": {"bin/gawk": 7}},
        ):
            store.state_path.write_text(
                json.dumps({
                    "schema_version": 1,
                    "catalog_id": catalog.catalog_id,
                    "active": {"gawk": malformed},
                    "previous": {},
                }),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(TransactionError, "selection"):
                store._state()
            self.assertTrue(generation.is_dir())

    def test_required_bytes_includes_normalized_termux_prefix_copy(self):
        _lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        spec = catalog.package("tool")
        required = store._required_bytes(spec, {}, {})
        self.assertEqual(
            required,
            spec.artifact.size + (2 * spec.install_bytes) + (16 * 1024 * 1024),
        )

    def test_required_bytes_does_not_recount_retained_active_or_previous_entries(self):
        _lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        spec = catalog.package("tool")
        baseline = store._required_bytes(spec, {}, {})
        retained = store._required_bytes(
            spec,
            {"libfoo": {"entry": "entries/libfoo/1.0.0"}},
            {"tool": {"entry": "entries/tool/1.0.0"}},
        )
        self.assertEqual(retained, baseline)

    def test_preflight_rejects_catalog_conflict_before_write(self):
        lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        doc = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        }).to_dict()
        doc["packages"][1]["conflicts"] = ["libfoo"]
        catalog = Catalog.from_dict(doc)
        store = ToolchainStore(self.root / "tools", catalog)
        store.install("libfoo", lib, self.host())
        with self.assertRaisesRegex(PreflightError, "conflicts"):
            store.preflight("tool", self.host())

    def test_install_update_and_rollback_preserve_user_data(self):
        lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        tool_v1, tool_hash_v1, tool_size_v1 = self.archive("tool", "1.0.0", "v1")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash_v1, tool_size_v1),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        store.install("libfoo", lib, self.host())
        store.install("tool", tool_v1, self.host())
        first = store.inventory(self.host())
        self.assertEqual(first["active"]["tool"]["version"], "1.0.0")
        self.assertEqual(self.user_state.read_text(encoding="utf-8"), '{"keep": true}\n')

        tool_v2, tool_hash_v2, tool_size_v2 = self.archive("tool", "2.0.0", "v2")
        updated_doc = catalog.to_dict()
        updated_doc["packages"][1]["version"] = "2.0.0"
        updated_doc["packages"][1]["artifact"].update({
            "url": "https://packages.invalid/tool_2.0.0.zip",
            "filename": "tool_2.0.0.zip",
            "sha256": tool_hash_v2,
            "size": tool_size_v2,
        })
        store = ToolchainStore(self.root / "tools", Catalog.from_dict(updated_doc))
        store.install("tool", tool_v2, self.host())
        self.assertEqual(store.inventory(self.host())["active"]["tool"]["version"], "2.0.0")
        self.assertTrue((self.root / "tools" / "entries" / "tool" / "1.0.0").is_dir())
        with self.assertRaisesRegex(TransactionError, "current catalog"):
            store.rollback(self.host())
        self.assertEqual(store.inventory(self.host())["active"]["tool"]["version"], "2.0.0")
        self.assertEqual(self.user_state.read_text(encoding="utf-8"), '{"keep": true}\n')

    def test_rollback_restores_verified_selection_within_current_catalog(self):
        lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        store.install("libfoo", lib, self.host())
        store.remove("libfoo")
        restored = store.rollback(self.host())
        self.assertEqual(restored["active"]["libfoo"]["version"], "1.0.0")
        self.assertEqual(store.inventory(self.host())["active"]["libfoo"]["version"], "1.0.0")

    def test_rollback_rejects_host_incompatible_previous_selection(self):
        lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        store.install("libfoo", lib, self.host())
        store.remove("libfoo")
        incompatible = HostFacts("armeabi-v7a", 35, "bionic", self.root / "tools", 100_000_000, True)
        with self.assertRaisesRegex(TransactionError, "dependency closure"):
            store.rollback(incompatible)

    def test_state_persists_catalog_id_and_rejects_catalog_mismatch(self):
        lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        store.install("libfoo", lib, self.host())
        state = json.loads((self.root / "tools" / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["catalog_id"], "test-catalog")
        updated_doc = catalog.to_dict()
        updated_doc["catalog_id"] = "different-catalog"
        mismatched = ToolchainStore(self.root / "tools", Catalog.from_dict(updated_doc))
        with self.assertRaisesRegex(TransactionError, "catalog identity"):
            mismatched.inventory(self.host())

    def test_rollback_rejects_previous_dependency_closure_before_commit(self):
        _lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        initial_doc = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        }).to_dict()
        initial_doc["packages"][1]["dependencies"] = []
        initial = Catalog.from_dict(initial_doc)
        store = ToolchainStore(self.root / "tools", initial)
        store.install("tool", tool, self.host())
        store.remove("tool")

        updated_doc = initial.to_dict()
        updated_doc["packages"][1]["dependencies"] = ["libfoo"]
        updated = ToolchainStore(self.root / "tools", Catalog.from_dict(updated_doc))
        with self.assertRaisesRegex(TransactionError, "dependency closure"):
            updated.rollback(self.host())
        self.assertEqual(updated._state()["active"], {})

    def test_remove_cascades_unused_dependencies_but_keeps_shared_dependency(self):
        lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        store.install("libfoo", lib, self.host())
        store.install("tool", tool, self.host())
        store.remove("tool")
        inventory = store.inventory(self.host())
        self.assertEqual(inventory["active"], {})
        self.assertTrue((self.root / "tools" / "entries" / "libfoo" / "1.0.0").is_dir())
        self.assertTrue((self.root / "tools" / "entries" / "tool" / "1.0.0").is_dir())

    def test_reinstall_does_not_destroy_active_or_previous_entry(self):
        lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        store.install("libfoo", lib, self.host())
        first = store.inventory(self.host())["active"]["libfoo"]["entry"]
        store.install("libfoo", lib, self.host())
        current = store.inventory(self.host())
        previous = current["previous"]["libfoo"]["entry"]
        self.assertNotEqual(current["active"]["libfoo"]["entry"], previous)
        self.assertTrue((self.root / "tools" / previous).is_dir())
        self.assertTrue((self.root / "tools" / first).is_dir())

    def test_hash_or_archive_failure_never_changes_active_state(self):
        lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        store.install("libfoo", lib, self.host())
        bad = self.root / "bad.zip"
        bad.write_bytes(b"not an archive")
        with self.assertRaises((TransactionError, ValueError)):
            store.install("tool", bad, self.host())
        self.assertEqual(
            store.inventory(self.host())["active"],
            {
                "libfoo": {
                    "entry": "entries/libfoo/1.0.0",
                    "version": "1.0.0",
                    "entrypoint_sha256": {},
                }
            },
        )
        self.assertEqual(self.user_state.read_text(encoding="utf-8"), '{"keep": true}\n')

    def test_artifact_source_replacement_after_snapshot_cannot_change_installed_bytes(self):
        lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        tool, tool_hash, tool_size = self.archive("tool", "1.0.0", "trusted")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        store.install("libfoo", lib, self.host())
        replacement = self.root / "replacement.zip"
        with zipfile.ZipFile(replacement, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("bin/tool", "#!/system/bin/sh\necho untrusted\n")
        original_extract = store._extract

        def replace_source_then_extract(snapshot, destination, **kwargs):
            tool.write_bytes(replacement.read_bytes())
            return original_extract(snapshot, destination, **kwargs)

        with patch.object(store, "_extract", side_effect=replace_source_then_extract):
            result = store.install("tool", tool, self.host())
        self.assertEqual(result["active"]["tool"]["version"], "1.0.0")
        installed = self.root / "tools" / result["active"]["tool"]["entry"] / "bin/tool"
        self.assertIn(b"trusted", installed.read_bytes())
        self.assertNotIn(b"untrusted", installed.read_bytes())


    def test_unsafe_resource_alias_failure_never_changes_active_state(self):
        lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        store.install("libfoo", lib, self.host())
        state_path = self.root / "tools" / "state.json"
        before = state_path.read_bytes()
        alias = self.root / ".t" / "gawk"
        alias.mkdir(parents=True)

        with self.assertRaisesRegex(TransactionError, "resource alias"):
            store.install("tool", tool, self.host())

        self.assertEqual(state_path.read_bytes(), before)
        self.assertFalse((self.root / "tools" / "entries" / "tool" / "1.0.0").exists())
        self.assertTrue(alias.is_dir())

    def test_resource_alias_publish_failure_restores_previous_live_alias(self):
        catalog = Catalog.load(Path(__file__).resolve().parents[1] / "android/app/src/main/assets/toolchain/catalog.json")
        store = ToolchainStore(self.root / "tools", catalog)
        old_entry = self.root / "tools" / "entries" / "gawk" / "5.4.2"
        new_entry = self.root / "tools" / "entries" / "gawk" / "5.4.2-000000000001"
        for entry in (old_entry, new_entry):
            self.materialize_selection_entry(store, "gawk", entry)

        def selection(entry: Path) -> dict[str, dict[str, object]]:
            return {"gawk": {
                "entry": entry.relative_to(self.root / "tools").as_posix(),
                "version": "5.4.2",
                "entrypoint_sha256": {
                    relative: hashlib.sha256((entry / relative).read_bytes()).hexdigest()
                    for relative in catalog.package("gawk").entrypoints
                },
            }}

        old_active = selection(old_entry)
        new_active = selection(new_entry)
        try:
            store._sync_resource_aliases(old_active)
            old_target = (self.root / ".t" / "gawk").resolve()
            with patch("android_toolchain.os.replace", side_effect=OSError("publish failed")), \
                self.assertRaisesRegex(TransactionError, "resource alias"):
                store._sync_resource_aliases(new_active)
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")

        alias = self.root / ".t" / "gawk"
        self.assertTrue(alias.is_symlink())
        self.assertEqual(alias.resolve(), old_target)

    def test_resource_alias_reconciles_after_crash_before_state_commit(self):
        catalog = Catalog.load(Path(__file__).resolve().parents[1] / "android/app/src/main/assets/toolchain/catalog.json")
        store = ToolchainStore(self.root / "tools", catalog)
        entry = self.root / "tools" / "entries" / "gawk" / "5.4.2"
        self.materialize_selection_entry(store, "gawk", entry)
        active = {"gawk": {"entry": "entries/gawk/5.4.2", "version": "5.4.2"}}
        state_path = self.root / "tools" / "state.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps({
                "schema_version": 1,
                "catalog_id": catalog.catalog_id,
                "active": {},
                "previous": {},
            }),
            encoding="utf-8",
        )
        try:
            # Simulate process death after aliases were published but before the
            # authoritative state replacement reached durable storage.
            store._sync_resource_aliases(active)
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")
        alias = self.root / ".t" / "gawk"
        self.assertTrue(alias.is_symlink())

        recovered = ToolchainStore(self.root / "tools", catalog)
        recovered.inventory(self.host())

        self.assertFalse(alias.exists() or alias.is_symlink())
        self.assertFalse(entry.exists())
        self.assertEqual(recovered._state()["active"], {})

    def test_crash_left_temporary_resource_alias_is_reconciled_on_startup(self):
        catalog = Catalog.load(Path(__file__).resolve().parents[1] / "android/app/src/main/assets/toolchain/catalog.json")
        store = ToolchainStore(self.root / "tools", catalog)
        entry = self.root / "tools" / "entries" / "gawk" / "5.4.2"
        self.materialize_selection_entry(store, "gawk", entry)
        active = {
            "gawk": {
                "entry": "entries/gawk/5.4.2",
                "version": "5.4.2",
                "entrypoint_sha256": {
                    relative: hashlib.sha256((entry / relative).read_bytes()).hexdigest()
                    for relative in catalog.package("gawk").entrypoints
                },
            }
        }
        state_path = self.root / "tools" / "state.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps({
                "schema_version": 1,
                "catalog_id": catalog.catalog_id,
                "active": active,
                "previous": {},
            }),
            encoding="utf-8",
        )
        try:
            with patch("android_toolchain.os.replace", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    store._sync_resource_aliases(active)
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")

        alias_root = self.root / ".t"
        self.assertTrue(list(alias_root.glob(".*.tmp")))

        recovered = ToolchainStore(self.root / "tools", catalog)
        recovered.inventory(self.host())

        self.assertFalse(list(alias_root.glob(".*.tmp")))
        alias = alias_root / "gawk"
        self.assertTrue(alias.is_symlink())
        self.assertEqual(alias.resolve(), entry.resolve())

    def test_startup_reclaims_orphaned_entries_and_staging_transactions(self):
        catalog = Catalog.load(Path(__file__).resolve().parents[1] / "android/app/src/main/assets/toolchain/catalog.json")
        store = ToolchainStore(self.root / "tools", catalog)
        entries = self.root / "tools" / "entries" / "gawk"
        active_entry = entries / "active"
        previous_entry = entries / "previous"
        pending_entry = entries / "pending"
        historical_entry = entries / "historical"
        orphan_entry = entries / "orphaned"
        for entry in (active_entry, previous_entry, pending_entry, historical_entry, orphan_entry):
            entry.mkdir(parents=True)
            (entry / "partial.bin").write_text(entry.name, encoding="utf-8")

        state_path = self.root / "tools" / "state.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps({
                "schema_version": 1,
                "catalog_id": catalog.catalog_id,
                "active": {"gawk": {"entry": "entries/gawk/active", "version": "5.4.2", "entrypoint_sha256": {}}},
                "previous": {"gawk": {"entry": "entries/gawk/previous", "version": "5.4.2", "entrypoint_sha256": {}}},
                "pending": {"gawk": {"entry": "entries/gawk/pending", "version": "5.4.2"}},
            }),
            encoding="utf-8",
        )
        alias_root = self.root / ".t"
        alias_root.mkdir()
        historical_alias = alias_root / store._resource_alias_name("gawk", historical_entry)
        try:
            historical_alias.symlink_to(historical_entry, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")
        transaction = self.root / "tools" / ".staging" / "crashed-transaction" / "gawk" / "package"
        transaction.mkdir(parents=True)
        (transaction / "partial.bin").write_text("staged", encoding="utf-8")

        recovered = ToolchainStore(self.root / "tools", catalog)
        recovered.inventory(self.host())

        self.assertTrue(active_entry.is_dir())
        self.assertTrue(previous_entry.is_dir())
        self.assertTrue(pending_entry.is_dir())
        self.assertFalse(historical_entry.exists())
        self.assertFalse(orphan_entry.exists())
        self.assertFalse((self.root / "tools" / ".staging" / "crashed-transaction").exists())
        self.assertFalse(historical_alias.exists() or historical_alias.is_symlink())

    def test_recovery_removes_unreferenced_generation_file(self):
        catalog = Catalog.load(Path(__file__).resolve().parents[1] / "android/app/src/main/assets/toolchain/catalog.json")
        store = ToolchainStore(self.root / "tools", catalog)
        malformed = store.root / "entries" / "gawk" / "orphaned"
        malformed.parent.mkdir(parents=True)
        malformed.write_text("not a generation directory", encoding="utf-8")
        store.state_path.write_text(
            json.dumps({
                "schema_version": 1,
                "catalog_id": catalog.catalog_id,
                "active": {},
                "previous": {},
            }),
            encoding="utf-8",
        )

        store.inventory(self.host())

        self.assertFalse(malformed.exists())

    def test_recovery_sweeps_uncommitted_and_dangling_resource_history_aliases(self):
        catalog = Catalog.load(Path(__file__).resolve().parents[1] / "android/app/src/main/assets/toolchain/catalog.json")
        store = ToolchainStore(self.root / "tools", catalog)
        committed_entry = self.root / "tools" / "entries" / "gawk" / "5.4.2"
        orphan_entry = self.root / "tools" / "entries" / "gawk" / "orphaned"
        orphan_entry.mkdir(parents=True)
        (orphan_entry / "marker").write_text("orphan", encoding="utf-8")
        dangling_entry = self.root / "tools" / "entries" / "gawk" / "dangling"
        alias_root = self.root / ".t"
        alias_root.mkdir()
        orphan_alias = alias_root / store._resource_alias_name("gawk", orphan_entry)
        dangling_alias = alias_root / store._resource_alias_name("gawk", dangling_entry)
        try:
            orphan_alias.symlink_to(orphan_entry, target_is_directory=True)
            dangling_alias.symlink_to(dangling_entry, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")
        state_path = self.root / "tools" / "state.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps({
                "schema_version": 1,
                "catalog_id": catalog.catalog_id,
                "active": {},
                "previous": {},
            }),
            encoding="utf-8",
        )

        ToolchainStore(self.root / "tools", catalog).inventory(self.host())

        self.assertFalse(orphan_alias.exists() or orphan_alias.is_symlink())
        self.assertFalse(dangling_alias.exists() or dangling_alias.is_symlink())
        self.assertFalse(orphan_entry.exists())
        self.assertFalse(committed_entry.exists())

    def test_recovery_rejects_reparse_staging_transaction_before_removal(self):
        catalog = Catalog.load(Path(__file__).resolve().parents[1] / "android/app/src/main/assets/toolchain/catalog.json")
        store = ToolchainStore(self.root / "tools", catalog)
        transaction = store.root / ".staging" / "crashed-transaction"
        transaction.mkdir(parents=True)
        marker = transaction / "outside-sensitive-data"
        marker.write_text("must remain", encoding="utf-8")
        store.state_path.write_text(
            json.dumps({
                "schema_version": 1,
                "catalog_id": catalog.catalog_id,
                "active": {},
                "previous": {},
            }),
            encoding="utf-8",
        )
        module = __import__("android_toolchain")
        real_check = module._is_reparse_or_symlink

        def reparse_check(path, metadata=None):
            if Path(path) == transaction:
                return True
            return real_check(path, metadata)

        with patch("android_toolchain._is_reparse_or_symlink", side_effect=reparse_check):
            with self.assertRaisesRegex(TransactionError, "reparse"):
                store.inventory(self.host())
        self.assertTrue(marker.exists())

    def test_recovery_rejects_reparse_generation_before_removal(self):
        catalog = Catalog.load(Path(__file__).resolve().parents[1] / "android/app/src/main/assets/toolchain/catalog.json")
        store = ToolchainStore(self.root / "tools", catalog)
        generation = store.root / "entries" / "gawk" / "orphaned"
        generation.mkdir(parents=True)
        marker = generation / "outside-sensitive-data"
        marker.write_text("must remain", encoding="utf-8")
        store.state_path.write_text(
            json.dumps({
                "schema_version": 1,
                "catalog_id": catalog.catalog_id,
                "active": {},
                "previous": {},
            }),
            encoding="utf-8",
        )
        module = __import__("android_toolchain")
        real_check = module._is_reparse_or_symlink

        def reparse_check(path, metadata=None):
            if Path(path) == generation:
                return True
            return real_check(path, metadata)

        with patch("android_toolchain._is_reparse_or_symlink", side_effect=reparse_check):
            with self.assertRaisesRegex(TransactionError, "reparse"):
                store.inventory(self.host())
        self.assertTrue(marker.exists())

    def test_resource_alias_rejects_reparse_alias_directory_before_write(self):
        catalog = Catalog.load(Path(__file__).resolve().parents[1] / "android/app/src/main/assets/toolchain/catalog.json")
        store = ToolchainStore(self.root / "tools", catalog)
        alias_root = self.root / ".t"
        alias_root.mkdir()
        marker = alias_root / "outside-sensitive-data"
        marker.write_text("must remain", encoding="utf-8")
        module = __import__("android_toolchain")
        real_check = module._is_reparse_or_symlink

        def reparse_check(path, metadata=None):
            if Path(path) == alias_root:
                return True
            return real_check(path, metadata)

        with patch("android_toolchain._is_reparse_or_symlink", side_effect=reparse_check):
            with self.assertRaisesRegex(TransactionError, "reparse"):
                store._sync_resource_aliases({})
        self.assertTrue(marker.exists())

    def test_resource_alias_rejects_symlinked_resource_subpath_before_publication(self):
        catalog = Catalog.load(Path(__file__).resolve().parents[1] / "android/app/src/main/assets/toolchain/catalog.json")
        store = ToolchainStore(self.root / "tools", catalog)
        entry = self.root / "tools" / "entries" / "gawk" / "5.4.2"
        self.materialize_selection_entry(store, "gawk", entry)
        resource = entry / "share" / "awk"
        resource.parent.mkdir(parents=True)
        outside = self.root / "outside-resource"
        outside.mkdir()
        try:
            resource.symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")

        active = {"gawk": {"entry": "entries/gawk/5.4.2", "version": "5.4.2"}}
        with self.assertRaisesRegex(TransactionError, "resource subpath"):
            store._sync_resource_aliases(active)
        alias = self.root / ".t" / "gawk"
        self.assertFalse(alias.exists() or alias.is_symlink())

    def test_resource_alias_rejects_nested_symlinked_resource_descendant_before_publication(self):
        catalog = Catalog.load(Path(__file__).resolve().parents[1] / "android/app/src/main/assets/toolchain/catalog.json")
        store = ToolchainStore(self.root / "tools", catalog)
        entry = self.root / "tools" / "entries" / "gawk" / "5.4.2"
        self.materialize_selection_entry(store, "gawk", entry)
        nested = entry / "share" / "awk" / "nested"
        outside = self.root / "outside-resource"
        nested.parent.mkdir(parents=True)
        outside.mkdir()
        try:
            nested.symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")

        active = {"gawk": {"entry": "entries/gawk/5.4.2", "version": "5.4.2"}}
        with self.assertRaisesRegex(TransactionError, "resource subpath"):
            store._sync_resource_aliases(active)
        alias = self.root / ".t" / "gawk"
        self.assertFalse(alias.exists() or alias.is_symlink())

    def test_resource_alias_rejects_nested_reparse_shaped_resource_descendant_before_publication(self):
        catalog = Catalog.load(Path(__file__).resolve().parents[1] / "android/app/src/main/assets/toolchain/catalog.json")
        store = ToolchainStore(self.root / "tools", catalog)
        entry = self.root / "tools" / "entries" / "gawk" / "5.4.2"
        self.materialize_selection_entry(store, "gawk", entry)
        nested = entry / "share" / "awk" / "nested"
        nested.mkdir(parents=True)
        module = __import__("android_toolchain")
        real_check = module._is_reparse_or_symlink

        def reparse_check(path, metadata=None):
            if Path(path) == nested:
                return True
            return real_check(path, metadata)

        active = {"gawk": {"entry": "entries/gawk/5.4.2", "version": "5.4.2"}}
        with patch("android_toolchain._is_reparse_or_symlink", side_effect=reparse_check), self.assertRaisesRegex(
            TransactionError, "resource subpath"
        ):
            store._sync_resource_aliases(active)
        alias = self.root / ".t" / "gawk"
        self.assertFalse(alias.exists() or alias.is_symlink())

    def test_resource_alias_rejects_junction_shaped_resource_subpath_before_publication(self):
        catalog = Catalog.load(Path(__file__).resolve().parents[1] / "android/app/src/main/assets/toolchain/catalog.json")
        store = ToolchainStore(self.root / "tools", catalog)
        entry = self.root / "tools" / "entries" / "gawk" / "5.4.2"
        self.materialize_selection_entry(store, "gawk", entry)
        resource = entry / "share" / "awk"
        resource.mkdir(parents=True)
        module = __import__("android_toolchain")
        real_check = module._is_reparse_or_symlink

        def reparse_check(path, metadata=None):
            if Path(path) == resource:
                return True
            return real_check(path, metadata)

        active = {"gawk": {"entry": "entries/gawk/5.4.2", "version": "5.4.2"}}
        with patch("android_toolchain._is_reparse_or_symlink", side_effect=reparse_check), self.assertRaisesRegex(
            TransactionError, "resource subpath"
        ):
            store._sync_resource_aliases(active)
        alias = self.root / ".t" / "gawk"
        self.assertFalse(alias.exists() or alias.is_symlink())

    def test_transaction_lock_rejects_hard_link_without_writing_external_file(self):
        _lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        store.root.mkdir()
        outside = self.root / "outside-owner.json"
        outside.write_bytes(b"outside-owner")
        lock_path = store.root / ".transaction.lock"
        try:
            os.link(outside, lock_path)
        except OSError as exc:
            self.skipTest(f"hard-link test unavailable: {exc}")

        acquired = None
        try:
            with self.assertRaisesRegex(TransactionError, "hard link"):
                acquired = store._acquire_transaction()
        finally:
            if acquired is not None:
                store._release_transaction(acquired)
        self.assertEqual(outside.read_bytes(), b"outside-owner")

    def test_resource_alias_generation_collision_allocates_distinct_generation_aliases(self):
        catalog = Catalog.load(Path(__file__).resolve().parents[1] / "android/app/src/main/assets/toolchain/catalog.json")
        store = ToolchainStore(self.root / "tools", catalog)
        seen = {}
        collision = None
        for index in range(100_000):
            name = f"5.4.2-{index:012x}"
            key = hashlib.sha256(f"gawk/{name}".encode("utf-8")).hexdigest()[:4]
            if key in seen:
                collision = (seen[key], name)
                break
            seen[key] = name
        self.assertIsNotNone(collision)
        first_name, second_name = collision
        first_entry = self.root / "tools" / "entries" / "gawk" / first_name
        second_entry = self.root / "tools" / "entries" / "gawk" / second_name
        self.materialize_selection_entry(store, "gawk", first_entry)
        self.materialize_selection_entry(store, "gawk", second_entry)
        first_active = {"gawk": {"entry": f"entries/gawk/{first_name}", "version": "5.4.2"}}
        second_active = {"gawk": {"entry": f"entries/gawk/{second_name}", "version": "5.4.2"}}
        try:
            store._sync_resource_aliases(first_active)
            store._sync_resource_aliases(second_active)
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")

        first_alias = self.root / ".t" / store._resource_alias_name("gawk", first_entry)
        second_alias = self.root / ".t" / store._resource_alias_name("gawk", second_entry)
        self.assertNotEqual(first_alias, second_alias)
        self.assertEqual(first_alias.resolve(), first_entry.resolve())
        self.assertEqual(second_alias.resolve(), second_entry.resolve())

    def test_resource_aliases_remain_bound_to_each_generation(self):
        catalog = Catalog.load(Path(__file__).resolve().parents[1] / "android/app/src/main/assets/toolchain/catalog.json")
        store = ToolchainStore(self.root / "tools", catalog)
        spec = catalog.package("gawk")
        first_entry = self.root / "tools" / "entries" / "gawk" / "5.4.2"
        second_entry = self.root / "tools" / "entries" / "gawk" / "5.4.2-000000000001"
        self.materialize_selection_entry(store, "gawk", first_entry)
        self.materialize_selection_entry(store, "gawk", second_entry)
        first_active = {"gawk": {"entry": "entries/gawk/5.4.2", "version": "5.4.2"}}
        second_active = {"gawk": {"entry": "entries/gawk/5.4.2-000000000001", "version": "5.4.2"}}
        try:
            store._sync_resource_aliases(first_active)
            binary = self.root / "gawk-generation.elf"
            binary.write_bytes(b"\x7fELF\0" + TERMUX_PREFIX.encode() + b"/share/awk\0")
            store._relocate_binary_runtime_literals(binary, first_entry, spec)
            store._sync_resource_aliases(second_active)
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")

        first_alias_name = store._resource_alias_name("gawk", first_entry)
        second_alias_name = store._resource_alias_name("gawk", second_entry)
        first_alias = self.root / ".t" / first_alias_name
        second_alias = self.root / ".t" / second_alias_name
        self.assertEqual(first_alias.resolve(), first_entry.resolve())
        self.assertEqual(second_alias.resolve(), second_entry.resolve())
        self.assertEqual((self.root / ".t" / "gawk").resolve(), second_entry.resolve())
        self.assertIn(
            f"/proc/self/fd/3/.t/{first_alias_name}/share/awk".encode(),
            binary.read_bytes(),
        )

    def test_historical_resource_aliases_reserve_repeated_same_version_generations(self):
        archive, digest, size = self.archive("gawk", "1.0.0")
        catalog = self.single_package_catalog("gawk", digest, size, "bin/gawk")
        store = ToolchainStore(self.root / "tools", catalog)
        try:
            first = store.install("gawk", archive, self.host())["active"]["gawk"]["entry"]
            for _ in range(3):
                store.install("gawk", archive, self.host())
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")

        first_entry = self.root / "tools" / first
        first_alias = self.root / ".t" / store._resource_alias_name("gawk", first_entry)
        self.assertTrue(first_alias.is_symlink())
        self.assertEqual(first_alias.resolve(), first_entry.resolve())
        self.assertTrue(first_entry.is_dir())
        current = store.inventory(self.host())
        self.assertNotEqual(current["active"]["gawk"]["entry"], first)
        self.assertIn(first, json.dumps(store._state().get("history", []), sort_keys=True))

    def test_retained_previous_resource_alias_rejects_reparse_descendant(self):
        archive, digest, size = self.archive("gawk", "1.0.0")
        catalog = self.single_package_catalog("gawk", digest, size, "bin/gawk")
        store = ToolchainStore(self.root / "tools", catalog)
        try:
            store.install("gawk", archive, self.host())
            store.install("gawk", archive, self.host())
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")

        previous = self.root / "tools" / store._state()["previous"]["gawk"]["entry"]
        resource = previous / "share" / "awk"
        outside = self.root / "outside-retained-resource"
        resource.mkdir(parents=True)
        outside.mkdir()
        nested = resource / "nested"
        try:
            nested.symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")

        with self.assertRaisesRegex(TransactionError, "resource subpath"):
            store.inventory(self.host())

    def test_historical_resource_alias_rejects_target_outside_entries(self):
        archive, digest, size = self.archive("gawk", "1.0.0")
        catalog = self.single_package_catalog("gawk", digest, size, "bin/gawk")
        store = ToolchainStore(self.root / "tools", catalog)
        try:
            store.install("gawk", archive, self.host())
            entry = self.root / "tools" / "entries" / "gawk" / "1.0.0"
            with tempfile.TemporaryDirectory(dir=self.root.parent) as outside_dir:
                outside = Path(outside_dir)
                alias = self.root / ".t" / store._resource_alias_name("gawk", entry)
                alias.unlink()
                alias.symlink_to(outside, target_is_directory=True)
                with self.assertRaisesRegex(TransactionError, "resource alias"):
                    store.inventory(self.host())
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")

    def test_historical_resource_alias_rejects_mismatched_generation(self):
        archive, digest, size = self.archive("gawk", "1.0.0")
        catalog = self.single_package_catalog("gawk", digest, size, "bin/gawk")
        store = ToolchainStore(self.root / "tools", catalog)
        try:
            store.install("gawk", archive, self.host())
            entry = self.root / "tools" / "entries" / "gawk" / "1.0.0"
            alias = self.root / ".t" / "gawk@0000"
            alias.symlink_to(entry, target_is_directory=True)
            with self.assertRaisesRegex(TransactionError, "generation"):
                store.inventory(self.host())
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")

    def test_missing_active_resource_entry_isolated_for_inventory_environment_and_repair(self):
        archive, digest, size = self.archive("gawk", "1.0.0")
        catalog = self.single_package_catalog("gawk", digest, size, "bin/gawk")
        store = ToolchainStore(self.root / "tools", catalog)
        try:
            store.install("gawk", archive, self.host())
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")
        entry = self.root / "tools" / "entries" / "gawk" / "1.0.0"
        shutil.rmtree(entry)

        row = next(item for item in store.inventory(self.host())["packages"] if item["name"] == "gawk")
        self.assertEqual(row["state"], "corrupt")
        self.assertEqual(store.environment(self.host()), {"path": [], "ld_library_path": []})

        removed = store.remove("gawk")
        self.assertEqual(removed["active"], {})
        repaired = store.install("gawk", archive, self.host())
        self.assertEqual(repaired["packages"][0]["state"], "active")
        self.assertTrue((self.root / "tools" / repaired["active"]["gawk"]["entry"]).is_dir())

    def test_python_environment_rejects_export_symlink_into_another_generation(self):
        archive, digest, size = self.archive("libfoo", "1.0.0")
        catalog = self.single_package_catalog("libfoo", digest, size, "bin/libfoo")
        store = ToolchainStore(self.root / "tools", catalog)
        try:
            store.install("libfoo", archive, self.host())
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")
        selected = self.root / "tools" / "entries" / "libfoo" / "1.0.0"
        other = self.root / "tools" / "entries" / "libfoo" / "1.0.0-other" / "lib"
        other.mkdir(parents=True)
        exported = selected / "lib"
        try:
            exported.symlink_to(other, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")

        self.assertNotIn(str(exported), store.environment(self.host())["path"])

    def test_selection_rejects_hard_linked_entrypoint_and_does_not_export_it(self):
        archive, digest, size = self.archive("tool", "1.0.0")
        catalog = self.single_package_catalog("tool", digest, size, "bin/tool")
        store = ToolchainStore(self.root / "tools", catalog)
        store.install("tool", archive, self.host())
        entrypoint = self.root / "tools" / "entries" / "tool" / "1.0.0" / "bin" / "tool"
        outside = self.root / "outside-executable"
        outside.write_bytes(entrypoint.read_bytes())
        if os.name != "nt":
            outside.chmod(outside.stat().st_mode | 0o100)
        try:
            entrypoint.unlink()
            os.link(outside, entrypoint)
        except OSError as exc:
            self.skipTest(f"hard-link test unavailable: {exc}")

        row = next(item for item in store.inventory(self.host())["packages"] if item["name"] == "tool")
        self.assertEqual(row["state"], "corrupt")
        self.assertEqual(store.environment(self.host()), {"path": [], "ld_library_path": []})
        self.assertEqual(outside.read_bytes(), entrypoint.read_bytes())

    def test_sha256_no_follow_rechecks_path_identity_after_read(self):
        module = __import__("android_toolchain")
        original = self.root / "original.bin"
        replacement = self.root / "replacement.bin"
        original.write_bytes(b"original")
        replacement.write_bytes(b"replacement")

        class PathProbe:
            def __init__(self):
                self.calls = 0

            def lstat(self):
                self.calls += 1
                return os.stat(original if self.calls == 1 else replacement)

        descriptor = os.open(original, os.O_RDONLY)
        try:
            with patch("android_toolchain._open_no_follow", return_value=descriptor):
                with self.assertRaisesRegex(TransactionError, "changed"):
                    module._sha256_no_follow(PathProbe())
        finally:
            try:
                os.close(descriptor)
            except OSError:
                pass

    def test_archive_and_relocation_reject_reparse_parent_components(self):
        module = __import__("android_toolchain")
        _lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)

        archive = self.root / "reparse-parent.zip"
        with zipfile.ZipFile(archive, "w") as compressed:
            compressed.writestr("bin/tool", "#!/system/bin/sh\\n")
        destination = self.root / "extract"
        (destination / "bin").mkdir(parents=True)
        real_check = module._is_reparse_or_symlink

        def reparse_check(path, metadata=None):
            if Path(path) == destination / "bin":
                return True
            return real_check(path, metadata)

        with patch("android_toolchain._is_reparse_or_symlink", side_effect=reparse_check):
            with self.assertRaisesRegex(TransactionError, "reparse"):
                with zipfile.ZipFile(archive) as compressed:
                    store._extract_zip(compressed, destination)

        entry = self.root / "relocate"
        (entry / "bin").mkdir(parents=True)
        (entry / "bin" / "tool").write_text("#!/system/bin/sh\\n", encoding="utf-8")
        reparse_check = lambda path, metadata=None: (
            True if Path(path) == entry / "bin" else real_check(path, metadata)
        )
        with patch("android_toolchain._is_reparse_or_symlink", side_effect=reparse_check):
            with self.assertRaisesRegex(TransactionError, "reparse"):
                store._relocate_entry(entry, catalog.package("tool"))

    def test_selection_rejects_modified_installed_entrypoint_bytes(self):
        archive, digest, size = self.archive("tool", "1.0.0")
        catalog = self.single_package_catalog("tool", digest, size, "bin/tool")
        store = ToolchainStore(self.root / "tools", catalog)
        store.install("tool", archive, self.host())
        entrypoint = self.root / "tools" / "entries" / "tool" / "1.0.0" / "bin" / "tool"
        entrypoint.write_bytes(b"#!/system/bin/sh\necho tampered\n")

        row = next(item for item in store.inventory(self.host())["packages"] if item["name"] == "tool")
        self.assertEqual(row["state"], "corrupt")
        self.assertEqual(store.environment(self.host()), {"path": [], "ld_library_path": []})

    def test_selection_rejects_entrypoint_when_manifest_hash_is_rewritten(self):
        archive, digest, size = self.archive("tool", "1.0.0")
        catalog = self.single_package_catalog("tool", digest, size, "bin/tool")
        store = ToolchainStore(self.root / "tools", catalog)
        store.install("tool", archive, self.host())
        entry = self.root / "tools" / "entries" / "tool" / "1.0.0"
        entrypoint = entry / "bin/tool"
        original_hash = hashlib.sha256(entrypoint.read_bytes()).hexdigest()
        tampered = b"#!/system/bin/sh\\necho attacker\\n"
        entrypoint.write_bytes(tampered)
        manifest_path = entry / ".hermes-package.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["entrypoint_sha256"]["bin/tool"] = hashlib.sha256(tampered).hexdigest()
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        row = next(item for item in store.inventory(self.host())["packages"] if item["name"] == "tool")
        self.assertEqual(row["state"], "corrupt")
        self.assertEqual(store.environment(self.host()), {"path": [], "ld_library_path": []})
        state = json.loads((self.root / "tools" / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["active"]["tool"]["entrypoint_sha256"]["bin/tool"], original_hash)

    def test_install_without_archive_downloads_only_the_locked_artifact(self):
        lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        with patch("android_toolchain.urllib.request.urlopen", return_value=self.Response(
            lib.read_bytes(), "https://packages.invalid/libfoo_1.0.0.zip"
        )):
            store.install("libfoo", None, self.host())
        self.assertEqual(store.inventory(self.host())["active"]["libfoo"]["version"], "1.0.0")

    def test_download_rejects_symlink_and_hardlink_destinations(self):
        archive, digest, size = self.archive("libfoo", "1.0.0")
        catalog = self.catalog({"libfoo": (digest, size), "tool": ("b" * 64, 1)})
        spec = catalog.package("libfoo")
        destination = self.root / "artifacts" / "libfoo_1.0.0.zip"
        destination.parent.mkdir()
        outside = self.root / "outside.bin"
        outside.write_bytes(b"must remain intact")

        try:
            destination.symlink_to(outside)
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")
        with patch("android_toolchain.urllib.request.urlopen", return_value=self.Response(
            archive.read_bytes(), spec.artifact.url
        )), self.assertRaisesRegex(TransactionError, "symlink or reparse"):
            ToolchainStore(self.root / "tools", catalog)._download_artifact(spec, destination)
        self.assertEqual(outside.read_bytes(), b"must remain intact")
        destination.unlink()

        try:
            os.link(outside, destination)
        except OSError as exc:
            self.skipTest(f"hard-link test unavailable: {exc}")
        with patch("android_toolchain.urllib.request.urlopen", return_value=self.Response(
            archive.read_bytes(), spec.artifact.url
        )), self.assertRaisesRegex(TransactionError, "hard link"):
            ToolchainStore(self.root / "tools", catalog)._download_artifact(spec, destination)
        self.assertEqual(outside.read_bytes(), b"must remain intact")

    def test_private_download_transaction_rejects_hardlink_insertion_before_write(self):
        archive, digest, size = self.archive("libfoo", "1.0.0")
        catalog = self.catalog({"libfoo": (digest, size), "tool": ("b" * 64, 1)})
        spec = catalog.package("libfoo")
        destination = self.root / "artifacts" / "libfoo_1.0.0.zip"
        destination.parent.mkdir()
        outside = self.root / "outside-private.bin"
        outside.write_bytes(b"must remain intact")
        real_temporary_file = tempfile.TemporaryFile

        def attack_private_file(*args, **kwargs):
            handle = real_temporary_file(*args, **kwargs)
            name = getattr(handle, "name", None)
            if not isinstance(name, (str, bytes)):
                handle.close()
                raise unittest.SkipTest("temporary file is anonymous on this host")
            try:
                os.link(name, outside)
            except OSError as exc:
                handle.close()
                raise unittest.SkipTest(f"hard-link insertion unavailable: {exc}")
            return handle

        with patch("android_toolchain.tempfile.TemporaryFile", side_effect=attack_private_file), patch(
            "android_toolchain.urllib.request.urlopen",
            return_value=self.Response(archive.read_bytes(), spec.artifact.url),
        ), self.assertRaisesRegex(TransactionError, "private artifact transaction file changed"):
            ToolchainStore(self.root / "tools", catalog)._download_artifact(spec, destination)
        self.assertEqual(outside.read_bytes(), b"must remain intact")

    def test_fetch_closes_mkstemp_descriptor_when_urlopen_fails(self):
        destination = self.root / "artifacts" / "item.zip"
        artifact = {
            "url": "https://packages.invalid/item.zip",
            "size": 1,
            "sha256": "0" * 64,
        }
        created_fd: int | None = None
        created_path: Path | None = None
        real_mkstemp = tempfile.mkstemp

        def recording_mkstemp(*args, **kwargs):
            nonlocal created_fd, created_path
            fd, name = real_mkstemp(*args, **kwargs)
            created_fd = fd
            created_path = Path(name)
            return fd, name

        with patch("fetch_toolchain_artifacts.tempfile.mkstemp", side_effect=recording_mkstemp), patch(
            "fetch_toolchain_artifacts.urllib.request.urlopen",
            side_effect=OSError("network down"),
        ), self.assertRaisesRegex(ArtifactFetchError, "artifact download failed"):
            _fetch(destination, artifact, "item")

        assert created_path is not None
        self.assertFalse(created_path.exists())
        assert created_fd is not None
        fd = created_fd
        try:
            os.fstat(fd)
        except OSError:
            pass
        else:
            self.fail("mkstemp descriptor remained open after fetch failure")
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def test_install_closure_orders_dependencies_before_requested_tool(self):
        lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        result = store.install_closure(
            ["tool"], self.host(), {"libfoo": lib, "tool": tool}
        )
        self.assertEqual(result["active"]["libfoo"]["version"], "1.0.0")
        self.assertEqual(result["active"]["tool"]["version"], "1.0.0")

    def test_install_closure_rechecks_host_for_current_selection(self):
        lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        store.install_closure(["tool"], self.host(), {"libfoo": lib, "tool": tool})
        before_state = (self.root / "tools" / "state.json").read_bytes()
        bad_hosts = (
            (HostFacts("arm64-v8a", 23, "bionic", self.root / "tools", 100_000_000, True), "below package minimum"),
            (HostFacts("armeabi-v7a", 35, "bionic", self.root / "tools", 100_000_000, True), "ABI mismatch"),
        )
        for bad_host, reason in bad_hosts:
            with self.subTest(reason=reason), self.assertRaisesRegex(PreflightError, reason):
                store.install_closure(["tool"], bad_host)
        self.assertEqual((self.root / "tools" / "state.json").read_bytes(), before_state)

    def test_install_closure_resamples_free_space_for_each_package(self):
        lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        usage = type("Usage", (), {"free": 100_000_000})()
        with patch("android_toolchain.shutil.disk_usage", return_value=usage) as sampled:
            store.install_closure(["tool"], self.host(), {"libfoo": lib, "tool": tool})
        self.assertGreaterEqual(sampled.call_count, 3)

    def test_install_closure_commits_once_after_all_packages_stage(self):
        lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        with patch.object(store, "_commit", wraps=store._commit) as commit:
            result = store.install_closure(["tool"], self.host(), {"libfoo": lib, "tool": tool})
        self.assertEqual(commit.call_count, 1)
        self.assertEqual(result["active"].keys(), {"libfoo", "tool"})

    def test_install_closure_failure_restores_prior_state_and_discards_staged_entries(self):
        lib_v1, lib_hash_v1, lib_size_v1 = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash_v1, lib_size_v1),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        store.install("libfoo", lib_v1, self.host())
        before_state = (self.root / "tools" / "state.json").read_bytes()
        before_entry = store._state()["active"]["libfoo"]["entry"]

        lib_v2, lib_hash_v2, lib_size_v2 = self.archive("libfoo", "2.0.0", "updated")
        updated_doc = catalog.to_dict()
        lib_record = updated_doc["packages"][0]
        lib_record["version"] = "2.0.0"
        lib_record["artifact"].update({
            "url": "https://packages.invalid/libfoo_2.0.0.zip",
            "filename": "libfoo_2.0.0.zip",
            "sha256": lib_hash_v2,
            "size": lib_size_v2,
        })
        updated = ToolchainStore(self.root / "tools", Catalog.from_dict(updated_doc))
        bad = self.root / "bad-tool.zip"
        bad.write_bytes(b"not the locked archive")
        with self.assertRaises(TransactionError):
            updated.install_closure(
                ["tool"],
                self.host(),
                {"libfoo": lib_v2, "tool": bad},
            )
        self.assertEqual((self.root / "tools" / "state.json").read_bytes(), before_state)
        self.assertEqual(updated._state()["active"]["libfoo"]["entry"], before_entry)
        self.assertTrue((self.root / "tools" / before_entry).is_dir())
        self.assertFalse((self.root / "tools" / "entries" / "libfoo" / "2.0.0").exists())

    def test_inventory_marks_old_active_version_and_install_closure_refreshes_it(self):
        lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        store.install("libfoo", lib, self.host())

        updated_doc = catalog.to_dict()
        updated_doc["packages"][0]["version"] = "2.0.0"
        updated_catalog = Catalog.from_dict(updated_doc)
        updated_store = ToolchainStore(self.root / "tools", updated_catalog)
        row = next(item for item in updated_store.inventory(self.host())["packages"] if item["name"] == "libfoo")
        self.assertEqual(row["state"], "outdated")
        refreshed = updated_store.install_closure(["libfoo"], self.host(), {"libfoo": lib})
        self.assertEqual(refreshed["active"]["libfoo"]["version"], "2.0.0")

    def test_inventory_marks_deleted_entrypoint_and_install_closure_reinstalls_it(self):
        lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        store.install("libfoo", lib, self.host())
        store.install("tool", tool, self.host())
        entry = Path(self.root / "tools" / store.inventory(self.host())["active"]["tool"]["entry"])
        (entry / "bin/tool").unlink()
        row = next(item for item in store.inventory(self.host())["packages"] if item["name"] == "tool")
        self.assertEqual(row["state"], "corrupt")
        refreshed = store.install_closure(["tool"], self.host(), {"tool": tool})
        self.assertEqual(refreshed["active"]["tool"]["version"], "1.0.0")
        self.assertEqual(next(item for item in refreshed["packages"] if item["name"] == "tool")["state"], "active")

    def test_install_acquires_cross_process_lock_before_preflight(self):
        lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        events = []
        acquire = store._acquire_transaction
        preflight = store.preflight

        def observed_acquire():
            lock = acquire()
            events.append("lock")
            return lock

        def observed_preflight(*args, **kwargs):
            events.append("preflight")
            self.assertTrue((store.root / ".transaction.lock").is_file())
            return preflight(*args, **kwargs)

        with patch.object(store, "_acquire_transaction", side_effect=observed_acquire), patch.object(
            store, "preflight", side_effect=observed_preflight
        ):
            store.install("libfoo", lib, self.host())
        self.assertEqual(events[:2], ["lock", "preflight"])

    def test_transaction_lock_verifies_owner_nonce_and_process_start_time(self):
        _lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        held = store._acquire_transaction()
        held.handle.seek(0)
        owner = json.loads(held.handle.read().decode("utf-8"))
        self.assertEqual(owner["nonce"], held.nonce)
        self.assertEqual(owner["pid"], os.getpid())
        self.assertTrue(owner["start_time"])
        with self.assertRaisesRegex(TransactionError, "active"):
            ToolchainStore(self.root / "tools", catalog)._acquire_transaction()
        store._release_transaction(held)
        self.assertTrue(held.path.is_file())
        self.assertEqual(json.loads(held.path.read_text(encoding="utf-8")), {})

        stale = self.root / "tools" / ".transaction.lock"
        stale.write_text(json.dumps({
            "pid": os.getpid(),
            "nonce": "reused-pid",
            "start_time": "not-this-process-start",
            "created_at": time.time() - 30,
        }), encoding="utf-8")
        recovered = store._acquire_transaction()
        self.assertNotEqual(recovered.nonce, "reused-pid")
        store._release_transaction(recovered)

        stale.write_bytes(b"")
        recovered = store._acquire_transaction()
        self.assertTrue(recovered.path.is_file())
        store._release_transaction(recovered)

    def test_transaction_release_keeps_lock_inode_stable(self):
        _lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        held = store._acquire_transaction()
        identity = (held.path.stat().st_dev, held.path.stat().st_ino)
        unlocked_while_present = []
        unlock = __import__("android_toolchain")._unlock_transaction_handle

        def observed_unlock(handle):
            unlocked_while_present.append(handle is held.handle and held.path.is_file())
            unlock(handle)

        try:
            with patch("android_toolchain._unlock_transaction_handle", side_effect=observed_unlock):
                store._release_transaction(held)
            self.assertEqual(unlocked_while_present, [True])
            next_lock = store._acquire_transaction()
            try:
                self.assertEqual(
                    (next_lock.path.stat().st_dev, next_lock.path.stat().st_ino),
                    identity,
                )
            finally:
                store._release_transaction(next_lock)
        finally:
            if held.handle is not None and not held.handle.closed:
                store._release_transaction(held)

    def test_empty_state_reconciliation_runs_under_transaction_lock(self):
        _lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)

        with patch.object(store, "_acquire_transaction", wraps=store._acquire_transaction) as acquire:
            store._state()

        self.assertEqual(acquire.call_count, 1)

    def test_state_reconciliation_runs_under_transaction_lock(self):
        _lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        store.root.mkdir(parents=True)
        events = []
        acquire = store._acquire_transaction
        reconcile = store._reconcile_resource_aliases

        def observed_acquire():
            events.append("lock")
            return acquire()

        def observed_reconcile(active):
            events.append("reconcile")
            return reconcile(active)

        with patch.object(store, "_acquire_transaction", side_effect=observed_acquire), patch.object(
            store, "_reconcile_resource_aliases", side_effect=observed_reconcile
        ):
            store._state()
        self.assertEqual(events[:2], ["lock", "reconcile"])

    def test_transaction_release_does_not_remove_replaced_owner(self):
        _lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        held = store._acquire_transaction()
        held.handle.seek(0)
        owner = json.loads(held.handle.read().decode("utf-8"))
        owner["nonce"] = "replacement-owner"
        held.handle.seek(0)
        held.handle.truncate()
        held.handle.write(json.dumps(owner).encode("utf-8"))
        held.handle.flush()
        store._release_transaction(held)
        self.assertTrue(held.path.is_file())
        held.path.unlink()

    def test_environment_exports_only_authoritatively_active_entries(self):
        lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        store.install("libfoo", lib, self.host())
        store.install("tool", tool, self.host())
        exported = store.environment(self.host())
        self.assertIn(str(self.root / "tools/entries/tool/1.0.0/bin"), exported["path"])
        entry = self.root / "tools" / "entries" / "tool" / "1.0.0"
        (entry / "bin/tool").unlink()
        self.assertNotIn(str(self.root / "tools/entries/tool/1.0.0/bin"), store.environment(self.host())["path"])

    def test_inventory_and_environment_reject_active_package_with_invalid_dependency_tree(self):
        lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        store.install("libfoo", lib, self.host())
        store.install("tool", tool, self.host())
        state_path = self.root / "tools" / "state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["active"].pop("libfoo")
        state["facts"]["packages"].pop("libfoo")
        state_path.write_text(json.dumps(state), encoding="utf-8")
        row = next(item for item in store.inventory(self.host())["packages"] if item["name"] == "tool")
        self.assertEqual(row["state"], "blocked")
        self.assertEqual(store.environment(self.host()), {"path": [], "ld_library_path": []})

    def test_environment_fails_closed_for_host_incompatibility_and_stale_facts(self):
        lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        store.install("libfoo", lib, self.host())
        incompatible = HostFacts("armeabi-v7a", 35, "bionic", self.root / "tools", 100_000_000, True)
        self.assertEqual(store.environment(incompatible), {"path": [], "ld_library_path": []})
        self.assertEqual(
            next(row for row in store.inventory(incompatible)["packages"] if row["name"] == "libfoo")["state"],
            "unsupported",
        )
        state_path = self.root / "tools" / "state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["facts"]["packages"]["libfoo"]["entry"] = "entries/libfoo/stale"
        state_path.write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(store.environment(self.host()), {"path": [], "ld_library_path": []})

    def test_environment_isolates_bad_facts_rows_from_healthy_active_entries(self):
        lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        store.install("libfoo", lib, self.host())
        store.install("tool", tool, self.host())
        state_path = self.root / "tools" / "state.json"
        baseline = json.loads(state_path.read_text(encoding="utf-8"))
        healthy_path = str(self.root / "tools/entries/libfoo/1.0.0/lib")
        healthy_ld = str(self.root / "tools/entries/libfoo/1.0.0/lib")
        tool_path = str(self.root / "tools/entries/tool/1.0.0/bin")

        cases = {
            "stale": lambda state: state["facts"]["packages"]["tool"].update(entry="entries/tool/stale"),
            "malformed": lambda state: state["facts"]["packages"].update(tool="not-a-facts-row"),
            "unknown": lambda state: state["active"].update(ghost={"version": "1.0.0", "entry": "entries/ghost/1.0.0", "entrypoint_sha256": {}}),
        }
        for label, mutate in cases.items():
            with self.subTest(label=label):
                state = json.loads(json.dumps(baseline))
                mutate(state)
                state_path.write_text(json.dumps(state), encoding="utf-8")
                exported = store.environment(self.host())
                self.assertIn(healthy_path, exported["path"])
                self.assertIn(healthy_ld, exported["ld_library_path"])
                if label != "unknown":
                    self.assertNotIn(tool_path, exported["path"])

    def test_inventory_isolates_unknown_active_state_rows(self):
        lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        store.install("libfoo", lib, self.host())
        state_path = self.root / "tools" / "state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["active"]["ghost"] = {
            "version": "9.9.9",
            "entry": "entries/ghost/9.9.9",
            "entrypoint_sha256": {},
        }
        state_path.write_text(json.dumps(state), encoding="utf-8")

        inventory = store.inventory(self.host())
        rows = {row["name"]: row for row in inventory["packages"]}

        self.assertEqual(rows["libfoo"]["state"], "active")
        self.assertEqual(rows["tool"]["state"], "available")
        self.assertNotIn("ghost", rows)
        self.assertIn("ghost", inventory["active"])

    def test_issue5_requested_tools_cover_inventory_install_update_remove_rollback(self):
        requested = {
            "ripgrep": "bin/rg",
            "ffmpeg": "bin/ffmpeg",
            "python": "bin/python",
            "nodejs": "bin/node",
            "npm": "bin/npm",
            "uv": "bin/uv",
        }
        archives = {}
        artifacts = {}
        for name, entrypoint in requested.items():
            archive = self.root / f"{name}-1.0.0.zip"
            with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as compressed:
                compressed.writestr(entrypoint, "#!/system/bin/sh\necho smoke\n")
            data = archive.read_bytes()
            archives[name] = archive
            artifacts[name] = (hashlib.sha256(data).hexdigest(), len(data), entrypoint)
        _lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        base = self.catalog({"libfoo": (lib_hash, lib_size), "tool": (tool_hash, tool_size)}).to_dict()
        base["packages"] = [{
            "name": name,
            "version": "1.0.0",
            "architecture": "aarch64",
            "min_sdk": 24,
            "dependencies": [],
            "conflicts": [],
            "source": {"package": name, "homepage": "https://packages.invalid/" + name},
            "license": "MIT",
            "entrypoints": [entrypoint],
            "exports": {"path": [entrypoint.rsplit("/", 1)[0]], "ld_library_path": []},
            "install_bytes": 128,
            "artifact": {
                "url": f"https://packages.invalid/{name}_1.0.0.zip",
                "filename": f"{name}_1.0.0.zip",
                "sha256": artifacts[name][0],
                "size": artifacts[name][1],
            },
        } for name, entrypoint in requested.items()]
        catalog = Catalog.from_dict(base)
        store = ToolchainStore(self.root / "tools", catalog)
        for name in requested:
            store.install(name, archives[name], self.host())
        active = store.inventory(self.host())["active"]
        self.assertEqual(set(active), set(requested))

        update = self.root / "ripgrep-2.0.0.zip"
        with zipfile.ZipFile(update, "w", compression=zipfile.ZIP_DEFLATED) as compressed:
            compressed.writestr("bin/rg", "#!/system/bin/sh\necho updated\n")
        update_data = update.read_bytes()
        updated_doc = catalog.to_dict()
        updated = next(item for item in updated_doc["packages"] if item["name"] == "ripgrep")
        updated["version"] = "2.0.0"
        updated["artifact"].update({
            "url": "https://packages.invalid/ripgrep_2.0.0.zip",
            "filename": "ripgrep_2.0.0.zip",
            "sha256": hashlib.sha256(update_data).hexdigest(),
            "size": len(update_data),
        })
        updated_store = ToolchainStore(self.root / "tools", Catalog.from_dict(updated_doc))
        updated_store.update("ripgrep", update, self.host())
        self.assertEqual(updated_store.inventory(self.host())["active"]["ripgrep"]["version"], "2.0.0")
        with self.assertRaisesRegex(TransactionError, "current catalog"):
            updated_store.rollback(self.host())
        self.assertEqual(updated_store.inventory(self.host())["active"]["ripgrep"]["version"], "2.0.0")
        updated_store.remove("uv")
        self.assertNotIn("uv", updated_store.inventory(self.host())["active"])

    def test_inventory_is_versioned_queryable_and_truthful(self):
        _lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        inventory = store.inventory(self.host())
        self.assertEqual(inventory["schema_version"], 1)
        self.assertEqual(inventory["target"]["abi"], "arm64-v8a")
        states = {row["name"]: row["state"] for row in inventory["packages"]}
        self.assertEqual(states["libfoo"], "available")
        self.assertEqual(states["tool"], "blocked")
        self.assertIn("dependency", inventory["packages"][1]["reason"])

    def test_inventory_reports_missing_active_entry_as_corrupt(self):
        lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        store.install("libfoo", lib, self.host())
        shutil.rmtree(self.root / "tools" / "entries" / "libfoo" / "1.0.0")
        row = next(item for item in store.inventory(self.host())["packages"] if item["name"] == "libfoo")
        self.assertEqual(row["state"], "corrupt")

    def test_malformed_active_entry_identity_never_materializes_or_exports(self):
        archive, digest, size = self.archive("gawk", "1.0.0")
        catalog = self.single_package_catalog("gawk", digest, size, "bin/gawk")
        store = ToolchainStore(self.root / "tools", catalog)
        try:
            store.install("gawk", archive, self.host())
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")

        state_path = self.root / "tools" / "state.json"
        baseline = json.loads(state_path.read_text(encoding="utf-8"))
        valid_entry = self.root / "tools" / "entries" / "gawk" / "1.0.0"
        manifest = (valid_entry / ".hermes-package.json").read_bytes()
        executable = valid_entry / "bin" / "gawk"
        cases = {
            "package-root": ("entries/gawk", self.root / "tools" / "entries" / "gawk"),
            "nested": (
                "entries/gawk/1.0.0/nested",
                self.root / "tools" / "entries" / "gawk" / "1.0.0" / "nested",
            ),
        }
        for label, (entry_name, forged_entry) in cases.items():
            with self.subTest(label=label):
                store._sync_resource_aliases(baseline["active"])
                forged_entry.mkdir(parents=True, exist_ok=True)
                (forged_entry / ".hermes-package.json").write_bytes(manifest)
                forged_executable = forged_entry / "bin" / "gawk"
                forged_executable.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(executable, forged_executable)

                state = json.loads(json.dumps(baseline))
                state["active"]["gawk"]["entry"] = entry_name
                state["facts"]["packages"]["gawk"]["entry"] = entry_name
                state_path.write_text(json.dumps(state), encoding="utf-8")

                row = next(item for item in store.inventory(self.host())["packages"] if item["name"] == "gawk")
                self.assertEqual(row["state"], "corrupt")
                self.assertEqual(store.environment(self.host()), {"path": [], "ld_library_path": []})
                alias = self.root / ".t" / "gawk"
                self.assertFalse(alias.exists() or alias.is_symlink())

    def test_invalid_manifest_selection_removes_current_alias_but_retains_generation_alias(self):
        archive, digest, size = self.archive("gawk", "1.0.0")
        catalog = self.single_package_catalog("gawk", digest, size, "bin/gawk")
        store = ToolchainStore(self.root / "tools", catalog)
        try:
            store.install("gawk", archive, self.host())
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")

        entry = self.root / "tools" / "entries" / "gawk" / "1.0.0"
        current_alias = self.root / ".t" / "gawk"
        generation_alias = self.root / ".t" / store._resource_alias_name("gawk", entry)
        self.assertTrue(current_alias.is_symlink())
        self.assertTrue(generation_alias.is_symlink())
        manifest_path = entry / ".hermes-package.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["entrypoints"] = []
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        row = next(item for item in store.inventory(self.host())["packages"] if item["name"] == "gawk")
        self.assertEqual(row["state"], "corrupt")
        self.assertFalse(current_alias.exists() or current_alias.is_symlink())
        self.assertTrue(generation_alias.is_symlink())
        self.assertEqual(generation_alias.resolve(), entry.resolve())

    def test_outdated_selection_removes_current_alias_but_retains_generation_alias(self):
        archive, digest, size = self.archive("gawk", "1.0.0")
        catalog = self.single_package_catalog("gawk", digest, size, "bin/gawk")
        store = ToolchainStore(self.root / "tools", catalog)
        try:
            store.install("gawk", archive, self.host())
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")

        entry = self.root / "tools" / "entries" / "gawk" / "1.0.0"
        stale_entry = self.root / "tools" / "entries" / "gawk" / "0.9.0"
        shutil.copytree(entry, stale_entry)
        stale_manifest = json.loads((stale_entry / ".hermes-package.json").read_text(encoding="utf-8"))
        stale_manifest["version"] = "0.9.0"
        (stale_entry / ".hermes-package.json").write_text(json.dumps(stale_manifest), encoding="utf-8")
        current_alias = self.root / ".t" / "gawk"
        generation_alias = self.root / ".t" / store._resource_alias_name("gawk", entry)
        state_path = self.root / "tools" / "state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["active"]["gawk"] = {
            "entry": "entries/gawk/0.9.0",
            "version": "0.9.0",
            "entrypoint_sha256": state["active"]["gawk"]["entrypoint_sha256"],
        }
        state_path.write_text(json.dumps(state), encoding="utf-8")

        row = next(item for item in store.inventory(self.host())["packages"] if item["name"] == "gawk")
        self.assertEqual(row["state"], "outdated")
        self.assertFalse(current_alias.exists() or current_alias.is_symlink())
        self.assertFalse(generation_alias.exists() or generation_alias.is_symlink())
        self.assertFalse(entry.exists())

    def test_path_traversal_archive_is_rejected_without_execution(self):
        lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        malicious = self.root / "malicious.zip"
        with zipfile.ZipFile(malicious, "w") as archive:
            archive.writestr("../../outside", "do not write")
        spec = catalog.package("tool")
        doc = catalog.to_dict()
        doc["packages"][1]["artifact"]["sha256"] = hashlib.sha256(malicious.read_bytes()).hexdigest()
        doc["packages"][1]["artifact"]["size"] = malicious.stat().st_size
        catalog = Catalog.from_dict(doc)
        store = ToolchainStore(self.root / "tools", catalog)
        store.install("libfoo", lib, self.host())
        with self.assertRaises(TransactionError):
            store.install("tool", malicious, self.host())
        self.assertFalse((self.root / "outside").exists())
        self.assertIsNotNone(spec)

    def test_package_relocation_rewrites_shebang_symlink_and_elf_runpath(self):
        _lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        entry = self.root / "entry"
        (entry / "bin").mkdir(parents=True)
        (entry / "lib").mkdir()
        (entry / "lib/python3.14").mkdir(parents=True)
        script = entry / "bin/npm"
        script.write_bytes(b"#!/data/data/com.termux/files/usr/bin/env node\nconsole.log(1)\n")
        subprocess_source = entry / "lib/python3.14/subprocess.py"
        subprocess_source.write_bytes(b'SHELL = "/data/data/com.termux/files/usr/bin/sh"\n')
        build_details = entry / "lib/python3.14/build-details.json"
        build_details.write_text(
            '{"prefix": "/data/data/com.termux/files/usr", "stdlib": "/data/data/com.termux/files/usr/lib/python3.14", "ldflags": "-L/data/data/com.termux/files/usr/lib"}\n',
            encoding="utf-8",
        )
        non_runtime = entry / "share/doc/build-path.txt"
        non_runtime.parent.mkdir(parents=True)
        non_runtime.write_text("documentation /data/data/com.termux/files/usr only\n", encoding="utf-8")
        elf = entry / "bin/node"
        elf.write_bytes(self.elf_with_runpath(b"/data/data/com.termux/files/usr/lib"))
        nested_elf = entry / "lib/python3.14/lib-dynload/_ssl.so"
        nested_elf.parent.mkdir(parents=True)
        nested_elf.write_bytes(self.elf_with_runpath(b"/data/data/com.termux/files/usr/lib"))
        raw_elf_data = entry / "bin/raw-elf-data"
        raw_elf_data.write_bytes(b"\x7fELF\0compiler-data:/data/data/com.termux/files/usr/lib\0")
        symlink = entry / "bin/env-link"
        try:
            symlink.symlink_to("/data/data/com.termux/files/usr/bin/env")
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")
        store._relocate_entry(entry, catalog.package("tool"))
        self.assertTrue(script.read_bytes().startswith(b"#!/system/bin/env node\n"))
        self.assertEqual(subprocess_source.read_bytes(), b'SHELL = "/system/bin/sh"\n')
        self.assertEqual(
            json.loads(build_details.read_text(encoding="utf-8"))["prefix"],
            entry.as_posix(),
        )
        self.assertNotIn("/data/data/com.termux/files/usr", build_details.read_text(encoding="utf-8"))
        self.assertIn("/data/data/com.termux/files/usr", non_runtime.read_text(encoding="utf-8"))
        relocated_elf = elf.read_bytes()
        self.assertNotIn(b"/data/data/com.termux/files/usr/lib", relocated_elf)
        self.assertIn(b"$ORIGIN/../lib", relocated_elf)
        self.assertIn(b"$ORIGIN/../..", nested_elf.read_bytes())
        self.assertIn(TERMUX_PREFIX.encode(), raw_elf_data.read_bytes())
        self.assertEqual(os.readlink(symlink), "/system/bin/env")

    def test_locked_roots_relocate_runtime_metadata_and_entrypoints(self):
        catalog_path = Path(__file__).resolve().parents[1] / "android/app/src/main/assets/toolchain/catalog.json"
        lock_path = Path(__file__).resolve().parents[1] / "toolchain/termux-catalog.lock.json"
        catalog = Catalog.load(catalog_path)
        roots = json.loads(lock_path.read_text(encoding="utf-8"))["roots"]
        store = ToolchainStore(self.root / "tools", catalog)
        for name in roots:
            spec = catalog.package(name)
            entry = self.root / "locked" / name
            for relative in spec.entrypoints:
                script = entry / relative
                script.parent.mkdir(parents=True, exist_ok=True)
                script.write_text("#!/data/data/com.termux/files/usr/bin/env sh\necho smoke\n", encoding="utf-8")
                script.chmod(script.stat().st_mode | 0o100)
            runtime_root = min(store._runtime_roots(spec))
            metadata = entry / runtime_root / "build-details.json"
            metadata.parent.mkdir(parents=True, exist_ok=True)
            metadata.write_text(
                '{"prefix": "/data/data/com.termux/files/usr", "root": "/data/data/com.termux/files/usr/'
                + runtime_root
                + '"}\n',
                encoding="utf-8",
            )
            store._relocate_entry(entry, spec)
            self.assertNotIn(TERMUX_PREFIX, metadata.read_text(encoding="utf-8"), name)
            for relative in spec.entrypoints:
                self.assertTrue((entry / relative).read_text(encoding="utf-8").startswith("#!/system/bin/env sh\n"), name)

    def test_termux_tools_pkg_relocation_accepts_closing_parenthesis_boundary(self):
        catalog_path = Path(__file__).resolve().parents[1] / "android/app/src/main/assets/toolchain/catalog.json"
        catalog = Catalog.load(catalog_path)
        store = ToolchainStore(self.root / "tools", catalog)
        spec = catalog.package("termux-tools")
        entry = self.root / "entries" / "termux-tools" / spec.version
        package = entry / "bin/pkg"
        package.parent.mkdir(parents=True)
        package.write_text(
            "install-prefix:/data/data/com.termux/files/usr)\n",
            encoding="utf-8",
        )

        store._relocate_entry(entry, spec)

        self.assertEqual(
            package.read_text(encoding="utf-8"),
            f"install-prefix:{entry.as_posix()})\n",
        )

    def test_binary_relocation_keeps_package_resources_out_of_system_and_ignores_raw_strings(self):
        catalog_path = Path(__file__).resolve().parents[1] / "android/app/src/main/assets/toolchain/catalog.json"
        catalog = Catalog.load(catalog_path)
        store = ToolchainStore(self.root / "tools", catalog)
        prefix = TERMUX_PREFIX.encode()
        fixtures = {
            "gawk": (b".:" + prefix + b"/share/awk", b".:entries/gawk/share/awk"),
            "ncurses": (prefix + b"/share/terminfo", b"entries/ncurses/share/terminfo"),
            "openssl": (prefix + b"/etc/tls", b"entries/openssl/etc/tls"),
            "openssl-modules": (prefix + b"/lib/ossl-modules", b"entries/openssl/lib/ossl-modules"),
        }
        for name, (literal, expected) in fixtures.items():
            binary = self.root / f"{name}.elf"
            binary.write_bytes(
                b"\x7fELF\0"
                + prefix + b"/bin/sh\0"
                + b"compiler-data:" + prefix + b"/lib\0"
                + literal + b"\0"
            )
            package_name = "openssl" if name == "openssl-modules" else name
            store._relocate_binary_runtime_literals(
                binary,
                Path("entries") / package_name,
                catalog.package(package_name),
            )
            data = binary.read_bytes()
            self.assertIn(b"/system/bin/sh\0", data)
            self.assertIn(b"compiler-data:" + prefix + b"/lib\0", data)
            self.assertIn(expected + b"\0", data)
            self.assertNotIn(literal + b"\0", data)
            self.assertNotIn(b"/system" + literal.split(prefix, 1)[-1] + b"\0", data)

    def test_openssl_labeled_runtime_literals_relocate_without_touching_raw_strings(self):
        catalog_path = Path(__file__).resolve().parents[1] / "android/app/src/main/assets/toolchain/catalog.json"
        catalog = Catalog.load(catalog_path)
        store = ToolchainStore(self.root / "tools", catalog)
        prefix = TERMUX_PREFIX.encode()
        runtime_root = Path("entries") / "openssl"
        suffixes = {
            b"MODULESDIR": b"/lib/ossl-modules",
            b"ENGINESDIR": b"/lib/engines-3",
            b"OPENSSLDIR": b"/etc/tls",
        }
        labeled = [
            label + b': "' + prefix + suffix + b'"'
            for label, suffix in suffixes.items()
        ]
        raw = b"compiler-data:" + prefix + b"/lib"
        binary = self.root / "openssl-labeled.elf"
        binary.write_bytes(b"\x7fELF\0" + raw + b"\0" + b"\0".join(labeled) + b"\0")

        store._relocate_binary_runtime_literals(binary, runtime_root, catalog.package("openssl"))

        data = binary.read_bytes()
        self.assertIn(raw + b"\0", data)
        for label, suffix in suffixes.items():
            self.assertIn(label + b': "' + runtime_root.as_posix().encode() + suffix + b'"\0', data)
            self.assertNotIn(label + b': "' + prefix + suffix + b'"\0', data)

    def test_openssl_labeled_runtime_literal_uses_indirect_path_when_target_is_longer(self):
        catalog_path = Path(__file__).resolve().parents[1] / "android/app/src/main/assets/toolchain/catalog.json"
        catalog = Catalog.load(catalog_path)
        store = ToolchainStore(self.root / "tools", catalog)
        prefix = TERMUX_PREFIX.encode()
        runtime_root = self.root / ("long-" + ("x" * 32)) / "entries" / "openssl" / "version"
        original_literal = b'MODULESDIR: "' + prefix + b"/lib/ossl-modules\""
        direct = b'MODULESDIR: "' + runtime_root.as_posix().encode() + b"/lib/ossl-modules\""
        indirect = (
            f'MODULESDIR: "/proc/self/fd/3/.t/openssl@{store._resource_alias_generation(runtime_root)}'
            '/lib/ossl-modules"'
        ).encode()
        self.assertGreater(len(direct), len(original_literal))
        self.assertLessEqual(len(indirect), len(original_literal))
        binary = self.root / "openssl-labeled-long.elf"
        binary.write_bytes(b"\x7fELF\0" + original_literal + b"\0")

        store._relocate_binary_runtime_literals(binary, runtime_root, catalog.package("openssl"))

        self.assertIn(indirect + b"\0", binary.read_bytes())
        self.assertNotIn(original_literal + b"\0", binary.read_bytes())

    def test_binary_app_private_resource_relocation_uses_componentwise_indirection(self):
        catalog_path = Path(__file__).resolve().parents[1] / "android/app/src/main/assets/toolchain/catalog.json"
        catalog = Catalog.load(catalog_path)
        store = ToolchainStore(self.root / "tools", catalog)
        prefix = TERMUX_PREFIX.encode()
        fixtures = {
            "gawk": ("gawk", b".:" + prefix + b"/share/awk", b"/share/awk", True),
            "ncurses": ("ncurses", prefix + b"/share/terminfo", b"/share/terminfo", False),
            "openssl-config": ("openssl", prefix + b"/etc/tls", b"/etc/tls", False),
            "openssl-modules": ("openssl", prefix + b"/lib/ossl-modules", b"/lib/ossl-modules", False),
        }
        for name, (package_name, literal, suffix, path_list) in fixtures.items():
            with self.subTest(name=name):
                runtime_root = self.root / ("long-" + ("x" * 32)) / "entries" / package_name / "version"
                target = (b".:" if path_list else b"") + runtime_root.as_posix().encode() + suffix
                indirect = (
                    (b".:" if path_list else b"")
                    + f"/proc/self/fd/3/.t/{package_name}@{store._resource_alias_generation(runtime_root)}".encode()
                    + suffix
                )
                self.assertGreater(len(target), len(literal))
                self.assertLessEqual(len(indirect), len(literal))
                binary = self.root / f"{name}-long.elf"
                original = b"\x7fELF\0" + literal + b"\0"
                binary.write_bytes(original)

                store._relocate_binary_runtime_literals(
                    binary,
                    runtime_root,
                    catalog.package(package_name),
                )

                data = binary.read_bytes()
                self.assertIn(indirect + b"\0", data)
                self.assertNotIn(literal + b"\0", data)

    def test_binary_resource_alias_is_independent_of_non_home_cwd(self):
        catalog_path = Path(__file__).resolve().parents[1] / "android/app/src/main/assets/toolchain/catalog.json"
        catalog = Catalog.load(catalog_path)
        store = ToolchainStore(self.root / "tools", catalog)
        workdir = self.root / "unrelated-workdir"
        workdir.mkdir()
        prefix = TERMUX_PREFIX.encode()
        runtime_root = self.root / ("long-" + ("x" * 32)) / "entries" / "gawk" / "version"
        literal = prefix + b"/share/awk"
        binary = self.root / "gawk-cwd-fixture.elf"
        binary.write_bytes(b"\x7fELF\0" + literal + b"\0")
        previous = Path.cwd()
        try:
            os.chdir(workdir)
            store._relocate_binary_runtime_literals(binary, runtime_root, catalog.package("gawk"))
        finally:
            os.chdir(previous)
        data = binary.read_bytes()
        expected = f"/proc/self/fd/3/.t/gawk@{store._resource_alias_generation(runtime_root)}/share/awk".encode() + bytes((0,))
        self.assertIn(expected, data)
        self.assertNotIn(b"/proc/self/cwd", data)

    def test_install_ignores_unlabelled_long_binary_resource(self):
        lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        tool = self.root / "tool-unlabelled-resource.zip"
        prefix = TERMUX_PREFIX.encode()
        literal = b"\x7fELF\0" + prefix + b"/share/gawk/awk\0"
        with zipfile.ZipFile(tool, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("bin/tool", literal)
        tool_data = tool.read_bytes()
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (hashlib.sha256(tool_data).hexdigest(), len(tool_data)),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        store.install("libfoo", lib, self.host())

        store.install("tool", tool, self.host())

        active = store.inventory(self.host())["active"]
        entry = self.root / "tools" / active["tool"]["entry"]
        self.assertEqual((entry / "bin/tool").read_bytes(), literal)

    def test_elf_runpath_parser_ignores_unreferenced_string_table_paths(self):
        catalog_path = Path(__file__).resolve().parents[1] / "android/app/src/main/assets/toolchain/catalog.json"
        catalog = Catalog.load(catalog_path)
        store = ToolchainStore(self.root / "tools", catalog)
        path = self.root / "node"
        prefix = TERMUX_PREFIX.encode()
        path.write_bytes(
            self.elf_with_runpath(
                prefix + b"/lib",
                extra=prefix + b"/share/gawk",
            )
        )

        self.assertTrue(store._relocate_elf_runpath(path, self.root))

        data = path.read_bytes()
        self.assertIn(b"$ORIGIN/lib", data)
        self.assertIn(prefix + b"/share/gawk", data)
        self.assertNotIn(b"/system/share/gawk", data)

    def test_binary_relocation_ignores_unlabelled_termux_strings_without_abort(self):
        catalog_path = Path(__file__).resolve().parents[1] / "android/app/src/main/assets/toolchain/catalog.json"
        catalog = Catalog.load(catalog_path)
        store = ToolchainStore(self.root / "tools", catalog)
        prefix = TERMUX_PREFIX.encode()
        runtime_root = self.root / ("long-" + ("x" * 32)) / "entries" / "tool" / "version"
        raw = prefix + b"/lib"
        compiler = b"compiler diagnostic: " + prefix + b"/share/awk"
        binary = self.root / "unlabelled.elf"
        original = b"\x7fELF\0" + raw + b"\0" + compiler + b"\0"
        binary.write_bytes(original)

        store._relocate_binary_runtime_literals(binary, runtime_root, catalog.package("gawk"))

        self.assertEqual(binary.read_bytes(), original)

    def test_exact_locked_gawk_ncurses_openssl_closure_relocates_when_artifacts_are_available(self):
        artifact_root = os.environ.get("HERMES_ANDROID_TOOLCHAIN_ARTIFACT_DIR")
        if not artifact_root:
            self.fail("HERMES_ANDROID_TOOLCHAIN_ARTIFACT_DIR is required for exact locked artifact coverage")
        artifact_path = Path(artifact_root)
        if not artifact_path.is_dir():
            self.fail(f"exact locked artifact directory is unavailable: {artifact_path}")
        catalog = Catalog.load(
            Path(__file__).resolve().parents[1] / "android/app/src/main/assets/toolchain/catalog.json"
        )
        requested = ("gawk", "ncurses", "openssl")
        archives = {}
        visiting = set()
        ordered = []

        def visit(name):
            if name in visiting:
                self.fail(f"dependency cycle in locked catalog: {name}")
            if name in ordered:
                return
            visiting.add(name)
            for dependency in catalog.package(name).dependencies:
                visit(dependency)
            visiting.remove(name)
            ordered.append(name)

        for name in requested:
            visit(name)
        for name in ordered:
            spec = catalog.package(name)
            archive = artifact_path / storage_filename(spec.artifact.filename)
            if not archive.is_file():
                self.fail(f"missing exact locked artifact for {name}: {archive}")
            archives[name] = archive

        store = ToolchainStore(self.root / "tools", catalog)
        result = store.install_closure(requested, self.host(), archives)
        rows = {row["name"]: row for row in result["packages"]}
        for name in requested:
            self.assertEqual(rows[name]["state"], "active", name)
            selected = result["active"][name]
            entry = self.root / "tools" / selected["entry"]
            alias = self.root / ".t" / name
            self.assertTrue(alias.is_symlink(), name)
            self.assertEqual(alias.resolve(), entry.resolve(), name)

        gawk = self.root / "tools" / result["active"]["gawk"]["entry"] / "bin/gawk"
        ncurses = self.root / "tools" / result["active"]["ncurses"]["entry"] / "lib/libncursesw.so.6.5"
        crypto = self.root / "tools" / result["active"]["openssl"]["entry"] / "lib/libcrypto.so.3"
        crypto_data = crypto.read_bytes()
        gawk_entry = self.root / "tools" / result["active"]["gawk"]["entry"]
        ncurses_entry = self.root / "tools" / result["active"]["ncurses"]["entry"]
        openssl_entry = self.root / "tools" / result["active"]["openssl"]["entry"]
        self.assertIn(
            f"/proc/self/fd/3/.t/gawk@{store._resource_alias_generation(gawk_entry)}/share/awk".encode(),
            gawk.read_bytes(),
        )
        self.assertIn(
            f"/proc/self/fd/3/.t/ncurses@{store._resource_alias_generation(ncurses_entry)}/share/terminfo".encode(),
            ncurses.read_bytes(),
        )
        self.assertIn(
            f"/proc/self/fd/3/.t/openssl@{store._resource_alias_generation(openssl_entry)}/etc/tls".encode(),
            crypto_data,
        )
        self.assertIn(
            f"/proc/self/fd/3/.t/openssl@{store._resource_alias_generation(openssl_entry)}/lib/ossl-modules".encode(),
            crypto_data,
        )
        for suffix in (
            b"/lib/gawk",
            b"/share/awk",
            b"/share/locale",
        ):
            self.assertNotIn(TERMUX_PREFIX.encode() + suffix, gawk.read_bytes())
        for suffix in (
            b"/etc/termcap",
            b"/share/misc/termcap",
            b"/share/terminfo",
        ):
            self.assertNotIn(TERMUX_PREFIX.encode() + suffix, ncurses.read_bytes())
        for suffix in (
            b"/etc/tls",
            b"/lib/engines-3",
            b"/lib/ossl-modules",
        ):
            self.assertNotIn(TERMUX_PREFIX.encode() + suffix, crypto_data)

    def test_tar_symlink_must_resolve_inside_staging_root(self):
        _lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)

        def tar_bytes(linkname):
            output = io.BytesIO()
            with tarfile.open(fileobj=output, mode="w") as archive:
                member = tarfile.TarInfo("data/data/com.termux/files/usr/share/doc/copyright")
                member.type = tarfile.SYMTYPE
                member.linkname = linkname
                archive.addfile(member)
            return io.BytesIO(output.getvalue())

        destination = self.root / "stage"
        destination.mkdir()
        store._extract_tar(tar_bytes("../../LICENSES/LGPL-2.1.txt"), destination)
        self.assertTrue((destination / "data/data/com.termux/files/usr/share/doc/copyright").is_symlink())

        store._extract_tar(
            tar_bytes("/data/data/com.termux/files/usr/share/doc/LICENSES/LGPL-2.1.txt"),
            destination,
        )
        self.assertTrue((destination / "data/data/com.termux/files/usr/share/doc/copyright").is_symlink())

        with self.assertRaises(TransactionError):
            store._extract_tar(tar_bytes("../../../../../../../../../../outside"), destination)
        with self.assertRaises(TransactionError):
            store._extract_tar(tar_bytes(r"..\..\..\..\..\..\..\..\outside"), destination)
        with self.assertRaises(TransactionError):
            store._extract_tar(tar_bytes(r"C:..\..\outside"), destination)
        with self.assertRaises(TransactionError):
            store._extract_tar(tar_bytes(r"\outside"), destination)
        with self.assertRaises(TransactionError):
            store._extract_tar(tar_bytes(r"\\server\share\outside"), destination)
        with self.assertRaises(TransactionError):
            store._extract_tar(tar_bytes("/system/bin/sh"), destination)
        self.assertFalse((self.root / "outside").exists())

    def test_toolchain_root_rejects_symlinked_root_before_state_creation(self):
        _lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        real_files = self.root / "real-files"
        real_files.mkdir()
        linked_root = self.root / "tools"
        try:
            linked_root.symlink_to(real_files, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")

        with self.assertRaisesRegex(TransactionError, "symlink|reparse"):
            ToolchainStore(linked_root, catalog)
        self.assertFalse((real_files / "state.json").exists())

    def test_recovery_rejects_symlinked_package_root_without_following_it(self):
        _lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        entries = store.root / "entries"
        entries.mkdir(parents=True)
        outside = self.root / "outside"
        outside.mkdir()
        try:
            (entries / "gawk").symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")
        store.state_path.write_text(
            json.dumps({
                "schema_version": 1,
                "catalog_id": catalog.catalog_id,
                "active": {},
                "previous": {},
            }),
            encoding="utf-8",
        )

        with self.assertRaisesRegex(TransactionError, "package root.*symlink"):
            store.inventory(self.host())
        self.assertFalse((outside / "1.0.0").exists())

    def test_transaction_lock_rejects_symlink_without_writing_owner_outside_root(self):
        _lib, lib_hash, lib_size = self.archive("libfoo", "1.0.0")
        _tool, tool_hash, tool_size = self.archive("tool", "1.0.0")
        catalog = self.catalog({
            "libfoo": (lib_hash, lib_size),
            "tool": (tool_hash, tool_size),
        })
        store = ToolchainStore(self.root / "tools", catalog)
        store.root.mkdir()
        outside = self.root / "outside-owner.json"
        outside.write_bytes(b"outside-owner")
        try:
            (store.root / ".transaction.lock").symlink_to(outside)
        except OSError as exc:
            self.skipTest(f"symlink test unavailable: {exc}")

        with self.assertRaisesRegex(TransactionError, "symlink|without following"):
            store._acquire_transaction()
        self.assertEqual(outside.read_bytes(), b"outside-owner")

    def test_exec_probe_executes_a_regular_probe_file_not_directory_access(self):
        root = self.root / "probe-root"
        with patch("android_toolchain.os.access", side_effect=AssertionError("directory access is not a probe")) as access:
            self.assertTrue(_probe_executable(root))
        access.assert_not_called()

    def test_exec_probe_fails_when_probe_execution_fails(self):
        result = type("Result", (), {"returncode": 126})()
        with patch("android_toolchain.subprocess.run", return_value=result) as run:
            self.assertFalse(_probe_executable(self.root / "probe-root"))
        command = run.call_args.args[0]
        self.assertNotEqual(Path(command[-1]), self.root / "probe-root")


if __name__ == "__main__":
    unittest.main()
