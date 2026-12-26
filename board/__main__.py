"""Run, initialize, provision or back up a self-hosted workboard."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

from . import __version__
from .auth import Auth, AuthError
from .domain import Board, BoardError
from .http import WorkboardServer
from .maintenance import HEARTBEAT_TIMEOUT, CONTROL_LIMIT


def db_path(val: str) -> Path:
    p = Path(val).expanduser().resolve()
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not p.exists():
        p.touch(mode=0o600)
    return p


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m board", description=__doc__)
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="command", required=True)

    def command(name, help):
        s = sub.add_parser(name, help=help)
        s.add_argument("--db", default=os.environ.get("BOARD_DB", "data/board.sqlite3"))
        return s

    s = command("serve", "serve API and local UI (loopback by default)")
    s.add_argument("--host", default=os.environ.get("BOARD_HOST", "127.0.0.1"))
    s.add_argument("--port", type=int, default=os.environ.get("BOARD_PORT", "8765"))
    s.add_argument("--web", default=str(Path(__file__).resolve().parents[1] / "web"))
    i = command("init", "create the first administrator; prints one-time token")
    i.add_argument("--name", default="owner")
    t = command("token", "provision a token using trusted local database access")
    t.add_argument("--name", required=True)
    t.add_argument("--role", choices=["admin", "owner", "agent", "viewer"], required=True)
    t.add_argument("--project")
    t.add_argument("--offline-managed", action="store_true", help="managed recovery only: supervisor stopped, no update pending, current release")
    r = command("revoke", "revoke a token using trusted local database access")
    r.add_argument("--id", required=True)
    r.add_argument("--offline-managed", action="store_true", help="managed recovery only: supervisor stopped, no update pending, current release")
    b = command("backup", "make a consistent SQLite snapshot to a new file")
    b.add_argument("--output", required=True)
    b.add_argument("--offline-managed", action="store_true", help="managed backup only: supervisor stopped and no update pending")
    return p


def _local_json(root: Path, filename: str) -> dict | None:
    p = root / filename
    try:
        if p.is_symlink() or not p.is_file() or p.stat().st_size > CONTROL_LIMIT:
            return None
        value = json.loads(p.read_bytes())
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, UnicodeError):
        return None


def _control_dir(db: Path) -> Path | None:
    configured = os.environ.get("BOARD_MANAGED_DIR")
    options = ([Path(configured)] if configured else []) + [
        db.parent / ".workboard-updates", db.parent / "update",
    ]
    for root in options:
        marker = root / "managed.json"
        enrollment = root / ".managed-enabled"
        if marker.exists() or marker.is_symlink() or enrollment.exists() or enrollment.is_symlink():
            return root
    if configured:
        # Compose supplies the dedicated path even while explicitly running
        # an unenrolled/manual instance. Never mistake an enrolled but broken
        # state directory for an unmanaged database.
        root = Path(configured)
        mode = os.environ.get("BOARD_MANAGED_UPDATES", "").strip().lower()
        enrollment = root / ".managed-enabled"
        if (mode in {"auto", "off", "0", "false", "no"} and not enrollment.exists()
                and not enrollment.is_symlink() and (not root.exists() or (root.is_dir() and not any(root.iterdir())))):
            return None
        raise AuthError(409, "managed supervisor marker missing; do not access the database directly")
    return None


def _take_supervisor_lock(root: Path):
    # Same cross-platform byte lock as the immutable supervisor. Hold it
    # until the offline operation is finished, not just during a check.
    p = root / "supervisor.lock"
    if p.is_symlink():
        raise AuthError(409, "managed supervisor lock is unsafe")
    stream = p.open("a+b")
    try:
        if stream.seek(0, os.SEEK_END) == 0:
            stream.write(bytes([0]))
            stream.flush()
        stream.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        stream.close()
        raise AuthError(409, "managed supervisor still owns this database") from None
    return stream


def _guard_local_access(args, db: Path):
    root = _control_dir(db)
    if root is None:
        return
    if args.command == "serve":
        # Only the managed child receives the supervisor marker environment.
        # A manual launcher cannot turn a managed DB into an ungated service.
        if not os.environ.get("BOARD_MANAGED_DIR"):
            raise AuthError(409, "this database is managed; launch it through the supervisor")
        return
    # The supervisor itself backs up SQLite after quiescence. Separate local
    # commands must not race the candidate migration or rollback.
    if any((root / n).exists() or (root / n).is_symlink() for n in ("request.json", "quiesce.json", "quiesced.json")):
        raise AuthError(409, "managed update is pending; direct database access is paused")
    marker, heartbeat = _local_json(root, "managed.json"), _local_json(root, "heartbeat.json")
    if marker is None or heartbeat is None:
        raise AuthError(409, "managed state is incomplete; recover through the supervisor")
    at = heartbeat.get("at")
    active = (marker.get("instance_id") == heartbeat.get("instance_id")
              and type(at) in (float, int) and -2 <= time.time() - at <= HEARTBEAT_TIMEOUT)
    if args.command == "init":
        # First-run bootstrap is needed for an empty managed instance. No
        # second initialization or older-schema mutator is admitted.
        if db.is_file():
            try:
                with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True) as conn:
                    table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='auth_tokens'").fetchone()
                    if table and conn.execute("SELECT 1 FROM auth_tokens LIMIT 1").fetchone():
                        raise AuthError(409, "managed instance is already initialized")
            except sqlite3.Error:
                raise AuthError(409, "managed database could not be checked") from None
        current = _local_json(root, "current.json")
        if current and current.get("version") != __version__:
            raise AuthError(409, "initialize through the active managed release")
        return
    if active or not getattr(args, "offline_managed", False):
        raise AuthError(409, "stop the managed supervisor and use explicit --offline-managed for recovery; use the authenticated API during normal operation")
    # A heartbeat alone cannot prevent an otherwise stopped controller from
    # starting concurrently. Reserve its OS lock before offline access and
    # recheck the markers under that lock.
    lock = _take_supervisor_lock(root)
    try:
        if any((root / n).exists() or (root / n).is_symlink() for n in ("request.json", "quiesce.json", "quiesced.json")):
            raise AuthError(409, "managed update is pending; direct database access is paused")
        if args.command in {"token", "revoke"}:
            current = _local_json(root, "current.json")
            if not current or current.get("version") != __version__:
                raise AuthError(409, "use the currently selected release for offline credential recovery")
        return lock
    except BaseException:
        lock.close()
        raise


def main() -> int:
    if os.name == "posix":
        os.umask(0o077)
    args = parser().parse_args()
    local_lock = None
    try:
        # Backups must not accidentally create an empty source or overwrite a
        # destination. SQLite's backup API includes committed WAL pages.
        if args.command == "backup":
            source = Path(args.db).expanduser().resolve()
            local_lock = _guard_local_access(args, source)
            if not source.is_file():
                raise AuthError(404, "database does not exist")
            destination = Path(args.output).expanduser().resolve()
            destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with destination.open("xb"):
                pass
            with sqlite3.connect(source) as src, sqlite3.connect(destination) as dst:
                src.backup(dst)
            print(json.dumps({"backup": str(destination), "status": "ok"}))
            return 0
        requested_db = Path(args.db).expanduser().resolve()
        local_lock = _guard_local_access(args, requested_db)
        path = db_path(args.db)
        if args.command == "serve":
            server = WorkboardServer((args.host, args.port), path, args.web)
            host, port = server.server_address
            print(f"Agent Workboard {__version__} listening on {host}:{port}", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                server.server_close()
            return 0
        board = Board(str(path))
        auth = Auth(path)
        if args.command == "init":
            result = auth.init(args.name)
        elif args.command == "token":
            if args.role != "admin" and (not args.project or not board.has_project(args.project)):
                raise AuthError(400, "provide an existing --project for a scoped token")
            result = auth.create_token(args.name, args.role, args.project)
        elif args.command == "revoke":
            result = auth.revoke(args.id)
        else:
            raise AuthError(400, "unknown command")
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (AuthError, BoardError, FileExistsError, OSError, sqlite3.Error) as exc:
        # Avoid dumping private paths or database error details on routine CLI failures.
        message = str(exc) if isinstance(exc, (AuthError, BoardError)) else type(exc).__name__
        print(message, file=sys.stderr)
        return 1
    finally:
        if local_lock is not None:
            local_lock.close()


if __name__ == "__main__":
    raise SystemExit(main())
