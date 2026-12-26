#!/usr/bin/env python3
"""Offline restore of a SQLite backup. Existing state is never replaced silently."""
from __future__ import annotations

import argparse
import os
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timezone


def stage_db(source: Path, destination: Path) -> Path:
    """Create an independent consistent DB; verify it before publishing."""
    if not source.is_file():
        raise ValueError(f"backup not found: {source}")
    with source.open("rb") as stream:
        if stream.read(16) != b"SQLite format 3\x00":
            raise ValueError("not a SQLite database")
    fd, filename = tempfile.mkstemp(prefix=".restore-", suffix=".sqlite3", dir=destination.parent)
    os.close(fd)
    out = Path(filename)
    try:
        # sqlite3 connections must be explicitly closed; their context manager
        # only manages transactions. Windows refuses to rename open files.
        src = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        dst = None
        try:
            dst = sqlite3.connect(out, timeout=5)
            src.backup(dst)
            result = dst.execute("PRAGMA integrity_check").fetchall()
            if result != [("ok",)]:
                raise ValueError("backup failed SQLite integrity_check")
            # Refuse empty/unrelated SQLite files. This is intentionally a small
            # identity check, not a promise of cross-version schema compatibility.
            names = {r[0] for r in dst.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"workboard_projects", "workboard_tasks", "auth_tokens"}.issubset(names):
                raise ValueError("backup does not contain expected Workboard tables")
        finally:
            if dst is not None:
                dst.close()
            src.close()
        if os.name == "posix":
            os.chmod(out, 0o600)
        return out
    except BaseException:
        out.unlink(missing_ok=True)
        raise


def publish_new(stage: Path, destination: Path) -> None:
    # Atomic, no-overwrite publication; local NTFS and Docker Linux volumes
    # support hard links. Fail rather than silently overwrite on other FSes.
    os.link(stage, destination)
    stage.unlink()


def offline_restore(source: Path, target: Path, replace_existing: bool) -> Path | None:
    if target.is_symlink() or source.resolve() == target.resolve():
        raise ValueError("source and destination must be different, no destination symlink")
    target.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("-wal", "-shm", "-journal"):
        if Path(str(target) + suffix).exists():
            raise ValueError(f"destination has SQLite sidecar {suffix}; stop service cleanly before restoring")
    if target.exists() and not replace_existing:
        raise FileExistsError("destination exists; restore to a fresh DB or pass --replace-existing")
    stage = stage_db(source, target)
    rollback = None
    try:
        if target.exists():
            if not replace_existing:
                raise FileExistsError("destination appeared during restore")
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            rollback = target.with_name(f"{target.name}.pre-restore-{stamp}.sqlite3")
            old = stage_db(target, rollback)
            try:
                publish_new(old, rollback)
            finally:
                old.unlink(missing_ok=True)
            os.replace(stage, target)
        else:
            publish_new(stage, target)
        return rollback
    finally:
        stage.unlink(missing_ok=True)


def compose_restore(backup: Path, target: str, replace_existing: bool) -> int:
    if not backup.is_file():
        raise ValueError(f"backup not found: {backup}")
    posix_target = PurePosixPath(target)
    if (not posix_target.is_relative_to(PurePosixPath("/data")) or posix_target == PurePosixPath("/data")
            or ".." in posix_target.parts):
        raise ValueError("Compose destination must be inside /data")
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        ["docker", "compose", "ps", "--status", "running", "--quiet", "board"],
        cwd=root, capture_output=True, text=True, check=True
    )
    if result.stdout.strip():
        raise ValueError("Compose service is still running; run docker compose stop board first")
    cmd = ["docker", "compose", "run", "--rm", "--no-deps", "-T", "board",
           "python", "scripts/restore_db.py", "--backup", "-", "--db", target,
           "--confirm-stopped", "--volume-root", "/data"]
    if replace_existing:
        cmd.append("--replace-existing")
    with backup.open("rb") as data:
        return subprocess.run(cmd, cwd=root, stdin=data).returncode


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup", required=True, help="path to a consistent Workboard SQLite backup")
    parser.add_argument("--db", help="destination DB (default BOARD_DB or data/board.sqlite3)")
    parser.add_argument("--compose", action="store_true", help="restore into the named Compose volume")
    parser.add_argument("--confirm-stopped", action="store_true", help="acknowledge the target service is stopped")
    parser.add_argument("--replace-existing", action="store_true", help="allow replacement after creating rollback copy")
    parser.add_argument("--volume-root", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not args.confirm_stopped:
        parser.error("stop the service before restore and pass --confirm-stopped")
    try:
        if args.compose:
            if args.backup == "-":
                parser.error("--compose requires a backup file path")
            return compose_restore(Path(args.backup), args.db or "/data/board.sqlite3", args.replace_existing)
        target = Path(args.db or os.environ.get("BOARD_DB", "data/board.sqlite3"))
        if args.volume_root and not target.resolve().is_relative_to(Path(args.volume_root).resolve()):
            raise ValueError("destination resolves outside the Compose volume")
        source_tmp: Path | None = None
        try:
            if args.backup == "-":
                target.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(prefix=".incoming-", suffix=".sqlite3",
                                                  dir=target.parent, delete=False) as temp:
                    source_tmp = Path(temp.name)
                    shutil.copyfileobj(sys.stdin.buffer, temp)
                source = source_tmp
            else:
                source = Path(args.backup)
            rollback = offline_restore(source, target, args.replace_existing)
            print(f"Restored {target}")
            if rollback:
                print(f"Previous database preserved at {rollback}")
            return 0
        finally:
            if source_tmp is not None:
                source_tmp.unlink(missing_ok=True)
    except (OSError, sqlite3.Error, ValueError, subprocess.SubprocessError) as exc:
        print(f"restore: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
