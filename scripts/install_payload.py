#!/usr/bin/env python3
"""Install payload.zip the way the app's PayloadInstaller.kt does (CI smoke test only).

Extracts into --dest, but resolves placeholders against --final-root: the path the
tree will have when it is used (inside the Android test container).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
import zipfile
from pathlib import Path


def write_state(path: Path, *, active: str | None, previous_good: str | None,
                pending: bool, generation: int, rejected: str | None = None) -> None:
    value = {
        "format": 1,
        "generation": generation,
        "active": active,
        "previous_good": previous_good,
        "pending": pending,
        "rejected": rejected,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(value, separators=(",", ":")) + "\n", encoding="utf-8")
    os.replace(temp, path)


def remove_tree(path: Path) -> None:
    if path.is_symlink():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def rewrite_bytes(data: bytes, replacements: list[tuple[str, str]]) -> bytes:
    """Rewrite UTF-8 placeholders without decoding unrelated payload bytes."""
    result = data
    for old, replacement in replacements:
        if old:
            result = result.replace(old.encode("utf-8"), replacement.encode("utf-8"))
    return result


def rewrite_file(path: Path, replacements: list[tuple[str, str]]) -> None:
    original = path.read_bytes()
    rewritten = rewrite_bytes(original, replacements)
    if rewritten != original:
        path.write_bytes(rewritten)


def canonical_json(value: object) -> str:
    """Match PayloadInstaller.canonicalJson without a trailing newline."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def slot_content_digest(root: Path) -> str:
    """Match PayloadInstaller.slotContentDigest, excluding its own record."""
    entries: list[tuple[str, str, Path | str, int | None]] = []

    def collect(current: Path, relative: str) -> None:
        info = current.lstat()
        if current.is_symlink():
            entries.append(("L", relative, os.readlink(current), None))
            return
        mode = stat.S_IMODE(info.st_mode) & 0o7777
        if current.is_dir():
            entries.append(("D", relative, current, mode))
            children = sorted(current.iterdir(), key=lambda child: child.name)
            for child in children:
                if relative == "" and child.name == ".payload_integrity.json":
                    continue
                child_relative = child.name if not relative else f"{relative}/{child.name}"
                collect(child, child_relative)
            return
        if current.is_file():
            entries.append(("F", relative, current, mode))
            return
        raise ValueError(f"unsupported payload entry: {current}")

    collect(root, "")
    digest = hashlib.sha256()
    for kind, relative, value, mode in sorted(entries, key=lambda entry: entry[1]):
        if kind == "D":
            digest.update(f"D\0{mode:o}\0{relative}\n".encode("utf-8"))
        elif kind == "L":
            digest.update(f"L\0{relative}\0{value}\n".encode("utf-8"))
        else:
            path = value
            assert isinstance(path, Path)
            digest.update(f"F\0{mode:o}\0{relative}\0{path.stat().st_size}\0".encode("utf-8"))
            digest.update(path.read_bytes())
            digest.update(b"\n")
    return digest.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--zip", type=Path, required=True)
    ap.add_argument("--manifest", type=Path, required=True)
    ap.add_argument("--dest", type=Path, required=True)
    ap.add_argument("--final-root", required=True)
    ap.add_argument("--slot-root", type=Path)
    ap.add_argument("--state", type=Path)
    ap.add_argument("--simulate-health-failure", action="store_true")
    args = ap.parse_args()
    if (args.slot_root is None) != (args.state is None):
        ap.error("--slot-root and --state must be supplied together")

    m = json.loads(args.manifest.read_text(encoding="utf-8"))
    payload_id = m["payload_id"]
    expected_zip_sha256 = (m.get("payload") or {}).get("zip_sha256")
    if expected_zip_sha256:
        digest = hashlib.sha256()
        with args.zip.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        digest = digest.hexdigest()
        if digest != expected_zip_sha256:
            raise SystemExit(f"payload zip SHA-256 mismatch: {digest}")
    state_path = args.state
    slot_root = args.slot_root
    previous = None
    generation = 0
    if slot_root is not None and state_path is not None:
        expected_dest = (slot_root / payload_id).resolve()
        if args.dest.resolve() != expected_dest:
            raise SystemExit("versioned smoke destination must be slot-root/payload_id")
        slot_root.mkdir(parents=True, exist_ok=True)
        if state_path.is_file():
            old = json.loads(state_path.read_text(encoding="utf-8"))
            generation = int(old.get("generation", 0))
            previous = old.get("active")
            if previous == payload_id:
                previous = old.get("previous_good")

    dest = args.dest
    activated = False
    committed = False
    try:
        remove_tree(dest)
        dest.mkdir(parents=True)
        with zipfile.ZipFile(args.zip) as zf:
            for name in zf.namelist():
                if name.startswith("/") or ".." in name.split("/"):
                    raise SystemExit(f"unsafe entry {name}")
            zf.extractall(dest)

        ph = m["placeholders"]
        final = args.final_root
        prefix = f"{final}/{ph.get('prefix_dir', 'prefix')}"

        def resolve(value: str) -> str:
            return value.replace(ph["root"], final).replace(ph["prefix"], prefix)

        replacements = [(ph["root"], final), (ph["prefix"], prefix)]
        for rel in m["rewrite"]:
            f = dest / rel
            if f.is_file():
                rewrite_file(f, replacements)
        for rel, target in m["symlinks"]:
            link = dest / rel
            link.parent.mkdir(parents=True, exist_ok=True)
            if link.is_symlink() or link.exists():
                link.unlink()
            os.symlink(resolve(target), link)
        for rel in m["executables"]:
            f = dest / rel
            if f.is_file():
                f.chmod(0o755)
        (dest / ".payload_id").write_text(payload_id, encoding="utf-8")
        (dest / ".payload_manifest.json").write_text(
            json.dumps(m, sort_keys=True) + "\n", encoding="utf-8"
        )
        integrity = {
            "format": 1,
            "payload_id": payload_id,
            "manifest_sha256": hashlib.sha256(canonical_json(m).encode("utf-8")).hexdigest(),
            "content_sha256": slot_content_digest(dest),
        }
        (dest / ".payload_integrity.json").write_text(
            json.dumps(integrity, separators=(",", ":")) + "\n", encoding="utf-8"
        )

        if state_path is not None and slot_root is not None:
            write_state(state_path, active=payload_id, previous_good=previous,
                        pending=True, generation=generation + 1)
            activated = True

        if args.simulate_health_failure:
            if state_path is None or slot_root is None:
                raise SystemExit("--simulate-health-failure requires versioned slot state")
            remove_tree(dest)
            write_state(state_path, active=previous, previous_good=None,
                        pending=False, generation=generation + 2, rejected=payload_id)
            activated = False
            committed = True
            print(f"simulated health rollback {payload_id} -> {previous or 'none'}")
            return 0

        if state_path is not None and slot_root is not None:
            write_state(state_path, active=payload_id, previous_good=previous,
                        pending=False, generation=generation + 1)
            activated = False
            committed = True
            keep = {payload_id}
            if previous:
                keep.add(previous)
            for child in slot_root.iterdir():
                if child.name not in keep:
                    remove_tree(child)
        else:
            committed = True

        print(f"installed {payload_id}: {len(m['rewrite'])} rewritten, "
              f"{len(m['symlinks'])} links, {len(m['executables'])} executables")
        return 0
    except BaseException:
        if committed:
            raise
        if state_path is not None and slot_root is not None and activated:
            remove_tree(dest)
            write_state(state_path, active=previous, previous_good=None,
                        pending=False, generation=generation + 2, rejected=payload_id)
        elif not activated:
            remove_tree(dest)
        raise


if __name__ == "__main__":
    raise SystemExit(main())
