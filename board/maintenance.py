"""Supervisor-controlled update admission, drain and freeze gate.

The board never downloads or executes release artifacts. It enqueues exactly
one administrator-selected stable version in a trusted, owner-only control
directory. A separate supervisor stages, verifies, backs up, restarts and
commits. This process acknowledges quiescence only under the same lock used
for all HTTP domain transactions.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import stat
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .auth import AuthError
from . import version

PROTOCOL = 1
CONTROL_LIMIT = 16384
HEARTBEAT_TIMEOUT = 15.0
STATES = {
    "idle", "queued", "downloading", "draining", "quiesced", "backing_up",
    "installing", "restarting", "verifying", "completed", "failed",
    "rolled_back", "cancelled",
}
MESSAGES = {
    "idle": "No update queued.",
    "queued": "Update queued; new work claims are paused.",
    "downloading": "Downloading and verifying the official release.",
    "draining": "Waiting for existing workers to checkpoint, finish or release their leases.",
    "quiesced": "Existing requests have finished. The board is paused for backup.",
    "backing_up": "Creating a consistent database backup.",
    "installing": "Preparing the verified release.",
    "restarting": "Restarting the board. It may be briefly unavailable.",
    "verifying": "Checking the new version before admitting any writes.",
    "completed": "The update completed and the board restarted.",
    "failed": "The update could not be completed. Check the supervisor log for details.",
    "rolled_back": "The new release failed its checks. The previous version and backup were restored.",
    "cancelled": "The queued update was cancelled.",
}
_ID = re.compile(r"[A-Za-z0-9_-]{1,80}\Z")
_VERSION = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\Z")
_CONTROL_NAMES = {"managed.json", "heartbeat.json", "request.json", "cancel.json",
                  "quiesce.json", "quiesced.json", "status.json"}


def _now_text() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _safe_id(value) -> str | None:
    return value if isinstance(value, str) and _ID.fullmatch(value) else None


def _safe_version(value) -> str | None:
    return value if isinstance(value, str) and _VERSION.fullmatch(value) else None


def _safe_time(value) -> str | None:
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if date.tzinfo is None:
            return None
        return date.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    except (ValueError, OverflowError):
        return None


class UpdateGate:
    def __init__(self, board, directory: str | None = None):
        self.board = board
        self.lock = threading.RLock()
        self.stopping = threading.Event()
        self.thread = None
        self.directory = None
        self.instance_id = None
        self.last_heartbeat = time.monotonic()
        configured = directory if directory is not None else os.environ.get("BOARD_MANAGED_DIR")
        if not configured:
            return
        path = Path(configured)
        if (not path.is_absolute() or path.is_symlink() or getattr(path, "is_junction", lambda: False)() or not path.is_dir()):
            raise AuthError(500, "managed update directory is invalid")
        path = path.resolve()
        metadata = path.stat()
        if os.name == "posix" and (metadata.st_uid != os.getuid() or metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
            raise AuthError(500, "managed update directory must be protected and owned by the service user")
        self.directory = path
        marker = self._read("managed.json")
        instance = _safe_id(marker.get("instance_id")) if marker else None
        if not marker or type(marker.get("schema")) is not int or marker["schema"] != PROTOCOL or not instance:
            raise AuthError(500, "managed supervisor marker is missing or incompatible")
        self.instance_id = instance

    @property
    def managed(self) -> bool:
        return self.directory is not None

    def _path(self, name: str) -> Path:
        if not self.directory or name not in _CONTROL_NAMES:
            raise ValueError("invalid control filename")
        return self.directory / name

    def _present(self, name: str) -> bool:
        if not self.managed:
            return False
        path = self._path(name)
        return path.exists() or path.is_symlink()

    def _read(self, name: str) -> dict | None:
        if not self.managed:
            return None
        path = self._path(name)
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > CONTROL_LIMIT:
                return None
            with path.open("rb") as f:
                raw = f.read(CONTROL_LIMIT + 1)
            if len(raw) > CONTROL_LIMIT:
                return None
            obj = json.loads(raw)
            return obj if isinstance(obj, dict) else None
        except (OSError, ValueError, UnicodeError, RecursionError):
            return None

    def _write(self, name: str, data: dict):
        path = self._path(name)
        if path.is_symlink():
            raise AuthError(503, "supervisor control state is invalid")
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(mode="wb", prefix=".control-", dir=self.directory, delete=False) as out:
                tmp = Path(out.name)
                out.write(json.dumps(data, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("ascii"))
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, path)
            tmp = None
            if os.name == "posix":
                fd = os.open(self.directory, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        except OSError:
            raise AuthError(503, "could not persist supervisor control state") from None
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)

    def heartbeat_age(self) -> float | None:
        h = self._read("heartbeat.json")
        marker = self._read("managed.json")
        if not h or not marker or marker.get("instance_id") != self.instance_id or h.get("instance_id") != self.instance_id:
            return None
        when = h.get("at")
        if type(when) not in (int, float):
            return None
        age = time.time() - when
        return float(age) if -2 <= age <= HEARTBEAT_TIMEOUT else None

    def heartbeat_valid(self) -> bool:
        return self.heartbeat_age() is not None

    def request(self) -> dict | None:
        r = self._read("request.json")
        if r and _safe_id(r.get("id")) and _safe_version(r.get("target_version")):
            return r
        return None

    def _matching(self, name: str, request_id: str) -> bool:
        value = self._read(name)
        return bool(value and value.get("id") == request_id)

    def is_frozen(self) -> bool:
        if not self._present("quiesce.json"):
            # Ignore a stale acknowledgement after the supervisor deliberately
            # removes the quiesce marker following a durable commit.
            return False
        request = self.request()
        quiesce = self._read("quiesce.json")
        if not request or not quiesce or quiesce.get("id") != request["id"]:
            # Broken generations fail closed, never start accepting writes.
            return True
        return self._present("quiesced.json")

    def current_quiesce_id(self) -> str | None:
        if not self.is_frozen():
            return None
        request, quiesce, ack = self.request(), self._read("quiesce.json"), self._read("quiesced.json")
        if request and quiesce and ack and quiesce.get("id") == request["id"] == ack.get("id"):
            return request["id"]
        return None

    def active_leases(self) -> int:
        return self.board.active_lease_count()

    def maybe_quiesce(self) -> None:
        """Caller holds lock. No domain/user mutation can overlap ACK."""
        if not self.managed or self.is_frozen() or not self._present("quiesce.json"):
            return
        r = self.request()
        if not r or not self._matching("quiesce.json", r["id"]) or self._matching("cancel.json", r["id"]):
            return
        if self.active_leases() != 0:
            return
        self._write("quiesced.json", {"id": r["id"]})

    def claims_paused(self) -> bool:
        return bool(self.managed and (self._present("request.json") or self._present("quiesce.json")))

    def assert_admission(self, method: str, parts: list[str]):
        if not self.managed:
            return
        self.maybe_quiesce()
        if self.is_frozen():
            safe_read = (method in {"GET", "HEAD"} and parts in (
                ["health"], ["me"], ["version"], ["update", "status"],
            ))
            if not safe_read:
                raise AuthError(503, "board is paused for a verified update; retry after restart")
        if self.claims_paused() and method == "POST":
            # Do not issue one-time member/machine credentials while a
            # managed restart is pending. Revocation and existing terminal
            # work remain available; no orphan code/receipt on cutover.
            fresh_grant = parts == ["pairings","redeem"] or (
                parts[:1] == ["projects"] and (
                    (len(parts)==3 and parts[2] in ("members","pairings")) or
                    (len(parts)==5 and parts[2]=="members" and parts[4]=="credentials")
                )
            )
            if fresh_grant:
                raise AuthError(503,"update queued; new member and machine credentials are paused")
            claim = (
                len(parts) == 4 and parts[0] == "projects" and parts[2:] in (["tasks", "claim-next"], ["agent", "claim"])
                or len(parts) == 5 and parts[0] == "projects" and parts[2] == "tasks" and parts[4] == "claim"
            )
            if claim:
                raise AuthError(503, "update queued; new claims are paused until existing workers finish")
            if len(parts) == 4 and parts[0] == "projects" and parts[2:] == ["agent", "renew"]:
                # Managed automation stops bounded renewals during drain.
                # Existing explicit heartbeats, checkpoint/release/submit stay
                # available so workers can finish or park safely.
                raise AuthError(503, "update queued; automated renewal paused; finish or checkpoint and release safely")

    def status(self, principal: dict) -> dict:
        if not self.managed:
            return {"managed": False, "can_install": False, "request_id": None, "state": "idle",
                    "installed_version": __version__, "target_version": None,
                    "message": "This installation requires a manual upgrade or managed supervisor opt-in.",
                    "updated_at": None, "active_leases": None, "draining": False, "quiesced": False, "can_cancel": False}
        r = self.request()
        s = self._read("status.json") or {}
        # The immutable supervisor durably records completion/rollback before
        # removing admission markers. It can remove them between these reads,
        # so retain a request observed by this status poll and use one
        # conservative snapshot for the returned state and admission fields.
        request_pending = bool(r) or self._present("request.json")
        quiesce_pending = self._present("quiesce.json")
        frozen = self.is_frozen()
        rid = r["id"] if r else _safe_id(s.get("request_id"))
        state = s.get("state") if isinstance(s.get("state"), str) and s["state"] in STATES else "idle"
        target = r["target_version"] if r else _safe_version(s.get("target_version"))
        if r and s.get("request_id") != r["id"]:
            state = "queued"
        if frozen and state in {"idle", "queued", "downloading", "draining"}:
            state = "quiesced"
        finalizing = False
        if (request_pending or quiesce_pending) and not r:
            # Missing/invalid request generation is an actual recovery error,
            # not a successful receipt awaiting cleanup.
            state = "failed"
        elif state in {"completed", "rolled_back", "cancelled"} and (request_pending or quiesce_pending or frozen):
            # Do not expose a successful terminal receipt until the gate
            # really allows normal operation. Preserve genuine failed states
            # (including rollback recovery failures with maintenance held).
            state = "verifying"
            finalizing = True
        admin = principal.get("role") == "admin"
        local_version = version.get_version(check=False)
        active = self.active_leases() if admin and not frozen else 0 if admin else None
        can_install = (
            admin and not request_pending and not quiesce_pending and not frozen
            and self.heartbeat_valid() and local_version.get("check_status") == "ok"
            and local_version.get("update_available") is True
            and bool(_safe_version(local_version.get("latest_version")))
        )
        can_cancel = bool(admin and r and state in {"queued", "downloading", "draining"} and not frozen and not self._matching("cancel.json", r["id"]))
        return {
            "managed": True, "can_install": bool(can_install), "request_id": rid,
            "state": state, "installed_version": __version__, "target_version": target,
            "message": "Finalizing the verified update outcome; waiting for admission controls to clear." if finalizing else MESSAGES[state],
            "updated_at": _safe_time(s.get("updated_at")) if s.get("request_id") == rid else _safe_time(r.get("created_at")) if r else None,
            "active_leases": active, "draining": bool(request_pending and not frozen), "quiesced": frozen,
            "can_cancel": can_cancel,
        }

    def install(self, principal: dict, body: dict) -> dict:
        if principal.get("role") != "admin":
            raise AuthError(403, "administrator permission required")
        if set(body) != {"version"} or not _safe_version(body.get("version")):
            raise AuthError(400, "provide only the exact stable version")
        if not self.managed:
            raise AuthError(409, "this installation is not managed; follow the manual upgrade instructions")
        if self._present("quiesce.json"):
            raise AuthError(409, "an update is already being installed")
        existing = self.request()
        if self._present("request.json"):
            if existing and existing["target_version"] == body["version"]:
                return self.status(principal)
            raise AuthError(409, "another update is already queued")
        if not self.heartbeat_valid():
            raise AuthError(503, "managed supervisor is unavailable")
        v = version.get_version(check=False)
        if (v.get("check_status") != "ok" or v.get("update_available") is not True
                or v.get("latest_version") != body["version"]):
            raise AuthError(409, "check the official latest release first")
        if tuple(map(int, body["version"].split("."))) <= tuple(map(int, __version__.split("."))):
            raise AuthError(409, "a newer verified release is required")
        # No URL, command, file path, token or credentials travel in the request.
        self._write("request.json", {"id": secrets.token_hex(16), "target_version": body["version"],
                                      "created_at": _now_text()})
        return self.status(principal)

    def cancel(self, principal: dict, body: dict) -> dict:
        if principal.get("role") != "admin":
            raise AuthError(403, "administrator permission required")
        if body:
            raise AuthError(400, "cancel accepts an empty JSON object")
        if not self.managed:
            raise AuthError(409, "this installation is not managed")
        r = self.request()
        if not r or self.is_frozen():
            raise AuthError(409, "no cancellable update; installation has already started or no request exists")
        self._write("cancel.json", {"id": r["id"]})
        return self.status(principal)

    def start(self, shutdown):
        if not self.managed or self.thread is not None:
            return
        def monitor():
            while not self.stopping.wait(0.25):
                age = self.heartbeat_age()
                if age is not None:
                    self.last_heartbeat = time.monotonic() - max(0.0, age)
                elif time.monotonic() - self.last_heartbeat > HEARTBEAT_TIMEOUT:
                    # No arbitrary PID signalling. A child whose supervisor
                    # disappeared stops accepting new work and exits.
                    shutdown()
                    return
                try:
                    with self.lock:
                        self.maybe_quiesce()
                except Exception:
                    # No ACK on error. Keep the system drained/fail-closed.
                    continue
        self.thread = threading.Thread(target=monitor, name="update-gate", daemon=True)
        self.thread.start()

    def stop(self):
        self.stopping.set()
