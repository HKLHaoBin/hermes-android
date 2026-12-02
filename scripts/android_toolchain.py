#!/usr/bin/env python3
"""Android app-private tool catalog and transactional tool store.

The module deliberately does not execute anything from an installed package. It
validates the signed catalog, verifies artifact bytes, extracts into an isolated
slot, and commits a small JSON selection record atomically. User data lives
outside the store root and is never touched by these operations.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import posixpath
import re
import shlex
import shutil
import stat
import struct
import subprocess
import tarfile
import tempfile
import threading
import time
import urllib.request
import uuid
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit

CATALOG_SCHEMA_VERSION = 1
INVENTORY_SCHEMA_VERSION = 1
TARGET_TRIPLE = "linux-arm64-bionic"
TARGET_ABI = "arm64-v8a"
TARGET_LIBC = "bionic"
TARGET_MIN_SDK = 24
TERMUX_PREFIX = "/data/data/com.termux/files/usr"
NON_RUNTIME_SHARE_DIRS = {"doc", "info", "licenses", "man"}
_BINARY_SYSTEM_RUNTIME_LITERALS = {
    b"/bin/sh": b"/system/bin/sh",
    b"/bin/env": b"/system/bin/env",
    b"/dev/null": b"/dev/null",
}
# These package data literals are explicit declarations, not a generic
# "anything below the package runtime root" rule. Other ELF string-table
# entries remain opaque unless they are verified DT_RPATH/DT_RUNPATH values or
# carry one of the explicit labels below.
_BINARY_PACKAGE_RUNTIME_SUFFIXES = {
    "gawk": frozenset({b"/lib/gawk", b"/share/awk", b"/share/locale"}),
    "ncurses": frozenset({b"/etc/termcap", b"/share/misc/termcap", b"/share/terminfo"}),
    "openssl": frozenset({b"/etc/tls", b"/lib/engines-3", b"/lib/ossl-modules"}),
}
# Android app-private roots are longer than the fixed literals shipped by some
# Termux binaries. A short alias under filesDir is activated atomically for the
# selected package. The Android launcher keeps filesDir open on descriptor 3 and
# passes it through terminal children, so this anchor is stable when a shell
# changes cwd; unlike /proc/self/cwd it cannot escape filesDir on chdir.
_RESOURCE_ALIAS_FD = 3
_BINARY_RESOURCE_ALIAS_PREFIX = b"/proc/self/fd/3/.t/"
_RESOURCE_ALIAS_DIRECTORY = ".t"
_BINARY_RESOURCE_TRAILING_DELIMITERS = (b'"', b"'", b")", b"]", b"}", b",", b";")
_OPENSSL_BINARY_RUNTIME_LABELS = (b"MODULESDIR", b"ENGINESDIR", b"OPENSSLDIR")
_TERMUX_LITERAL_START = r"(?:(?<![A-Za-z0-9_.+/-])|(?<=-L))"
_TERMUX_LITERAL_END = r"(?![A-Za-z0-9_.+-])"
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_HEX40 = re.compile(r"^[0-9A-Fa-f]{40}$")
_HEX12 = re.compile(r"^[0-9a-f]{12}$")
_NAME = re.compile(r"^[a-z0-9][a-z0-9+._-]*$")
_RESOURCE_ALIAS_GENERATION = re.compile(r"^(?P<package>[a-z0-9][a-z0-9+._-]*)@(?P<generation>[0-9a-f]{4})$")
_RESOURCE_ALIAS_TEMPORARY = re.compile(
    r"^\.(?P<alias>[a-z0-9][a-z0-9+._-]*(?:@[0-9a-f]{4})?)\.[0-9a-f]{32}\.tmp$"
)


class CatalogError(ValueError):
    """The catalog is malformed or not backed by a verified source lock."""


class PreflightError(RuntimeError):
    """A package cannot be installed on this host before any write begins."""


class TransactionError(RuntimeError):
    """An install transaction failed and its active selection was preserved."""


@dataclass(frozen=True)
class Artifact:
    url: str
    filename: str
    sha256: str
    size: int


@dataclass(frozen=True)
class PackageSpec:
    name: str
    version: str
    architecture: str
    min_sdk: int
    dependencies: tuple[str, ...]
    conflicts: tuple[str, ...]
    entrypoints: tuple[str, ...]
    path: tuple[str, ...]
    ld_library_path: tuple[str, ...]
    install_bytes: int
    artifact: Artifact


@dataclass(frozen=True)
class HostFacts:
    abi: str
    api: int
    libc: str
    root: Path
    free_bytes: int
    exec_probe: bool


@dataclass(frozen=True)
class TransactionLock:
    path: Path
    nonce: str
    pid: int
    start_time: str | None
    handle: Any


def _process_start_time(pid: int) -> str | None:
    """Return a kernel/process start identity when the host exposes one."""
    proc_stat = Path("/proc") / str(pid) / "stat"
    try:
        text = proc_stat.read_text(encoding="ascii")
        fields = text[text.rfind(")") + 2 :].split()
        return fields[19]
    except (OSError, IndexError, ValueError):
        pass
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class FileTime(ctypes.Structure):
            _fields_ = [("low", wintypes.DWORD), ("high", wintypes.DWORD)]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return None
        creation = FileTime()
        exit_time = FileTime()
        kernel_time = FileTime()
        user_time = FileTime()
        try:
            if not kernel32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_time),
                ctypes.byref(kernel_time),
                ctypes.byref(user_time),
            ):
                return None
            return str((creation.high << 32) | creation.low)
        finally:
            kernel32.CloseHandle(handle)
    except (AttributeError, OSError, ValueError):
        return None


def _try_lock_transaction_handle(handle: Any) -> bool:
    if os.name == "nt":
        import msvcrt

        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    import fcntl

    try:
        # Android's native bridge uses java.nio FileChannel locks, which map to
        # POSIX byte-range locks. Use lockf on the same first byte rather than
        # flock so Python installs and native status/reconciliation exclude one
        # another across processes.
        fcntl.lockf(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB, 1, 0, os.SEEK_SET)
        return True
    except (BlockingIOError, OSError):
        return False


def _unlock_transaction_handle(handle: Any) -> None:
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        return
    import fcntl

    try:
        fcntl.lockf(handle.fileno(), fcntl.LOCK_UN, 1, 0, os.SEEK_SET)
    except OSError:
        pass



def _require_safe_rel(value: str, field: str) -> str:
    if not isinstance(value, str) or not value or "\\" in value:
        raise CatalogError(f"invalid {field}")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts:
        raise CatalogError(f"unsafe {field}")
    return path.as_posix()


def _locked_url_path(base_parts: Any, url: str, filename: str, field: str) -> None:
    """Require one canonical, query-free URL path under the locked repository."""
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.netloc != base_parts.netloc
        or parts.query
        or parts.fragment
        or not parts.path
        or "\\" in parts.path
        or "%" in parts.path
    ):
        raise CatalogError(f"{field} is outside the locked repository")
    decoded = unquote(parts.path)
    if "%" in decoded or "\\" in decoded or "\x00" in decoded:
        raise CatalogError(f"{field} contains encoded or alternate path separators")
    path_parts = PurePosixPath(decoded).parts
    if "." in path_parts or ".." in path_parts:
        raise CatalogError(f"{field} contains path traversal")
    canonical = posixpath.normpath(decoded)
    base = base_parts.path.rstrip("/") or "/"
    if canonical != decoded or not canonical.startswith(base.rstrip("/") + "/"):
        raise CatalogError(f"{field} is outside the locked repository")
    if PurePosixPath(canonical).name != filename:
        raise CatalogError(f"{field} filename does not match the locked artifact")


def _storage_version(version: str) -> str:
    """Keep package versions readable while making them valid on Windows and POSIX."""
    return "".join(
        character if character.isalnum() or character in ".-_+" else f"%{ord(character):02X}"
        for character in version
    )


def _valid_storage_generation(version: str, generation: str) -> bool:
    expected = _storage_version(version)
    if generation == expected:
        return True
    prefix = expected + "-"
    return generation.startswith(prefix) and _HEX12.fullmatch(generation[len(prefix):]) is not None


def _canonical_selection_text(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value == value.strip()
        and not any(character.isspace() for character in value)
        and not any(ord(character) < 0x20 for character in value)
    )


def _atomic_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as output:
            json.dump(data, output, ensure_ascii=False, indent=2, sort_keys=True)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _read_json(path: Path, default: Any) -> Any:
    descriptor = -1
    try:
        try:
            before = path.lstat()
        except FileNotFoundError:
            return default
        if (
            _is_reparse_or_symlink(path, before)
            or not stat.S_ISREG(before.st_mode)
            or getattr(before, "st_nlink", 1) != 1
        ):
            raise TransactionError(f"state path is not a regular single-link file: {path}")
        descriptor = _open_no_follow(path, os.O_RDONLY)
        with os.fdopen(descriptor, "rb") as source:
            descriptor = -1
            opened = os.fstat(source.fileno())
            if (
                not stat.S_ISREG(opened.st_mode)
                or getattr(opened, "st_nlink", 1) != 1
                or (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino)
            ):
                raise TransactionError(f"state path changed while opening: {path}")
            data = source.read()
            after = path.lstat()
            opened_after = os.fstat(source.fileno())
            if (
                not stat.S_ISREG(after.st_mode)
                or getattr(after, "st_nlink", 1) != 1
                or (after.st_dev, after.st_ino) != (opened_after.st_dev, opened_after.st_ino)
                or (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino)
            ):
                raise TransactionError(f"state path changed while reading: {path}")
        return json.loads(data.decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise TransactionError(f"cannot read state {path}: {exc}") from exc
    finally:
        if descriptor >= 0:
            try:
                os.close(descriptor)
            except OSError:
                pass


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _tree_bytes(root: Path) -> int:
    if not root.exists():
        return 0
    total = 0
    for path in root.rglob("*"):
        try:
            if path.is_file() and not path.is_symlink():
                total += path.stat().st_size
        except OSError:
            continue
    return total


def _absolute_path(path: Path) -> Path:
    candidate = Path(path)
    return candidate if candidate.is_absolute() else Path.cwd() / candidate


def _is_reparse_or_symlink(path: Path, metadata: os.stat_result | None = None) -> bool:
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    attributes = getattr(metadata, "st_file_attributes", 0)
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _remove_tree_no_follow(root: Path, label: str) -> None:
    """Remove a tree without traversing symlinks or Windows reparse points."""
    current = Path(root)
    try:
        metadata = current.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise TransactionError(f"cannot inspect {label}: {current}") from exc
    if _is_reparse_or_symlink(current, metadata):
        try:
            if stat.S_ISDIR(metadata.st_mode):
                current.rmdir()
            else:
                current.unlink()
        except OSError as exc:
            raise TransactionError(f"cannot remove reparse point from {label}: {current}") from exc
        return
    if not stat.S_ISDIR(metadata.st_mode):
        try:
            current.unlink()
        except OSError as exc:
            raise TransactionError(f"cannot remove {label}: {current}") from exc
        return
    try:
        children = sorted(current.iterdir(), key=lambda item: item.name)
    except OSError as exc:
        raise TransactionError(f"cannot inspect {label}: {current}") from exc
    for child in children:
        _remove_tree_no_follow(child, label)
    try:
        current.rmdir()
    except OSError as exc:
        raise TransactionError(f"cannot remove {label}: {current}") from exc


def _reject_symlink_components(path: Path, label: str) -> Path:
    """Reject symlink/reparse components without resolving through them."""
    absolute = _absolute_path(path)
    current = Path(absolute.anchor)
    if not current:
        raise TransactionError(f"{label} must be absolute")
    for part in absolute.parts[1:]:
        current /= part
        try:
            metadata = current.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise TransactionError(f"cannot inspect {label}: {current}") from exc
        if _is_reparse_or_symlink(current, metadata):
            raise TransactionError(f"{label} contains a symlink or reparse point: {current}")
    return absolute


def _reject_reparse_descendants(path: Path, label: str) -> None:
    """Reject symlink/reparse descendants without traversing through them."""
    root = Path(path)
    try:
        metadata = root.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise TransactionError(f"cannot inspect {label}: {root}") from exc
    pending: list[tuple[Path, os.stat_result]] = [(root, metadata)]
    while pending:
        current, current_metadata = pending.pop()
        if _is_reparse_or_symlink(current, current_metadata):
            raise TransactionError(f"{label} contains a symlink or reparse point: {current}")
        if not stat.S_ISDIR(current_metadata.st_mode):
            continue
        try:
            children = sorted(current.iterdir(), key=lambda item: item.name, reverse=True)
        except OSError as exc:
            raise TransactionError(f"cannot inspect {label}: {current}") from exc
        for child in children:
            try:
                child_metadata = child.lstat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise TransactionError(f"cannot inspect {label}: {child}") from exc
            pending.append((child, child_metadata))


def _ensure_directory_no_follow(path: Path, label: str) -> Path:
    """Create a directory chain while rejecting links at every component."""
    absolute = _absolute_path(path)
    current = Path(absolute.anchor)
    if not current:
        raise TransactionError(f"{label} must be absolute")
    for part in absolute.parts[1:]:
        current /= part
        try:
            metadata = current.lstat()
        except FileNotFoundError:
            try:
                os.mkdir(current)
            except FileExistsError:
                pass
            try:
                metadata = current.lstat()
            except OSError as exc:
                raise TransactionError(f"cannot create {label}: {current}") from exc
        except OSError as exc:
            raise TransactionError(f"cannot inspect {label}: {current}") from exc
        if _is_reparse_or_symlink(current, metadata):
            raise TransactionError(f"{label} contains a symlink or reparse point: {current}")
        if not stat.S_ISDIR(metadata.st_mode):
            raise TransactionError(f"{label} component is not a directory: {current}")
    return absolute


def _validated_store_root(root: Path) -> tuple[Path, Path]:
    """Return a canonical tool root and its approved, real filesDir parent."""
    requested = _reject_symlink_components(Path(root), "toolchain root")
    approved_files_dir = requested.parent
    if not approved_files_dir.exists() or not approved_files_dir.is_dir():
        raise TransactionError("approved filesDir is missing or not a directory")
    _reject_symlink_components(approved_files_dir, "approved filesDir")
    try:
        approved = approved_files_dir.resolve(strict=True)
        canonical = requested.resolve(strict=False)
    except OSError as exc:
        raise TransactionError("cannot canonicalize toolchain root") from exc
    if canonical == approved or not canonical.is_relative_to(approved):
        raise TransactionError("toolchain root is outside approved filesDir")
    if requested.exists() and not requested.is_dir():
        raise TransactionError("toolchain root is not a directory")
    return canonical, approved


def _open_no_follow(path: Path, flags: int, mode: int = 0o600) -> int:
    """Open a final path component without accepting a link/reparse target."""
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        metadata = None
    except OSError as exc:
        raise TransactionError(f"cannot inspect path: {path}") from exc
    if metadata is not None and _is_reparse_or_symlink(path, metadata):
        raise TransactionError(f"refusing symlink or reparse path: {path.name}")
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags | no_follow, mode)
    except OSError as exc:
        raise TransactionError(f"cannot open path without following links: {path}") from exc
    try:
        metadata = path.lstat()
        if _is_reparse_or_symlink(path, metadata):
            raise TransactionError(f"refusing symlink or reparse path: {path.name}")
        opened = os.fstat(descriptor)
        if (
            getattr(metadata, "st_nlink", 1) != 1
            or getattr(opened, "st_nlink", 1) != 1
        ):
            raise TransactionError(f"refusing hard link path: {path.name}")
        if (
            metadata.st_dev != opened.st_dev
            or metadata.st_ino != opened.st_ino
        ):
            raise TransactionError(f"path changed while opening: {path.name}")
        return descriptor
    except Exception:
        try:
            os.close(descriptor)
        except OSError:
            pass
        raise


def _unlink_if_same_file(path: Path, identity: tuple[int, int] | None) -> None:
    """Remove only the regular single-link inode previously opened by us."""
    if identity is None:
        return
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return
    except OSError:
        return
    if (
        _is_reparse_or_symlink(path, metadata)
        or not stat.S_ISREG(metadata.st_mode)
        or getattr(metadata, "st_nlink", 1) != 1
        or (metadata.st_dev, metadata.st_ino) != identity
    ):
        return
    try:
        path.unlink()
    except OSError:
        pass


def _sha256_no_follow(path: Path) -> str:
    """Hash one regular file while binding the descriptor to its path inode."""
    descriptor = _open_no_follow(path, os.O_RDONLY)
    try:
        with os.fdopen(descriptor, "rb") as source:
            descriptor = -1
            path_before = path.lstat()
            opened_before = os.fstat(source.fileno())
            if (
                not stat.S_ISREG(path_before.st_mode)
                or not stat.S_ISREG(opened_before.st_mode)
                or getattr(path_before, "st_nlink", 1) != 1
                or getattr(opened_before, "st_nlink", 1) != 1
                or path_before.st_dev != opened_before.st_dev
                or path_before.st_ino != opened_before.st_ino
            ):
                raise TransactionError(f"file changed while hashing: {path}")
            digest = hashlib.sha256()
            for block in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(block)
            opened_after = os.fstat(source.fileno())
            path_after = path.lstat()
            if (
                not stat.S_ISREG(path_after.st_mode)
                or not stat.S_ISREG(opened_after.st_mode)
                or getattr(path_after, "st_nlink", 1) != 1
                or getattr(opened_after, "st_nlink", 1) != 1
                or path_after.st_dev != opened_after.st_dev
                or path_after.st_ino != opened_after.st_ino
                or path_after.st_dev != path_before.st_dev
                or path_after.st_ino != path_before.st_ino
            ):
                raise TransactionError(f"file changed while hashing: {path}")
        return digest.hexdigest()
    finally:
        if descriptor >= 0:
            try:
                os.close(descriptor)
            except OSError:
                pass


def _writable_probe(root: Path) -> Path:
    candidate = root if root.exists() else root.parent
    return candidate if candidate.exists() else Path.cwd()


def _probe_is_windows() -> bool:
    return os.name == "nt"


def _probe_executable(root: Path) -> bool:
    """Execute a fixed probe file on the target mount, not a directory access check."""
    probe_root = _absolute_path(root)
    probe: Path | None = None
    descriptor: int | None = None
    try:
        _ensure_directory_no_follow(probe_root, "toolchain executable probe root")
        if _probe_is_windows():
            payload = b"@echo off\r\nexit /b 0\r\n"
            suffix = ".cmd"
        else:
            shell = "/system/bin/sh" if Path("/system/bin/sh").is_file() else "/bin/sh"
            payload = f"#!{shell}\nexit 0\n".encode("ascii")
            suffix = ""
        descriptor, name = tempfile.mkstemp(
            prefix=".hermes-exec-probe-",
            suffix=suffix,
            dir=str(probe_root),
        )
        probe = Path(name)
        with os.fdopen(descriptor, "wb") as output:
            descriptor = None
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        metadata = probe.lstat()
        if _is_reparse_or_symlink(probe, metadata) or not stat.S_ISREG(metadata.st_mode):
            return False
        if not _probe_is_windows():
            if not payload.startswith(b"#!"):
                return False
            os.chmod(probe, metadata.st_mode | stat.S_IXUSR)
            if not (probe.stat().st_mode & stat.S_IXUSR):
                return False
            command = [str(probe)]
        else:
            command = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", str(probe)]
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=5,
        )
        return result.returncode == 0
    except (OSError, TransactionError, subprocess.SubprocessError, ValueError):
        return False
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
        if probe is not None:
            try:
                probe.unlink()
            except OSError:
                pass


class Catalog:
    def __init__(self, data: dict[str, Any], packages: dict[str, PackageSpec]):
        self._data = data
        self._packages = packages

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Catalog:
        if not isinstance(data, dict) or data.get("schema_version") != CATALOG_SCHEMA_VERSION:
            raise CatalogError("unsupported catalog schema")
        catalog_id = data.get("catalog_id")
        if not isinstance(catalog_id, str) or not catalog_id:
            raise CatalogError("missing catalog identity")
        target = data.get("target")
        if not isinstance(target, dict):
            raise CatalogError("missing target")
        if target.get("triple") != TARGET_TRIPLE:
            raise CatalogError("unsupported target triple")
        if target.get("abi") != TARGET_ABI:
            raise CatalogError("unsupported ABI")
        if target.get("libc") != TARGET_LIBC:
            raise CatalogError("unsupported libc")
        if type(target.get("min_sdk")) is not int or target["min_sdk"] < TARGET_MIN_SDK:
            raise CatalogError("invalid minimum Android API")

        repository = data.get("repository")
        if not isinstance(repository, dict):
            raise CatalogError("missing repository lock")
        for key in ("inrelease_sha256", "packages_index_sha256"):
            if not isinstance(repository.get(key), str) or not _HEX64.fullmatch(repository[key]):
                raise CatalogError(f"invalid repository {key}")
        for key in ("inrelease_size", "packages_index_size"):
            if type(repository.get(key)) is not int or repository[key] <= 0:
                raise CatalogError(f"invalid repository {key}")
        fingerprint = repository.get("key_fingerprint")
        if not isinstance(fingerprint, str) or not _HEX40.fullmatch(fingerprint):
            raise CatalogError("invalid repository key fingerprint")
        signature = repository.get("signature")
        if not isinstance(signature, dict) or signature.get("type") != "openpgp-inrelease":
            raise CatalogError("missing repository signature")
        if signature.get("status") != "verified" or signature.get("verified_by") != "gpgv":
            raise CatalogError("repository signature is not verified")
        base_url = repository.get("base_url")
        base_parts = urlsplit(base_url) if isinstance(base_url, str) else None
        if (
            base_parts is None
            or base_parts.scheme != "https"
            or not base_parts.netloc
            or not base_parts.path.endswith("/")
            or base_parts.query
            or base_parts.fragment
            or "\\" in base_parts.path
            or "%" in base_parts.path
            or "." in PurePosixPath(base_parts.path).parts
            or ".." in PurePosixPath(base_parts.path).parts
        ):
            raise CatalogError("invalid repository base URL")
        keyring = repository.get("keyring_artifact")
        if not isinstance(keyring, dict):
            raise CatalogError("missing repository keyring artifact")
        keyring_filename = _require_safe_rel(keyring.get("filename", ""), "keyring filename")
        keyring_hash = keyring.get("sha256")
        keyring_size = keyring.get("size")
        keyring_url = keyring.get("url")
        if (
            not isinstance(keyring_url, str)
            or not isinstance(keyring_hash, str)
            or not _HEX64.fullmatch(keyring_hash)
            or type(keyring_size) is not int
            or keyring_size <= 0
        ):
            raise CatalogError("invalid repository keyring artifact")
        _locked_url_path(base_parts, keyring_url, keyring_filename, "repository keyring URL")

        raw_packages = data.get("packages")
        if not isinstance(raw_packages, list) or not raw_packages:
            raise CatalogError("catalog has no packages")
        packages: dict[str, PackageSpec] = {}
        for raw in raw_packages:
            if not isinstance(raw, dict):
                raise CatalogError("invalid package record")
            name = raw.get("name")
            if not isinstance(name, str) or not _NAME.fullmatch(name) or name in packages:
                raise CatalogError(f"invalid or duplicate package name: {name!r}")
            version = raw.get("version")
            if not isinstance(version, str) or not version or "/" in version or "\\" in version:
                raise CatalogError(f"invalid version for {name}")
            if raw.get("architecture") not in ("aarch64", "all"):
                raise CatalogError(f"unsupported package architecture for {name}")
            min_sdk = raw.get("min_sdk")
            if type(min_sdk) is not int or min_sdk < TARGET_MIN_SDK:
                raise CatalogError(f"invalid package minimum API for {name}")
            dependencies = raw.get("dependencies", [])
            if not isinstance(dependencies, list) or any(
                not isinstance(item, str) or not _NAME.fullmatch(item) for item in dependencies
            ):
                raise CatalogError(f"invalid dependencies for {name}")
            conflicts = raw.get("conflicts", [])
            if not isinstance(conflicts, list) or any(
                not isinstance(item, str) or not _NAME.fullmatch(item) for item in conflicts
            ):
                raise CatalogError(f"invalid conflicts for {name}")
            source = raw.get("source")
            if (
                not isinstance(source, dict)
                or not isinstance(source.get("package"), str)
                or not source["package"]
                or not isinstance(source.get("homepage", ""), str)
            ):
                raise CatalogError(f"invalid source provenance for {name}")
            license_name = raw.get("license")
            if not isinstance(license_name, str) or not license_name:
                raise CatalogError(f"invalid license provenance for {name}")
            entrypoints = raw.get("entrypoints", [])
            if not isinstance(entrypoints, list):
                raise CatalogError(f"invalid entrypoints for {name}")
            safe_entrypoints = tuple(_require_safe_rel(item, f"entrypoint for {name}") for item in entrypoints)
            exports = raw.get("exports", {})
            if not isinstance(exports, dict):
                raise CatalogError(f"invalid exports for {name}")

            export_paths = exports.get("path", [])
            export_ld_paths = exports.get("ld_library_path", [])
            if not isinstance(export_paths, list) or not isinstance(export_ld_paths, list):
                raise CatalogError(f"invalid exports for {name}")
            paths = tuple(_require_safe_rel(item, f"PATH export for {name}") for item in export_paths)
            ld_paths = tuple(_require_safe_rel(item, f"library export for {name}") for item in export_ld_paths)
            install_bytes = raw.get("install_bytes")
            if type(install_bytes) is not int or install_bytes <= 0:
                raise CatalogError(f"invalid install_bytes for {name}")
            artifact = raw.get("artifact")
            if not isinstance(artifact, dict):
                raise CatalogError(f"missing artifact for {name}")
            filename = _require_safe_rel(artifact.get("filename", ""), f"artifact filename for {name}")
            sha256 = artifact.get("sha256")
            if not isinstance(sha256, str) or not _HEX64.fullmatch(sha256):
                raise CatalogError(f"invalid artifact hash for {name}")
            size = artifact.get("size")
            if type(size) is not int or size <= 0:
                raise CatalogError(f"invalid artifact size for {name}")
            url = artifact.get("url")
            if not isinstance(url, str):
                raise CatalogError(f"artifact URL is outside the locked repository for {name}")
            _locked_url_path(base_parts, url, filename, f"artifact URL for {name}")
            packages[name] = PackageSpec(
                name=name,
                version=version,
                architecture=raw["architecture"],
                min_sdk=min_sdk,
                dependencies=tuple(dependencies),
                conflicts=tuple(conflicts),
                entrypoints=safe_entrypoints,
                path=paths,
                ld_library_path=ld_paths,
                install_bytes=install_bytes,
                artifact=Artifact(url, filename, sha256, size),
            )
        missing = sorted({dep for package in packages.values() for dep in package.dependencies if dep not in packages})
        if missing:
            raise CatalogError(f"catalog has missing dependencies: {', '.join(missing)}")
        cycles = []
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(package_name: str) -> None:
            if package_name in visited:
                return
            if package_name in visiting:
                cycles.append(package_name)
                return
            visiting.add(package_name)
            for dependency in packages[package_name].dependencies:
                visit(dependency)
            visiting.remove(package_name)
            visited.add(package_name)

        for package_name in packages:
            visit(package_name)
        if cycles:
            raise CatalogError(f"catalog has dependency cycle: {cycles[0]}")
        return cls(data, packages)

    @classmethod
    def load(cls, path: Path) -> Catalog:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise CatalogError(f"cannot load catalog {path}: {exc}") from exc
        return cls.from_dict(data)

    def to_dict(self) -> dict[str, Any]:
        return json.loads(json.dumps(self._data))

    def package(self, name: str) -> PackageSpec:
        try:
            return self._packages[name]
        except KeyError as exc:
            raise CatalogError(f"unknown package: {name}") from exc

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._packages))

    @property
    def target(self) -> dict[str, Any]:
        return dict(self._data["target"])

    @property
    def catalog_id(self) -> str:
        return self._data["catalog_id"]

    @property
    def repository(self) -> dict[str, Any]:
        return dict(self._data["repository"])


class ToolchainStore:
    """Immutable package entries with atomic active/previous selections."""

    _lock = threading.RLock()

    def __init__(self, root: Path, catalog: Catalog):
        self.root, self.approved_files_dir = _validated_store_root(Path(root))
        self.catalog = catalog
        self.entries = self.root / "entries"
        self.staging = self.root / ".staging"
        self.state_path = self.root / "state.json"
        self.facts_path = self.root / "facts.json"

    def _state_entry_references(self, state: dict[str, Any]) -> set[str] | None:
        """Return durable generation references, or None when GC must stop."""
        retained: set[str] = set()
        entries_root = _reject_symlink_components(
            self.entries,
            "toolchain entries directory",
        ).resolve(strict=False)
        invalid = False

        def visit(value: Any) -> None:
            nonlocal invalid
            if isinstance(value, dict):
                if "entry" in value:
                    entry_name = value.get("entry")
                    if not isinstance(entry_name, str):
                        invalid = True
                        return
                    try:
                        entry = self._safe_path(self.root, entry_name)
                        relative = entry.resolve(strict=False).relative_to(entries_root)
                    except (OSError, TransactionError, ValueError):
                        invalid = True
                        return
                    if len(relative.parts) != 2:
                        invalid = True
                        return
                    retained.add((self.entries / relative).relative_to(self.root).as_posix())
                    return
                for child in value.values():
                    visit(child)
            elif isinstance(value, list):
                for child in value:
                    visit(child)

        # Active/previous/rejected are authoritative selection maps. A package
        # value without an exact entry reference is corruption, not an empty
        # selection; recovery must fail closed before destructive GC.
        for field in ("active", "previous", "rejected"):
            if field not in state:
                continue
            selection = state[field]
            if not isinstance(selection, dict):
                invalid = True
                continue
            for package, selected in selection.items():
                if (
                    not isinstance(package, str)
                    or not isinstance(selected, dict)
                    or not _canonical_selection_text(selected.get("version"))
                    or not _canonical_selection_text(selected.get("entry"))
                    or not isinstance(selected.get("entrypoint_sha256"), dict)
                    or not all(
                        _canonical_selection_text(relative)
                        and isinstance(digest, str)
                        and _HEX64.fullmatch(digest)
                        for relative, digest in selected.get("entrypoint_sha256", {}).items()
                    )
                ):
                    invalid = True
                    continue
                visit(selected)

        # Keep the optional transition/history/lease envelopes so recovery
        # cannot reclaim a generation still part of a durable transition.
        for field in ("pending", "historical", "history", "leases"):
            if field in state:
                visit(state[field])
        return None if invalid else retained

    @staticmethod
    def _selection_shapes_valid(state: dict[str, Any]) -> bool:
        """Reject missing selection records without rejecting unsafe entry paths here."""
        for field in ("active", "previous", "rejected"):
            if field not in state:
                continue
            selection = state[field]
            if not isinstance(selection, dict):
                return False
            for package, selected in selection.items():
                if (
                    not isinstance(package, str)
                    or not isinstance(selected, dict)
                    or not _canonical_selection_text(selected.get("version"))
                    or not _canonical_selection_text(selected.get("entry"))
                    or not isinstance(selected.get("entrypoint_sha256"), dict)
                    or not all(
                        _canonical_selection_text(relative)
                        and isinstance(digest, str)
                        and _HEX64.fullmatch(digest)
                        for relative, digest in selected.get("entrypoint_sha256", {}).items()
                    )
                ):
                    return False
        return True

    def _history_for_commit(self, before: dict[str, Any]) -> list[Any]:
        """Append prior selections to durable history without reusing entries."""
        history = before.get("history", [])
        if not isinstance(history, list):
            raise TransactionError("toolchain state history is malformed")
        retained = json.loads(json.dumps(history))
        seen: set[str] = set()

        def collect(value: Any) -> None:
            if isinstance(value, dict):
                entry = value.get("entry")
                if isinstance(entry, str):
                    seen.add(entry)
                for child in value.values():
                    collect(child)
            elif isinstance(value, list):
                for child in value:
                    collect(child)

        collect(retained)
        for field in ("active", "previous"):
            selection = before.get(field, {})
            if not isinstance(selection, dict):
                raise TransactionError(f"toolchain state field is malformed: {field}")
            for package, selected in selection.items():
                if not isinstance(selected, dict) or not isinstance(selected.get("entry"), str):
                    continue
                entry = selected["entry"]
                if entry in seen:
                    continue
                retained.append({
                    "package": package,
                    "version": selected.get("version", ""),
                    "entry": entry,
                })
                seen.add(entry)
        return retained

    def _cleanup_staging_transactions(self) -> None:
        try:
            metadata = self.staging.lstat()
        except FileNotFoundError:
            return
        except OSError as exc:
            raise TransactionError(f"cannot inspect toolchain staging directory: {self.staging}") from exc
        if _is_reparse_or_symlink(self.staging, metadata):
            raise TransactionError(f"toolchain staging directory contains a symlink or reparse point: {self.staging}")
        if not stat.S_ISDIR(metadata.st_mode):
            raise TransactionError("toolchain staging directory is unsafe")
        for child in sorted(self.staging.iterdir(), key=lambda item: item.name):
            child_metadata = child.lstat()
            if _is_reparse_or_symlink(child, child_metadata):
                _remove_tree_no_follow(child, "toolchain staging directory")
            elif stat.S_ISREG(child_metadata.st_mode):
                child.unlink()
            elif stat.S_ISDIR(child_metadata.st_mode):
                _remove_tree_no_follow(child, "toolchain staging directory")
            else:
                child.unlink(missing_ok=True)

    def _resource_alias_target_live(self, target: Path, alias: Path) -> bool:
        try:
            metadata = target.lstat()
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise TransactionError(f"cannot inspect resource alias target: {alias.name}") from exc
        if _is_reparse_or_symlink(target, metadata):
            raise TransactionError(f"resource alias target is a symlink or reparse point: {alias.name}")
        if not stat.S_ISDIR(metadata.st_mode):
            raise TransactionError(f"resource alias target is not a directory: {alias.name}")
        return True

    def _cleanup_orphaned_resource_aliases(self, state: dict[str, Any]) -> None:
        """Remove aliases not backed by a live generation named by state."""
        committed = self._state_entry_references(state)
        if committed is None:
            # A malformed state must not turn alias recovery into destructive GC.
            return
        alias_root = self._resource_alias_root()
        if not alias_root.exists():
            return
        if not alias_root.is_dir():
            raise TransactionError("resource alias directory is unsafe")
        assignments = self._resource_alias_assignments(state)
        for alias in sorted(alias_root.iterdir(), key=lambda item: item.name):
            if _RESOURCE_ALIAS_TEMPORARY.fullmatch(alias.name):
                continue
            target = self._validated_resource_alias_target(alias, assignments)
            relative = target.relative_to(self.root).as_posix()
            live = self._resource_alias_target_live(target, alias)
            if relative not in committed or not live:
                # Unlink only the alias itself; never traverse its target.
                alias.unlink()
            else:
                package = target.relative_to(self.entries).parts[0]
                self._validate_resource_subpaths(package, target)

    def _cleanup_orphaned_entries(self, state: dict[str, Any]) -> None:
        retained = self._state_entry_references(state)
        if retained is None:
            # A malformed selection must not turn recovery into destructive GC.
            return
        retained.update(self._resource_alias_reserved_entries(state))
        try:
            entries_metadata = self.entries.lstat()
        except FileNotFoundError:
            return
        except OSError as exc:
            raise TransactionError(f"cannot inspect toolchain entries directory: {self.entries}") from exc
        if _is_reparse_or_symlink(self.entries, entries_metadata):
            raise TransactionError(f"toolchain entries directory contains a symlink or reparse point: {self.entries}")
        if not stat.S_ISDIR(entries_metadata.st_mode):
            raise TransactionError("toolchain entries directory is unsafe")
        for package_root in sorted(self.entries.iterdir(), key=lambda item: item.name):
            package_metadata = package_root.lstat()
            if _is_reparse_or_symlink(package_root, package_metadata):
                raise TransactionError(
                    f"toolchain package root contains a symlink or reparse point: {package_root.name}"
                )
            if not stat.S_ISDIR(package_metadata.st_mode):
                raise TransactionError(f"toolchain package root is unsafe: {package_root.name}")
            for generation in sorted(package_root.iterdir(), key=lambda item: item.name):
                generation_metadata = generation.lstat()
                if _is_reparse_or_symlink(generation, generation_metadata):
                    raise TransactionError(
                        f"toolchain generation contains a symlink or reparse point: {generation.name}"
                    )
                relative = generation.relative_to(self.root).as_posix()
                if not stat.S_ISDIR(generation_metadata.st_mode):
                    if relative in retained:
                        raise TransactionError(f"retained toolchain generation is not a directory: {generation.name}")
                    try:
                        generation.unlink()
                    except OSError as exc:
                        raise TransactionError(
                            f"cannot remove malformed toolchain generation: {generation.name}"
                        ) from exc
                    continue
                if relative not in retained:
                    # An entry is transactionally complete only once state.json
                    # or a retained historical alias names it. An unreferenced
                    # directory is therefore an incomplete/orphaned generation,
                    # even if staging finished writing its manifest before death.
                    _remove_tree_no_follow(generation, "toolchain orphaned generation")

    def _has_durable_store_data(self) -> bool:
        """Tell missing-state recovery apart from a never-used empty store."""
        alias_root = self._resource_alias_root()
        for candidate in (
            self.entries,
            self.staging,
            self.facts_path,
            self.root / "active.json",
            self.root / "previous.json",
            alias_root,
        ):
            try:
                metadata = candidate.lstat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise TransactionError(f"cannot inspect toolchain recovery marker: {candidate}") from exc
            if _is_reparse_or_symlink(candidate, metadata):
                raise TransactionError(f"toolchain recovery marker is unsafe: {candidate}")
            if stat.S_ISDIR(metadata.st_mode):
                if candidate not in (self.entries, self.staging, alias_root):
                    raise TransactionError(f"toolchain recovery marker is unsafe: {candidate}")
                try:
                    if any(candidate.iterdir()):
                        return True
                except OSError as exc:
                    raise TransactionError(f"cannot inspect toolchain recovery marker: {candidate}") from exc
            else:
                return True
        return False

    def _reconcile_storage(self, state: dict[str, Any]) -> None:
        self._cleanup_temporary_resource_aliases()
        self._cleanup_staging_transactions()
        self._cleanup_orphaned_resource_aliases(state)
        self._cleanup_orphaned_entries(state)

    def _state_locked(self) -> dict[str, Any]:
        missing = object()
        state = _read_json(self.state_path, missing)
        if state is missing:
            if self._has_durable_store_data():
                raise TransactionError("authoritative toolchain state is missing")
            state = {
                "schema_version": INVENTORY_SCHEMA_VERSION,
                "catalog_id": self.catalog.catalog_id,
                "active": {},
                "previous": {},
            }
        if not isinstance(state, dict) or state.get("schema_version") != INVENTORY_SCHEMA_VERSION:
            raise TransactionError("invalid toolchain state schema")
        if state.get("catalog_id") != self.catalog.catalog_id:
            raise TransactionError("toolchain state catalog identity mismatch")
        for key in ("active", "previous"):
            if not isinstance(state.get(key), dict):
                raise TransactionError(f"invalid toolchain state field: {key}")
        if "rejected" in state and not isinstance(state["rejected"], dict):
            raise TransactionError("invalid toolchain state field: rejected")
        if "history" in state and not isinstance(state["history"], list):
            raise TransactionError("invalid toolchain state field: history")
        if "leases" in state and not isinstance(state["leases"], dict):
            raise TransactionError("invalid toolchain state field: leases")
        if not self._selection_shapes_valid(state):
            raise TransactionError("toolchain state selections are malformed")
        # state.json is authoritative. Reconcile crashed temporary aliases,
        # staging transactions, and unreferenced generations while the caller
        # still holds the cross-process transaction lock.
        self._reconcile_storage(state)
        # Materialized aliases may be ahead or behind after a process death, so
        # repair them from the committed active selection before any caller
        # consumes the state.
        assignments = self._resource_alias_assignments(state)
        if assignments:
            self._reconcile_resource_aliases(state["active"], assignments)
        else:
            self._reconcile_resource_aliases(state["active"])
        return state

    def _state(self, transaction_lock: TransactionLock | None = None) -> dict[str, Any]:
        """Read and reconcile one state generation under the transaction lock."""
        if transaction_lock is not None:
            return self._state_locked()
        with self._lock:
            lock = self._acquire_transaction()
            try:
                return self._state_locked()
            finally:
                self._release_transaction(lock)

    def _active_bytes(self, active: dict[str, Any]) -> int:
        return sum(_tree_bytes(self.root / item["entry"]) for item in active.values() if isinstance(item, dict))

    def _selection_bytes(self, *selections: dict[str, Any]) -> int:
        entries = {
            item["entry"]
            for selection in selections
            for item in selection.values()
            if isinstance(item, dict) and isinstance(item.get("entry"), str)
        }
        return sum(_tree_bytes(self.root / entry) for entry in entries)

    def _required_bytes(self, spec: PackageSpec, active: dict[str, Any], previous: dict[str, Any]) -> int:
        # free_bytes comes from shutil.disk_usage(...).free, so retained
        # selections are already accounted for in the available-space input.
        # Only incremental allocation during download/extraction is required.
        normalized_copy = spec.install_bytes
        return spec.artifact.size + spec.install_bytes + normalized_copy + 16 * 1024 * 1024

    def _selection_entry_identity(
        self,
        name: str,
        version: Any,
        entry_name: Any,
    ) -> tuple[Path | None, str]:
        """Return only the exact, canonical package generation named by state."""
        if not isinstance(version, str) or not version:
            return None, "selection version is missing"
        if not isinstance(entry_name, str) or not entry_name or "\\" in entry_name:
            return None, "selection entry is unsafe"
        relative = PurePosixPath(entry_name)
        parts = relative.parts
        if (
            relative.is_absolute()
            or len(parts) != 3
            or parts[0] != "entries"
            or parts[1] != name
            or not _valid_storage_generation(version, parts[2])
            or entry_name != f"entries/{name}/{parts[2]}"
        ):
            return None, "selection entry is not the exact package generation path"

        generation = parts[2]
        expected_entry = self.entries / name / generation
        try:
            entry = self._safe_path(self.root, entry_name)
            if entry != expected_entry or entry.absolute() != expected_entry.absolute():
                return None, "selection entry is not the exact package generation path"
            root_canonical = self.root.resolve(strict=True)
            entries_canonical = self.entries.resolve(strict=True)
            package_canonical = expected_entry.parent.resolve(strict=True)
            expected_canonical = expected_entry.resolve(strict=True)
            for candidate, label in (
                (self.entries, "entries directory"),
                (expected_entry.parent, "package slot"),
                (expected_entry, "generation"),
            ):
                metadata = candidate.lstat()
                if _is_reparse_or_symlink(candidate, metadata):
                    return None, f"selection {label} is a symlink or reparse point"
                if not stat.S_ISDIR(metadata.st_mode):
                    return None, f"selection {label} is not a directory"
            canonical_entry = entry.resolve(strict=True)
        except FileNotFoundError:
            return None, "active entry is missing"
        except (OSError, TransactionError, ValueError) as exc:
            return None, f"selection entry is unsafe: {exc}"

        if (
            canonical_entry != expected_canonical
            or entry.absolute() != canonical_entry
            or expected_entry.absolute() != expected_canonical
            or expected_entry.parent.absolute() != package_canonical
            or not package_canonical.is_relative_to(entries_canonical)
            or not canonical_entry.is_relative_to(root_canonical)
            or not canonical_entry.is_relative_to(entries_canonical)
            or not canonical_entry.is_relative_to(package_canonical)
        ):
            return None, "selection entry is not the exact canonical package generation"
        return entry, ""

    def _selection_status(
        self,
        name: str,
        selected: Any,
        *,
        require_current_version: bool = True,
    ) -> tuple[bool, str]:
        if not isinstance(selected, dict):
            return False, "selection record is malformed"
        try:
            spec = self.catalog.package(name)
        except CatalogError:
            return False, "package is not present in the current catalog"
        version = selected.get("version")
        if not isinstance(version, str) or not version:
            return False, "selection version is missing"
        if require_current_version and version != spec.version:
            return False, f"active version {version} is outdated; catalog requires {spec.version}"
        entry, entry_reason = self._selection_entry_identity(name, version, selected.get("entry"))
        if entry is None:
            return False, entry_reason
        if not entry.is_dir():
            return False, "active entry is missing"
        manifest_path = entry / ".hermes-package.json"
        try:
            manifest_metadata = manifest_path.lstat()
            if (
                _is_reparse_or_symlink(manifest_path, manifest_metadata)
                or not stat.S_ISREG(manifest_metadata.st_mode)
                or getattr(manifest_metadata, "st_nlink", 1) != 1
            ):
                return False, "package manifest is not a regular single-link file"
            manifest = _read_json(manifest_path, None)
        except TransactionError:
            return False, "package manifest is unreadable"
        except OSError:
            return False, "package manifest is unreadable"
        if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
            return False, "package manifest is missing or invalid"
        if (
            manifest.get("name") != name
            or manifest.get("version") != version
            or manifest.get("target") != self.catalog.target["triple"]
        ):
            return False, "package manifest does not match selection"
        manifest_hash = manifest.get("artifact_sha256")
        if not isinstance(manifest_hash, str) or not _HEX64.fullmatch(manifest_hash):
            return False, "package manifest hash is invalid"
        if require_current_version and manifest_hash != spec.artifact.sha256:
            return False, "package manifest hash does not match catalog"
        manifest_entrypoints = manifest.get("entrypoints")
        if not isinstance(manifest_entrypoints, list) or any(not isinstance(item, str) for item in manifest_entrypoints):
            return False, "package manifest entrypoints are invalid"
        if require_current_version and manifest_entrypoints != list(spec.entrypoints):
            return False, "package manifest entrypoints do not match catalog"
        expected_entrypoint_hashes = selected.get("entrypoint_sha256")
        if not isinstance(expected_entrypoint_hashes, dict):
            return False, "selection entrypoint hashes are missing"
        expected_entrypoints = list(spec.entrypoints)
        if set(expected_entrypoint_hashes) != set(expected_entrypoints):
            return False, "selection entrypoint hashes do not match catalog"
        for relative in expected_entrypoints:
            try:
                path = self._safe_path(entry, relative)
            except TransactionError as exc:
                return False, str(exc)
            expected_hash = expected_entrypoint_hashes.get(relative)
            if not isinstance(expected_hash, str) or not _HEX64.fullmatch(expected_hash):
                return False, f"selected entrypoint hash is invalid: {relative}"
            try:
                metadata = path.lstat()
                if (
                    _is_reparse_or_symlink(path, metadata)
                    or not stat.S_ISREG(metadata.st_mode)
                    or getattr(metadata, "st_nlink", 1) != 1
                ):
                    return False, f"declared entrypoint is not a regular single-link file: {relative}"
                actual_hash = _sha256_no_follow(path)
            except (FileNotFoundError, OSError, TransactionError):
                return False, f"declared entrypoint is missing or unreadable: {relative}"
            if actual_hash != expected_hash:
                return False, f"declared entrypoint bytes do not match committed artifact: {relative}"
            try:
                # Windows does not preserve POSIX executable mode bits; Android
                # runs on POSIX and enforces the bit during real activation.
                if os.name != "nt" and not (metadata.st_mode & stat.S_IXUSR):
                    return False, f"declared entrypoint is not executable: {relative}"
            except OSError:
                return False, f"declared entrypoint cannot be inspected: {relative}"
        return True, ""

    def _active_tree_valid(self, name: str, active: dict[str, Any], visiting: set[str] | None = None) -> bool:
        visiting = set() if visiting is None else visiting
        if name in visiting:
            return False
        valid, _ = self._selection_status(name, active.get(name))
        if not valid:
            return False
        visiting.add(name)
        try:
            return all(
                self._active_tree_valid(dependency, active, visiting)
                for dependency in self.catalog.package(name).dependencies
            )
        finally:
            visiting.remove(name)

    def _host_compatible(self, name: str, host: HostFacts) -> bool:
        spec = self.catalog.package(name)
        target = self.catalog.target
        return (
            host.abi == target["abi"]
            and host.api >= max(target["min_sdk"], spec.min_sdk)
            and host.libc == target["libc"]
            and spec.architecture in {"aarch64", "all"}
        )

    def _host_tree_valid(
        self,
        name: str,
        active: dict[str, Any],
        host: HostFacts,
        visiting: set[str] | None = None,
    ) -> bool:
        visiting = set() if visiting is None else visiting
        if name in visiting or not self._host_compatible(name, host):
            return False
        if not self._active_tree_valid(name, active):
            return False
        visiting.add(name)
        try:
            return all(
                self._host_tree_valid(dependency, active, host, visiting)
                for dependency in self.catalog.package(name).dependencies
            )
        finally:
            visiting.remove(name)

    @staticmethod
    def _transaction_owner(lock: Path, handle: Any | None = None) -> dict[str, Any] | None:
        try:
            if handle is None:
                raw = lock.read_bytes()
            else:
                position = handle.tell()
                handle.seek(0)
                raw = handle.read()
                handle.seek(position)
            value = json.loads(raw.decode("utf-8"))
        except (OSError, ValueError, TypeError):
            return None
        return value if isinstance(value, dict) else None

    @staticmethod
    def _transaction_owner_alive(owner: dict[str, Any] | None) -> bool:
        if not isinstance(owner, dict):
            return False
        try:
            pid = int(owner["pid"])
        except (KeyError, TypeError, ValueError):
            return False
        try:
            os.kill(pid, 0)
        except PermissionError:
            return True
        except OSError:
            return False
        expected_start = owner.get("start_time")
        actual_start = _process_start_time(pid)
        if isinstance(expected_start, str) and expected_start and actual_start is not None:
            return expected_start == actual_start
        # If the platform cannot expose process start time, fail closed rather
        # than reclaiming a live PID whose identity cannot be verified.
        return True

    def _acquire_transaction(self) -> TransactionLock:
        _ensure_directory_no_follow(self.root, "toolchain root")
        lock = self.root / ".transaction.lock"
        # Keep one inode for the lifetime of the store. Unlinking a POSIX lock
        # path before releasing flock lets a concurrent caller create and lock
        # a replacement inode while this transaction is still publishing state.
        descriptor = _open_no_follow(
            lock,
            os.O_RDWR | os.O_CREAT,
            0o600,
        )
        handle = os.fdopen(descriptor, "r+b")
        if not _try_lock_transaction_handle(handle):
            handle.close()
            raise TransactionError("another toolchain transaction is active")
        if self._transaction_owner_alive(self._transaction_owner(lock, handle)):
            _unlock_transaction_handle(handle)
            handle.close()
            raise TransactionError("another toolchain transaction is active")
        nonce = uuid.uuid4().hex
        pid = os.getpid()
        start_time = _process_start_time(pid)
        owner = {
            "pid": pid,
            "nonce": nonce,
            "start_time": start_time or "",
            "created_at": time.time(),
        }
        try:
            handle.seek(0)
            handle.truncate()
            handle.write(json.dumps(owner, sort_keys=True).encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        except OSError:
            _unlock_transaction_handle(handle)
            handle.close()
            raise
        return TransactionLock(lock, nonce, pid, start_time, handle)

    @staticmethod
    def _release_transaction(lock: TransactionLock) -> None:
        owner = ToolchainStore._transaction_owner(lock.path, lock.handle)
        owned = False
        if isinstance(owner, dict) and owner.get("nonce") == lock.nonce and owner.get("pid") == lock.pid:
            expected_start = owner.get("start_time")
            actual_start = _process_start_time(lock.pid)
            owned = not (expected_start and actual_start is not None and expected_start != actual_start)
        try:
            if owned:
                # Clear the owner record while the OS lock is still held. The
                # lock inode itself is intentionally retained so the next
                # caller cannot race a path replacement against flock release.
                try:
                    lock.handle.seek(0)
                    lock.handle.truncate()
                    lock.handle.write(b"{}")
                    lock.handle.flush()
                    os.fsync(lock.handle.fileno())
                except OSError:
                    pass
        finally:
            _unlock_transaction_handle(lock.handle)
            lock.handle.close()

    def _preflight_spec(
        self,
        name: str,
        host: HostFacts,
        active: dict[str, Any],
        previous: dict[str, Any],
        *,
        abi: str | None = None,
    ) -> PackageSpec:
        spec = self.catalog.package(name)
        expected = self.catalog.target
        actual_abi = abi or host.abi
        if actual_abi != expected["abi"]:
            raise PreflightError(f"ABI mismatch: host={actual_abi}, package={expected['abi']}")
        if host.api < max(expected["min_sdk"], spec.min_sdk):
            raise PreflightError(f"Android API {host.api} is below package minimum")
        if host.libc != expected["libc"]:
            raise PreflightError(f"unsupported libc: {host.libc}")
        if not host.exec_probe:
            raise PreflightError("app-private executable probe failed")
        probe = _writable_probe(host.root)
        if not os.access(probe, os.W_OK):
            raise PreflightError("app-private tool root is not writable")
        conflicts = [
            package_name
            for package_name in active
            if package_name in spec.conflicts or name in self.catalog.package(package_name).conflicts
        ]
        if conflicts:
            raise PreflightError(f"package conflicts with active package: {', '.join(sorted(conflicts))}")
        missing = [dep for dep in spec.dependencies if not self._host_tree_valid(dep, active, host)]
        if missing:
            raise PreflightError(f"dependency not installed: {', '.join(missing)}")
        required = self._required_bytes(spec, active, previous)
        if host.free_bytes < required:
            raise PreflightError(f"insufficient space: need {required}, have {host.free_bytes}")
        return spec

    def preflight(
        self,
        name: str,
        host: HostFacts,
        *,
        abi: str | None = None,
        _transaction_lock: TransactionLock | None = None,
    ) -> PackageSpec:
        state = self._state(_transaction_lock)
        return self._preflight_spec(name, host, state["active"], state["previous"], abi=abi)

    def _verify_artifact(self, spec: PackageSpec, archive: Path) -> None:
        try:
            size = archive.stat().st_size
        except OSError as exc:
            raise TransactionError(f"cannot read package archive: {exc}") from exc
        if size != spec.artifact.size:
            raise TransactionError(f"artifact size mismatch for {spec.name}")
        if _sha256(archive) != spec.artifact.sha256:
            raise TransactionError(f"artifact SHA-256 mismatch for {spec.name}")

    def _snapshot_verified_artifact(self, spec: PackageSpec, archive: Path, snapshot: Path | None = None) -> bytes:
        """Read and verify one immutable descriptor before extraction consumes it."""
        descriptor = _open_no_follow(archive, os.O_RDONLY)
        try:
            with os.fdopen(descriptor, "rb") as source:
                descriptor = -1
                path_before = archive.lstat()
                opened_before = os.fstat(source.fileno())
                if (
                    not stat.S_ISREG(path_before.st_mode)
                    or not stat.S_ISREG(opened_before.st_mode)
                    or getattr(path_before, "st_nlink", 1) != 1
                    or getattr(opened_before, "st_nlink", 1) != 1
                    or path_before.st_dev != opened_before.st_dev
                    or path_before.st_ino != opened_before.st_ino
                ):
                    raise TransactionError(f"artifact changed while opening: {spec.name}")
                digest = hashlib.sha256()
                total = 0
                data = bytearray()
                while True:
                    block = source.read(1024 * 1024)
                    if not block:
                        break
                    total += len(block)
                    if total > spec.artifact.size:
                        raise TransactionError(f"artifact is larger than catalog for {spec.name}")
                    digest.update(block)
                    data.extend(block)
                path_after = archive.lstat()
                opened_after = os.fstat(source.fileno())
                if (
                    not stat.S_ISREG(path_after.st_mode)
                    or not stat.S_ISREG(opened_after.st_mode)
                    or getattr(path_after, "st_nlink", 1) != 1
                    or getattr(opened_after, "st_nlink", 1) != 1
                    or path_after.st_dev != opened_after.st_dev
                    or path_after.st_ino != opened_after.st_ino
                    or path_after.st_dev != path_before.st_dev
                    or path_after.st_ino != path_before.st_ino
                ):
                    raise TransactionError(f"artifact changed while snapshotting: {spec.name}")
        finally:
            if descriptor >= 0:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
        if total != spec.artifact.size or digest.hexdigest() != spec.artifact.sha256:
            raise TransactionError(f"artifact snapshot does not match catalog for {spec.name}")
        return bytes(data)

    def _download_artifact(self, spec: PackageSpec, destination: Path) -> bytes:
        request = urllib.request.Request(
            spec.artifact.url,
            headers={"User-Agent": "hermes-android-toolchain/1"},
        )
        try:
            metadata = destination.lstat()
        except FileNotFoundError:
            metadata = None
        except OSError as exc:
            raise TransactionError(f"cannot inspect artifact destination for {spec.name}") from exc
        if metadata is not None and _is_reparse_or_symlink(destination, metadata):
            raise TransactionError(f"artifact destination is a symlink or reparse path: {spec.name}")
        if metadata is not None and getattr(metadata, "st_nlink", 1) != 1:
            raise TransactionError(f"artifact destination is a hard link: {spec.name}")
        if metadata is not None and not stat.S_ISREG(metadata.st_mode):
            raise TransactionError(f"artifact destination is not a regular single-link file: {spec.name}")

        try:
            with tempfile.TemporaryFile(mode="w+b", dir=str(destination.parent)) as output:
                private_before = os.fstat(output.fileno())
                total = 0
                digest = hashlib.sha256()
                with urllib.request.urlopen(request, timeout=300) as response:
                    if response.geturl() != spec.artifact.url:
                        raise TransactionError(f"artifact redirect differs from catalog for {spec.name}")
                    while True:
                        block = response.read(1024 * 1024)
                        if not block:
                            break
                        private_now = os.fstat(output.fileno())
                        if (
                            private_now.st_dev != private_before.st_dev
                            or private_now.st_ino != private_before.st_ino
                            or private_now.st_nlink != private_before.st_nlink
                            or private_now.st_nlink > 1
                        ):
                            raise TransactionError(f"private artifact transaction file changed for {spec.name}")
                        total += len(block)
                        if total > spec.artifact.size:
                            raise TransactionError(f"artifact is larger than catalog for {spec.name}")
                        digest.update(block)
                        output.write(block)
                output.flush()
                os.fsync(output.fileno())
                private_after = os.fstat(output.fileno())
                if (
                    private_after.st_dev != private_before.st_dev
                    or private_after.st_ino != private_before.st_ino
                    or private_after.st_nlink != private_before.st_nlink
                    or private_after.st_nlink > 1
                ):
                    raise TransactionError(f"private artifact transaction file changed for {spec.name}")
                if total != spec.artifact.size or digest.hexdigest() != spec.artifact.sha256:
                    raise TransactionError(f"downloaded artifact does not match catalog for {spec.name}")
                output.seek(0)
                return output.read()
        except TransactionError:
            raise
        except OSError as exc:
            raise TransactionError(f"artifact download failed for {spec.name}: {exc}") from exc

    def _safe_path(self, root: Path, name: str) -> Path:
        if not isinstance(name, str) or "\\" in name:
            raise TransactionError("unsafe archive path")
        rel = PurePosixPath(name)
        if rel.is_absolute() or ".." in rel.parts:
            raise TransactionError(f"unsafe archive path: {name}")
        target = root.joinpath(*rel.parts)
        if not target.resolve().is_relative_to(root.resolve()):
            raise TransactionError(f"archive path escapes staging root: {name}")
        return target

    def _ensure_parent(self, root: Path, path: Path) -> None:
        relative = path.relative_to(root)
        _ensure_directory_no_follow(root, "archive staging root")
        current = root
        for part in relative.parts[:-1]:
            current /= part
            _ensure_directory_no_follow(current, "archive parent")

    @staticmethod
    def _open_archive_output(path: Path) -> Any:
        # Validate the existing inode before truncating it. Opening with
        # O_TRUNC first would destroy a hard-linked external target before
        # _open_no_follow can reject the archive output.
        descriptor = _open_no_follow(
            path,
            os.O_WRONLY | os.O_CREAT,
            0o666,
        )
        try:
            os.ftruncate(descriptor, 0)
            return os.fdopen(descriptor, "wb")
        except Exception:
            try:
                os.close(descriptor)
            except OSError:
                pass
            raise

    def _extract_tar(self, stream: Any, destination: Path) -> None:
        with tarfile.open(fileobj=stream, mode="r:*") as archive:
            members = archive.getmembers()
            for member in members:
                target = self._safe_path(destination, member.name)
                if member.isdir():
                    self._ensure_parent(destination, target)
                    _ensure_directory_no_follow(target, "archive directory")
                elif member.isreg():
                    self._ensure_parent(destination, target)
                    source = archive.extractfile(member)
                    if source is None:
                        raise TransactionError(f"missing archive member: {member.name}")
                    with source, self._open_archive_output(target) as output:
                        shutil.copyfileobj(source, output)
                    os.chmod(target, stat.S_IMODE(member.mode) | stat.S_IXUSR if member.mode & stat.S_IXUSR else stat.S_IMODE(member.mode))
                elif member.issym():
                    target_text = member.linkname
                    normalized_target = target_text.replace("\\", "/")
                    if (
                        "\x00" in normalized_target
                        or normalized_target.startswith("//")
                        or re.match(r"^[A-Za-z]:", normalized_target)
                    ):
                        raise TransactionError(f"unsafe symlink target: {member.name}")
                    member_rel = PurePosixPath(member.name)
                    link_target = normalized_target
                    if normalized_target.startswith("/"):
                        absolute_target = PurePosixPath(normalized_target.lstrip("/"))
                        prefix = PurePosixPath("data/data/com.termux/files/usr")
                        if absolute_target.parts[:len(prefix.parts)] != prefix.parts:
                            raise TransactionError(f"unsafe symlink target: {member.name}")
                        link_target = posixpath.relpath(
                            absolute_target.as_posix(), member_rel.parent.as_posix()
                        )
                    resolved_target = PurePosixPath(
                        posixpath.normpath(str(member_rel.parent / link_target))
                    )
                    if resolved_target.is_absolute() or ".." in resolved_target.parts:
                        raise TransactionError(f"unsafe symlink target: {member.name}")
                    self._ensure_parent(destination, target)
                    target.unlink(missing_ok=True)
                    target.symlink_to(link_target)
                else:
                    raise TransactionError(f"unsupported archive member: {member.name}")

    def _extract_zip(self, archive: zipfile.ZipFile, destination: Path) -> None:
        for member in archive.infolist():
            target = self._safe_path(destination, member.filename)
            if member.is_dir():
                self._ensure_parent(destination, target)
                _ensure_directory_no_follow(target, "archive directory")
                continue
            self._ensure_parent(destination, target)
            with archive.open(member) as source, self._open_archive_output(target) as output:
                shutil.copyfileobj(source, output)
            mode = (member.external_attr >> 16) & 0o777
            if mode:
                os.chmod(target, mode)

    def _extract_deb(self, archive: Path | bytes, destination: Path) -> None:
        data = archive if isinstance(archive, bytes) else archive.read_bytes()
        if not data.startswith(b"!<arch>\n"):
            raise TransactionError("not a Debian ar archive")
        position = 8
        data_member = None
        while position < len(data):
            header = data[position:position + 60]
            if len(header) != 60 or header[58:60] != b"`\n":
                raise TransactionError("malformed Debian ar archive")
            name = header[:16].decode("ascii", "replace").strip().rstrip("/")
            try:
                size = int(header[48:58].decode("ascii").strip())
            except ValueError as exc:
                raise TransactionError("malformed Debian ar member size") from exc
            member = data[position + 60:position + 60 + size]
            if name.startswith("data.tar"):
                data_member = member
                break
            position += 60 + size + size % 2
        if data_member is None:
            raise TransactionError("Debian package has no data archive")
        self._extract_tar(io_bytes(data_member), destination)

    def _extract(self, archive: Path, destination: Path, *, verified_bytes: bytes | None = None) -> None:
        suffixes = "".join(archive.suffixes[-2:]).lower()
        stream = io_bytes(verified_bytes) if verified_bytes is not None else None
        if archive.name.endswith(".deb"):
            self._extract_deb(verified_bytes if verified_bytes is not None else archive, destination)
        elif archive.suffix.lower() == ".zip":
            with zipfile.ZipFile(stream if stream is not None else archive) as compressed:
                self._extract_zip(compressed, destination)
        elif suffixes in {".tar.gz", ".tar.xz", ".tar.bz2", ".tar.zst"} or archive.suffix.lower() == ".tar":
            with (stream if stream is not None else archive.open("rb")) as archive_stream:
                self._extract_tar(archive_stream, destination)
        else:
            raise TransactionError(f"unsupported package archive: {archive.name}")
        self._normalize_termux_prefix(destination)

    def _normalize_termux_prefix(self, destination: Path) -> None:
        prefix = destination / "data" / "data" / "com.termux" / "files" / "usr"
        if not prefix.is_dir():
            return
        normalized = destination / ".normalized"
        if normalized.exists():
            shutil.rmtree(normalized)
        shutil.copytree(prefix, normalized, symlinks=True)
        for item in destination.iterdir():
            if item.name != ".normalized":
                if item.is_dir() and not item.is_symlink():
                    shutil.rmtree(item)
                else:
                    item.unlink()
        for item in normalized.iterdir():
            shutil.move(str(item), destination / item.name)
        normalized.rmdir()

    def _relocate_shebang(self, path: Path) -> bool:
        data = path.read_bytes()
        if not data.startswith(b"#!"):
            return False
        newline = data.find(b"\n")
        if newline < 0:
            newline = len(data)
        line = data[:newline]
        if TERMUX_PREFIX.encode() not in line:
            return False
        body = line[2:].strip()
        env_prefix = TERMUX_PREFIX.encode() + b"/bin/env"
        bin_prefix = TERMUX_PREFIX.encode() + b"/bin/"
        if body.startswith(env_prefix):
            replacement = b"#!/system/bin/env" + body[len(env_prefix):]
        elif body.startswith(bin_prefix):
            command = body[len(bin_prefix):].split(None, 1)
            if not command or not command[0]:
                raise TransactionError(f"invalid Termux shebang: {path}")
            replacement = b"#!/system/bin/env " + command[0]
            if len(command) > 1:
                replacement += b" " + command[1]
        else:
            raise TransactionError(f"unsupported absolute Termux shebang: {path}")
        path.write_bytes(replacement + data[newline:])
        return True

    def _relocate_symlink(self, path: Path, root: Path) -> bool:
        target = os.readlink(path)
        if not target.startswith(TERMUX_PREFIX):
            return False
        relative = target[len(TERMUX_PREFIX):].lstrip("/")
        if relative in {"bin/sh", "bin/env"}:
            new_target = f"/system/{relative}"
        else:
            resolved = self._safe_path(root, relative)
            if not resolved.exists():
                raise TransactionError(f"unresolved absolute Termux symlink: {path}")
            new_target = os.path.relpath(resolved, path.parent).replace(os.sep, "/")
        path.unlink()
        path.symlink_to(new_target)
        return True

    @staticmethod
    def _elf_dynamic_path_ranges(data: bytes) -> list[tuple[int, int]]:
        """Return byte ranges for real ELF DT_RPATH/DT_RUNPATH strings.

        A raw byte search is deliberately not used here: ELF string tables also
        contain compiler paths, help text, and unrelated data that must not be
        treated as a dynamic loader search path.
        """
        if len(data) < 16 or data[:4] != b"\x7fELF" or data[5] != 1:
            return []
        elf_class = data[4]
        if elf_class == 2:
            if len(data) < 64:
                return []
            phoff = struct.unpack_from("<Q", data, 32)[0]
            phentsize = struct.unpack_from("<H", data, 54)[0]
            phnum = struct.unpack_from("<H", data, 56)[0]
            ph_min = 56
            ph_type = lambda offset: struct.unpack_from("<I", data, offset)[0]
            ph_offset = lambda offset: struct.unpack_from("<Q", data, offset + 8)[0]
            ph_vaddr = lambda offset: struct.unpack_from("<Q", data, offset + 16)[0]
            ph_filesz = lambda offset: struct.unpack_from("<Q", data, offset + 32)[0]
            dyn_size = 16
            dyn_tag = lambda offset: struct.unpack_from("<q", data, offset)[0]
            dyn_value = lambda offset: struct.unpack_from("<Q", data, offset + 8)[0]
        elif elf_class == 1:
            if len(data) < 52:
                return []
            phoff = struct.unpack_from("<I", data, 28)[0]
            phentsize = struct.unpack_from("<H", data, 42)[0]
            phnum = struct.unpack_from("<H", data, 44)[0]
            ph_min = 32
            ph_type = lambda offset: struct.unpack_from("<I", data, offset)[0]
            ph_offset = lambda offset: struct.unpack_from("<I", data, offset + 4)[0]
            ph_vaddr = lambda offset: struct.unpack_from("<I", data, offset + 8)[0]
            ph_filesz = lambda offset: struct.unpack_from("<I", data, offset + 16)[0]
            dyn_size = 8
            dyn_tag = lambda offset: struct.unpack_from("<i", data, offset)[0]
            dyn_value = lambda offset: struct.unpack_from("<I", data, offset + 4)[0]
        else:
            return []
        if phentsize < ph_min:
            return []
        loads: list[tuple[int, int, int, int]] = []
        dynamic: tuple[int, int] | None = None
        for index in range(phnum):
            offset = phoff + (index * phentsize)
            if offset < 0 or offset + ph_min > len(data):
                return []
            kind = ph_type(offset)
            file_offset = ph_offset(offset)
            virtual_address = ph_vaddr(offset)
            file_size = ph_filesz(offset)
            if file_offset + file_size > len(data):
                return []
            if kind == 1:
                loads.append((virtual_address, file_offset, file_size, file_offset + file_size))
            elif kind == 2:
                dynamic = (file_offset, file_size)
        if dynamic is None:
            return []

        string_table = None
        string_table_size = None
        runpath_offsets: list[int] = []
        dynamic_offset, dynamic_size = dynamic
        for offset in range(dynamic_offset, dynamic_offset + dynamic_size, dyn_size):
            if offset + dyn_size > len(data):
                return []
            tag = dyn_tag(offset)
            value = dyn_value(offset)
            if tag == 0:
                break
            if tag == 5:  # DT_STRTAB
                string_table = value
            elif tag == 10:  # DT_STRSZ
                string_table_size = value
            elif tag in (15, 29):  # DT_RPATH / DT_RUNPATH
                runpath_offsets.append(value)
            elif tag == 1:  # DT_NEEDED; parsed to distinguish a real dynamic table
                continue
        if string_table is None or string_table_size is None:
            return []
        string_file_offset = None
        for virtual_address, file_offset, file_size, _ in loads:
            if virtual_address <= string_table < virtual_address + file_size:
                string_file_offset = file_offset + (string_table - virtual_address)
                break
        if string_file_offset is None or string_file_offset + string_table_size > len(data):
            return []
        ranges = []
        for string_offset in runpath_offsets:
            start = string_file_offset + string_offset
            if start < string_file_offset or start >= string_file_offset + string_table_size:
                return []
            end = data.find(b"\0", start, string_file_offset + string_table_size)
            if end < 0:
                return []
            ranges.append((start, end))
        return ranges

    def _relocate_elf_runpath(self, path: Path, root: Path) -> bool:
        data = bytearray(path.read_bytes())
        if not data.startswith(b"\x7fELF"):
            return False
        changed = False
        for start, end in self._elf_dynamic_path_ranges(bytes(data)):
            old = bytes(data[start:end])
            components = old.split(b":")
            relocated: list[bytes] = []
            saw_termux = False
            for component in components:
                library_name = None
                suffix = b""
                for candidate in ("lib64", "lib"):
                    prefix = f"{TERMUX_PREFIX}/{candidate}".encode()
                    if component == prefix or component.startswith(prefix + b"/"):
                        library_name = candidate
                        suffix = component[len(prefix):]
                        break
                if library_name is None:
                    if TERMUX_PREFIX.encode() in component:
                        raise TransactionError(f"unsupported ELF dynamic path: {path}")
                    relocated.append(component)
                    continue
                saw_termux = True
                library_root = root / library_name
                target = library_root / suffix.decode("utf-8") if suffix else library_root
                relative = os.path.relpath(target, path.parent).replace(os.sep, "/")
                relocated.append(b"$ORIGIN" if relative == "." else f"$ORIGIN/{relative}".encode())
            if not saw_termux:
                continue
            replacement = b":".join(relocated)
            if len(replacement) > len(old):
                raise TransactionError(f"ELF runpath replacement is too long: {path}")
            data[start:end] = replacement + (b"\0" * (len(old) - len(replacement)))
            changed = True
        if changed:
            path.write_bytes(bytes(data))
        return changed

    @staticmethod
    def _binary_path_list(segment: bytes) -> bool:
        """Return whether a NUL-delimited string is an unambiguous path list."""
        components = segment.split(b":")
        return len(components) > 1 and all(
            component in {b"", b".", b".."} or component.startswith(b"/")
            for component in components
        )

    @staticmethod
    def _binary_package_resource_suffix(spec: PackageSpec | None, suffix: bytes) -> bytes | None:
        if spec is None:
            return None
        roots = _BINARY_PACKAGE_RUNTIME_SUFFIXES.get(spec.name, ())
        for root in sorted(roots, key=len, reverse=True):
            if suffix == root or suffix.startswith(root + b"/"):
                return suffix
        return None

    @staticmethod
    def _binary_package_resource_parts(
        spec: PackageSpec | None,
        suffix: bytes,
    ) -> tuple[bytes, bytes] | None:
        resource = ToolchainStore._binary_package_resource_suffix(spec, suffix)
        if resource is not None:
            return resource, b""
        for delimiter in _BINARY_RESOURCE_TRAILING_DELIMITERS:
            if not suffix.endswith(delimiter):
                continue
            resource = ToolchainStore._binary_package_resource_suffix(spec, suffix[:-len(delimiter)])
            if resource is not None:
                return resource, delimiter
        return None

    def _resource_alias_identity(self, runtime_root: Path) -> bytes:
        try:
            relative = Path(runtime_root).resolve(strict=False).relative_to(self.entries.resolve())
        except (OSError, ValueError):
            relative = Path(runtime_root)
        return relative.as_posix().encode("utf-8")

    @staticmethod
    def _resource_alias_candidate(identity: bytes, counter: int) -> str:
        seed = identity if counter == 0 else identity + b"\0" + str(counter).encode("ascii")
        return hashlib.sha256(seed).hexdigest()[:4]

    def _resource_alias_root(self) -> Path:
        return _reject_symlink_components(
            self.root.parent / _RESOURCE_ALIAS_DIRECTORY,
            "resource alias directory",
        )

    def _validate_resource_subpaths(self, package: str, entry: Path) -> None:
        """Reject reparse resource paths that could escape a generation alias."""
        suffixes = _BINARY_PACKAGE_RUNTIME_SUFFIXES.get(package, ())
        if not suffixes:
            return
        try:
            canonical_entry = entry.resolve(strict=True)
        except (OSError, ValueError) as exc:
            raise TransactionError(f"resource subpath root is unsafe: {package}") from exc
        for suffix in sorted(suffixes):
            relative = PurePosixPath(suffix.decode("ascii").lstrip("/"))
            try:
                candidate = self._safe_path(entry, relative.as_posix())
            except (OSError, TransactionError, ValueError) as exc:
                raise TransactionError(
                    f"resource subpath is unsafe: {package}/{relative.as_posix()}"
                ) from exc
            label = f"resource subpath {package}/{relative.as_posix()}"
            _reject_symlink_components(candidate, label)
            _reject_reparse_descendants(candidate, label)
            try:
                canonical = candidate.resolve(strict=False)
            except (OSError, ValueError) as exc:
                raise TransactionError(
                    f"resource subpath cannot be canonicalized: {package}/{relative.as_posix()}"
                ) from exc
            if not canonical.is_relative_to(canonical_entry):
                raise TransactionError(
                    f"resource subpath escapes selected entry: {package}/{relative.as_posix()}"
                )

    def _resource_alias_target_parts(self, alias: Path) -> tuple[Path, str]:
        """Return a safe entry target and package for an alias or temp alias."""
        alias_root = self._resource_alias_root()
        if alias.parent != alias_root:
            raise TransactionError(f"resource alias is outside alias directory: {alias.name}")
        try:
            alias_metadata = alias.lstat()
        except OSError as exc:
            raise TransactionError(f"resource alias is unreadable: {alias.name}") from exc
        if not alias.is_symlink() or not _is_reparse_or_symlink(alias, alias_metadata):
            raise TransactionError(f"resource alias is not a symlink: {alias.name}")
        try:
            entries_path = _reject_symlink_components(self.entries, "toolchain entries directory")
            target = alias.resolve(strict=False)
            root = self.root.resolve()
            entries_root = entries_path.resolve(strict=False)
            relative = target.relative_to(entries_root)
        except (OSError, ValueError) as exc:
            raise TransactionError(f"resource alias target is unsafe: {alias.name}") from exc
        if (
            not target.is_relative_to(root)
            or len(relative.parts) != 2
            or relative.parts[0] not in _BINARY_PACKAGE_RUNTIME_SUFFIXES
        ):
            raise TransactionError(f"resource alias target is unsafe: {alias.name}")
        try:
            target_metadata = target.lstat()
        except FileNotFoundError:
            target_metadata = None
        except OSError as exc:
            raise TransactionError(f"resource alias target is unreadable: {alias.name}") from exc
        if target_metadata is not None and _is_reparse_or_symlink(target, target_metadata):
            raise TransactionError(f"resource alias target is a symlink or reparse point: {alias.name}")
        return target, relative.parts[0]

    def _resource_alias_generation(
        self,
        runtime_root: Path,
        *,
        package: str | None = None,
        ignore_alias: str | None = None,
        assignments: dict[str, str] | None = None,
    ) -> str:
        """Return a compact, collision-safe identity for one package generation."""
        identity = self._resource_alias_identity(runtime_root)
        if package is None:
            return self._resource_alias_candidate(identity, 0)
        target = Path(runtime_root).resolve(strict=False)
        try:
            target_relative = target.relative_to(self.entries.resolve(strict=False)).as_posix()
        except ValueError:
            target_relative = None
        for alias, entry in (assignments or {}).items():
            if alias == ignore_alias or target_relative is None or entry != target_relative:
                continue
            if _RESOURCE_ALIAS_GENERATION.fullmatch(alias) and alias.startswith(f"{package}@"):
                return alias.split("@", 1)[1]
        alias_root = self._resource_alias_root()
        used: set[str] = set()
        existing: list[str] = []
        if alias_root.exists():
            if not alias_root.is_dir():
                raise TransactionError("resource alias directory is unsafe")
            for alias in sorted(alias_root.iterdir(), key=lambda item: item.name):
                if alias.name == ignore_alias or _RESOURCE_ALIAS_TEMPORARY.fullmatch(alias.name):
                    continue
                alias_target, alias_package = self._resource_alias_target_parts(alias)
                if alias_package != package:
                    continue
                match = _RESOURCE_ALIAS_GENERATION.fullmatch(alias.name)
                if match is None:
                    continue
                generation = match.group("generation")
                if alias_target == target:
                    existing.append(generation)
                else:
                    used.add(generation)
        if existing:
            return min(existing)
        for counter in range(0x10000):
            candidate = self._resource_alias_candidate(identity, counter)
            if candidate not in used:
                return candidate
        raise TransactionError(f"resource alias generation namespace exhausted: {package}")

    def _resource_alias_name(
        self,
        name: str,
        entry: Path,
        *,
        ignore_alias: str | None = None,
        assignments: dict[str, str] | None = None,
    ) -> str:
        return f"{name}@{self._resource_alias_generation(entry, package=name, ignore_alias=ignore_alias, assignments=assignments)}"

    def _binary_resource_alias(
        self,
        spec: PackageSpec | None,
        runtime_root: Path,
        suffix: bytes,
    ) -> bytes | None:
        parts = ToolchainStore._binary_package_resource_parts(spec, suffix)
        if spec is None or parts is None:
            return None
        resource, trailing = parts
        alias_name = self._resource_alias_name(spec.name, runtime_root)
        return (
            _BINARY_RESOURCE_ALIAS_PREFIX
            + alias_name.encode("ascii")
            + resource
            + trailing
        )

    def _binary_runtime_replacement(
        self,
        segment: bytes,
        runtime_root: Path,
        spec: PackageSpec | None = None,
    ) -> bytes | None:
        """Relocate one declared NUL-delimited runtime literal.

        ELF string tables contain arbitrary diagnostics, compiler paths, and
        package metadata. Only explicit system literals, explicitly declared
        package resource suffixes, and labeled OpenSSL literals are eligible
        here; DT_RPATH/DT_RUNPATH are handled separately by the dynamic-table
        parser.

        A NUL-delimited literal is fixed-width. Package resources first use the
        final entry path. If that path does not fit, the same declared suffix is
        represented through the short active-package alias. If neither
        component-wise representation fits, the disposable staging transaction
        fails closed instead of truncating or silently leaving a required
        resource stale.
        """
        prefix = TERMUX_PREFIX.encode()

        def replacement_for(component: bytes, indirect: bool = False) -> bytes | None:
            if not component.startswith(prefix):
                return None
            suffix = component[len(prefix):]
            if suffix in _BINARY_SYSTEM_RUNTIME_LITERALS:
                return _BINARY_SYSTEM_RUNTIME_LITERALS[suffix]
            if suffix == b"/tmp" or suffix.startswith(b"/tmp/"):
                return suffix
            resource_parts = self._binary_package_resource_parts(spec, suffix)
            if resource_parts is None:
                return None
            resource_suffix, trailing = resource_parts
            if indirect:
                return self._binary_resource_alias(spec, runtime_root, suffix)
            return runtime_root.as_posix().encode() + resource_suffix + trailing

        def path_list_candidate(indirect: bool) -> tuple[bytes | None, bool]:
            components = segment.split(b":")
            relocated: list[bytes] = []
            changed = False
            for component in components:
                replacement = replacement_for(component, indirect)
                if replacement is None:
                    relocated.append(component)
                else:
                    relocated.append(replacement)
                    changed = True
            if not changed:
                return None, False
            return b":".join(relocated), True

        def labeled_candidate(indirect: bool) -> tuple[bytes | None, bool]:
            if spec is None or spec.name != "openssl":
                return None, False
            for label in _OPENSSL_BINARY_RUNTIME_LABELS:
                if not segment.startswith(label):
                    continue
                remainder = segment[len(label):]
                separator = next((item for item in (b"=", b":") if remainder.startswith(item)), None)
                if separator is None:
                    return None, False
                remainder = remainder[len(separator):]
                whitespace = remainder[: len(remainder) - len(remainder.lstrip(b" \t"))]
                remainder = remainder[len(whitespace):]
                quote = b'"' if remainder.startswith(b'"') else b""
                if quote:
                    remainder = remainder[1:]
                closing_quote = quote if quote and remainder.endswith(quote) else b""
                if closing_quote:
                    remainder = remainder[:-1]
                replacement = replacement_for(remainder, indirect)
                if replacement is None:
                    return None, False
                return (
                    label + separator + whitespace + quote + replacement + closing_quote,
                    True,
                )
            return None, False

        candidates: list[tuple[bytes, bool]] = []
        labeled, changed = labeled_candidate(False)
        if changed and labeled is not None:
            candidates.append((labeled, True))
            indirect_labeled, _ = labeled_candidate(True)
            if indirect_labeled is not None and indirect_labeled != labeled:
                candidates.append((indirect_labeled, True))
        elif ToolchainStore._binary_path_list(segment):
            direct, changed = path_list_candidate(False)
            if changed and direct is not None:
                candidates.append((direct, True))
                indirect, _ = path_list_candidate(True)
                if indirect is not None and indirect != direct:
                    candidates.append((indirect, True))
        else:
            direct = replacement_for(segment)
            if direct is not None:
                candidates.append((direct, True))
                indirect = replacement_for(segment, True)
                if indirect is not None and indirect != direct:
                    candidates.append((indirect, True))

        for candidate, _ in candidates:
            if len(candidate) <= len(segment):
                return candidate
        if candidates:
            raise TransactionError("binary runtime literal replacement is too long")
        return None

    def _relocate_binary_runtime_literals(
        self,
        path: Path,
        runtime_root: Path,
        spec: PackageSpec | None = None,
    ) -> bool:
        data = bytearray(path.read_bytes())
        if not data.startswith(b"\x7fELF") or b"\0" not in data or TERMUX_PREFIX.encode() not in data:
            return False
        changed = False
        start = 0
        while start < len(data):
            end = data.find(b"\0", start)
            if end < 0:
                break
            segment = bytes(data[start:end])
            replacement = self._binary_runtime_replacement(segment, runtime_root, spec)
            if replacement is not None and replacement != segment:
                data[start:end] = replacement + (b"\0" * (len(segment) - len(replacement)))
                changed = True
            start = end + 1
        if changed:
            path.write_bytes(bytes(data))
        return changed

    @staticmethod
    def _runtime_roots(spec: PackageSpec) -> set[str]:
        roots: set[str] = set()
        for relative in (*spec.path, *spec.ld_library_path, *spec.entrypoints):
            parts = PurePosixPath(relative).parts
            if parts:
                roots.add(parts[0])
        return roots

    def _relocate_runtime_literals(
        self,
        path: Path,
        root: Path,
        spec: PackageSpec,
        runtime_root: Path,
    ) -> bool:
        relative = path.relative_to(root)
        if not relative.parts or not self._is_runtime_path(relative, spec):
            return False
        data = path.read_bytes()
        if b"\0" in data:
            return False
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return False
        escaped_prefix = TERMUX_PREFIX.replace("/", r"\/")
        if TERMUX_PREFIX not in text and escaped_prefix not in text:
            return False
        replacement_root = runtime_root.as_posix()
        def replace_literal(source: str, target: str) -> None:
            nonlocal text
            pattern = _TERMUX_LITERAL_START + re.escape(source) + _TERMUX_LITERAL_END
            text = re.sub(pattern, lambda _: target, text)

        escaped_root = replacement_root.replace("/", r"\/")
        replace_literal(
            escaped_prefix + r"\/bin\/sh",
            r"\/system\/bin\/sh",
        )
        replace_literal(
            escaped_prefix + r"\/bin\/env",
            r"\/system\/bin\/env",
        )
        replace_literal(escaped_prefix, escaped_root)
        replace_literal(f"{TERMUX_PREFIX}/bin/sh", "/system/bin/sh")
        replace_literal(f"{TERMUX_PREFIX}/bin/env", "/system/bin/env")
        replace_literal(TERMUX_PREFIX, replacement_root)
        if TERMUX_PREFIX in text or escaped_prefix in text:
            raise TransactionError(f"unrelocated Termux runtime literal: {relative}")
        path.write_bytes(text.encode("utf-8"))
        return True

    @staticmethod
    def _is_runtime_path(relative: PurePosixPath | Path, spec: PackageSpec) -> bool:
        roots = ToolchainStore._runtime_roots(spec)
        if not relative.parts:
            return False
        if relative.parts[0] in roots:
            return True
        if relative.parts[0] in {"etc", "libexec"}:
            return True
        return relative.parts[0] == "share" and (
            len(relative.parts) == 1 or relative.parts[1] not in NON_RUNTIME_SHARE_DIRS
        )

    def _relocate_entry(self, entry: Path, spec: PackageSpec, runtime_root: Path | None = None) -> None:
        """Make extracted Termux scripts, links, and ELF loaders app-private."""
        runtime_root = entry if runtime_root is None else runtime_root
        for dirpath, dirnames, filenames in os.walk(entry, followlinks=False):
            current = Path(dirpath)
            try:
                current_metadata = current.lstat()
            except OSError as exc:
                raise TransactionError(f"cannot inspect package relocation directory: {current}") from exc
            if _is_reparse_or_symlink(current, current_metadata):
                raise TransactionError(f"package relocation directory contains a symlink or reparse point: {current}")
            if not stat.S_ISDIR(current_metadata.st_mode):
                raise TransactionError(f"package relocation path is not a directory: {current}")
            for name in list(dirnames):
                path = current / name
                try:
                    metadata = path.lstat()
                except OSError as exc:
                    raise TransactionError(f"cannot inspect package relocation parent: {path}") from exc
                if _is_reparse_or_symlink(path, metadata):
                    if path.is_symlink():
                        dirnames.remove(name)
                        self._relocate_symlink(path, entry)
                        continue
                    raise TransactionError(f"package relocation parent contains a symlink or reparse point: {path}")
                if not stat.S_ISDIR(metadata.st_mode):
                    raise TransactionError(f"package relocation parent is not a directory: {path}")
            for name in filenames:
                path = current / name
                try:
                    metadata = path.lstat()
                except OSError as exc:
                    raise TransactionError(f"cannot inspect package relocation file: {path}") from exc
                if _is_reparse_or_symlink(path, metadata):
                    if path.is_symlink():
                        self._relocate_symlink(path, entry)
                        continue
                    raise TransactionError(f"package relocation file is a reparse point: {path}")
                if not stat.S_ISREG(metadata.st_mode) or getattr(metadata, "st_nlink", 1) != 1:
                    raise TransactionError(f"package relocation file is not a regular single-link file: {path}")
                self._relocate_shebang(path)
                self._relocate_elf_runpath(path, entry)
                self._relocate_binary_runtime_literals(path, runtime_root, spec)
                self._relocate_runtime_literals(path, entry, spec, runtime_root)

    def _validate_entry(self, spec: PackageSpec, entry: Path) -> None:
        for relative in spec.entrypoints:
            path = self._safe_path(entry, relative)
            try:
                metadata = path.lstat()
                if (
                    _is_reparse_or_symlink(path, metadata)
                    or not stat.S_ISREG(metadata.st_mode)
                    or getattr(metadata, "st_nlink", 1) != 1
                ):
                    raise TransactionError(
                        f"declared entrypoint is not a regular single-link file: {spec.name}/{relative}"
                    )
                mode = metadata.st_mode
                if not (mode & stat.S_IXUSR):
                    os.chmod(path, mode | stat.S_IXUSR)
            except OSError as exc:
                raise TransactionError(f"cannot make entrypoint executable: {relative}") from exc

    def _write_manifest(self, spec: PackageSpec, entry: Path) -> dict[str, str]:
        entrypoint_hashes = {
            relative: _sha256_no_follow(self._safe_path(entry, relative))
            for relative in spec.entrypoints
        }
        _atomic_json(entry / ".hermes-package.json", {
            "schema_version": 1,
            "name": spec.name,
            "version": spec.version,
            "artifact_sha256": spec.artifact.sha256,
            "target": self.catalog.target["triple"],
            "entrypoints": list(spec.entrypoints),
            "entrypoint_sha256": entrypoint_hashes,
        })
        return entrypoint_hashes

    @staticmethod
    def _alias_exists(path: Path) -> bool:
        return path.is_symlink() or path.exists()

    def _cleanup_temporary_resource_aliases(self) -> None:
        alias_root = self._resource_alias_root()
        if not alias_root.exists():
            return
        if not alias_root.is_dir():
            raise TransactionError("resource alias directory is unsafe")
        for alias in sorted(alias_root.iterdir(), key=lambda item: item.name):
            if _RESOURCE_ALIAS_TEMPORARY.fullmatch(alias.name) is None:
                continue
            if not alias.is_symlink():
                raise TransactionError(f"temporary resource alias is not a symlink: {alias.name}")
            # Validate only the target shape. The temporary name is never an
            # authoritative alias and must not participate in generation
            # collision checks or historical retention.
            self._resource_alias_target_parts(alias)
            alias.unlink()

    def _validated_resource_alias_target(
        self,
        alias: Path,
        assignments: dict[str, str] | None = None,
    ) -> Path:
        """Return a canonical package-generation target for one alias."""
        target, package = self._resource_alias_target_parts(alias)
        expected_generation_alias = self._resource_alias_name(
            package,
            target,
            ignore_alias=alias.name,
            assignments=assignments,
        )
        if alias.name not in {package, expected_generation_alias}:
            raise TransactionError(f"resource alias generation does not match target: {alias.name}")
        return target

    def _resource_alias_snapshot(
        self,
        assignments: dict[str, str] | None = None,
    ) -> tuple[bool, dict[str, str | None]]:
        self._cleanup_temporary_resource_aliases()
        alias_root = self._resource_alias_root()
        if not alias_root.exists():
            return False, {}
        if not alias_root.is_dir():
            raise TransactionError("resource alias directory is unsafe")
        snapshot: dict[str, str | None] = {}
        for alias in sorted(alias_root.iterdir(), key=lambda item: item.name):
            self._validated_resource_alias_target(alias, assignments)
            snapshot[alias.name] = os.readlink(alias)
        return True, snapshot

    def _resource_alias_reserved_entries(self, state: dict[str, Any]) -> set[str]:
        """Return live alias targets also named by committed state."""
        committed = self._state_entry_references(state)
        if committed is None:
            return set()
        self._cleanup_temporary_resource_aliases()
        alias_root = self._resource_alias_root()
        if not alias_root.exists():
            return set()
        if not alias_root.is_dir():
            raise TransactionError("resource alias directory is unsafe")
        assignments = self._resource_alias_assignments(state)
        reserved: set[str] = set()
        for alias in alias_root.iterdir():
            target = self._validated_resource_alias_target(alias, assignments)
            relative = target.relative_to(self.root).as_posix()
            if relative in committed and self._resource_alias_target_live(target, alias):
                package = target.relative_to(self.entries).parts[0]
                self._validate_resource_subpaths(package, target)
                reserved.add(relative)
        return reserved

    def _validated_resource_alias_entry(
        self,
        alias: str | None,
        entry: str,
        retained: set[str],
        *,
        strict: bool,
    ) -> Path | None:
        if alias is not None:
            if not isinstance(alias, str):
                raise TransactionError(f"malformed persisted resource alias: {alias!r}")
            match = _RESOURCE_ALIAS_GENERATION.fullmatch(alias)
            if match is None:
                raise TransactionError(f"malformed persisted resource alias: {alias}")
            package = match.group("package")
        else:
            package = None
        if not isinstance(entry, str) or entry != PurePosixPath(entry).as_posix():
            raise TransactionError(f"malformed persisted resource alias target: {entry!r}")
        parts = PurePosixPath(entry).parts
        if len(parts) != 3 or parts[0] != "entries" or parts[1] not in _BINARY_PACKAGE_RUNTIME_SUFFIXES:
            raise TransactionError(f"persisted resource alias target is not a package generation: {entry}")
        if package is not None and package != parts[1]:
            raise TransactionError(f"persisted resource alias package does not match target: {alias}")
        target = self._safe_path(self.root, entry)
        expected = self.entries / parts[1] / parts[2]
        if target != expected or target.absolute() != expected.absolute():
            raise TransactionError(f"persisted resource alias target escapes entries: {entry}")
        if entry not in retained or not expected.is_dir():
            return None
        try:
            entries_metadata = self.entries.lstat()
            package_metadata = expected.parent.lstat()
            generation_metadata = expected.lstat()
            if any(
                _is_reparse_or_symlink(path, metadata) or not stat.S_ISDIR(metadata.st_mode)
                for path, metadata in (
                    (self.entries, entries_metadata),
                    (expected.parent, package_metadata),
                    (expected, generation_metadata),
                )
            ):
                raise TransactionError(f"persisted resource alias target is not a real generation: {entry}")
            manifest = _read_json(expected / ".hermes-package.json", None)
        except FileNotFoundError:
            return None
        if (
            not isinstance(manifest, dict)
            or manifest.get("name") != parts[1]
            or not isinstance(manifest.get("version"), str)
            or not _valid_storage_generation(manifest["version"], parts[2])
        ):
            if strict:
                raise TransactionError(f"persisted resource alias target has an invalid generation: {entry}")
            return None
        self._validate_resource_subpaths(parts[1], expected)
        return expected

    def _resource_alias_assignments(self, state: dict[str, Any]) -> dict[str, str]:
        """Persist generation aliases for every retained history/lease entry."""
        assignments: dict[str, str] = {}
        retained = self._state_entry_references(state)
        if retained is None:
            return {}
        raw = state.get("resource_aliases", {})
        if raw is not None and not isinstance(raw, dict):
            raise TransactionError("persisted resource aliases are malformed")
        for alias, entry in (raw or {}).items():
            target = self._validated_resource_alias_entry(alias, entry, retained, strict=True)
            if target is not None:
                assignments[alias] = entry
        used = set(assignments)
        for entry in sorted(retained):
            parts = PurePosixPath(entry).parts
            if len(parts) != 3 or parts[0] != "entries" or parts[1] not in _BINARY_PACKAGE_RUNTIME_SUFFIXES:
                continue
            if entry in assignments.values():
                continue
            target = self._validated_resource_alias_entry(None, entry, retained, strict=False)
            if target is None:
                continue
            generation = self._resource_alias_generation(
                target,
                package=parts[1],
                assignments=assignments,
            )
            alias = f"{parts[1]}@{generation}"
            if alias in used:
                for counter in range(0x10000):
                    generation = self._resource_alias_candidate(self._resource_alias_identity(target), counter)
                    alias = f"{parts[1]}@{generation}"
                    if alias not in used:
                        break
                else:
                    raise TransactionError(f"resource alias generation namespace exhausted: {parts[1]}")
            assignments[alias] = entry
            used.add(alias)
        return assignments

    def _restore_resource_aliases(self, snapshot: tuple[bool, dict[str, str | None]]) -> None:
        root_existed, links = snapshot
        alias_root = self._resource_alias_root()
        _ensure_directory_no_follow(alias_root, "resource alias directory")
        for alias in sorted(alias_root.iterdir(), key=lambda item: item.name):
            if self._alias_exists(alias):
                if not alias.is_symlink():
                    raise TransactionError(f"resource alias is not a symlink: {alias.name}")
                alias.unlink()
        for name, target in sorted(links.items()):
            if target is not None:
                (alias_root / name).symlink_to(target, target_is_directory=True)
        if not root_existed and alias_root.exists():
            try:
                alias_root.rmdir()
            except OSError:
                pass

    def _resource_alias_targets(
        self,
        active: dict[str, Any],
        *,
        require_integrity: bool = True,
        assignments: dict[str, str] | None = None,
    ) -> dict[str, Path]:
        desired: dict[str, Path] = {}
        for name in sorted(_BINARY_PACKAGE_RUNTIME_SUFFIXES):
            selected = active.get(name)
            if selected is None:
                continue
            if not isinstance(selected, dict) or not isinstance(selected.get("entry"), str):
                continue
            if require_integrity:
                valid, _ = self._selection_status(name, selected)
                if not valid:
                    continue
            entry, _ = self._selection_entry_identity(
                name,
                selected.get("version"),
                selected.get("entry"),
            )
            if entry is not None:
                self._validate_resource_subpaths(name, entry)
                desired[name] = entry
        return desired

    def _resource_generation_alias_targets(
        self,
        active: dict[str, Any],
        *,
        require_integrity: bool = True,
        assignments: dict[str, str] | None = None,
    ) -> dict[str, Path]:
        if assignments is not None:
            return {
                alias: self.root / entry
                for alias, entry in assignments.items()
                if (self.root / entry).is_dir()
            }
        return {
            self._resource_alias_name(name, entry): entry
            for name, entry in self._resource_alias_targets(active, require_integrity=require_integrity).items()
        }

    def _resource_aliases_match(
        self,
        active: dict[str, Any],
        assignments: dict[str, str] | None = None,
    ) -> bool:
        self._cleanup_temporary_resource_aliases()
        desired = self._resource_alias_targets(active, assignments=assignments)
        generation_desired = self._resource_generation_alias_targets(active, assignments=assignments)
        alias_root = self._resource_alias_root()
        if not alias_root.exists():
            return not desired and not generation_desired
        if not alias_root.is_dir():
            raise TransactionError("resource alias directory is unsafe")

        for alias in alias_root.iterdir():
            self._validated_resource_alias_target(alias, assignments)

        for name in sorted(_BINARY_PACKAGE_RUNTIME_SUFFIXES):
            alias = alias_root / name
            if name not in desired:
                if self._alias_exists(alias):
                    return False
                continue
            if not alias.is_symlink():
                return False
            try:
                if alias.resolve() != desired[name].resolve():
                    return False
            except OSError:
                return False

        for name, target in generation_desired.items():
            alias = alias_root / name
            if not alias.is_symlink():
                return False
            try:
                if alias.resolve() != target.resolve():
                    return False
            except OSError:
                return False
        return True

    def _reconcile_resource_aliases(
        self,
        active: dict[str, Any],
        assignments: dict[str, str] | None = None,
    ) -> None:
        self._cleanup_temporary_resource_aliases()
        if not self._resource_aliases_match(active, assignments=assignments):
            self._sync_resource_aliases(active, require_integrity=True, assignments=assignments)

    def _publish_resource_alias(self, temporary: Path, alias: Path) -> None:
        try:
            os.replace(temporary, alias)
            return
        except PermissionError:
            # Windows cannot replace a directory symlink in place. Move the
            # old link as one filesystem operation, publish the new link, and
            # restore the old link if publication fails. The transaction lock
            # fences readers across this platform-specific fallback.
            if os.name != "nt" or not self._alias_exists(alias):
                raise
        backup = alias.parent / f".{alias.name}.{uuid.uuid4().hex}.old"
        os.replace(alias, backup)
        try:
            os.replace(temporary, alias)
        except Exception:
            try:
                os.replace(backup, alias)
            except OSError as restore_error:
                raise TransactionError(f"resource alias publish rollback failed: {restore_error}")
            raise
        backup.unlink()

    def _sync_resource_aliases(
        self,
        active: dict[str, Any],
        *,
        require_integrity: bool = False,
        assignments: dict[str, str] | None = None,
    ) -> tuple[bool, dict[str, str | None]]:
        snapshot = self._resource_alias_snapshot(assignments)
        alias_root = self._resource_alias_root()
        temporary: list[tuple[Path, Path]] = []
        try:
            desired = self._resource_alias_targets(active, require_integrity=require_integrity, assignments=assignments)
            generation_desired = self._resource_generation_alias_targets(active, require_integrity=require_integrity, assignments=assignments)
            _ensure_directory_no_follow(alias_root, "resource alias directory")
            for name, target in generation_desired.items():
                alias = alias_root / name
                if self._alias_exists(alias):
                    if not alias.is_symlink():
                        raise TransactionError(f"resource alias is not a symlink: {name}")
                    try:
                        if alias.resolve() != target.resolve():
                            raise TransactionError(f"generation resource alias target changed: {name}")
                    except OSError as exc:
                        raise TransactionError(f"generation resource alias is unreadable: {name}") from exc
                    continue
                temporary_path = alias_root / f".{name}.{uuid.uuid4().hex}.tmp"
                temporary_path.symlink_to(
                    os.path.relpath(target, alias_root),
                    target_is_directory=True,
                )
                temporary.append((temporary_path, alias))

            for name, target in desired.items():
                alias = alias_root / name
                if self._alias_exists(alias) and not alias.is_symlink():
                    raise TransactionError(f"resource alias is not a symlink: {name}")
                temporary_path = alias_root / f".{name}.{uuid.uuid4().hex}.tmp"
                temporary_path.symlink_to(
                    os.path.relpath(target, alias_root),
                    target_is_directory=True,
                )
                temporary.append((temporary_path, alias))

            for name in sorted(_BINARY_PACKAGE_RUNTIME_SUFFIXES):
                alias = alias_root / name
                if name not in desired and self._alias_exists(alias):
                    if not alias.is_symlink():
                        raise TransactionError(f"resource alias is not a symlink: {name}")
                    alias.unlink()

            for temporary_path, alias in temporary:
                self._publish_resource_alias(temporary_path, alias)
        except Exception as exc:
            for temporary_path, _ in temporary:
                temporary_path.unlink(missing_ok=True)
            try:
                self._restore_resource_aliases(snapshot)
            except (OSError, TransactionError, ValueError) as restore_error:
                raise TransactionError(f"resource alias rollback failed: {restore_error}") from exc
            if isinstance(exc, TransactionError):
                raise
            raise TransactionError(f"resource alias activation failed: {exc}") from exc
        return snapshot

    def _facts(self, active: dict[str, Any]) -> dict[str, Any]:
        rows = {}
        for name, selected in sorted(active.items()):
            spec = self.catalog.package(name)
            rows[name] = {
                "version": selected["version"],
                "entry": selected["entry"],
                "sha256": spec.artifact.sha256,
                "target": self.catalog.target["triple"],
                "path": [f"{selected['entry']}/{item}" for item in spec.path],
                "ld_library_path": [f"{selected['entry']}/{item}" for item in spec.ld_library_path],
                "dependencies": list(spec.dependencies),
                "conflicts": list(spec.conflicts),
            }
        return {
            "schema_version": INVENTORY_SCHEMA_VERSION,
            "catalog_id": self.catalog.catalog_id,
            "packages": rows,
        }

    def _validated_facts(self, state: dict[str, Any]) -> dict[str, dict[str, Any]]:
        facts = state.get("facts")
        if not isinstance(facts, dict) or facts.get("schema_version") != INVENTORY_SCHEMA_VERSION:
            raise TransactionError("toolchain facts are missing or malformed")
        if facts.get("catalog_id") != self.catalog.catalog_id:
            raise TransactionError("toolchain facts catalog identity mismatch")
        packages = facts.get("packages")
        if not isinstance(packages, dict):
            raise TransactionError("toolchain facts packages are malformed")

        # The facts envelope and catalog identity are generation-wide invariants,
        # but one bad active row must not poison unrelated healthy exports. Keep
        # only rows that match their own authoritative selection and catalog
        # declaration; environment() applies the dependency/host checks below.
        valid_packages: dict[str, dict[str, Any]] = {}
        for name, selected in state["active"].items():
            if not isinstance(name, str) or not isinstance(selected, dict):
                continue
            try:
                spec = self.catalog.package(name)
            except CatalogError:
                continue
            row = packages.get(name)
            if not isinstance(row, dict):
                continue
            expected_path = [f"{selected.get('entry')}/{item}" for item in spec.path]
            expected_ld = [f"{selected.get('entry')}/{item}" for item in spec.ld_library_path]
            if (
                row.get("entry") != selected.get("entry")
                or row.get("version") != selected.get("version")
                or row.get("sha256") != spec.artifact.sha256
                or row.get("target") != self.catalog.target["triple"]
                or row.get("path") != expected_path
                or row.get("ld_library_path") != expected_ld
                or row.get("dependencies") != list(spec.dependencies)
                or row.get("conflicts") != list(spec.conflicts)
            ):
                continue
            valid_packages[name] = row
        return valid_packages

    def _facts_tree_valid(
        self,
        name: str,
        active: dict[str, Any],
        facts: dict[str, dict[str, Any]],
        host: HostFacts,
        visiting: set[str] | None = None,
    ) -> bool:
        visiting = set() if visiting is None else visiting
        if name in visiting or name not in facts:
            return False
        try:
            if not self._host_tree_valid(name, active, host):
                return False
            spec = self.catalog.package(name)
        except (CatalogError, TransactionError):
            return False
        visiting.add(name)
        try:
            return all(
                self._facts_tree_valid(dependency, active, facts, host, visiting)
                for dependency in spec.dependencies
            )
        finally:
            visiting.remove(name)

    def _commit(
        self,
        active: dict[str, Any],
        previous: dict[str, Any],
        operation: str,
        *,
        before: dict[str, Any] | None = None,
    ) -> None:
        facts = self._facts(active)
        prior = before or {}
        history = self._history_for_commit(prior) if before is not None else []
        leases = prior.get("leases", {})
        if not isinstance(leases, dict):
            raise TransactionError("toolchain state leases are malformed")
        leases = json.loads(json.dumps(leases))
        resource_aliases = self._resource_alias_assignments({**prior, "active": active, "previous": previous})
        state = {
            "schema_version": INVENTORY_SCHEMA_VERSION,
            "catalog_id": self.catalog.catalog_id,
            "operation": operation,
            "active": active,
            "previous": previous,
            "history": history,
            "leases": leases,
            "resource_aliases": resource_aliases,
            "facts": facts,
        }
        alias_snapshot = self._sync_resource_aliases(active, assignments=resource_aliases)
        try:
            _atomic_json(self.root / "active.json", active)
            _atomic_json(self.root / "previous.json", previous)
            _atomic_json(self.facts_path, facts)
            # state.json is the authoritative commit point; aliases and
            # materialized files may lag after process death and are regenerated
            # from this committed selection at the next state read.
            _atomic_json(self.state_path, state)
        except Exception as exc:
            try:
                self._restore_resource_aliases(alias_snapshot)
            except (OSError, TransactionError, ValueError) as restore_error:
                raise TransactionError(f"resource alias rollback failed: {restore_error}") from exc
            raise

    def _stage_package(
        self,
        spec: PackageSpec,
        archive: Path | None,
        host: HostFacts,
        active: dict[str, Any],
        previous: dict[str, Any],
        transaction: Path,
        created_entries: list[Path],
        *,
        preflighted: bool = False,
        durable_state: dict[str, Any] | None = None,
    ) -> None:
        if not preflighted:
            self._preflight_spec(spec.name, host, active, previous)
        package_transaction = transaction / spec.name
        stage = package_transaction / "package"
        state_for_retention = durable_state or {"active": active, "previous": previous}
        retained = self._state_entry_references(state_for_retention)
        if retained is None:
            raise TransactionError("toolchain state history or leases are malformed")
        reserved = set(retained)
        for selection in (active, previous):
            for selected in selection.values():
                if isinstance(selected, dict) and isinstance(selected.get("entry"), str):
                    reserved.add(selected["entry"])
        reserved.update(self._resource_alias_reserved_entries(state_for_retention))
        entry = self.entries / spec.name / _storage_version(spec.version)
        if entry.relative_to(self.root).as_posix() in reserved:
            while True:
                candidate = self.entries / spec.name / f"{_storage_version(spec.version)}-{uuid.uuid4().hex[:12]}"
                candidate_name = candidate.relative_to(self.root).as_posix()
                if candidate_name not in reserved and not candidate.exists():
                    entry = candidate
                    break
        try:
            _ensure_directory_no_follow(self.staging, "toolchain staging directory")
            _ensure_directory_no_follow(transaction, "toolchain transaction directory")
            _ensure_directory_no_follow(stage, "toolchain package staging directory")
            source = Path(archive) if archive is not None else package_transaction / spec.artifact.filename
            if archive is None:
                verified_bytes = self._download_artifact(spec, source)
            else:
                verified_source = package_transaction / f"verified-{spec.artifact.filename}"
                verified_bytes = self._snapshot_verified_artifact(spec, source, verified_source)
            verified_source = package_transaction / f"verified-{spec.artifact.filename}"
            self._extract(verified_source, stage, verified_bytes=verified_bytes)
            self._relocate_entry(stage, spec, runtime_root=entry)
            self._validate_entry(spec, stage)
            entrypoint_hashes = self._write_manifest(spec, stage)
            _ensure_directory_no_follow(entry.parent, f"toolchain package root for {spec.name}")
            if entry.is_symlink():
                raise TransactionError(f"toolchain entry is a symlink: {entry}")
            if entry.exists():
                raise TransactionError(f"toolchain entry already exists: {entry}")
            os.replace(stage, entry)
            created_entries.append(entry)
            active[spec.name] = {
                "version": spec.version,
                "entry": entry.relative_to(self.root).as_posix(),
                "entrypoint_sha256": entrypoint_hashes,
            }
        except (CatalogError, PreflightError, TransactionError):
            raise
        except (OSError, ValueError, zipfile.BadZipFile, tarfile.TarError) as exc:
            raise TransactionError(f"install failed for {spec.name}: {exc}") from exc

    @staticmethod
    def _discard_created_entries(entries: Iterable[Path]) -> None:
        for entry in reversed(list(entries)):
            shutil.rmtree(entry, ignore_errors=True)

    def install(self, name: str, archive: Path | None, host: HostFacts) -> dict[str, Any]:
        with self._lock:
            transaction_lock = self._acquire_transaction()
            transaction = self.staging / uuid.uuid4().hex
            created_entries: list[Path] = []
            try:
                before = self._state(transaction_lock)
                active = dict(before["active"])
                sampled_host = self._sample_host_free_bytes(host)
                self.preflight(name, sampled_host, _transaction_lock=transaction_lock)
                self._stage_package(
                    self.catalog.package(name),
                    archive,
                    sampled_host,
                    active,
                    before["previous"],
                    transaction,
                    created_entries,
                    preflighted=True,
                    durable_state=before,
                )
                self._commit(active, before["active"], "install", before=before)
                created_entries.clear()
                return self.inventory(
                    self._sample_host_free_bytes(host),
                    _transaction_lock=transaction_lock,
                )
            except Exception:
                self._discard_created_entries(created_entries)
                raise
            finally:
                shutil.rmtree(transaction, ignore_errors=True)
                self._release_transaction(transaction_lock)

    def update(self, name: str, archive: Path | None, host: HostFacts) -> dict[str, Any]:
        return self.install(name, archive, host)

    def _sample_host_free_bytes(self, host: HostFacts) -> HostFacts:
        try:
            free_bytes = shutil.disk_usage(_writable_probe(self.root)).free
        except OSError:
            return host
        return HostFacts(host.abi, host.api, host.libc, host.root, free_bytes, host.exec_probe)

    def install_closure(
        self,
        names: Iterable[str],
        host: HostFacts,
        archives: dict[str, Path] | None = None,
    ) -> dict[str, Any]:
        order: list[str] = []
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(package_name: str) -> None:
            if package_name in visited:
                return
            if package_name in visiting:
                raise TransactionError(f"dependency cycle involving {package_name}")
            spec = self.catalog.package(package_name)
            visiting.add(package_name)
            for dependency in spec.dependencies:
                visit(dependency)
            visiting.remove(package_name)
            visited.add(package_name)
            order.append(package_name)

        requested = list(names)
        if not requested:
            raise TransactionError("at least one package is required")
        for package_name in requested:
            visit(package_name)
        with self._lock:
            transaction_lock = self._acquire_transaction()
            transaction = self.staging / uuid.uuid4().hex
            created_entries: list[Path] = []
            try:
                before = self._state(transaction_lock)
                active = dict(before["active"])
                for package_name in order:
                    sampled_host = self._sample_host_free_bytes(host)
                    # Re-run the complete host preflight even when the selected
                    # entry already matches the catalog. A valid-on-disk entry
                    # must not bypass API/ABI/libc, writable-root, dependency,
                    # conflict, or space checks for the current host.
                    self._preflight_spec(
                        package_name,
                        sampled_host,
                        active,
                        before["previous"],
                    )
                    selected = active.get(package_name)
                    valid, _ = self._selection_status(package_name, selected)
                    if valid:
                        continue
                    archive = archives.get(package_name) if archives else None
                    self._stage_package(
                        self.catalog.package(package_name),
                        archive,
                        sampled_host,
                        active,
                        before["previous"],
                        transaction,
                        created_entries,
                        preflighted=True,
                        durable_state=before,
                    )
                for package_name in requested:
                    if not self._host_tree_valid(package_name, active, host):
                        raise TransactionError(f"host-compatible dependency closure is invalid for {package_name}")
                if active != before["active"]:
                    self._commit(active, before["active"], "install-closure", before=before)
                created_entries.clear()
                return self.inventory(
                    self._sample_host_free_bytes(host),
                    _transaction_lock=transaction_lock,
                )
            except Exception:
                self._discard_created_entries(created_entries)
                raise
            finally:
                shutil.rmtree(transaction, ignore_errors=True)
                self._release_transaction(transaction_lock)

    def environment(
        self,
        host: HostFacts,
        *,
        _transaction_lock: TransactionLock | None = None,
    ) -> dict[str, list[str]]:
        state = self._state(_transaction_lock)
        facts = self._validated_facts(state)
        path_entries: list[str] = []
        ld_entries: list[str] = []
        for name in sorted(state["active"]):
            if name not in facts or not self._facts_tree_valid(name, state["active"], facts, host):
                continue
            package_facts = facts[name]
            for field, output in (("path", path_entries), ("ld_library_path", ld_entries)):
                values = package_facts.get(field, [])
                if not isinstance(values, list):
                    continue
                for relative in values:
                    if not isinstance(relative, str) or not relative:
                        continue
                    exported = self._canonical_export_path(name, state["active"].get(name), relative)
                    if exported is not None:
                        output.append(exported)
        return {"path": list(dict.fromkeys(path_entries)), "ld_library_path": list(dict.fromkeys(ld_entries))}

    def _canonical_export_path(self, name: str, selected: Any, relative: str) -> str | None:
        """Return an export only when it stays inside its selected generation."""
        if not isinstance(selected, dict) or not isinstance(selected.get("entry"), str):
            return None
        entry, _ = self._selection_entry_identity(
            name,
            selected.get("version"),
            selected.get("entry"),
        )
        if entry is None:
            return None
        try:
            selected_entry = entry.resolve()
            exported = self._safe_path(self.root, relative).resolve()
            if not exported.is_relative_to(self.root.resolve()) or not exported.is_relative_to(selected_entry):
                return None
            return str(exported)
        except (OSError, TransactionError, ValueError):
            return None

    def remove(self, name: str) -> dict[str, Any]:
        with self._lock:
            transaction_lock = self._acquire_transaction()
            try:
                before = self._state(transaction_lock)
                if name not in before["active"]:
                    raise TransactionError(f"package is not active: {name}")
                active = dict(before["active"])
                dependents = [
                    package_name
                    for package_name in active
                    if package_name != name and name in self.catalog.package(package_name).dependencies
                ]
                if dependents:
                    raise TransactionError(f"package is required by active packages: {', '.join(sorted(dependents))}")
                remove = {name}
                changed = True
                while changed:
                    changed = False
                    for removed_name in tuple(remove):
                        for dependency in self.catalog.package(removed_name).dependencies:
                            if dependency not in active or dependency in remove:
                                continue
                            other_users = [
                                other for other in active
                                if other not in remove and dependency in self.catalog.package(other).dependencies
                            ]
                            if not other_users:
                                remove.add(dependency)
                                changed = True
                for package_name in remove:
                    active.pop(package_name, None)
                self._commit(active, before["active"], "remove", before=before)
                return {"active": active, "removed": sorted(remove)}
            finally:
                self._release_transaction(transaction_lock)

    def rollback(self, host: HostFacts) -> dict[str, Any]:
        with self._lock:
            transaction_lock = self._acquire_transaction()
            try:
                state = self._state(transaction_lock)
                previous = state["previous"]
                if not previous:
                    raise TransactionError("no rollback selection is available")
                for name, selected in previous.items():
                    valid, reason = self._selection_status(name, selected, require_current_version=True)
                    if not valid:
                        raise TransactionError(f"rollback requires the current catalog for {name}: {reason}")
                    if not self._host_tree_valid(name, previous, host):
                        raise TransactionError(f"rollback dependency closure is invalid for {name}")
                self._commit(previous, state["active"], "rollback", before=state)
                return {"active": previous, "previous": state["active"]}
            finally:
                self._release_transaction(transaction_lock)

    def inventory(
        self,
        host: HostFacts,
        *,
        _transaction_lock: TransactionLock | None = None,
    ) -> dict[str, Any]:
        state = self._state(_transaction_lock)
        active = state["active"]
        rows = []
        for name in self.catalog.names():
            spec = self.catalog.package(name)
            reason = ""
            if name in active:
                valid, reason = self._selection_status(name, active[name])
                if not self._host_compatible(name, host):
                    status = "unsupported"
                    reason = "host ABI/API/libc/architecture does not match"
                elif valid:
                    missing = [dep for dep in spec.dependencies if not self._host_tree_valid(dep, active, host)]
                    if missing:
                        status = "blocked"
                        reason = f"dependency not installed: {', '.join(missing)}"
                    else:
                        status = "active"
                elif "outdated" in reason:
                    status = "outdated"
                else:
                    status = "corrupt"
            elif not self._host_compatible(name, host):
                status, reason = "unsupported", "host ABI/API/libc/architecture does not match"
            else:
                missing = [
                    dep for dep in spec.dependencies
                    if not self._active_tree_valid(dep, active)
                ]
                conflicts = [
                    package_name
                    for package_name in active
                    if package_name in self.catalog.names()
                    and (package_name in spec.conflicts or name in self.catalog.package(package_name).conflicts)
                ]
                status = "blocked" if missing or conflicts else "available"
                if missing:
                    reason = f"dependency not installed: {', '.join(missing)}"
                elif conflicts:
                    reason = f"conflicts with active package: {', '.join(sorted(conflicts))}"
            rows.append({
                "name": name,
                "version": spec.version,
                "state": status,
                "reason": reason,
                "dependencies": list(spec.dependencies),
                "conflicts": list(spec.conflicts),
                "sha256": spec.artifact.sha256,
            })
        return {
            "schema_version": INVENTORY_SCHEMA_VERSION,
            "catalog_id": self.catalog.catalog_id,
            "catalog_schema_version": CATALOG_SCHEMA_VERSION,
            "target": self.catalog.target,
            "repository": self.catalog.repository,
            "root": str(self.root),
            "active": active,
            "previous": state["previous"],
            "packages": rows,
        }


def io_bytes(data: bytes):
    import io
    return io.BytesIO(data)


def _cli_catalog(path: str) -> Catalog:
    return Catalog.load(Path(path))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="android-toolchain")
    parser.add_argument("--catalog", required=True)
    parser.add_argument("--root", required=True)
    parser.add_argument("--abi", default=TARGET_ABI)
    parser.add_argument("--api", type=int, default=35)
    parser.add_argument("--libc", default=TARGET_LIBC)
    parser.add_argument("--free-bytes", type=int, default=None)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("inventory")
    preflight = sub.add_parser("preflight")
    preflight.add_argument("name")
    for command in ("install", "update"):
        command_parser = sub.add_parser(command)
        command_parser.add_argument("name")
        command_parser.add_argument("--archive", type=Path)
    closure = sub.add_parser("install-closure")
    closure.add_argument("names", nargs="+")
    env = sub.add_parser("env")
    env.add_argument("--shell", action="store_true")
    remove = sub.add_parser("remove")
    remove.add_argument("name")
    sub.add_parser("rollback")
    args = parser.parse_args(argv)
    catalog = _cli_catalog(args.catalog)
    root = Path(args.root)
    store = ToolchainStore(root, catalog)
    probe = _writable_probe(root)
    free_bytes = args.free_bytes if args.free_bytes is not None else shutil.disk_usage(probe).free
    host = HostFacts(args.abi, args.api, args.libc, root, free_bytes, _probe_executable(root))
    try:
        if args.command == "inventory":
            result = store.inventory(host)
        elif args.command == "preflight":
            spec = store.preflight(args.name, host)
            state = store._state()
            result = {
                "ok": True,
                "package": spec.name,
                "version": spec.version,
                "required_bytes": store._required_bytes(
                    spec, state["active"], state["previous"]
                ),
            }
        elif args.command in {"install", "update"}:
            result = getattr(store, args.command)(args.name, args.archive, host)
        elif args.command == "install-closure":
            result = store.install_closure(args.names, host)
        elif args.command == "env":
            result = store.environment(host)
        elif args.command == "remove":
            result = store.remove(args.name)
        else:
            result = store.rollback(host)
    except (CatalogError, PreflightError, TransactionError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 2
    if args.command == "env" and args.shell:
        print(f"export HERMES_ANDROID_TOOLCHAIN_PATH={shlex.quote(':'.join(result['path']))}")
        print(f"export HERMES_ANDROID_TOOLCHAIN_LD_LIBRARY_PATH={shlex.quote(':'.join(result['ld_library_path']))}")
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
