#!/usr/bin/env python3
"""Container launcher: explicitly enroll managed mode, never silently downgrade."""
from __future__ import annotations

import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]


def launch_plan(env: dict[str, str]) -> tuple[list[str], dict[str, str]]:
    """Select the immutable direct server or persistent managed controller."""
    clean = dict(env)
    db = Path(clean.get("BOARD_DB", "data/board.sqlite3")).expanduser().resolve()
    state = Path(clean.get("BOARD_MANAGED_DIR", str(db.parent / ".workboard-updates"))).expanduser().resolve()
    mode = clean.get("BOARD_MANAGED_UPDATES", "auto").strip().lower()
    if mode in {"1", "true", "yes"}:
        mode = "on"
    elif mode in {"0", "false", "no"}:
        mode = "off"
    if mode not in {"auto", "on", "off"}:
        raise ValueError("BOARD_MANAGED_UPDATES must be auto, on, or off")
    # State must be dedicated, not the database directory itself, nor a
    # location where the immutable runtime or public web can be overwritten.
    if db.is_relative_to(state) or ROOT.is_relative_to(state) or any(
        state.is_relative_to(ROOT / name) or (ROOT / name).is_relative_to(state)
        for name in ("board", "web", "scripts")
    ):
        raise ValueError("managed state must be separate from the DB and base runtime")
    marker = state / ".managed-enabled"
    initialized = state.exists() and any(state.iterdir())
    enrolled = marker.exists() or marker.is_symlink()
    if enrolled and (marker.is_symlink() or not marker.is_file()
                      or marker.stat().st_size != len(b"managed supervisor enabled\n")
                      or marker.read_bytes() != b"managed supervisor enabled\n"):
        raise ValueError("invalid managed-mode marker; stop and inspect dedicated update state")
    if initialized and not enrolled:
        raise ValueError("nonempty update state without explicit managed enrollment; stop and inspect before recovery")
    if mode == "off" and enrolled:
        raise ValueError("managed state already exists; refusing to run the immutable base against its database. "
                         "Use auto/on, or recover offline using the documented restore procedure.")
    if mode == "on" or (mode == "auto" and enrolled):
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not marker.exists():
            try:
                fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                with os.fdopen(fd, "wb") as f:
                    f.write(b"managed supervisor enabled\n")
        clean["BOARD_MANAGED_DIR"] = str(state)
        return [sys.executable, "-B", str(ROOT / "scripts" / "supervisor.py"),
                "--db", str(db), "--state", str(state)], clean

    # A direct server is deliberately not allowed to install updates.
    clean.pop("BOARD_MANAGED_DIR", None)
    clean["BOARD_DB"] = str(db)
    return [sys.executable, "-B", "-m", "board", "serve"], clean


def main() -> int:
    try:
        args, env = launch_plan(dict(os.environ))
    except (OSError, ValueError) as exc:
        print(f"workboard launcher: {exc}", file=sys.stderr)
        return 2
    os.chdir(ROOT)
    # PID 1 becomes the direct server or supervisor, so container stop signals
    # are not swallowed by an intermediate wrapper process.
    os.execvpe(args[0], args, env)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
