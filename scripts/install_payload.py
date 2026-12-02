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
import tempfile
import uuid
import zipfile
from pathlib import Path


def write_state(path: Path, *, active: str | None, previous_good: str | None,
                pending: bool, generation: int, rejected: str | None = None,
                reused_previous_good: bool = False) -> None:
    value = {
        "format": 1,
        "generation": generation,
        "active": active,
        "previous_good": previous_good,
        "pending": pending,
        "rejected": rejected,
        "reused_previous_good": reused_previous_good,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(value, separators=(",", ":")) + "\n", encoding="utf-8")
    os.replace(temp, path)


def remove_tree(path: Path) -> None:
    if not os.path.lexists(path):
        return
    info = path.lstat()
    if path.is_symlink():
        path.unlink()
        return
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    if getattr(info, "st_file_attributes", 0) & reparse:
        raise OSError(f"refusing reparse-point cleanup: {path}")
    mode = info.st_mode
    if stat.S_ISDIR(mode):
        shutil.rmtree(path)
    elif stat.S_ISREG(mode):
        path.unlink()
    else:
        raise OSError(f"refusing special-file cleanup: {path}")


def replace_staged(staging: Path, dest: Path) -> Path | None:
    """Promote a verified staging tree while retaining an old destination."""
    backup: Path | None = None
    if os.path.lexists(dest):
        backup = dest.with_name(f".backup-{dest.name}-{uuid.uuid4().hex}")
        os.replace(dest, backup)
    try:
        os.replace(staging, dest)
    except BaseException:
        if backup is not None and os.path.lexists(backup):
            if os.path.lexists(dest):
                remove_tree(dest)
            os.replace(backup, dest)
        raise
    return backup


def restore_replaced(dest: Path, backup: Path | None) -> None:
    """Undo a promotion before state publication when installation fails."""
    if os.path.lexists(dest):
        remove_tree(dest)
    if backup is not None and os.path.lexists(backup):
        os.replace(backup, dest)


def backup_is_intact(backup: Path, expected_digest: str | None) -> bool:
    """Only restore a backup whose complete tree still matches its receipt."""
    if expected_digest is None or not os.path.lexists(backup) or not backup.is_dir():
        return False
    try:
        return slot_content_digest(backup) == expected_digest
    except Exception:
        return False


def preserve_backup_receipt(
    backup: Path,
    *,
    dest: Path,
    state_path: Path | None,
    payload_id: str,
    previous_good: str | None,
    error: BaseException,
) -> Path:
    """Record an untrusted cleanup failure without restoring damaged bytes."""
    receipt = backup.with_name(backup.name + ".receipt.json")
    receipt.write_text(json.dumps({
        "format": 1,
        "status": "backup-cleanup-pending",
        "backup": str(backup),
        "destination": str(dest),
        "state": str(state_path) if state_path is not None else None,
        "payload_id": payload_id,
        "previous_good": previous_good,
        "error": str(error),
    }, sort_keys=True) + "\n", encoding="utf-8")
    return receipt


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
    prior_state = None
    previous = None
    reused_previous_good = False
    generation = 0
    if slot_root is not None and state_path is not None:
        expected_dest = (slot_root / payload_id).resolve()
        if args.dest.resolve() != expected_dest:
            raise SystemExit("versioned smoke destination must be slot-root/payload_id")
        slot_root.mkdir(parents=True, exist_ok=True)
        if state_path.is_file():
            prior_state = json.loads(state_path.read_text(encoding="utf-8"))
            if prior_state.get("rejected") == payload_id:
                raise SystemExit(f"refusing rejected payload: {payload_id}")
            generation = int(prior_state.get("generation", 0))
            prior_active = prior_state.get("active")
            prior_previous_good = prior_state.get("previous_good")
            reused_previous_good = (
                prior_previous_good == payload_id
                and prior_active != payload_id
                and os.path.lexists(args.dest)
            )
            previous = prior_previous_good if prior_active == payload_id else prior_active

    dest = args.dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    staging: Path | None = None
    backup: Path | None = None
    backup_digest: str | None = None
    promoted = False
    activated = False
    committed = False

    def restore_prior_state() -> None:
        if state_path is None or slot_root is None:
            return
        if prior_state is None:
            remove_tree(state_path)
            return
        write_state(
            state_path,
            active=prior_state.get("active"),
            previous_good=prior_state.get("previous_good"),
            pending=bool(prior_state.get("pending", False)),
            generation=int(prior_state.get("generation", 0)),
            rejected=prior_state.get("rejected"),
            reused_previous_good=bool(prior_state.get("reused_previous_good", False)),
        )

    try:
        staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=dest.parent))
        with zipfile.ZipFile(args.zip) as zf:
            for name in zf.namelist():
                if name.startswith("/") or ".." in name.split("/"):
                    raise SystemExit(f"unsafe entry {name}")
            zf.extractall(staging)

        ph = m["placeholders"]
        final = args.final_root
        prefix = f"{final}/{ph.get('prefix_dir', 'prefix')}"

        def resolve(value: str) -> str:
            return value.replace(ph["root"], final).replace(ph["prefix"], prefix)

        replacements = [(ph["root"], final), (ph["prefix"], prefix)]
        for rel in m["rewrite"]:
            f = staging / rel
            if f.is_file():
                rewrite_file(f, replacements)
        for rel, target in m["symlinks"]:
            link = staging / rel
            link.parent.mkdir(parents=True, exist_ok=True)
            if link.is_symlink() or link.exists():
                link.unlink()
            os.symlink(resolve(target), link)
        for rel in m["executables"]:
            f = staging / rel
            if f.is_file():
                f.chmod(0o755)
        (staging / ".payload_id").write_text(payload_id, encoding="utf-8")
        (staging / ".payload_manifest.json").write_text(
            json.dumps(m, sort_keys=True) + "\n", encoding="utf-8"
        )
        integrity = {
            "format": 1,
            "payload_id": payload_id,
            "manifest_sha256": hashlib.sha256(canonical_json(m).encode("utf-8")).hexdigest(),
            "content_sha256": slot_content_digest(staging),
        }
        (staging / ".payload_integrity.json").write_text(
            json.dumps(integrity, separators=(",", ":")) + "\n", encoding="utf-8"
        )
        if slot_content_digest(staging) != integrity["content_sha256"]:
            raise SystemExit("staged payload integrity changed before promotion")

        backup = replace_staged(staging, dest)
        staging = None
        promoted = True
        if backup is not None:
            try:
                backup_digest = slot_content_digest(backup)
            except Exception:
                backup_digest = None

        if state_path is not None and slot_root is not None:
            write_state(state_path, active=payload_id, previous_good=previous,
                        pending=True, generation=generation + 1,
                        reused_previous_good=reused_previous_good)
            activated = True

        if args.simulate_health_failure:
            if state_path is None or slot_root is None:
                raise SystemExit("--simulate-health-failure requires versioned slot state")
            rollback_previous_good = payload_id if reused_previous_good else None
            if reused_previous_good and backup is not None:
                remove_tree(dest)
                os.replace(backup, dest)
                # The destination owns the original previous-good tree again.
                # If rollback-state publication fails, restore only prior state;
                # promotion recovery must not delete this already-restored slot.
                promoted = False
                backup = None
            else:
                remove_tree(dest)
            write_state(state_path, active=previous, previous_good=rollback_previous_good,
                        pending=False, generation=generation + 2, rejected=payload_id,
                        reused_previous_good=False)
            if backup is not None:
                remove_tree(backup)
                backup = None
            activated = False
            committed = True
            print(f"simulated health rollback {payload_id} -> {previous or 'none'}")
            return 0

        if state_path is not None and slot_root is not None:
            write_state(state_path, active=payload_id, previous_good=previous,
                        pending=False, generation=generation + 1,
                        reused_previous_good=False)
            if backup is not None:
                remove_tree(backup)
                backup = None
            activated = False
            committed = True
            keep = {payload_id}
            if previous:
                keep.add(previous)
            for child in slot_root.iterdir():
                if child.name not in keep:
                    remove_tree(child)
        else:
            if backup is not None:
                remove_tree(backup)
                backup = None
            committed = True

        print(f"installed {payload_id}: {len(m['rewrite'])} rewritten, "
              f"{len(m['symlinks'])} links, {len(m['executables'])} executables")
        return 0
    except BaseException as error:
        if committed:
            raise
        if staging is not None:
            remove_tree(staging)
        if promoted:
            if backup is not None and not backup_is_intact(backup, backup_digest):
                preserve_backup_receipt(
                    backup,
                    dest=dest,
                    state_path=state_path,
                    payload_id=payload_id,
                    previous_good=previous,
                    error=error,
                )
                # The state write has already published the verified new
                # destination in the cleanup-failure path. Do not rename a
                # damaged backup over it or claim that rollback succeeded.
                activated = False
                committed = True
            else:
                restore_replaced(dest, backup)
                backup = None
                promoted = False
        if activated:
            restore_prior_state()
        raise


if __name__ == "__main__":
    raise SystemExit(main())
