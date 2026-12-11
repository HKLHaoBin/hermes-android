"""Deterministic, secret-free identity helpers for payload manifests."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Mapping

_SECRET_WORDS = ("secret", "token", "password", "passwd", "private", "credential", "apikey", "api_key")
_HEX64 = set("0123456789abcdef")


def _reject_secrets(value: Any, path: str = "$") -> None:
    if isinstance(value, Mapping):
        for key, child in value.items():
            if not isinstance(key, str):
                raise ValueError(f"non-string key at {path}")
            normalized = key.lower().replace("-", "_")
            if any(word in normalized for word in _SECRET_WORDS):
                raise ValueError(f"secret-looking field rejected: {path}.{key}")
            _reject_secrets(child, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, child in enumerate(value):
            _reject_secrets(child, f"{path}[{index}]")
    elif isinstance(value, (bytes, bytearray)):
        raise ValueError(f"raw material rejected at {path}")


def canonical_json_bytes(value: Any) -> bytes:
    """Return stable UTF-8 JSON, rejecting secret-looking structures."""
    _reject_secrets(value)
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                          allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError("value is not canonical JSON") from exc


def sha256_bytes(data: bytes) -> str:
    if not isinstance(data, bytes):
        raise TypeError("data must be bytes")
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: os.PathLike[str] | str) -> str:
    with Path(path).open("rb") as stream:
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_tree(root: os.PathLike[str] | str) -> str:
    """Hash regular-file relative paths and bytes; reject symlinks and special files."""
    base = Path(root)
    if not base.is_dir() or base.is_symlink():
        raise ValueError("tree root must be a real directory")
    entries = []
    for current, dirs, files in os.walk(base, followlinks=False):
        current_path = Path(current)
        for name in dirs + files:
            path = current_path / name
            relative = path.relative_to(base).as_posix()
            if path.is_symlink():
                raise ValueError(f"symlink rejected: {relative}")
            if path.is_file():
                entries.append((relative, path))
            elif not path.is_dir():
                raise ValueError(f"special file rejected: {relative}")
    digest = hashlib.sha256()
    for relative, path in sorted(entries):
        name = relative.encode("utf-8")
        data = path.read_bytes()
        digest.update(len(name).to_bytes(8, "big")); digest.update(name)
        digest.update(len(data).to_bytes(8, "big")); digest.update(data)
    return digest.hexdigest()


def _digest(value: Any, field: str) -> str:
    if not isinstance(value, str) or len(value) != 64 or set(value.lower()) - _HEX64:
        raise ValueError(f"{field} must be a SHA-256 hex digest")
    return value.lower()


def pair_identity(runtime_digest: str, webui_digest: str) -> str:
    """Bind both labelled component digests, preventing field/order ambiguity."""
    runtime = _digest(runtime_digest, "runtime_digest")
    webui = _digest(webui_digest, "webui_digest")
    return sha256_bytes(canonical_json_bytes({"runtime_digest": runtime, "webui_digest": webui}))


def payload_id(payload: Mapping[str, Any]) -> str:
    """Return the full canonical payload digest; required fields are explicit."""
    if not isinstance(payload, Mapping):
        raise ValueError("payload must be an object")
    required = {"runtime_digest", "webui_digest", "manifest_version"}
    missing = required - set(payload)
    if missing:
        raise ValueError(f"missing required fields: {sorted(missing)}")
    if not isinstance(payload["manifest_version"], str) or not payload["manifest_version"]:
        raise ValueError("manifest_version must be a non-empty string")
    _digest(payload["runtime_digest"], "runtime_digest")
    _digest(payload["webui_digest"], "webui_digest")
    return sha256_bytes(canonical_json_bytes(dict(payload)))
