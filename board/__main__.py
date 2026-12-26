"""Run, initialize, provision or back up a self-hosted workboard."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

from . import __version__
from .auth import Auth, AuthError
from .domain import Board, BoardError
from .http import WorkboardServer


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
    r = command("revoke", "revoke a token using trusted local database access")
    r.add_argument("--id", required=True)
    b = command("backup", "make a consistent SQLite snapshot to a new file")
    b.add_argument("--output", required=True)
    return p


def main() -> int:
    if os.name == "posix":
        os.umask(0o077)
    args = parser().parse_args()
    try:
        # Backups must not accidentally create an empty source or overwrite a
        # destination. SQLite's backup API includes committed WAL pages.
        if args.command == "backup":
            source = Path(args.db).expanduser().resolve()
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


if __name__ == "__main__":
    raise SystemExit(main())
