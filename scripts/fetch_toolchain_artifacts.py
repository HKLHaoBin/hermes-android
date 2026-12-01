#!/usr/bin/env python3
"""Fetch and verify a catalog-locked Termux artifact closure.

This is a build gate, not a floating package downloader: every URL, size, and
SHA-256 comes from the generated catalog and redirects or mismatched bytes fail.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
import urllib.request
from pathlib import Path
from typing import Any

from android_toolchain import Catalog


class ArtifactFetchError(RuntimeError):
    """A locked artifact cannot be fetched or does not match the catalog."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def storage_filename(filename: str) -> str:
    """Keep catalog filenames exact on POSIX and filesystem-safe on Windows."""
    return filename.replace(":", "%3A") if os.name == "nt" else filename


def _closure(packages: dict[str, dict[str, Any]], roots: list[str]) -> list[str]:
    order: list[str] = []
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(name: str) -> None:
        if name in visited:
            return
        if name in visiting:
            raise ArtifactFetchError(f"dependency cycle involving {name}")
        if name not in packages:
            raise ArtifactFetchError(f"locked catalog is missing package {name}")
        visiting.add(name)
        dependencies = packages[name].get("dependencies", [])
        if not isinstance(dependencies, list) or any(not isinstance(item, str) for item in dependencies):
            raise ArtifactFetchError(f"invalid dependencies for {name}")
        for dependency in dependencies:
            visit(dependency)
        visiting.remove(name)
        visited.add(name)
        order.append(name)

    for root in roots:
        visit(root)
    return order


def _verify(path: Path, artifact: dict[str, Any], name: str) -> None:
    try:
        expected_size = int(artifact["size"])
        expected_hash = str(artifact["sha256"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ArtifactFetchError(f"invalid artifact lock for {name}") from exc
    if path.stat().st_size != expected_size or _sha256(path) != expected_hash:
        raise ArtifactFetchError(f"existing artifact does not match lock for {name}: {path}")


def _fetch(path: Path, artifact: dict[str, Any], name: str) -> None:
    url = artifact.get("url")
    if not isinstance(url, str) or not url.startswith("https://"):
        raise ArtifactFetchError(f"artifact URL is not locked HTTPS for {name}")
    try:
        expected_size = int(artifact["size"])
        expected_hash = str(artifact["sha256"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ArtifactFetchError(f"invalid artifact lock for {name}") from exc
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    temporary = Path(temporary_name)
    digest = hashlib.sha256()
    total = 0
    try:
        with os.fdopen(fd, "wb") as output:
            fd = None
            request = urllib.request.Request(url, headers={"User-Agent": "hermes-android-toolchain/1"})
            with urllib.request.urlopen(request, timeout=300) as response:
                if response.geturl() != url:
                    raise ArtifactFetchError(f"artifact redirect differs from lock for {name}")
                while True:
                    block = response.read(1024 * 1024)
                    if not block:
                        break
                    total += len(block)
                    if total > expected_size:
                        raise ArtifactFetchError(f"artifact is larger than lock for {name}")
                    digest.update(block)
                    output.write(block)
            output.flush()
            os.fsync(output.fileno())
        if total != expected_size or digest.hexdigest() != expected_hash:
            raise ArtifactFetchError(f"downloaded artifact does not match lock for {name}")
        os.replace(temporary, path)
    except ArtifactFetchError:
        raise
    except (OSError, ValueError) as exc:
        raise ArtifactFetchError(f"artifact download failed for {name}: {exc}") from exc
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        temporary.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("roots", nargs="+" )
    args = parser.parse_args(argv)
    try:
        catalog = json.loads(args.catalog.read_text(encoding="utf-8"))
        # Validate every locked artifact and repository URL before any network call.
        Catalog.from_dict(catalog)
        packages = {item["name"]: item for item in catalog["packages"]}
        ordered = _closure(packages, args.roots)
        args.out.mkdir(parents=True, exist_ok=True)
        for name in ordered:
            artifact = packages[name].get("artifact")
            if not isinstance(artifact, dict):
                raise ArtifactFetchError(f"missing artifact lock for {name}")
            filename = artifact.get("filename")
            if not isinstance(filename, str) or not filename or "/" in filename or "\\" in filename:
                raise ArtifactFetchError(f"unsafe artifact filename for {name}")
            destination = args.out / storage_filename(filename)
            if destination.exists():
                _verify(destination, artifact, name)
            else:
                _fetch(destination, artifact, name)
            print(f"locked artifact: {name} -> {destination}")
    except (ArtifactFetchError, OSError, ValueError, KeyError, TypeError) as exc:
        print(f"toolchain artifacts: {exc}")
        return 2
    print(f"toolchain artifacts: verified {len(ordered)} packages")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
