"""Transactional task domain for a self-hosted orchestration board.

No repository files are read, and task text is never executed. File paths are
logical reservation labels. Every lease/state mutation and its audit event are
committed atomically in SQLite.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .auth import Auth, AuthError, MEMBER_RE, TOKEN_ID_RE
from .secret_guard import OAUTH_SECRET, contains_oauth_secret, random_credential_payload


class BoardError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


_STATUSES = ("ready", "in_progress", "review", "playtest", "done", "blocked")
_PRIORITIES = ("P0", "P1", "P2", "P3")
_MAX_LIST = 250
_MAX_PATHS = 100
_MAX_DEPS = 100
_MAX_LEASE = 3600
_DEFAULT_LEASE = 300
_RUNNER_TTL = 90
_MAX_RUNNERS = 128
_RUNNER_ID = re.compile(r"^runner_[a-f0-9]{32}$")
_RUNNER_LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}$")
_RUNNER_REASONS = ("ready", "not_installed", "t3_unreachable", "workflow_unavailable",
                   "configuration_invalid", "local_disabled", "unknown")
_ROUTE_MODES = ("manual", "mixed", "any", "pinned")
_SLUG = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
_TASK_ID = re.compile(r"^T-[1-9][0-9]{0,11}$")
_SHA = re.compile(r"^[0-9a-fA-F]{7,64}$")
_WIN_DEV = re.compile(r"^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", re.I)


def _iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if ts is None else ts, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _decode(value: str | None, default: Any) -> Any:
    return json.loads(value) if value else default


def _text(value: Any, label: str, *, maximum: int, required: bool = False) -> str:
    if not isinstance(value, str):
        raise BoardError(400, f"{label} must be a string")
    value = value.strip()
    if OAUTH_SECRET.search(value):
        raise BoardError(400, f"{label} must not contain OAuth credentials")
    if required and not value:
        raise BoardError(400, f"{label} is required")
    if len(value) > maximum or any(unicodedata.category(c) in ("Cc", "Cs") and c not in "\r\n\t" for c in value):
        raise BoardError(400, f"{label} contains invalid characters or exceeds {maximum} characters")
    return value


def _one_line(value: Any, label: str, *, maximum: int, required: bool = False) -> str:
    result = _text(value, label, maximum=maximum, required=required)
    if any(unicodedata.category(c) in ("Cc", "Cs", "Cf") for c in result):
        raise BoardError(400, f"{label} must be on one line")
    return result


def _bool(value: Any, label: str) -> bool:
    if type(value) is not bool:
        raise BoardError(400, f"{label} must be true or false")
    return value


def _number(value: Any, label: str, low: int, high: int) -> int:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,12}", value):
        value = int(value)
    if type(value) is not int or not low <= value <= high:
        raise BoardError(400, f"{label} must be an integer from {low} to {high}")
    return value


def _q(query: dict[str, list[str]], key: str, default: str = "") -> str:
    v = query.get(key, [])
    return v[0] if v else default


def _only(body: dict[str, Any], names: set[str]) -> None:
    if not isinstance(body, dict) or set(body) - names:
        unknown = set(body) - names if isinstance(body, dict) else set()
        raise BoardError(400, f"Unknown fields: {', '.join(sorted(unknown))}" if unknown else "Expected a JSON object")


def _id(value: Any, label: str = "task id") -> str:
    if not isinstance(value, str) or not _TASK_ID.fullmatch(value):
        raise BoardError(400, f"Invalid {label}; expected T-1")
    return value


def _slug(value: Any) -> str:
    if not isinstance(value, str) or not _SLUG.fullmatch(value):
        raise BoardError(400, "Project id must be a lowercase slug, 1–64 characters")
    return value


def _priority(value: Any) -> str:
    if not isinstance(value, str) or value not in _PRIORITIES:
        raise BoardError(400, "priority must be P0, P1, P2 or P3")
    return value


def _paths(value: Any) -> list[str]:
    if not isinstance(value, list) or len(value) > _MAX_PATHS:
        raise BoardError(400, f"touches must be a list of at most {_MAX_PATHS} relative paths")
    seen: set[str] = set()
    result: list[str] = []
    for raw in value:
        if not isinstance(raw, str) or not raw or len(raw) > 1024 or raw != raw.strip():
            raise BoardError(400, "touches contains invalid path")
        if OAUTH_SECRET.search(raw):
            raise BoardError(400,"touches must not contain OAuth credentials")
        normalized = unicodedata.normalize("NFC", raw.replace("\\", "/"))
        if any(unicodedata.category(c) in ("Cc", "Cs", "Cf") for c in normalized):
            raise BoardError(400, "touches path contains control characters")
        if normalized.startswith("/") or re.search(r'[:*?"<>|]', normalized):
            raise BoardError(400, "touches paths must be repository-relative without drive letters or wildcards")
        # A trailing slash denotes the same logical reservation as its directory.
        normalized = normalized.rstrip("/")
        parts = normalized.split("/")
        if any(not p or p in (".", "..") or p != p.strip() or p.endswith(".") or _WIN_DEV.match(p) for p in parts):
            raise BoardError(400, "touches paths cannot contain traversal, ambiguous, or empty components")
        key = normalized.casefold()
        if key not in seen:
            seen.add(key)
            result.append(normalized)
    return result


def _deps(value: Any) -> list[str]:
    if not isinstance(value, list) or len(value) > _MAX_DEPS:
        raise BoardError(400, f"depends_on must be a list of at most {_MAX_DEPS} task ids")
    return list(dict.fromkeys(_id(x, "dependency id") for x in value))


def _overlap(a: str, b: str) -> bool:
    # Conservative, cross-platform reservations: case-insensitive, component aware.
    a, b = a.casefold(), b.casefold()
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def _lease_duration(body: dict[str, Any]) -> int:
    return _number(body.get("lease_seconds", _DEFAULT_LEASE), "lease_seconds", 1, _MAX_LEASE)


def _commit(value: Any) -> str:
    result = _one_line(value, "commit_sha", maximum=64)
    if result and not _SHA.fullmatch(result):
        raise BoardError(400, "commit_sha must be a hexadecimal Git object id")
    return result


def _evidence(value: Any) -> Any:
    # Evidence is inert, untrusted metadata. Never open links or local paths.
    try:
        encoded = _json(value).encode("utf-8")
    except (ValueError, TypeError, RecursionError, UnicodeEncodeError):
        raise BoardError(400, "Invalid JSON evidence") from None
    if contains_oauth_secret(value):
        raise BoardError(400,"Evidence must not contain OAuth credentials")
    if len(encoded) > 16384:
        raise BoardError(400, "Evidence exceeds 16 KiB")
    if not isinstance(value, (str, list, dict)):
        raise BoardError(400, "evidence must be a string, list or object")
    return value


from . import oversight, github_events


_SCHEMA = """
CREATE TABLE IF NOT EXISTS workboard_projects (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  description TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  next_task INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS workboard_tasks (
  project_id TEXT NOT NULL REFERENCES workboard_projects(id) ON DELETE CASCADE,
  id TEXT NOT NULL,
  sequence INTEGER NOT NULL,
  title TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  priority TEXT NOT NULL DEFAULT 'P2' CHECK(priority IN ('P0','P1','P2','P3')),
  status TEXT NOT NULL DEFAULT 'ready' CHECK(status IN ('ready','in_progress','review','playtest','done','blocked')),
  kind TEXT NOT NULL DEFAULT 'task',
  feature TEXT NOT NULL DEFAULT '',
  model_hint TEXT NOT NULL DEFAULT '',
  depends_on TEXT NOT NULL DEFAULT '[]',
  touches TEXT NOT NULL DEFAULT '[]',
  owner_hold INTEGER NOT NULL DEFAULT 0 CHECK(owner_hold IN (0,1)),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  lease_id TEXT,
  agent_id TEXT,
  worker TEXT,
  branch TEXT,
  lease_expires REAL,
  heartbeat REAL,
  checkpoint TEXT,
  review_evidence TEXT,
  PRIMARY KEY(project_id,id),
  UNIQUE(project_id,sequence),
  CHECK((status='in_progress' AND lease_id IS NOT NULL AND agent_id IS NOT NULL AND worker IS NOT NULL
          AND lease_expires IS NOT NULL AND heartbeat IS NOT NULL)
     OR (status!='in_progress' AND lease_id IS NULL AND agent_id IS NULL AND worker IS NULL
          AND lease_expires IS NULL AND heartbeat IS NULL))
);
CREATE INDEX IF NOT EXISTS workboard_task_status ON workboard_tasks(project_id,status,priority,sequence);
CREATE INDEX IF NOT EXISTS workboard_task_lease ON workboard_tasks(project_id,lease_expires) WHERE status='in_progress';
CREATE TABLE IF NOT EXISTS workboard_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id TEXT NOT NULL REFERENCES workboard_projects(id) ON DELETE CASCADE,
  task_id TEXT,
  type TEXT NOT NULL,
  actor_id TEXT NOT NULL,
  actor TEXT NOT NULL,
  at TEXT NOT NULL,
  details TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS workboard_event_project ON workboard_events(project_id,id);
CREATE TABLE IF NOT EXISTS workboard_comments (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id TEXT NOT NULL,
  task_id TEXT NOT NULL,
  actor_id TEXT NOT NULL,
  actor TEXT NOT NULL,
  body TEXT NOT NULL,
  created_at TEXT NOT NULL,
  FOREIGN KEY(project_id,task_id) REFERENCES workboard_tasks(project_id,id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS workboard_comment_task ON workboard_comments(project_id,task_id,id);
CREATE TABLE IF NOT EXISTS workboard_workers (
  project_id TEXT NOT NULL REFERENCES workboard_projects(id) ON DELETE CASCADE,
  id TEXT NOT NULL,
  name TEXT NOT NULL,
  role TEXT NOT NULL,
  last_seen REAL NOT NULL,
  PRIMARY KEY(project_id,id)
);
CREATE TABLE IF NOT EXISTS workboard_runners (
  project_id TEXT NOT NULL REFERENCES workboard_projects(id) ON DELETE CASCADE,
  id TEXT NOT NULL,
  credential_id TEXT NOT NULL,
  credential_name TEXT NOT NULL,
  label TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('cli','t3')),
  enabled INTEGER NOT NULL DEFAULT 0 CHECK(enabled IN (0,1)),
  approved_at REAL,
  registered_at REAL NOT NULL,
  last_seen REAL NOT NULL,
  reported_ready INTEGER NOT NULL CHECK(reported_ready IN (0,1)),
  reason TEXT NOT NULL,
  PRIMARY KEY(project_id,id),
  UNIQUE(project_id,credential_id)
);
CREATE TABLE IF NOT EXISTS workboard_project_routes (
  project_id TEXT PRIMARY KEY REFERENCES workboard_projects(id) ON DELETE CASCADE,
  mode TEXT NOT NULL CHECK(mode IN ('manual','mixed','any','pinned')),
  runner_id TEXT,
  CHECK((mode='pinned' AND runner_id IS NOT NULL) OR (mode!='pinned' AND runner_id IS NULL)),
  FOREIGN KEY(project_id,runner_id) REFERENCES workboard_runners(project_id,id)
);
CREATE TABLE IF NOT EXISTS workboard_task_routes (
  project_id TEXT NOT NULL,
  task_id TEXT NOT NULL,
  mode TEXT NOT NULL CHECK(mode IN ('manual','mixed','any','pinned')),
  runner_id TEXT,
  PRIMARY KEY(project_id,task_id),
  CHECK((mode='pinned' AND runner_id IS NOT NULL) OR (mode!='pinned' AND runner_id IS NULL)),
  FOREIGN KEY(project_id,task_id) REFERENCES workboard_tasks(project_id,id) ON DELETE CASCADE,
  FOREIGN KEY(project_id,runner_id) REFERENCES workboard_runners(project_id,id)
);
CREATE TABLE IF NOT EXISTS workboard_runner_claims (
  project_id TEXT NOT NULL,
  task_id TEXT NOT NULL,
  runner_id TEXT NOT NULL,
  lease_digest TEXT NOT NULL,
  PRIMARY KEY(project_id,task_id),
  FOREIGN KEY(project_id,task_id) REFERENCES workboard_tasks(project_id,id) ON DELETE CASCADE,
  FOREIGN KEY(project_id,runner_id) REFERENCES workboard_runners(project_id,id)
);
CREATE INDEX IF NOT EXISTS workboard_runner_claim_runner ON workboard_runner_claims(project_id,runner_id);
CREATE TABLE IF NOT EXISTS workboard_task_requesters (
  project_id TEXT NOT NULL,
  task_id TEXT NOT NULL,
  member_id TEXT NOT NULL,
  PRIMARY KEY(project_id,task_id),
  FOREIGN KEY(project_id,task_id) REFERENCES workboard_tasks(project_id,id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS workboard_runner_sharing (
  project_id TEXT NOT NULL,
  runner_id TEXT NOT NULL,
  mode TEXT NOT NULL CHECK(mode IN ('private','project','members')),
  member_ids TEXT NOT NULL DEFAULT '[]',
  include_unattributed INTEGER NOT NULL DEFAULT 0 CHECK(include_unattributed IN (0,1)),
  generation INTEGER NOT NULL DEFAULT 0,
  consent_generation INTEGER,
  PRIMARY KEY(project_id,runner_id),
  FOREIGN KEY(project_id,runner_id) REFERENCES workboard_runners(project_id,id) ON DELETE CASCADE
);
"""


class Board:
    """SQLite persistence and orchestration operations; one connection per call."""

    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        self._uri = False
        self._anchor: sqlite3.Connection | None = None
        if self.db_path == ":memory:":
            self.db_path = f"file:workboard-{secrets.token_hex(16)}?mode=memory&cache=shared"
            self._uri = True
            self._anchor = self._connect()
        c = self._anchor if self._anchor is not None else self._connect()
        try:
            if not self._uri:
                c.execute("PRAGMA journal_mode=WAL")
            c.executescript(_SCHEMA)
            from .workflows import WORKFLOW_SCHEMA
            c.executescript(WORKFLOW_SCHEMA)
            from .collaboration import CHAT_SCHEMA
            c.executescript(CHAT_SCHEMA)
            c.executescript(oversight.SCHEMA)
            c.executescript(github_events.SCHEMA)
            from .overview import SCHEMA as OVERVIEW_SCHEMA
            c.executescript(OVERVIEW_SCHEMA)
            from .mission import SCHEMA as MISSION_SCHEMA
            c.executescript(MISSION_SCHEMA)
            from .completion import SCHEMA as COMPLETION_SCHEMA
            c.executescript(COMPLETION_SCHEMA)
            from .independent_review import SCHEMA as INDEPENDENT_REVIEW_SCHEMA
            c.executescript(INDEPENDENT_REVIEW_SCHEMA)
        finally:
            if self._anchor is None:
                c.close()

    def active_lease_count(self) -> int:
        """Read-only global lease count for the serialized maintenance drain."""
        c = self._connect()
        try:
            return int(c.execute(
                "SELECT count(*) FROM workboard_tasks WHERE status='in_progress' AND lease_expires>?",
                (time.time(),),
            ).fetchone()[0])
        finally:
            c.close()

    def _connect(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.db_path, timeout=10.0, isolation_level=None, uri=self._uri)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        c.execute("PRAGMA busy_timeout=10000")
        return c

    @contextmanager
    def _tx(self):
        c = self._connect()
        try:
            c.execute("BEGIN IMMEDIATE")
            yield c
            c.execute("COMMIT")
        except Exception:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise
        finally:
            c.close()

    @staticmethod
    def _role(principal: dict) -> str:
        role = principal.get("role")
        if role not in ("admin", "owner", "agent", "viewer"):
            raise BoardError(403, "Permission denied")
        return role

    def _permit(self, principal: dict, *roles: str) -> None:
        if self._role(principal) not in roles:
            raise BoardError(403, "Permission denied")

    def _scope(self, principal: dict, project: str) -> None:
        if self._role(principal) != "admin" and principal.get("project") != project:
            raise BoardError(403, "Credential is not scoped to this project")

    @staticmethod
    def _principal_id(principal: dict) -> str:
        id_ = principal.get("id")
        if id_ is None or str(id_) == "":
            raise BoardError(403, "Invalid credential identity")
        return str(id_)

    @staticmethod
    def _principal_name(principal: dict) -> str:
        return str(principal.get("name") or principal.get("id") or "unknown")[:120]

    def _project(self, c: sqlite3.Connection, project: str) -> sqlite3.Row:
        r = c.execute("SELECT * FROM workboard_projects WHERE id=?", (project,)).fetchone()
        if r is None:
            raise BoardError(404, "Project not found")
        return r

    @staticmethod
    def _project_view(row: sqlite3.Row) -> dict:
        return {k: row[k] for k in ("id", "name", "description", "created_at", "updated_at")}

    def has_project(self, project_id: str) -> bool:
        with self._tx() as c:
            return c.execute("SELECT 1 FROM workboard_projects WHERE id=?", (project_id,)).fetchone() is not None

    def projects(self, principal: dict) -> dict:
        with self._tx() as c:
            if self._role(principal) == "admin":
                rows = c.execute("SELECT * FROM workboard_projects ORDER BY name,id")
            else:
                rows = c.execute("SELECT * FROM workboard_projects WHERE id=?", (principal.get("project"),))
            from .completion import policy
            return {"projects": [{**self._project_view(r), "completion_policy": policy(c, r["id"])} for r in rows]}

    def create_project(self, body: dict, principal: dict) -> dict:
        self._permit(principal, "admin")
        _only(body, {"id", "slug", "name", "description"})
        name = _one_line(body.get("name", ""), "name", maximum=120, required=True)
        project = body.get("id", body.get("slug"))
        if project is None:
            project = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:64].rstrip("-")
        project = _slug(project)
        description = _text(body.get("description", ""), "description", maximum=4000)
        with self._tx() as c:
            now = _iso()
            try:
                c.execute("INSERT INTO workboard_projects(id,name,description,created_at,updated_at) VALUES(?,?,?,?,?)",
                          (project, name, description, now, now))
            except sqlite3.IntegrityError:
                raise BoardError(409, "Project id already exists") from None
            self._event(c, project, None, "project_created", principal, {"name": name}, now)
            return {"project": self._project_view(self._project(c, project))}


    def _event(self, c: sqlite3.Connection, project: str, task_id: str | None,
               event: str, principal: dict, details: dict | None = None,
               at: str | None = None) -> None:
        c.execute(
            "INSERT INTO workboard_events(project_id,task_id,type,actor_id,actor,at,details) VALUES(?,?,?,?,?,?,?)",
            (project, task_id, event, self._principal_id(principal), self._principal_name(principal),
             at or _iso(), _json(details or {})),
        )

    def _comment(self, c: sqlite3.Connection, project: str, task_id: str,
                 principal: dict, body: str) -> dict:
        now = _iso()
        cur = c.execute(
            "INSERT INTO workboard_comments(project_id,task_id,actor_id,actor,body,created_at) VALUES(?,?,?,?,?,?)",
            (project, task_id, self._principal_id(principal), self._principal_name(principal), body, now),
        )
        c.execute("UPDATE workboard_tasks SET updated_at=? WHERE project_id=? AND id=?", (now, project, task_id))
        return {"id": cur.lastrowid, "actor_id": self._principal_id(principal),
                "actor": self._principal_name(principal), "body": body, "created_at": now}

    def _touch_worker(self, c: sqlite3.Connection, project: str, principal: dict,
                      now: float | None = None) -> None:
        # Agents and any human acting as a worker are identified by their authenticated
        # credential, never an actor or worker in the task request body.
        c.execute(
            """INSERT INTO workboard_workers(project_id,id,name,role,last_seen) VALUES(?,?,?,?,?)
               ON CONFLICT(project_id,id) DO UPDATE SET
               name=excluded.name,role=excluded.role,last_seen=excluded.last_seen""",
            (project, self._principal_id(principal), self._principal_name(principal),
             self._role(principal), time.time() if now is None else now),
        )

    def _task(self, c: sqlite3.Connection, project: str, task_id: str) -> sqlite3.Row:
        r = c.execute("SELECT * FROM workboard_tasks WHERE project_id=? AND id=?",
                      (project, _id(task_id))).fetchone()
        if r is None:
            raise BoardError(404, "Task not found")
        return r

    @staticmethod
    def _rows(c: sqlite3.Connection, project: str) -> list[sqlite3.Row]:
        return list(c.execute("SELECT * FROM workboard_tasks WHERE project_id=? ORDER BY priority,sequence", (project,)))

    @staticmethod
    def _clear_lease(c: sqlite3.Connection, project: str, task_id: str, status: str, at: str) -> None:
        c.execute("DELETE FROM workboard_runner_claims WHERE project_id=? AND task_id=?", (project, task_id))
        c.execute(
            """UPDATE workboard_tasks SET status=?,lease_id=NULL,agent_id=NULL,worker=NULL,
               branch=NULL,lease_expires=NULL,heartbeat=NULL,updated_at=?
               WHERE project_id=? AND id=?""",
            (status, at, project, task_id),
        )

    def _expire(self, c: sqlite3.Connection, project: str, now: float) -> None:
        expired = c.execute(
            "SELECT id,worker FROM workboard_tasks WHERE project_id=? AND status='in_progress' AND lease_expires<=?",
            (project, now),
        ).fetchall()
        at = _iso(now)
        system = {"id": "system", "name": "System", "role": "admin"}
        for row in expired:
            self._clear_lease(c, project, row["id"], "ready", at)
            self._event(c, project, row["id"], "lease_expired", system, {"worker": row["worker"]}, at)

    @staticmethod
    def _fresh_member_principal(c: sqlite3.Connection, principal: dict) -> dict:
        identity = principal.get("id")
        real_token = (isinstance(identity,str) and TOKEN_ID_RE.fullmatch(identity) and
                      c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='auth_tokens'").fetchone())
        if principal.get("credential_kind") in ("human", "runner") or real_token:
            try:
                return Auth.fresh_principal(c, principal)
            except AuthError as exc:
                raise BoardError(exc.status, str(exc)) from None
        return principal

    @staticmethod
    def _active_request_members(c: sqlite3.Connection, project: str) -> set[str]:
        if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='auth_members'").fetchone():
            return set()
        return {r[0] for r in c.execute("""SELECT m.id FROM auth_members m
            LEFT JOIN auth_member_projects p ON p.member_id=m.id AND p.project_id=?
            WHERE m.revoked_at IS NULL AND (m.admin=1 OR (p.revoked_at IS NULL AND p.role IN ('owner','agent')))""", (project,))}

    @staticmethod
    def _requesters(c: sqlite3.Connection, project: str) -> dict:
        return {r["task_id"]:r["member_id"] for r in c.execute(
            "SELECT task_id,member_id FROM workboard_task_requesters WHERE project_id=?", (project,))}

    @staticmethod
    def _requester_view(c: sqlite3.Connection, project: str, task_id: str) -> dict | None:
        row = c.execute("SELECT member_id FROM workboard_task_requesters WHERE project_id=? AND task_id=?", (project,task_id)).fetchone()
        if row is None:
            return None
        member = c.execute("SELECT name FROM auth_members WHERE id=?", (row["member_id"],)).fetchone()
        return {"member_id":row["member_id"],"member_name":member["name"] if member else "Member"}

    @staticmethod
    def _sharing_view(row: sqlite3.Row | None, *, can_manage: bool, can_ack: bool) -> dict:
        mode = row["mode"] if row else "private"
        generation = row["generation"] if row else 0
        return {"mode":mode, "member_ids":_decode(row["member_ids"],[]) if row else [],
                "include_unattributed":bool(row["include_unattributed"]) if row else False,
                "generation":generation, "consented":bool(row and mode!="private" and row["consent_generation"]==generation),
                "can_manage":can_manage,"can_ack":can_ack}

    @staticmethod
    def _shared_request_allowed(runner: dict, requester: str | None, active_members: set[str]) -> bool:
        owner = runner.get("member_id")
        if owner is None:
            # Historical unpaired runners preserve their explicitly configured
            # 0.2.5 project-wide behavior. Never infer their human owner.
            return True
        if requester == owner:
            return True
        share = runner.get("sharing")
        if not share or not share["consented"] or share["mode"] == "private":
            return False
        if requester is None:
            return share["mode"] == "project" and share["include_unattributed"]
        if requester not in active_members:
            return False
        return share["mode"] == "project" or (share["mode"] == "members" and requester in share["member_ids"])

    @staticmethod
    def _runner_id(value: Any) -> str:
        if not isinstance(value, str) or not _RUNNER_ID.fullmatch(value):
            raise BoardError(400, "Invalid runner id")
        return value

    @staticmethod
    def _safe_runner_label(label: str) -> bool:
        return bool(_RUNNER_LABEL.fullmatch(label) and
                    not re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", label) and
                    not OAUTH_SECRET.search(label) and
                    not label.casefold().startswith(("awb_", "aws_", "awp_", "awo_", "awc_", "awq_", "tok_", "runner_", "member_", "pair_")))

    @staticmethod
    def _query_runner(query: dict) -> str | None:
        if "runner_id" not in query:
            return None
        if len(query["runner_id"]) != 1:
            raise BoardError(400, "Ambiguous runner id")
        return Board._runner_id(query["runner_id"][0])

    @staticmethod
    def _runner_report(body: dict) -> tuple[bool, str]:
        ready = _bool(body.get("ready"), "ready")
        reason = body.get("reason")
        if not isinstance(reason, str) or reason not in _RUNNER_REASONS or ready != (reason == "ready"):
            raise BoardError(400, "Readiness requires ready=true with reason=ready, or a supported not-ready reason")
        return ready, reason

    @staticmethod
    def _lease_digest(receipt: str) -> str:
        return hashlib.sha256(receipt.encode("utf-8")).hexdigest()

    @staticmethod
    def _policy(c: sqlite3.Connection, project: str) -> dict:
        row = c.execute("SELECT mode,runner_id FROM workboard_project_routes WHERE project_id=?", (project,)).fetchone()
        return dict(row) if row else {"mode": "manual", "runner_id": None}

    def _runner_views(self, c: sqlite3.Connection, project: str, principal: dict | None, now: float) -> tuple[dict, dict]:
        identity = self._principal_id(principal) if principal is not None else None
        # Board's domain-only fixtures can run without the Auth schema. In the
        # real service the current token table always exists; check revocation
        # and exact original scoped role at every availability read.
        has_auth = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='auth_tokens'").fetchone()
        if has_auth:
            rows = c.execute("""SELECT r.*, a.name AS current_name,
                CASE WHEN a.id IS NULL OR a.revoked_at IS NOT NULL OR a.role!='agent'
                          OR a.project IS NULL OR a.project!=r.project_id THEN 1 ELSE 0 END AS revoked
                FROM workboard_runners r LEFT JOIN auth_tokens a ON a.id=r.credential_id
                WHERE r.project_id=? ORDER BY r.label,r.id""", (project,))
        else:
            rows = c.execute("""SELECT r.*, r.credential_name AS current_name, 0 AS revoked
                FROM workboard_runners r WHERE r.project_id=? ORDER BY r.label,r.id""", (project,))
        registry = {}
        has_member_auth = c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='auth_credential_grants'").fetchone()
        shares = {r["runner_id"]:r for r in c.execute(
            "SELECT * FROM workboard_runner_sharing WHERE project_id=?", (project,))}
        for r in rows:
            revoked = bool(r["revoked"])
            member_id = None
            member_name = None
            if has_member_auth:
                grant = c.execute("""SELECT g.*,m.name AS member_name FROM auth_credential_grants g
                    JOIN auth_members m ON m.id=g.member_id WHERE g.token_id=?""", (r["credential_id"],)).fetchone()
                if grant is not None:
                    member_id, member_name = grant["member_id"], grant["member_name"]
                    # Dynamic parent/membership validation defends against
                    # revoked grants even before any cached presence expires.
                    token = c.execute("SELECT * FROM auth_tokens WHERE id=?", (r["credential_id"],)).fetchone()
                    try:
                        actual = Auth.principal_for_row(c, token)
                        if (actual.get("credential_kind") != "runner" or actual.get("machine_label") != r["label"]
                            or actual.get("machine_kind") != r["kind"]):
                            revoked = True
                    except AuthError:
                        revoked = True
            online = bool(not revoked and 0 <= now - r["last_seen"] < _RUNNER_TTL)
            name = r["current_name"] or r["credential_name"]
            if not self._safe_runner_label(name):
                name = "Scoped agent"
            status = ("revoked" if revoked else "pending" if r["approved_at"] is None
                      else "disabled" if not r["enabled"] else "offline" if not online
                      else "ready" if r["reported_ready"] else "online_not_ready")
            registry[r["id"]] = {
                "id": r["id"], "label": r["label"], "kind": r["kind"],
                "credential_name": name,
                "owned": r["credential_id"] == identity,
                "enabled": bool(r["enabled"] and not revoked),
                "registered_at": _iso(r["registered_at"]), "last_seen": _iso(r["last_seen"]),
                "online": online, "reported_ready": bool(r["reported_ready"]),
                "reason": r["reason"], "status": status, "active_task_id": None,
                "member_id":member_id,"member_name":member_name,
                "sharing":self._sharing_view(shares.get(r["id"]),
                    can_manage=bool(not revoked and principal and principal.get("credential_kind")=="human" and
                                    principal.get("role") in ("admin","owner","agent") and
                                    member_id and principal.get("member_id")==member_id),
                    can_ack=bool(principal and principal.get("credential_kind")=="runner" and
                                 r["credential_id"]==identity and member_id)) if member_id else None,
            }
        active = {}
        for r in c.execute("""SELECT m.task_id,m.runner_id,m.lease_digest,t.lease_id,t.lease_expires
                              FROM workboard_runner_claims m JOIN workboard_tasks t
                              ON t.project_id=m.project_id AND t.id=m.task_id
                              JOIN workboard_runners r ON r.project_id=m.project_id AND r.id=m.runner_id
                              WHERE m.project_id=? AND t.status='in_progress' AND t.agent_id=r.credential_id""", (project,)):
            if (r["runner_id"] in registry and r["lease_id"] and
                secrets.compare_digest(r["lease_digest"], self._lease_digest(r["lease_id"]))):
                active[r["task_id"]] = r["runner_id"]
                if r["lease_expires"] > now:
                    registry[r["runner_id"]]["active_task_id"] = r["task_id"]
        # A newly registered credential can still hold an older, unbound
        # lease. It must not acquire a second task via a legacy claim endpoint.
        for r in c.execute("""SELECT t.id,r.id AS runner_id FROM workboard_tasks t JOIN workboard_runners r
                              ON r.project_id=t.project_id AND r.credential_id=t.agent_id
                              WHERE t.project_id=? AND t.status='in_progress' AND t.lease_expires>?
                              ORDER BY t.sequence DESC""", (project, now)):
            registry[r["runner_id"]]["active_task_id"] = r["id"]
        return registry, active

    @staticmethod
    def _runner_unavailable(runner: dict) -> str | None:
        return {
            "pending": "Runner awaits owner approval", "disabled": "Runner is disabled",
            "revoked": "Runner credential was revoked", "offline": "Runner is offline",
            "online_not_ready": "Runner reports it is not ready",
        }.get(runner["status"])

    def _route_context(self, c: sqlite3.Connection, project: str, principal: dict | None, now: float,
                       requested: str | None = None) -> dict:
        from .workflows import claim_context
        registry, bindings = self._runner_views(c, project, principal, now)
        selected = None
        error = None
        if requested is not None:
            requested = self._runner_id(requested)
            selected = registry.get(requested)
            if selected is None or not selected["owned"] or principal is None or self._role(principal) != "agent":
                raise BoardError(403, "Runner is not bound to this scoped agent credential")
            error = self._runner_unavailable(selected)
            if selected["active_task_id"] is not None and not error:
                error = "Runner already owns active work"
        elif any(r["owned"] for r in registry.values()) or (principal and principal.get("credential_kind")=="runner"):
            error = "Registered runner credential requires its explicit runner_id"
        return {
            "policy": self._policy(c, project), "registry": registry, "bindings": bindings,
            "overrides": {r["task_id"]: {"mode": r["mode"], "runner_id": r["runner_id"]}
                          for r in c.execute("SELECT * FROM workboard_task_routes WHERE project_id=?", (project,))},
            "selected": selected, "selection_error": error,
            "requesters":self._requesters(c,project),
            "active_request_members":self._active_request_members(c,project),
            "workflows": claim_context(c, project, principal),
            "oversight": oversight.context(c, project, principal, now),
        }

    @staticmethod
    def _effective_route(ctx: dict, task_id: str) -> dict:
        override = ctx["overrides"].get(task_id)
        return {**(override or ctx["policy"]), "inherited": override is None}

    def _route_view(self, ctx: dict, task_id: str) -> dict:
        route = self._effective_route(ctx, task_id)
        mode = route["mode"]
        blocked = []
        if mode == "pinned":
            target = ctx["registry"].get(route["runner_id"])
            reason = self._runner_unavailable(target) if target else "Pinned runner is unavailable"
            if reason:
                blocked.append(reason)
            elif not self._shared_request_allowed(target, ctx["requesters"].get(task_id), ctx["active_request_members"]):
                blocked.append("Pinned runner owner has not shared this machine with the task requester")
            elif target["active_task_id"] is not None:
                blocked.append("Pinned runner already owns active work")
        elif mode == "any" and not any(r["status"] == "ready" and r["active_task_id"] is None
                                       and self._shared_request_allowed(r,ctx["requesters"].get(task_id),ctx["active_request_members"])
                                       for r in ctx["registry"].values()):
            blocked.append("No approved online ready runner available for this requester")
        workflow = ctx.get("workflows", {}).get(task_id)
        if workflow and workflow["common_block"]:
            blocked.append(workflow["common_block"])
        ov = ctx["oversight"]
        required = oversight.needs_cap(ov["requirements"].get(task_id))
        choices = oversight.recommended(ctx, task_id, route) if required else []
        if required and not choices:
            blocked.append("No approved ready runner satisfies reported requirements")
        budget = oversight.budget_error(ov, None, task=task_id)
        if budget:
            blocked.append(budget)
        result = {**route, "manual_allowed": mode in ("manual", "mixed") and not required,
                  "blocked_by": list(dict.fromkeys(blocked))}
        if oversight.nonempty(ov["requirements"].get(task_id)):
            result["requirements"] = ov["public_requirements"][task_id]
            result["recommended_runners"] = choices
        return result

    def _route_claim_error(self, ctx: dict, task_id: str) -> str | None:
        workflow = ctx.get("workflows", {}).get(task_id)
        if workflow and workflow["claim_block"]:
            return workflow["claim_block"]
        if ctx["selection_error"]:
            return ctx["selection_error"]
        route = self._effective_route(ctx, task_id)
        selected = ctx["selected"]
        if selected is None:
            if route["mode"] not in ("manual", "mixed"):
                # Include the actual reason when the pinned device is down,
                # rather than making an ordinary user think another PC can take it.
                blocked = self._route_view(ctx, task_id)["blocked_by"]
                return blocked[0] if blocked else "Task requires an approved registered runner"
        elif route["mode"] == "manual":
            return "Task is configured for manual claims only"
        elif route["mode"] == "pinned" and route["runner_id"] != selected["id"]:
            return "Task is pinned to a different runner"
        elif not self._shared_request_allowed(selected, ctx["requesters"].get(task_id), ctx["active_request_members"]):
            return "Runner owner has not shared this machine with the task requester"
        return oversight.claim_error(ctx, task_id)

    def _route_policy_body(self, c: sqlite3.Connection, project: str, body: dict, principal: dict,
                           now: float, *, inherit: bool = False, requester: str | None = None,
                           task_policy: bool = False) -> dict:
        self._permit(principal, "admin", "owner")
        _only(body, {"mode", "runner_id"})
        mode = body.get("mode")
        if not isinstance(mode, str) or mode not in (*_ROUTE_MODES, *(("inherit",) if inherit else ())):
            raise BoardError(400, "Invalid routing mode")
        rid = body.get("runner_id")
        if mode == "pinned":
            rid = self._runner_id(rid)
            registry, _ = self._runner_views(c, project, principal, now)
            target = registry.get(rid)
            if not target or not target["enabled"]:
                raise BoardError(409, "Pin requires a locally registered, owner-enabled runner with an active credential")
            requested_by = requester if task_policy else principal.get("member_id")
            if not self._shared_request_allowed(target,requested_by,self._active_request_members(c,project)):
                raise BoardError(409, "Runner owner has not shared this machine with the task requester")
        elif rid is not None:
            raise BoardError(400, "runner_id is allowed only with pinned mode")
        return {"mode": mode, "runner_id": rid}

    def _registry_result(self, c: sqlite3.Connection, project: str, principal: dict, now: float,
                         rid: str | None = None) -> dict:
        registry, _ = self._runner_views(c, project, principal, now)
        active_members = self._active_request_members(c,project)
        def visible(runner: dict) -> dict:
            # Personal sharing choices are only editable/read in detail by
            # their human owner and exact local machine. Other project members
            # can see whether their requests are admitted without exposing the
            # complete personal allowlist.
            view = dict(runner)
            if runner.get("sharing"):
                share = dict(runner["sharing"])
                detail = share["can_manage"] or share["can_ack"]
                share.update(member_ids_visible=bool(detail),allowed_member_count=len(share["member_ids"]),
                             can_request=bool(self._role(principal) in ("admin","owner","agent") and
                                 self._shared_request_allowed(runner,principal.get("member_id"),active_members)))
                if not detail:
                    share["member_ids"] = []
                view["sharing"] = share
            return view
        base = {"policy": self._policy(c, project), "online_ttl_seconds": _RUNNER_TTL}
        if rid is None:
            return {**base, "runners": [visible(r) for r in registry.values()],
                    "can_manage": self._role(principal) in ("admin", "owner")}
        runner = registry.get(self._runner_id(rid))
        if runner is None:
            raise BoardError(404, "Runner not found")
        return {**base, "runner": visible(runner)}

    def runner_snapshot(self, project: str, tail: list[str], query: dict, principal: dict) -> dict:
        """Read-only registry/policy view; never refreshes worker presence or leases."""
        project = _slug(project)
        self._scope(principal, project)
        if query:
            raise BoardError(400, "Runner status does not accept query parameters")
        c = self._connect()
        try:
            c.execute("PRAGMA query_only=ON")
            c.execute("BEGIN")
            self._project(c, project)
            principal = self._fresh_member_principal(c,principal)
            return self._registry_result(c, project, principal, time.time(), tail[1] if tail[0] == "runners" else None)
        finally:
            c.close()

    def _registry_mutation(self, c: sqlite3.Connection, project: str, method: str, tail: list[str], body: dict,
                           principal: dict, now: float) -> dict:
        if method == "PATCH" and tail == ["routing"]:
            policy = self._route_policy_body(c, project, body, principal, now)
            c.execute("""INSERT INTO workboard_project_routes(project_id,mode,runner_id) VALUES(?,?,?)
                ON CONFLICT(project_id) DO UPDATE SET mode=excluded.mode,runner_id=excluded.runner_id""",
                      (project, policy["mode"], policy["runner_id"]))
            self._event(c, project, None, "routing_changed", principal, policy)
            return self._registry_result(c, project, principal, now)
        if method == "POST" and tail == ["runners", "register"]:
            self._permit(principal, "agent")
            if principal.get("credential_kind") == "human":
                raise BoardError(403, "Human member credentials cannot register machines; pair a scoped runner credential")
            _only(body, {"label", "kind", "ready", "reason"})
            label = _one_line(body.get("label", ""), "label", maximum=64, required=True)
            if not self._safe_runner_label(label):
                raise BoardError(400, "Use a friendly runner label, not a path, address or credential")
            kind = body.get("kind")
            if not isinstance(kind, str) or kind not in ("cli", "t3"):
                raise BoardError(400, "kind must be cli or t3")
            if principal.get("credential_kind") == "runner" and (principal.get("machine_label") != label or principal.get("machine_kind") != kind):
                raise BoardError(403, "Runner registration must match the paired machine label and kind")
            ready, reason = self._runner_report(body)
            identity = self._principal_id(principal)
            row = c.execute("SELECT * FROM workboard_runners WHERE project_id=? AND credential_id=?",
                            (project, identity)).fetchone()
            if row:
                if row["label"] != label or row["kind"] != kind:
                    raise BoardError(409, "Credential already has a runner; use its existing label/kind or a separate scoped token")
                rid = row["id"]
                c.execute("UPDATE workboard_runners SET last_seen=?,reported_ready=?,reason=? WHERE project_id=? AND id=?",
                          (now, int(ready), reason, project, rid))
            else:
                if c.execute("SELECT COUNT(*) FROM workboard_runners WHERE project_id=?", (project,)).fetchone()[0] >= _MAX_RUNNERS:
                    raise BoardError(429, "Runner registry capacity reached")
                rid = "runner_" + secrets.token_hex(16)
                c.execute("""INSERT INTO workboard_runners(project_id,id,credential_id,credential_name,label,kind,
                    registered_at,last_seen,reported_ready,reason) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                          (project, rid, identity, self._principal_name(principal) if
                           self._safe_runner_label(self._principal_name(principal)) else "Scoped agent",
                           label, kind, now, now, int(ready), reason))
                self._event(c, project, None, "runner_registered", principal, {"runner_id": rid, "label": label, "kind": kind})
            return self._registry_result(c, project, principal, now, rid)
        if len(tail) >= 2 and tail[0] == "runners":
            rid = self._runner_id(tail[1])
            row = c.execute("SELECT * FROM workboard_runners WHERE project_id=? AND id=?", (project, rid)).fetchone()
            if method == "POST" and len(tail) == 3 and tail[2] == "heartbeat":
                self._permit(principal, "agent")
                if row is None or row["credential_id"] != self._principal_id(principal):
                    raise BoardError(403, "Runner is not bound to this scoped agent credential")
                _only(body, {"ready", "reason"})
                ready, reason = self._runner_report(body)
                c.execute("UPDATE workboard_runners SET last_seen=?,reported_ready=?,reason=? WHERE project_id=? AND id=?",
                          (now, int(ready), reason, project, rid))
                # Presence is coalesced in one row, not a permanent event or
                # idempotency record per heartbeat.
                return self._registry_result(c, project, principal, now, rid)
            if len(tail) == 3 and tail[2] == "sharing" and method == "PATCH":
                if row is None:
                    raise BoardError(404, "Runner not found")
                registry, _ = self._runner_views(c,project,principal,now)
                share = registry[rid]["sharing"]
                if not share or not share["can_manage"]:
                    raise BoardError(403, "Only the owning human member can configure machine sharing")
                _only(body,{"mode","member_ids","include_unattributed"})
                mode = body.get("mode")
                ids = body.get("member_ids",[])
                unattributed = _bool(body.get("include_unattributed",False),"include_unattributed")
                if not isinstance(mode,str) or mode not in ("private","project","members"):
                    raise BoardError(400,"Invalid sharing mode")
                if not isinstance(ids,list) or len(ids)>64 or any(not isinstance(mid,str) or not MEMBER_RE.fullmatch(mid) for mid in ids):
                    raise BoardError(400,"member_ids must contain at most 64 valid member ids")
                ids = sorted(set(ids)-{principal["member_id"]})
                if mode!="members" and ids:
                    raise BoardError(400,"Member allowlist is only valid for members mode")
                if mode=="members" and not ids:
                    raise BoardError(400,"Members mode requires another permitted member")
                if unattributed and mode!="project":
                    raise BoardError(400,"Unattributed legacy tasks require explicit project sharing")
                if not set(ids)<=self._active_request_members(c,project):
                    raise BoardError(400,"Sharing recipients must be active project members allowed to request work")
                if mode!=share["mode"] or ids!=sorted(share["member_ids"]) or unattributed!=share["include_unattributed"]:
                    generation = share["generation"]+1
                    c.execute("""INSERT INTO workboard_runner_sharing(project_id,runner_id,mode,member_ids,include_unattributed,generation)
                        VALUES(?,?,?,?,?,?) ON CONFLICT(project_id,runner_id) DO UPDATE SET mode=excluded.mode,
                        member_ids=excluded.member_ids,include_unattributed=excluded.include_unattributed,
                        generation=excluded.generation,consent_generation=NULL""",(project,rid,mode,_json(ids),int(unattributed),generation))
                    self._event(c,project,None,"runner_sharing_changed",principal,{"runner_id":rid,"mode":mode,"generation":generation})
                return self._registry_result(c,project,principal,now,rid)
            if len(tail) == 3 and tail[2] == "sharing-consent" and method == "POST":
                if row is None:
                    raise BoardError(404,"Runner not found")
                registry,_ = self._runner_views(c,project,principal,now)
                share = registry[rid]["sharing"]
                if not share or not share["can_ack"]:
                    raise BoardError(403,"Only the exact paired local runner may consent to sharing")
                _only(body,{"generation","allow"})
                generation = _number(body.get("generation"),"generation",0,1000000000)
                allow = _bool(body.get("allow"),"allow")
                if generation!=share["generation"]:
                    raise BoardError(409,"Sharing policy changed; inspect it before giving local consent")
                if share["mode"]=="private":
                    if allow:
                        raise BoardError(409,"Private mode does not authorize shared use")
                elif allow!=share["consented"]:
                    c.execute("UPDATE workboard_runner_sharing SET consent_generation=? WHERE project_id=? AND runner_id=?",
                              (generation if allow else None,project,rid))
                    self._event(c,project,None,"runner_sharing_consent",principal,{"runner_id":rid,"generation":generation,"allow":allow})
                return self._registry_result(c,project,principal,now,rid)
            if method == "PATCH" and len(tail) == 2:
                self._permit(principal, "admin", "owner")
                _only(body, {"enabled"})
                enabled = _bool(body.get("enabled"), "enabled")
                if row is None:
                    raise BoardError(404, "Runner not found")
                registry, _ = self._runner_views(c, project, principal, now)
                if enabled and registry[rid]["status"] == "revoked":
                    raise BoardError(409, "Cannot enable a revoked credential")
                if bool(row["enabled"]) != enabled:
                    c.execute("""UPDATE workboard_runners SET enabled=?,
                        approved_at=CASE WHEN ?=1 THEN COALESCE(approved_at,?) ELSE approved_at END
                        WHERE project_id=? AND id=?""", (int(enabled), int(enabled), now, project, rid))
                    self._event(c, project, None, "runner_enabled" if enabled else "runner_disabled", principal,
                                {"runner_id": rid})
                return self._registry_result(c, project, principal, now, rid)
        raise BoardError(404, "Route not found")

    def _task_route_edit(self, c: sqlite3.Connection, project: str, task_id: str, body: dict,
                         principal: dict, now: float) -> dict:
        row = self._task(c, project, task_id)
        from .workflows import validate_task_edit
        validate_task_edit(c,project,task_id,{"routing":body})
        policy = self._route_policy_body(c, project, body, principal, now, inherit=True,
                                         requester=self._requesters(c,project).get(task_id),task_policy=True)
        if row["status"] not in ("ready", "blocked"):
            raise BoardError(409, "Only ready or blocked tasks can change assigned routing")
        if policy["mode"] == "inherit":
            c.execute("DELETE FROM workboard_task_routes WHERE project_id=? AND task_id=?", (project, task_id))
        else:
            c.execute("""INSERT INTO workboard_task_routes(project_id,task_id,mode,runner_id) VALUES(?,?,?,?)
                ON CONFLICT(project_id,task_id) DO UPDATE SET mode=excluded.mode,runner_id=excluded.runner_id""",
                      (project, task_id, policy["mode"], policy["runner_id"]))
        self._event(c, project, task_id, "task_routing_changed", principal, policy)
        return self._get_task_result(c, project, task_id)

    def _adopt_request(self,c:sqlite3.Connection,project:str,task_id:str,body:dict,principal:dict) -> dict:
        self._permit(principal,"admin","owner")
        if principal.get("credential_kind")!="human":
            raise BoardError(403,"A human member profile is required to adopt an unattributed task")
        _only(body,set())
        row = self._task(c,project,task_id)
        # A workflow freezes the initiating requester across every generated
        # task. Do not silently attribute individual legacy workflow nodes to
        # a different human in order to bypass personal runner sharing.
        if c.execute("SELECT 1 FROM workboard_workflow_steps WHERE project_id=? AND task_id=?",
                     (project,task_id)).fetchone():
            raise BoardError(409,"Workflow task requester is fixed by the initiating workflow identity")
        if row["status"] not in ("ready","blocked"):
            raise BoardError(409,"Only ready or blocked unattributed tasks can be adopted")
        existing = self._requesters(c,project).get(task_id)
        if existing and existing!=principal["member_id"]:
            raise BoardError(409,"Existing task requester cannot be replaced")
        if not existing:
            c.execute("INSERT INTO workboard_task_requesters(project_id,task_id,member_id) VALUES(?,?,?)",
                      (project,task_id,principal["member_id"]))
            self._event(c,project,task_id,"task_requester_adopted",principal,{"member_id":principal["member_id"]})
        return self._get_task_result(c,project,task_id)

    @staticmethod
    def _blocked(row: sqlite3.Row, others: list[sqlite3.Row]) -> tuple[list[str], list[str], list[dict]]:
        by_id = {r["id"]: r for r in others}
        blocked: list[str] = []
        bad_deps: list[str] = []
        locks: list[dict] = []
        if row["owner_hold"]:
            blocked.append("Owner hold")
        if row["status"] == "blocked":
            blocked.append("Manually blocked")
        for dep in _decode(row["depends_on"], []):
            prior = by_id.get(dep)
            if prior is None or prior["status"] != "done":
                bad_deps.append(dep)
                blocked.append(f"Dependency {dep} ({prior['status'] if prior is not None else 'missing'})")
        if row["status"] in ("ready", "blocked"):
            touches = _decode(row["touches"], [])
            for active in others:
                if active["status"] != "in_progress" or active["id"] == row["id"]:
                    continue
                held = _decode(active["touches"], [])
                conflicts = {(p, q) for p in touches for q in held if _overlap(p, q)}
                if conflicts:
                    pairs = sorted(conflicts)
                    locks.append({"task_id": active["id"], "worker": active["worker"],
                                  "paths": [{"requested": p, "held": q} for p, q in pairs[:20]]})
                    blocked.append(f"File lock {pairs[0][0]} ({active['id']} holds {pairs[0][1]})")
        return blocked, bad_deps, locks

    def _task_view(self, c: sqlite3.Connection, row: sqlite3.Row,
                   others: list[sqlite3.Row] | None = None, *, compact: bool = False,
                   route_ctx: dict | None = None) -> dict:
        if others is None:
            others = self._rows(c, row["project_id"])
        blocked, bad_deps, locks = self._blocked(row, others)
        if route_ctx is None:
            route_ctx = self._route_context(c, row["project_id"], None, time.time())
        routing = self._route_view(route_ctx, row["id"])
        claim_error = self._route_claim_error(route_ctx, row["id"]) if row["status"] in ("ready", "blocked") else None
        routing.update(claim_blocked_by=claim_error, structural_blocked_by=list(blocked))
        if claim_error:
            blocked.append(claim_error)
        notes = [
            dict(n) for n in reversed(c.execute(
                """SELECT id,actor_id,actor,body,created_at FROM workboard_comments
                   WHERE project_id=? AND task_id=? ORDER BY id DESC LIMIT ?""",
                (row["project_id"], row["id"], 3 if compact else 100),
            ).fetchall())
        ]
        claim = None
        if row["status"] == "in_progress":
            rid = route_ctx["bindings"].get(row["id"])
            claim = {
                "worker": row["worker"], "worker_id": row["agent_id"], "branch": row["branch"] or "",
                "lease_expires": _iso(row["lease_expires"]), "heartbeat": _iso(row["heartbeat"]),
                "runner_id": rid, "runner_label": route_ctx["registry"][rid]["label"] if rid else None,
            }
        result = {k: row[k] for k in (
            "id", "project_id", "title", "description", "priority", "status",
            "kind", "feature", "model_hint", "created_at", "updated_at",
        )}
        result.update(
            depends_on=_decode(row["depends_on"], []), touches=_decode(row["touches"], []),
            owner_hold=bool(row["owner_hold"]), claim=claim, claimable=row["status"] == "ready" and not blocked,
            blocked_by=blocked, blocked_dependencies=bad_deps, lock_conflicts=locks,
            checkpoint=_decode(row["checkpoint"], None), review_evidence=_decode(row["review_evidence"], None),
            notes=notes, routing=routing, requester=self._requester_view(c,row["project_id"],row["id"]),
        )
        from .completion import task_view as direct_completion_view
        direct = direct_completion_view(c, row)
        if direct is not None:
            result["direct_completion"] = direct
        workflow = route_ctx.get("workflows", {}).get(row["id"])
        if workflow is not None:
            result["workflow"] = {k: v for k, v in workflow.items() if k not in ("common_block", "claim_block")}
        if compact:
            total = c.execute(
                "SELECT COUNT(*) FROM workboard_comments WHERE project_id=? AND task_id=?",
                (row["project_id"], row["id"]),
            ).fetchone()[0]
            for note in notes:
                if len(note["body"]) > 1200:
                    note["body"] = note["body"][:1200]
                    note["body_truncated"] = True
            result["notes_omitted"] = total - len(notes)
            evidence = result["review_evidence"]
            if isinstance(evidence, dict) and "evidence" in evidence:
                # Preserve the complete review summary and decision (including
                # rework instructions); omit only potentially bulky evidence.
                evidence = dict(evidence)
                evidence.pop("evidence")
                result["review_evidence"] = evidence
                result["evidence_omitted"] = True
            else:
                result["evidence_omitted"] = False
        return result

    def _validate_deps(self, c: sqlite3.Connection, project: str, task_id: str, dependencies: list[str]) -> None:
        graph = {r["id"]: _decode(r["depends_on"], []) for r in self._rows(c, project)}
        for dep in dependencies:
            if dep == task_id:
                raise BoardError(400, "A task cannot depend on itself")
            if dep not in graph:
                raise BoardError(400, f"Dependency {dep} does not exist in this project")
        # A new edge is cyclic exactly when following prerequisites can reach task_id.
        # Iterative graph traversal also handles large projects without recursion.
        pending = list(dependencies)
        visited: set[str] = set()
        while pending:
            node = pending.pop()
            if node == task_id:
                raise BoardError(409, "Dependency cycle")
            if node not in visited:
                visited.add(node)
                pending.extend(graph.get(node, []))

    def _get_task_result(self, c: sqlite3.Connection, project: str, task_id: str, *, compact: bool = False,
                         route_ctx: dict | None = None) -> dict:
        return {"task": self._task_view(c, self._task(c, project, task_id), compact=compact, route_ctx=route_ctx)}

    @staticmethod
    def _task_fields(body: dict) -> dict:
        values: dict[str, Any] = {}
        for key in ("title", "kind", "feature", "model_hint"):
            if key in body:
                maximum = {"title": 240, "kind": 60, "feature": 120, "model_hint": 100}[key]
                values[key] = _one_line(body[key], key, maximum=maximum, required=key in ("title", "kind"))
        if "description" in body:
            values["description"] = _text(body["description"], "description", maximum=16000)
        if "priority" in body:
            values["priority"] = _priority(body["priority"])
        if "status" in body:
            if body["status"] not in ("ready", "blocked"):
                raise BoardError(400, "Only ready/blocked may be assigned directly; use the workflow actions")
            values["status"] = body["status"]
        if "touches" in body:
            values["touches"] = _json(_paths(body["touches"]))
        if "depends_on" in body:
            values["depends_on"] = _json(_deps(body["depends_on"]))
        if "owner_hold" in body:
            values["owner_hold"] = int(_bool(body["owner_hold"], "owner_hold"))
        return values

    def _create_task(self, c: sqlite3.Connection, project: str, body: dict, principal: dict) -> dict:
        self._permit(principal, "admin", "owner", "agent")
        _only(body, {"title", "description", "priority", "status", "kind", "feature",
                     "model_hint", "owner_hold", "touches", "depends_on", "routing", "requirements"})
        routing = None
        if "routing" in body:
            if not isinstance(body["routing"], dict):
                raise BoardError(400, "routing must be an object")
            routing = self._route_policy_body(c, project, body["routing"], principal, time.time(), inherit=True,
                                              requester=principal.get("member_id"),task_policy=True)
        fields = self._task_fields(body)
        if "title" not in fields:
            raise BoardError(400, "title is required")
        if self._role(principal) == "agent" and (fields.get("status", "ready") != "ready" or fields.get("owner_hold")):
            raise BoardError(403, "Agents may only create ready tasks without owner hold")
        seq = self._project(c, project)["next_task"]
        task_id = f"T-{seq}"
        self._validate_deps(c, project, task_id, _decode(fields.get("depends_on"), []))
        now = _iso()
        record = {"project_id": project, "id": task_id, "sequence": seq,
                  "created_at": now, "updated_at": now, **fields}
        columns = ",".join(record)
        params = ",".join("?" for _ in record)
        c.execute(f"INSERT INTO workboard_tasks({columns}) VALUES({params})", tuple(record.values()))
        if principal.get("member_id"):
            c.execute("INSERT INTO workboard_task_requesters(project_id,task_id,member_id) VALUES(?,?,?)",
                      (project,task_id,principal["member_id"]))
        if "requirements" in body:
            oversight.set_requirements(self, c, project, task_id, body["requirements"], principal, time.time())
        if routing is not None and routing["mode"] != "inherit":
            c.execute("INSERT INTO workboard_task_routes(project_id,task_id,mode,runner_id) VALUES(?,?,?,?)",
                      (project, task_id, routing["mode"], routing["runner_id"]))
            self._event(c, project, task_id, "task_routing_changed", principal, routing, now)
        c.execute("UPDATE workboard_projects SET next_task=next_task+1,updated_at=? WHERE id=?", (now, project))
        self._event(c, project, task_id, "task_created", principal,
                    {"title": fields["title"], "priority": fields.get("priority", "P2")}, now)
        return self._get_task_result(c, project, task_id)

    def _edit_task(self, c: sqlite3.Connection, project: str, task_id: str,
                   body: dict, principal: dict) -> dict:
        self._permit(principal, "admin", "owner")
        _only(body, {"title", "description", "priority", "status", "kind", "feature",
                     "model_hint", "owner_hold", "touches", "depends_on"})
        row = self._task(c, project, task_id)
        from .workflows import validate_task_edit
        validate_task_edit(c, project, task_id, body)
        if row["status"] not in ("ready", "blocked"):
            raise BoardError(409, "Only ready or blocked tasks can be edited; use workflow actions for active/review work")
        fields = self._task_fields(body)
        if not fields:
            return self._get_task_result(c, project, task_id)
        if "depends_on" in fields:
            self._validate_deps(c, project, task_id, _decode(fields["depends_on"], []))
        fields["updated_at"] = _iso()
        updates = ",".join(f"{key}=?" for key in fields)
        c.execute(f"UPDATE workboard_tasks SET {updates} WHERE project_id=? AND id=?",
                  (*fields.values(), project, task_id))
        self._event(c, project, task_id, "task_edited", principal,
                    {"fields": [k for k in fields if k != "updated_at"]}, fields["updated_at"])
        return self._get_task_result(c, project, task_id)

    def _list_tasks(self, c: sqlite3.Connection, project: str, query: dict, principal: dict, now: float,
                    *, rows=None) -> dict:
        if rows is None:
            rows = self._rows(c, project)
        route_ctx = self._route_context(c, project, principal, now, self._query_runner(query))
        status = _q(query, "status")
        if status == "active":
            status = "in_progress"
        if status and status not in _STATUSES:
            raise BoardError(400, "Unknown task status")
        priority = _q(query, "priority")
        if priority:
            _priority(priority)
        term = _q(query, "q").strip().casefold()
        if len(term) > 500:
            raise BoardError(400, "Search exceeds 500 characters")
        filters = {k: _q(query, k) for k in ("kind", "feature", "model_hint")}
        selected = [
            r for r in rows if (not status or r["status"] == status)
            and (not priority or r["priority"] == priority)
            and all(not v or r[k] == v for k, v in filters.items())
            and (not term or any(term in str(r[k]).casefold() for k in ("id", "title", "description", "feature")))
        ]
        claimable = _q(query, "claimable")
        if claimable:
            if claimable not in ("true", "false", "1", "0"):
                raise BoardError(400, "claimable must be true or false")
            desired = claimable in ("true", "1")
            selected = [r for r in selected if (r["status"] == "ready" and not self._blocked(r, rows)[0]
                                               and not self._route_claim_error(route_ctx, r["id"])) == desired]
        limit = _number(_q(query, "limit", "100"), "limit", 1, _MAX_LIST)
        offset = _number(_q(query, "offset", "0"), "offset", 0, 1000000)
        return {"tasks": [self._task_view(c, r, rows, route_ctx=route_ctx) for r in selected[offset:offset+limit]],
                "total": len(selected), "limit": limit, "offset": offset}



    def _claim(self, c: sqlite3.Connection, project: str, row: sqlite3.Row,
               body: dict, principal: dict, now: float, *, compact: bool = False,
               route_ctx: dict | None = None) -> dict:
        if row["status"] != "ready":
            raise BoardError(409, f"Task is {row['status']}, not ready")
        blocked, _, _ = self._blocked(row, self._rows(c, project))
        if blocked:
            raise BoardError(409, "Task blocked: " + "; ".join(blocked[:5]))
        if route_ctx is None:
            route_ctx = self._route_context(c, project, principal, now, body.get("runner_id"))
        route_error = self._route_claim_error(route_ctx, row["id"])
        if route_error:
            raise BoardError(409, route_error)
        rid = route_ctx["selected"]["id"] if route_ctx["selected"] else None
        duration = _lease_duration(body)
        branch = _one_line(body.get("branch", ""), "branch", maximum=160)
        lease_id = random_credential_payload()
        expires = now + duration
        at = _iso(now)
        cur = c.execute(
            """UPDATE workboard_tasks SET status='in_progress',lease_id=?,agent_id=?,worker=?,
               branch=?,lease_expires=?,heartbeat=?,updated_at=?
               WHERE project_id=? AND id=? AND status='ready'""",
            (lease_id, self._principal_id(principal), self._principal_name(principal), branch, expires,
             now, at, project, row["id"]),
        )
        if cur.rowcount != 1:
            raise BoardError(409, "Task changed, retry selection")
        c.execute("DELETE FROM workboard_runner_claims WHERE project_id=? AND task_id=?", (project, row["id"]))
        details = {"branch": branch, "lease_expires": _iso(expires)}
        if rid:
            c.execute("INSERT INTO workboard_runner_claims(project_id,task_id,runner_id,lease_digest) VALUES(?,?,?,?)",
                      (project, row["id"], rid, self._lease_digest(lease_id)))
            details["runner_id"] = rid
        self._touch_worker(c, project, principal, now)
        self._event(c, project, row["id"], "claimed", principal, details, at)
        from .workflows import record_actor
        record_actor(c, project, row["id"], principal, "claimed", at)
        result = self._get_task_result(c, project, row["id"], compact=compact)
        result.update(lease_id=lease_id, lease_expires=_iso(expires))
        if rid or compact:
            result["runner_id"] = rid
        return result

    def _claim_next(self, c: sqlite3.Connection, project: str, body: dict,
                    principal: dict, now: float, *, compact: bool = False) -> dict:
        self._permit(principal, "admin", "owner", "agent")
        _only(body, {"branch", "lease_seconds", "kind", "model_hint", "priority", "feature", "runner_id"})
        _lease_duration(body)
        _one_line(body.get("branch", ""), "branch", maximum=160)
        filters = {
            k: _one_line(body[k], k, maximum=120) for k in ("kind", "model_hint", "feature")
            if k in body and body[k] != ""
        }
        if "priority" in body:
            filters["priority"] = _priority(body["priority"])
        route_ctx = self._route_context(c, project, principal, now, body.get("runner_id"))
        if route_ctx["selection_error"]:
            raise BoardError(409, route_ctx["selection_error"])
        rows = self._rows(c, project)
        for row in rows:
            if row["status"] == "ready" and all(row[k] == v for k, v in filters.items()):
                if not self._blocked(row, rows)[0] and not self._route_claim_error(route_ctx, row["id"]):
                    return self._claim(c, project, row, body, principal, now, compact=compact, route_ctx=route_ctx)
        result = {"task": None, "lease_id": None, "lease_expires": None}
        if compact:
            result["runner_id"] = body.get("runner_id")
        return result

    @staticmethod
    def _agent_filters(query: dict, *, waiting: bool = False) -> dict:
        keys = {"kind", "model_hint", "priority", "feature", "runner_id"}
        if waiting:
            keys |= {"since", "timeout"}
        if set(query) - keys or any(len(v) != 1 for v in query.values()):
            raise BoardError(400, "Invalid or ambiguous agent context query")
        filters = {
            k: _one_line(query[k][0], k, maximum=120)
            for k in ("kind", "model_hint", "feature") if k in query
        }
        if "priority" in query:
            filters["priority"] = _priority(query["priority"][0])
        Board._query_runner(query)
        return {k: v for k, v in filters.items() if v}

    @staticmethod
    def _agent_cursor(c: sqlite3.Connection, project: str) -> int:
        return c.execute("SELECT COALESCE(MAX(id),0) FROM workboard_events WHERE project_id=?",
                         (project,)).fetchone()[0]

    @staticmethod
    def _agent_marker(c: sqlite3.Connection, project: str, now: float) -> tuple[int, int]:
        # The expiry count lets a waiter notice elapsed leases without writing
        # an expiry event. Every actual claim/reap remains a fenced mutation.
        return (Board._agent_cursor(c, project), c.execute(
            "SELECT count(*) FROM workboard_tasks WHERE project_id=? AND status='in_progress' AND lease_expires<=?",
            (project, now),
        ).fetchone()[0])

    def agent_snapshot(self, project: str, query: dict, principal: dict, *,
                       waiting: bool = False, previous: tuple | None = None) -> tuple[dict | None, tuple]:
        """Read-only scoped context, or cheap marker check for a sleeping worker.

        No task expiry, worker registration, idempotency receipts, or database
        changes occur here. Expired claims are projected as ready for selection;
        only a later atomic POST actually reaps and claims them.
        """
        project = _slug(project)
        self._scope(principal, project)
        self._permit(principal, "admin", "owner", "agent")
        filters = self._agent_filters(query, waiting=waiting)
        identity = self._principal_id(principal)
        c = self._connect()
        try:
            # Enforce actual read-only DB operations even if a future helper is
            # mistakenly changed to write. A coherent SQLite snapshot avoids
            # returning a cursor ahead of the eligibility information.
            c.execute("PRAGMA query_only=ON")
            c.execute("BEGIN")
            self._project(c, project)
            principal = self._fresh_member_principal(c,principal)
            now = time.time()
            route_ctx = self._route_context(c, project, principal, now, self._query_runner(query))
            # Read-only marker observes readiness, presence timeout, revocation
            # and capacity changes even without a task/history event.
            marker = (*self._agent_marker(c, project, now),
                      tuple((r["id"], r["status"], r["online"], r["reason"], r["active_task_id"],
                             r["sharing"]["generation"] if r["sharing"] else 0,
                             r["sharing"]["consented"] if r["sharing"] else False)
                            for r in route_ctx["registry"].values()),
                      tuple(sorted(route_ctx["active_request_members"])), route_ctx["oversight"]["day"])
            if marker == previous:
                return None, marker
            raw = c.execute(
                """SELECT id,title,status,priority,kind,feature,model_hint,depends_on,touches,
                          owner_hold,agent_id,branch,lease_expires,
                          CASE WHEN agent_id=? AND lease_expires>? THEN checkpoint ELSE NULL END AS checkpoint
                   FROM workboard_tasks WHERE project_id=? ORDER BY priority,sequence""",
                (identity, now, project),
            )
            rows = []
            for item in raw:
                row = dict(item)
                if row["status"] == "in_progress" and row["lease_expires"] <= now:
                    row.update(status="ready", agent_id=None, branch=None, lease_expires=None)
                rows.append(row)
            active_rows = [r for r in rows if r["status"] == "in_progress"]
            own = [r for r in active_rows if r["agent_id"] == identity]
            held_paths = [p for r in active_rows for p in _decode(r["touches"], [])]
            done_ids = {r["id"] for r in rows if r["status"] == "done"}
            counts = dict.fromkeys(_STATUSES, 0)
            matched = dict.fromkeys(_STATUSES, 0)
            next_task = None
            route_reasons = set()
            if route_ctx["selection_error"]:
                route_reasons.add(route_ctx["selection_error"])
            for row in rows:
                counts[row["status"]] += 1
                if not all(row[k] == v for k, v in filters.items()):
                    continue
                matched[row["status"]] += 1
                if next_task is not None or row["status"] != "ready" or row["owner_hold"]:
                    continue
                if not all(d in done_ids for d in _decode(row["depends_on"], [])):
                    continue
                if any(_overlap(p, h) for p in _decode(row["touches"], []) for h in held_paths):
                    continue
                route_error = self._route_claim_error(route_ctx, row["id"])
                if route_error:
                    route_reasons.add(route_error)
                    continue
                next_task = {k: row[k] for k in ("id", "title", "kind", "feature", "priority", "model_hint")}
            active = []
            for row in own[:8]:
                checkpoint = _decode(row["checkpoint"], None)
                if isinstance(checkpoint, dict):
                    checkpoint = {k: checkpoint[k] for k in ("branch", "commit_sha", "note", "worker", "at")
                                  if k in checkpoint}
                    note = checkpoint.get("note")
                    if isinstance(note, str) and len(note) > 512:
                        checkpoint["note"] = note[:512]
                        checkpoint["note_truncated"] = True
                rid = route_ctx["bindings"].get(row["id"])
                active.append({"id": row["id"], "title": row["title"], "branch": row["branch"] or "",
                               "lease_expires": _iso(row["lease_expires"]), "checkpoint": checkpoint, "runner_id": rid})
            state = ("active" if own else "ready" if next_task else
                     "review" if matched["review"] or matched["playtest"] else
                     "blocked" if matched["ready"] or matched["blocked"] else "idle")
            from .completion import policy as completion_mode
            return {
                "state": state, "cursor": marker[0], "next_task": None if own else next_task,
                "completion_policy": completion_mode(c, project),
                "active": active, "active_count": len(own), "counts": counts, "matched_counts": matched,
                "expired_projected": marker[1],
                "routing": {"policy": route_ctx["policy"], "runner_id": self._query_runner(query),
                            "runner_status": route_ctx["selected"]["status"] if route_ctx["selected"] else None,
                            "blocked_by": sorted(route_reasons)},
            }, marker
        finally:
            c.close()

    def _agent_claim(self, c: sqlite3.Connection, project: str, body: dict,
                     principal: dict, now: float) -> dict:
        self._permit(principal, "admin", "owner", "agent")
        if c.execute(
            "SELECT 1 FROM workboard_tasks WHERE project_id=? AND status='in_progress' AND agent_id=? LIMIT 1",
            (project, self._principal_id(principal)),
        ).fetchone():
            raise BoardError(409, "Credential already owns active work; inspect agent context and resume its existing lease")
        result = self._claim_next(c, project, body, principal, now, compact=True)
        result["cursor"] = self._agent_cursor(c, project)
        return result

    def validate_active_receipt(self, project: str, task_id: str, lease_id: str, principal: dict,
                                runner_id: str | None = None) -> None:
        """A replay receipt is historical; refuse it when the real fence ended."""
        project = _slug(project)
        self._scope(principal, project)
        self._permit(principal, "admin", "owner", "agent")
        c = self._connect()
        try:
            c.execute("PRAGMA query_only=ON")
            c.execute("BEGIN")
            principal = self._fresh_member_principal(c,principal)
            row = self._task(c, project, task_id)
            self._assert_lease(row, {"lease_id": lease_id}, principal, time.time())
            self._assert_runner_claim(c, project, row, runner_id)
        finally:
            c.close()

    def _agent_renew(self, c: sqlite3.Connection, project: str, body: dict,
                     principal: dict, now: float) -> dict:
        _only(body, {"id", "lease_id", "lease_seconds", "runner_id"})
        task_id = _id(body.get("id"))
        fields = {k: v for k, v in body.items() if k != "id"}
        return self._lease_action(c, project, task_id, "heartbeat", fields, principal, now, compact=True)

    def _assert_lease(self, row: sqlite3.Row, body: dict, principal: dict, now: float) -> None:
        receipt = body.get("lease_id")
        if not isinstance(receipt, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", receipt):
            raise BoardError(400, "A valid lease_id is required")
        if (row["status"] != "in_progress" or row["agent_id"] != self._principal_id(principal)
                or row["lease_expires"] <= now or not secrets.compare_digest(receipt, row["lease_id"])):
            raise BoardError(409, "Lease is expired, revoked or owned by another credential")

    def _assert_runner_claim(self, c: sqlite3.Connection, project: str, row: sqlite3.Row,
                             requested: str | None) -> None:
        mapping = c.execute("SELECT runner_id,lease_digest FROM workboard_runner_claims WHERE project_id=? AND task_id=?",
                            (project, row["id"])).fetchone()
        if mapping is None:
            if requested is not None:
                raise BoardError(409, "This existing lease has no registered runner binding")
            return
        if (requested is None or requested != mapping["runner_id"] or
            not secrets.compare_digest(mapping["lease_digest"], self._lease_digest(row["lease_id"]))):
            raise BoardError(409, "Lease is bound to another runner or requires its explicit runner_id")
        # A valid bound lease can finish even if policy changes or admin
        # disables new work for this runner. Token revocation is still checked
        # by HTTP auth; policy does not bypass the existing receipt fence.

    def _lease_action(self, c: sqlite3.Connection, project: str, task_id: str,
                      action: str, body: dict, principal: dict, now: float, *, compact: bool = False) -> dict:
        self._permit(principal, "admin", "owner", "agent")
        row = self._task(c, project, task_id)
        if action == "claim":
            _only(body, {"branch", "lease_seconds", "runner_id"})
            return self._claim(c, project, row, body, principal, now)
        allowed = {
            "heartbeat": {"lease_id", "lease_seconds"},
            "release": {"lease_id", "status", "note"},
            "checkpoint": {"lease_id", "note", "branch", "commit_sha"},
            "submit": {"lease_id", "summary", "evidence", "commit_sha", "review_kind"},
        }
        _only(body, allowed[action] | {"runner_id"})
        self._assert_lease(row, body, principal, now)
        self._assert_runner_claim(c, project, row, body.get("runner_id"))
        at = _iso(now)
        self._touch_worker(c, project, principal, now)
        if action == "heartbeat":
            expires = now + _lease_duration(body)
            c.execute("UPDATE workboard_tasks SET lease_expires=?,heartbeat=?,updated_at=? WHERE project_id=? AND id=?",
                      (expires, now, at, project, task_id))
            self._event(c, project, task_id, "heartbeat", principal, {"lease_expires": _iso(expires)}, at)
            if compact:
                return {"id": task_id, "lease_expires": _iso(expires), "state": "active"}
            result = self._get_task_result(c, project, task_id)
            result.update(lease_id=row["lease_id"], lease_expires=_iso(expires))
            return result
        if action == "checkpoint":
            note = _text(body.get("note", ""), "note", maximum=8000, required=True)
            branch = _one_line(body.get("branch", row["branch"] or ""), "branch", maximum=160)
            previous = _decode(row["checkpoint"], {}) or {}
            commit = _commit(body.get("commit_sha", previous.get("commit_sha", "")))
            checkpoint = {"note": note, "branch": branch, "commit_sha": commit,
                          "worker": self._principal_name(principal), "at": at}
            c.execute("UPDATE workboard_tasks SET checkpoint=?,branch=?,updated_at=? WHERE project_id=? AND id=?",
                      (_json(checkpoint), branch, at, project, task_id))
            self._event(c, project, task_id, "checkpoint", principal, checkpoint, at)
            return self._get_task_result(c, project, task_id)
        if action == "release":
            status = body.get("status", "ready")
            if status not in ("ready", "blocked"):
                raise BoardError(400, "release status must be ready or blocked")
            note = _text(body.get("note", ""), "note", maximum=8000)
            if note:
                self._comment(c, project, task_id, principal, note)
            self._clear_lease(c, project, task_id, status, at)
            self._event(c, project, task_id, "released", principal, {"status": status, "note": note}, at)
            return self._get_task_result(c, project, task_id)
        status = body.get("review_kind", "review")
        if status not in ("review", "playtest"):
            raise BoardError(400, "review_kind must be review or playtest")
        summary = _text(body.get("summary", ""), "summary", maximum=8000)
        evidence = _evidence(body.get("evidence", []))
        checkpoint = _decode(row["checkpoint"], {}) or {}
        commit = _commit(body.get("commit_sha", checkpoint.get("commit_sha", "")))
        review = {
            "summary": summary, "evidence": evidence, "commit_sha": commit, "review_kind": status,
            "branch": row["branch"] or "", "submitted_by": self._principal_name(principal),
            "submitted_at": at,
        }
        c.execute("UPDATE workboard_tasks SET review_evidence=? WHERE project_id=? AND id=?",
                  (_json(review), project, task_id))
        self._clear_lease(c, project, task_id, status, at)
        self._event(c, project, task_id, "submitted", principal,
                    review, at)
        from .workflows import record_actor
        record_actor(c, project, task_id, principal, "submitted", at)
        return self._get_task_result(c, project, task_id)

    def _review(self, c: sqlite3.Connection, project: str, task_id: str,
                action: str, body: dict, principal: dict) -> dict:
        self._permit(principal, "admin", "owner")
        row = self._task(c, project, task_id)
        from .workflows import before_task_review, after_task_rework
        before_task_review(c, project, task_id, action, principal, body)
        now = _iso()
        note = _text(body.get("note", ""), "note", maximum=8000, required=action in ("rework", "revoke"))
        if action == "revoke":
            if row["status"] != "in_progress":
                raise BoardError(409, "No active lease to revoke")
            self._clear_lease(c, project, task_id, "ready", now)
            if note:
                self._comment(c, project, task_id, principal, note)
            self._event(c, project, task_id, "lease_revoked", principal,
                        {"previous_worker": row["worker"], "note": note}, now)
            return self._get_task_result(c, project, task_id)
        if row["status"] not in ("review", "playtest"):
            raise BoardError(409, "Only a submitted task may be approved or returned for rework")
        evidence = _decode(row["review_evidence"], {}) or {}
        evidence["decision"] = {"status": "approved" if action == "approve" else "rework",
                                "reviewer": self._principal_name(principal), "note": note, "at": now}
        status = "done" if action == "approve" else "ready"
        c.execute("UPDATE workboard_tasks SET status=?,review_evidence=?,updated_at=? WHERE project_id=? AND id=?",
                  (status, _json(evidence), now, project, task_id))
        if note:
            self._comment(c, project, task_id, principal, note)
        event = "approved" if action == "approve" else "rework_requested"
        if action == "rework":
            after_task_rework(c, project, task_id)
        self._event(c, project, task_id, event, principal, {"note": note}, now)
        return self._get_task_result(c, project, task_id)

    def _stats(self, c: sqlite3.Connection, project: str, *, rows=None) -> dict:
        if rows is None:
            rows = self._rows(c, project)
        route_ctx = self._route_context(c, project, None, time.time())
        by_status = dict.fromkeys(_STATUSES, 0)
        ready_unlocked, blocked = 0, 0
        for row in rows:
            by_status[row["status"]] += 1
            if row["status"] == "ready":
                if self._blocked(row, rows)[0] or self._route_view(route_ctx, row["id"])["blocked_by"]:
                    blocked += 1
                else:
                    ready_unlocked += 1
            elif row["status"] == "blocked":
                blocked += 1
        return {"total": len(rows), "by_status": by_status, "ready_unlocked": ready_unlocked,
                "blocked": blocked, "active_leases": by_status["in_progress"],
                "in_progress": by_status["in_progress"], "review": by_status["review"],
                "playtest": by_status["playtest"], "done": by_status["done"]}

    def _events(self, c: sqlite3.Connection, project: str, query: dict) -> dict:
        limit = _number(_q(query, "limit", "100"), "limit", 1, _MAX_LIST)
        offset = _number(_q(query, "offset", "0"), "offset", 0, 1000000)
        since_text = _q(query, "since", _q(query, "since_id"))
        if since_text:
            since = _number(since_text, "since", 0, 999999999999)
            rows = c.execute(
                "SELECT * FROM workboard_events WHERE project_id=? AND id>? ORDER BY id ASC LIMIT ? OFFSET ?",
                (project, since, limit, offset),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM workboard_events WHERE project_id=? ORDER BY id DESC LIMIT ? OFFSET ?",
                (project, limit, offset),
            ).fetchall()
        events = []
        oversight_types={"usage_reported","evidence_reported","knowledge_versioned","git_delivery_recorded",
                         "git_link_changed","capabilities_changed","capabilities_review_changed",
                         "requirements_changed","oversight_policy_changed"}
        receipts=oversight.stored_receipts(c) if any(r["type"] in oversight_types for r in rows) else ()
        for r in rows:
            d = {k: r[k] for k in ("id", "task_id", "type", "actor_id", "actor", "at")}
            details = _decode(r["details"], {})
            if r["type"] in oversight_types:
                details=oversight.public_value(details,receipts)
            d.update(details=details, created_at=r["at"], note=details.get("note", ""))
            events.append(d)
        total, max_id = c.execute("SELECT COUNT(*),COALESCE(MAX(id),0) FROM workboard_events WHERE project_id=?",
                                  (project,)).fetchone()
        return {"events": events, "total": total, "latest_id": max_id,
                "next_since": max((e["id"] for e in events), default=0)}

    def _workers(self, c: sqlite3.Connection, project: str, now: float) -> dict:
        from .overview import actor_key
        rows = [r for r in self._rows(c, project) if r["status"] == "in_progress"]
        workers = []
        for worker in c.execute("SELECT * FROM workboard_workers WHERE project_id=? ORDER BY last_seen DESC", (project,)):
            own = [r for r in rows if r["agent_id"] == worker["id"]]
            task = own[0] if own else None
            workers.append({
                "id": worker["id"], "name": worker["name"], "worker": worker["name"], "role": worker["role"],
                "actor_key": actor_key(project, worker["id"]),
                "last_seen": _iso(worker["last_seen"]),
                "status": "active" if own else ("idle" if now-worker["last_seen"] < 900 else "offline"),
                "current_task": task["id"] if task else None, "task_id": task["id"] if task else None,
                "active_tasks": [r["id"] for r in own],
                "heartbeat": _iso(task["heartbeat"]) if task else None,
                "lease_expires": _iso(task["lease_expires"]) if task else None,
            })
        return {"workers": workers}


    def _dispatch(self, c: sqlite3.Connection, method: str, project: str,
                  tail: list[str], query: dict, body: dict, principal: dict, now: float) -> dict:
        if not tail and method == "GET":
            return {"project": self._project_view(self._project(c, project))}
        if tail == ["events"] and method == "GET":
            return self._events(c, project, query)
        if tail == ["stats"] and method == "GET":
            return self._stats(c, project)
        if tail == ["workers"] and method == "GET":
            return self._workers(c, project, now)
        if tail == ["agent", "claim"] and method == "POST":
            if query:
                raise BoardError(400, "Agent claim does not accept query parameters")
            return self._agent_claim(c, project, body, principal, now)
        if tail == ["agent", "renew"] and method == "POST":
            if query:
                raise BoardError(400, "Agent renew does not accept query parameters")
            return self._agent_renew(c, project, body, principal, now)
        if tail and tail[0] == "workflows":
            from .workflows import handle
            return handle(self, c, project, method, tail[1:], query, body, principal, now)
        if not tail or tail[0] != "tasks":
            raise BoardError(404, "Route not found")
        if len(tail) == 1:
            if method == "GET":
                return self._list_tasks(c, project, query, principal, now)
            if method == "POST":
                return self._create_task(c, project, body, principal)
        if tail == ["tasks", "claim-next"] and method == "POST":
            return self._claim_next(c, project, body, principal, now)
        if len(tail) >= 2:
            task_id = _id(tail[1])
            if len(tail) == 2:
                if method == "GET":
                    route_ctx = self._route_context(c, project, principal, now, self._query_runner(query))
                    return self._get_task_result(c, project, task_id, route_ctx=route_ctx)
                if method == "PATCH":
                    return self._edit_task(c, project, task_id, body, principal)
            if len(tail) == 3:
                action = tail[2]
                if method == "PATCH" and action == "routing":
                    if query:
                        raise BoardError(400, "Task routing does not accept query parameters")
                    return self._task_route_edit(c, project, task_id, body, principal, now)
                if method == "POST" and action == "requester":
                    if query:
                        raise BoardError(400,"Task requester adoption does not accept query parameters")
                    return self._adopt_request(c,project,task_id,body,principal)
                if method == "POST" and action in ("claim", "heartbeat", "release", "checkpoint", "submit"):
                    return self._lease_action(c, project, task_id, action, body, principal, now)
                if method == "POST" and action in ("approve", "rework", "revoke"):
                    return self._review(c, project, task_id, action, body, principal)
                if action == "comments":
                    self._task(c, project, task_id)
                    if method == "GET":
                        return {"comments": self._get_task_result(c, project, task_id)["task"]["notes"]}
                    if method == "POST":
                        self._permit(principal, "admin", "owner", "agent")
                        _only(body, {"body"})
                        note = _text(body.get("body", ""), "body", maximum=8000, required=True)
                        comment = self._comment(c, project, task_id, principal, note)
                        self._event(c, project, task_id, "commented", principal, {"comment_id": comment["id"]})
                        return {**self._get_task_result(c, project, task_id), "comment": comment}
        raise BoardError(404, "Route not found")

    def _hosted_human(self,c,project,principal):
        """Current scoped human only; OAuth authorization is checked upstream."""
        self._project(c,project)
        principal=self._fresh_member_principal(c,principal)
        self._scope(principal,project)
        self._permit(principal,"owner","agent","viewer")
        if principal.get("credential_kind")!="human" or principal.get("project")!=project:
            raise BoardError(403,"Hosted requests require a scoped human member")
        return principal

    def hosted_snapshot(self,project,tail,query,principal):
        """Strictly read-only, with clock expiry projected rather than reaped.

        Hosted MCP is a request/inspection connector, not worker presence.
        Never route it through the legacy GET expiry/worker transaction.
        """
        project=_slug(project)
        from .workflows import projected_rows
        c=self._connect()
        try:
            c.execute("PRAGMA query_only=ON")
            c.execute("BEGIN")
            principal=self._hosted_human(c,project,principal)
            now=time.time()
            rows=projected_rows(self,c,project,now)
            if tail==["stats"] and not query:
                return self._stats(c,project,rows=rows)
            if tail==["tasks"]:
                return self._list_tasks(c,project,query,principal,now,rows=rows)
            if len(tail)==2 and tail[0]=="tasks" and not query:
                task_id=_id(tail[1])
                row=next((r for r in rows if r["id"]==task_id),None)
                if row is None:
                    raise BoardError(404,"Task not found")
                ctx=self._route_context(c,project,principal,now)
                return {"task":self._task_view(c,row,rows,route_ctx=ctx)}
            raise BoardError(404,"Hosted snapshot route not found")
        finally:
            c.close()

    def hosted_request(self,project,tail,body,principal):
        """Explicit request-only writes: no worker activation or lease cleanup."""
        project=_slug(project)
        if tail==["tasks"]:
            _only(body,{"title","description","priority","kind","feature","model_hint","depends_on","touches","status"})
            if body.get("status")!="ready":
                raise BoardError(400,"Hosted task requests must be ready")
        elif len(tail)==3 and tail[0]=="tasks" and tail[2]=="comments":
            _id(tail[1]); _only(body,{"body"})
        else:
            raise BoardError(404,"Hosted request route not found")
        if contains_oauth_secret(body):
            raise BoardError(400,"Hosted request must not contain OAuth credentials")
        with self._tx() as c:
            principal=self._hosted_human(c,project,principal)
            self._permit(principal,"owner","agent")
            return self._dispatch(c,"POST",project,tail,{},body,principal,time.time())

    def dispatch(self, method: str, project_id: str, tail: list[str], query: dict[str, list[str]],
                 body: dict, principal: dict) -> dict:
        """Route task-domain operations while maintaining one atomic project transaction."""
        method = method.upper()
        if method == "GET" and tail == ["agent", "context"]:
            result, _ = self.agent_snapshot(project_id, query, principal)
            return result
        if method == "GET" and (tail == ["routing"] or (len(tail) == 2 and tail[0] == "runners")):
            return self.runner_snapshot(project_id, tail, query, principal)
        project_id = _slug(project_id)
        self._scope(principal, project_id)
        if body is None:
            body = {}
        if not isinstance(body, dict):
            raise BoardError(400, "Expected a JSON object")
        from . import completion, independent_review
        special = completion if completion.is_route(tail) else independent_review if independent_review.is_route(tail) else None
        if special is not None:
            if method == "GET":
                c = self._connect()
                try:
                    c.execute("PRAGMA query_only=ON")
                    c.execute("BEGIN")
                    self._project(c, project_id)
                    principal = self._fresh_member_principal(c, principal)
                    self._scope(principal, project_id)
                    return special.handle(self, c, method, project_id, tail, query, body, principal, time.time())
                finally:
                    c.close()
            with self._tx() as c:
                self._project(c, project_id)
                principal = self._fresh_member_principal(c, principal)
                self._scope(principal, project_id)
                return special.handle(self, c, method, project_id, tail, query, body, principal, time.time())
        from .collaboration import event_snapshot, fresh_principal, handle_messages, is_message_read, is_message_write
        if method == "GET" and tail == ["events", "feed"]:
            return event_snapshot(self, project_id, query, principal)
        if tail == ["review"] or (len(tail) == 3 and tail[0] == "tasks" and tail[2] == "activity"):
            from . import review_activity
            return review_activity.handle(self, method, project_id, tail, query, principal)
        if is_message_read(method, tail):
            c = self._connect()
            try:
                c.execute("PRAGMA query_only=ON")
                c.execute("BEGIN")
                self._project(c, project_id)
                principal = fresh_principal(self, c, project_id, principal)
                return handle_messages(self, c, project_id, method, tail, query, body, principal, time.time())
            finally:
                c.close()
        if is_message_write(method, tail):
            # Chat and event pointer commit together, without task expiration,
            # worker presence updates, new leases or arbitrary task changes.
            with self._tx() as c:
                self._project(c, project_id)
                principal = fresh_principal(self, c, project_id, principal)
                return handle_messages(self, c, project_id, method, tail, query, body, principal, time.time())
        if tail and tail[0] == "workflows" and (method == "GET" or (method == "POST" and tail == ["workflows", "preview"])):
            # Lists, run inspection and preview are actual read-only snapshots.
            # Do not reap expired leases or touch worker presence.
            from .workflows import handle
            c = self._connect()
            try:
                c.execute("PRAGMA query_only=ON")
                c.execute("BEGIN")
                self._project(c, project_id)
                principal = self._fresh_member_principal(c,principal)
                return handle(self, c, project_id, method, tail[1:], query, body, principal, time.time())
            finally:
                c.close()
        if tail and tail[0] in ("routing", "runners"):
            if query:
                raise BoardError(400, "Runner routing does not accept query parameters")
            # Presence mutations never reap leases or update unrelated worker
            # records. They are small, authenticated, atomic registry actions.
            with self._tx() as c:
                self._project(c, project_id)
                principal = self._fresh_member_principal(c,principal)
                return self._registry_mutation(c, project_id, method, tail, body, principal, time.time())
        if tail and tail[0] == "overview":
            from . import overview
            if method == "GET":
                if tail not in (["overview"],["overview","live"],["overview","metrics"]) or query and tail != ["overview","live"]:
                    raise BoardError(404, "Overview route not found")
                c = self._connect()
                try:
                    c.execute("PRAGMA query_only=ON")
                    c.execute("BEGIN")
                    self._project(c, project_id)
                    principal = self._fresh_member_principal(c, principal)
                    self._scope(principal, project_id)
                    self._permit(principal,"admin","owner","agent","viewer")
                    if tail==["overview","live"]:
                        from .mission import snapshot
                        return snapshot(c,project_id,query,time.time())
                    if tail==["overview","metrics"]:
                        from .flow_metrics import snapshot
                        return snapshot(c,project_id,time.time())
                    return overview.summary(self, c, project_id, principal, time.time())
                finally:
                    c.close()
            with self._tx() as c:
                self._project(c, project_id)
                principal = self._fresh_member_principal(c, principal)
                self._scope(principal, project_id)
                return overview.mutation(self, c, project_id, tail[1:], method, query, body, principal, time.time())
        if tail and tail[0] == "oversight":
            if method == "GET":
                c = self._connect()
                try:
                    c.execute("PRAGMA query_only=ON")
                    c.execute("BEGIN")
                    self._project(c, project_id)
                    principal = self._fresh_member_principal(c,principal)
                    self._scope(principal, project_id)
                    return oversight.dispatch(self, c, project_id, tail[1:], method, query, body, principal, time.time())
                finally:
                    c.close()
            with self._tx() as c:
                self._project(c, project_id)
                principal = self._fresh_member_principal(c,principal)
                self._scope(principal, project_id)
                return oversight.dispatch(self, c, project_id, tail[1:], method, query, body, principal, time.time())
        error: BoardError | None = None
        result: dict = {}
        with self._tx() as c:
            self._project(c, project_id)
            principal = self._fresh_member_principal(c,principal)
            now = time.time()
            self._expire(c, project_id, now)
            # Even a failed user action should persist expiry cleanup, while any
            # partial effects of that failed action itself must be rolled back.
            c.execute("SAVEPOINT user_action")
            try:
                if self._role(principal) == "agent":
                    self._touch_worker(c, project_id, principal, now)
                result = self._dispatch(c, method.upper(), project_id, tail, query, body, principal, now)
            except BoardError as exc:
                c.execute("ROLLBACK TO user_action")
                error = exc
            finally:
                c.execute("RELEASE user_action")
        if error is not None:
            raise error
        return result
