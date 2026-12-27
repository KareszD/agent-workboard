"""Bearer authentication and request replay fencing for the local SQLite store."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from .secret_guard import OAUTH_SECRET, scrub_oauth, random_credential_payload


ROLES = {"admin", "owner", "agent", "viewer"}
TOKEN_RE = re.compile(r"^awb_[A-Za-z0-9_-]{43}$")
SESSION_RE = re.compile(r"^aws_[A-Za-z0-9_-]{43}$")
SESSION_DAY = 24 * 60 * 60
SESSION_IDLE = 90 * SESSION_DAY
SESSION_RENEW = 30 * SESSION_DAY
SESSION_ABSOLUTE = 365 * SESSION_DAY
SESSION_LIMIT = 32
KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
MEMBER_RE = re.compile(r"^member_[a-f0-9]{32}$")
PAIRING_RE = re.compile(r"^pair_[a-f0-9]{32}$")
PAIR_CODE_RE = re.compile(r"^awp_[A-Za-z0-9_-]{43}$")
TOKEN_ID_RE = re.compile(r"^tok_[a-f0-9]{24}$")
MACHINE_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}$")
PROJECT_ROLES = ("owner", "agent", "viewer")
PAIRING_TTL = 300
PAIRING_MAX_TTL = 900
PAIRING_LIMIT = 8
MEMBER_LIMIT = 256
CREDENTIAL_LIMIT = 64


class AuthError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def clean_name(name: object) -> str:
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80 or any(unicodedata.category(c) in ("Cc", "Cs", "Cf") for c in name):
        raise AuthError(400, "name must be a non-empty printable string up to 80 characters")
    if OAUTH_SECRET.search(name):
        raise AuthError(400,"Use a friendly name, not an OAuth credential")
    return name.strip()


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _utc(ts: int | float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _fields(body: dict, permitted: set[str]) -> None:
    if not isinstance(body, dict) or set(body) - permitted:
        raise AuthError(400, "Invalid request fields")


def _member_name(value: object) -> str:
    name = clean_name(value)
    if (name.casefold().startswith(("awb_", "aws_", "awp_", "awo_", "awc_", "awq_", "tok_", "member_", "runner_", "pair_")) or
        re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", name) or
        any(not (unicodedata.category(c)[0] in ("L", "N", "M") or c in " ._-'()") for c in name)):
        raise AuthError(400, "Use a friendly member name, not a credential, path or address")
    return name


def _machine_label(value: object) -> str:
    label = clean_name(value)
    if (not MACHINE_LABEL_RE.fullmatch(label) or
        label.casefold().startswith(("awb_", "aws_", "awp_", "awo_", "awc_", "awq_", "tok_", "member_", "runner_", "pair_")) or
        re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", label)):
        raise AuthError(400, "Use a friendly machine label, not a credential, path or address")
    return label


class Auth:
    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript("""
            CREATE TABLE IF NOT EXISTS auth_tokens (
                id TEXT PRIMARY KEY, digest TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL, role TEXT NOT NULL,
                project TEXT, created_at TEXT NOT NULL, revoked_at TEXT,
                CHECK(role IN ('admin','owner','agent','viewer')),
                CHECK((role='admin' AND project IS NULL) OR (role<>'admin' AND project IS NOT NULL))
            );
            CREATE TABLE IF NOT EXISTS browser_sessions (
                digest TEXT PRIMARY KEY,
                token_id TEXT NOT NULL REFERENCES auth_tokens(id) ON DELETE CASCADE,
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                persistent INTEGER NOT NULL CHECK(persistent IN (0,1))
            );
            CREATE INDEX IF NOT EXISTS browser_sessions_token ON browser_sessions(token_id);
            CREATE INDEX IF NOT EXISTS browser_sessions_expiry ON browser_sessions(expires_at);
            CREATE TABLE IF NOT EXISTS request_fences (
                principal TEXT NOT NULL, key TEXT NOT NULL, fingerprint TEXT NOT NULL,
                created_at INTEGER NOT NULL, status INTEGER, response TEXT,
                PRIMARY KEY(principal,key)
            );
            CREATE INDEX IF NOT EXISTS request_fences_age ON request_fences(principal, created_at);
            CREATE TABLE IF NOT EXISTS auth_members (
                id TEXT PRIMARY KEY, name TEXT NOT NULL,
                admin INTEGER NOT NULL DEFAULT 0 CHECK(admin IN (0,1)),
                created_at TEXT NOT NULL, revoked_at TEXT
            );
            CREATE TABLE IF NOT EXISTS auth_member_projects (
                member_id TEXT NOT NULL REFERENCES auth_members(id) ON DELETE CASCADE,
                project_id TEXT NOT NULL REFERENCES workboard_projects(id) ON DELETE CASCADE,
                role TEXT NOT NULL CHECK(role IN ('owner','agent','viewer')),
                created_at TEXT NOT NULL, revoked_at TEXT,
                PRIMARY KEY(member_id,project_id)
            );
            CREATE INDEX IF NOT EXISTS auth_member_project ON auth_member_projects(project_id,member_id);
            CREATE TABLE IF NOT EXISTS auth_credential_grants (
                token_id TEXT PRIMARY KEY REFERENCES auth_tokens(id) ON DELETE CASCADE,
                member_id TEXT NOT NULL REFERENCES auth_members(id),
                kind TEXT NOT NULL CHECK(kind IN ('human','runner')),
                parent_id TEXT REFERENCES auth_tokens(id),
                machine_label TEXT, machine_kind TEXT CHECK(machine_kind IS NULL OR machine_kind IN ('cli','t3')),
                CHECK((kind='human' AND parent_id IS NULL AND machine_label IS NULL AND machine_kind IS NULL)
                   OR (kind='runner' AND parent_id IS NOT NULL AND machine_label IS NOT NULL AND machine_kind IS NOT NULL))
            );
            CREATE INDEX IF NOT EXISTS auth_grants_member ON auth_credential_grants(member_id,token_id);
            CREATE INDEX IF NOT EXISTS auth_grants_parent ON auth_credential_grants(parent_id);
            CREATE TABLE IF NOT EXISTS auth_pairings (
                id TEXT PRIMARY KEY,
                digest TEXT NOT NULL UNIQUE,
                parent_id TEXT NOT NULL REFERENCES auth_tokens(id),
                member_id TEXT NOT NULL REFERENCES auth_members(id),
                project_id TEXT NOT NULL REFERENCES workboard_projects(id) ON DELETE CASCADE,
                label TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('cli','t3')),
                created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
                consumed_at INTEGER, revoked_at INTEGER,
                child_id TEXT REFERENCES auth_tokens(id)
            );
            CREATE INDEX IF NOT EXISTS auth_pairings_project ON auth_pairings(project_id,member_id,created_at);
            CREATE INDEX IF NOT EXISTS auth_pairings_parent ON auth_pairings(parent_id,expires_at);
            """)

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.db_path, timeout=15, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=15000")
            with conn:
                yield conn
        finally:
            conn.close()

    @staticmethod
    def public(row: sqlite3.Row) -> dict:
        return {k: row[k] for k in ("id", "name", "role", "project", "created_at", "revoked_at")}

    @staticmethod
    def _active_member(conn: sqlite3.Connection, member_id: str) -> sqlite3.Row:
        member = conn.execute("SELECT * FROM auth_members WHERE id=? AND revoked_at IS NULL", (member_id,)).fetchone()
        if member is None:
            raise AuthError(401, "member identity is no longer active")
        return member

    @staticmethod
    def _membership(conn: sqlite3.Connection, member_id: str, project: str) -> sqlite3.Row | None:
        return conn.execute("""SELECT * FROM auth_member_projects WHERE member_id=? AND project_id=? AND revoked_at IS NULL""",
                            (member_id, project)).fetchone()

    @staticmethod
    def _human_grant_valid(conn: sqlite3.Connection, row: sqlite3.Row, grant: sqlite3.Row,
                           member: sqlite3.Row) -> bool:
        if grant["kind"] != "human" or grant["parent_id"] is not None or row["revoked_at"] is not None:
            return False
        if row["role"] == "admin":
            return bool(member["admin"] and row["project"] is None)
        membership = Auth._membership(conn, member["id"], row["project"])
        return membership is not None and membership["role"] == row["role"]

    @staticmethod
    def principal_for_row(conn: sqlite3.Connection, row: sqlite3.Row | None, *, allow_runner: bool = True) -> dict:
        if row is None or row["revoked_at"] is not None:
            raise AuthError(401, "invalid or revoked credential")
        result = Auth.public(row)
        grant = conn.execute("SELECT * FROM auth_credential_grants WHERE token_id=?", (row["id"],)).fetchone()
        # The migration adds empty tables; never infer a human from an old
        # token label or expand that token's historical role/project scope.
        if grant is None:
            return result
        member = Auth._active_member(conn, grant["member_id"])
        if grant["kind"] == "human":
            if not Auth._human_grant_valid(conn, row, grant, member):
                raise AuthError(401, "member project grant is no longer active")
        elif grant["kind"] == "runner":
            if not allow_runner:
                raise AuthError(403, "runner credentials cannot create browser sessions")
            parent = conn.execute("SELECT * FROM auth_tokens WHERE id=?", (grant["parent_id"],)).fetchone()
            parent_grant = conn.execute("SELECT * FROM auth_credential_grants WHERE token_id=?", (grant["parent_id"],)).fetchone()
            if (row["role"] != "agent" or not row["project"] or parent is None or parent_grant is None
                or parent_grant["member_id"] != member["id"] or not Auth._human_grant_valid(conn, parent, parent_grant, member)
                or not (parent["role"] == "admin" or (parent["role"] in ("owner", "agent") and parent["project"] == row["project"]))):
                raise AuthError(401, "runner parent credential or project grant is no longer active")
        else:
            raise AuthError(401, "invalid credential grant")
        result.update(member_id=member["id"], member_name=member["name"], credential_kind=grant["kind"],
                      parent_id=grant["parent_id"])
        if grant["kind"] == "runner":
            result.update(machine_label=grant["machine_label"], machine_kind=grant["machine_kind"])
        return result

    @staticmethod
    def fresh_principal(conn: sqlite3.Connection, principal: dict, *, allow_runner: bool = True) -> dict:
        row = conn.execute("SELECT * FROM auth_tokens WHERE id=?", (principal.get("id"),)).fetchone()
        current = Auth.principal_for_row(conn, row, allow_runner=allow_runner)
        if current["role"] != principal.get("role") or current["project"] != principal.get("project"):
            raise AuthError(401, "credential scope changed")
        return current

    def setup_required(self) -> bool:
        with self.connect() as conn:
            return conn.execute("SELECT 1 FROM auth_tokens WHERE role='admin' AND revoked_at IS NULL LIMIT 1").fetchone() is None

    def _insert(self, conn: sqlite3.Connection, name: object, role: object, project: object = None) -> dict:
        name = clean_name(name)
        if not isinstance(role, str) or role not in ROLES:
            raise AuthError(400, "role must be admin, owner, agent or viewer")
        if role == "admin":
            if project is not None:
                raise AuthError(400, "admin tokens are not project-scoped")
        elif not isinstance(project, str) or not project:
            raise AuthError(400, "project is required for non-admin tokens")
        token = "awb_" + random_credential_payload()
        token_id = "tok_" + secrets.token_hex(12)
        created = utc_now()
        conn.execute("INSERT INTO auth_tokens (id,digest,name,role,project,created_at) VALUES (?,?,?,?,?,?)",
                     (token_id, hash_token(token), name, role, project, created))
        return {"id": token_id, "token": token, "name": name, "role": role, "project": project,
                "created_at": created, "revoked_at": None}

    def init(self, name: object) -> dict:
        # Atomic even across two server processes. An intentionally revoked
        # historical admin does not reopen network bootstrap.
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM auth_tokens LIMIT 1").fetchone():
                raise AuthError(409, "this board has already been initialized")
            result = self._insert(conn, name, "admin")
            conn.commit()
            return result

    def network_setup(self, name: object, provided: object, configured: str | None) -> dict:
        if not configured or len(configured) < 16:
            raise AuthError(403, "network setup is disabled; initialize locally with python -m board init")
        if not isinstance(provided, str) or len(provided) > 1024 or not hmac.compare_digest(
            provided.encode("utf-8"), configured.encode("utf-8")
        ):
            raise AuthError(403, "invalid setup token")
        return self.init(name)

    @staticmethod
    def _bearer_digest(header: str | None) -> str:
        if not isinstance(header, str):
            raise AuthError(401, "Bearer token required")
        parts = header.split()
        if len(parts) != 2 or parts[0].lower() != "bearer" or not TOKEN_RE.fullmatch(parts[1]):
            raise AuthError(401, "invalid bearer token")
        return hash_token(parts[1])

    def authenticate(self, header: str | None) -> dict:
        digest = self._bearer_digest(header)
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM auth_tokens WHERE digest=? AND revoked_at IS NULL",
                               (digest,)).fetchone()
            if row is None:
                raise AuthError(401, "invalid or revoked bearer token")
            return self.principal_for_row(conn, row)

    @staticmethod
    def _session_digest(secret: str | None) -> str | None:
        return hash_token(secret) if isinstance(secret, str) and SESSION_RE.fullmatch(secret) else None

    @staticmethod
    def _session_meta(created: int, expires: int, persistent: bool) -> dict:
        return {"persistent": bool(persistent), "expires_at": expires,
                "renew_after": expires - SESSION_RENEW
                if persistent and expires < created + SESSION_ABSOLUTE else None}

    @staticmethod
    def _session_row(conn: sqlite3.Connection, digest: str, now: int):
        # Resolve the current role and project from the parent credential on
        # every request. Revocation/expiry is immediate, without a write on GET.
        return conn.execute("""
            SELECT t.*,s.created_at AS session_created_at,
                   s.expires_at AS session_expires_at,s.persistent AS session_persistent
            FROM browser_sessions s JOIN auth_tokens t ON t.id=s.token_id
            WHERE s.digest=? AND t.revoked_at IS NULL AND s.expires_at>?
                  AND s.created_at<=? AND s.expires_at<=s.created_at+?
        """, (digest, now, now, SESSION_ABSOLUTE)).fetchone()

    @staticmethod
    def _session_result(conn: sqlite3.Connection, row: sqlite3.Row) -> tuple[dict, dict]:
        return Auth.principal_for_row(conn, row, allow_runner=False), Auth._session_meta(
            row["session_created_at"], row["session_expires_at"], bool(row["session_persistent"])
        )

    def authenticate_session(self, secret: str | None) -> tuple[dict, dict]:
        digest = self._session_digest(secret)
        if digest is None:
            raise AuthError(401, "Browser session required")
        with self.connect() as conn:
            row = self._session_row(conn, digest, int(time.time()))
            if row is None:
                raise AuthError(401, "browser session expired or revoked")
            return self._session_result(conn, row)

    def issue_session(self, header: str | None, previous: str | None, remember: bool,
                      expected_identity: str | None = None) -> tuple[str, dict, dict]:
        if type(remember) is not bool:
            raise AuthError(400, "remember must be a boolean")
        token_digest = self._bearer_digest(header)
        previous_digest = self._session_digest(previous)
        now = int(time.time())
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            token = conn.execute("SELECT * FROM auth_tokens WHERE digest=? AND revoked_at IS NULL",
                                 (token_digest,)).fetchone()
            if token is None:
                raise AuthError(401, "invalid or revoked bearer token")
            me = self.principal_for_row(conn, token, allow_runner=False)
            # A change in one tab must not silently overwrite a different
            # identity that another tab just installed in the shared cookie.
            if expected_identity is not None:
                old = self._session_row(conn, previous_digest, now) if previous_digest else None
                if old is None or old["id"] != expected_identity:
                    raise AuthError(409, "browser identity changed; refresh before switching")
                try:
                    self.principal_for_row(conn, old, allow_runner=False)
                except AuthError:
                    raise AuthError(409, "browser identity changed; refresh before switching") from None
            # Only a successfully authenticated login can prune expired rows
            # or revoke the previous browser session. Keep all other devices.
            conn.execute("DELETE FROM browser_sessions WHERE expires_at<=?", (now,))
            if previous_digest:
                conn.execute("DELETE FROM browser_sessions WHERE digest=?", (previous_digest,))
            count = conn.execute("SELECT count(*) FROM browser_sessions WHERE token_id=?",
                                 (token["id"],)).fetchone()[0]
            if count >= SESSION_LIMIT:
                raise AuthError(409, "browser session limit reached; sign out on another browser")
            secret = "aws_" + random_credential_payload()
            expires = now + (SESSION_IDLE if remember else SESSION_DAY)
            conn.execute("""INSERT INTO browser_sessions
                (digest,token_id,created_at,expires_at,persistent) VALUES (?,?,?,?,?)""",
                         (hash_token(secret), token["id"], now, expires, int(remember)))
            conn.commit()
            return secret, me, self._session_meta(now, expires, remember)

    def renew_session(self, secret: str | None, expected_identity: str | None,
                      remember: bool | None = None) -> tuple[dict, dict]:
        if remember is not None and type(remember) is not bool:
            raise AuthError(400, "remember must be a boolean")
        digest = self._session_digest(secret)
        if digest is None:
            raise AuthError(401, "Browser session required")
        now = int(time.time())
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._session_row(conn, digest, now)
            if row is None:
                raise AuthError(401, "browser session expired or revoked")
            if expected_identity != row["id"]:
                raise AuthError(409, "browser identity changed; refresh before changing the session")
            me = self.principal_for_row(conn, row, allow_runner=False)
            created, expires = row["session_created_at"], row["session_expires_at"]
            prior = bool(row["session_persistent"])
            persistent = prior if remember is None else remember
            if (remember is not None and persistent != prior) or (persistent and expires - now <= SESSION_RENEW):
                expires = min(now + (SESSION_IDLE if persistent else SESSION_DAY), created + SESSION_ABSOLUTE)
                conn.execute("UPDATE browser_sessions SET expires_at=?,persistent=? WHERE digest=?",
                             (expires, int(persistent), digest))
            conn.commit()
            return me, self._session_meta(created, expires, persistent)

    def logout_session(self, secret: str | None, expected_identity: str | None) -> None:
        digest = self._session_digest(secret)
        if digest is None:
            return
        now = int(time.time())
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._session_row(conn, digest, now)
            if row is not None and expected_identity != row["id"]:
                raise AuthError(409, "browser identity changed; refresh before signing out")
            # Invalid/expired/revoked cookies are idempotently forgotten;
            # a valid session can only be removed by its current browser.
            conn.execute("DELETE FROM browser_sessions WHERE digest=?", (digest,))
            conn.commit()

    @staticmethod
    def require_admin(principal: dict) -> None:
        if principal.get("role") != "admin":
            raise AuthError(403, "administrator permission required")

    def create_token(self, name: object, role: object, project: object) -> dict:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM auth_tokens WHERE role='admin' AND revoked_at IS NULL").fetchone() is None:
                raise AuthError(409, "initialize the board first")
            result = self._insert(conn, name, role, project)
            conn.commit()
            return result

    def list_tokens(self) -> dict:
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM auth_tokens ORDER BY created_at,id").fetchall()
            return {"tokens": [self.public(row) for row in rows]}

    @staticmethod
    def _revoke_grants(conn: sqlite3.Connection, token_ids: list[str]) -> int:
        # Child credentials are at most one level deep by construction.
        # Revoking a parent also closes pending pairings and browser cookies.
        ids = set(token_ids)
        for token_id in token_ids:
            ids.update(r[0] for r in conn.execute(
                "SELECT token_id FROM auth_credential_grants WHERE parent_id=?", (token_id,)))
        if not ids:
            return 0
        active_admins = {r[0] for r in conn.execute("SELECT id FROM auth_tokens WHERE role='admin' AND revoked_at IS NULL")}
        if active_admins and not (active_admins - ids):
            raise AuthError(409, "cannot revoke the final active administrator")
        now = utc_now()
        changed = 0
        for token_id in ids:
            changed += conn.execute("UPDATE auth_tokens SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
                                    (now, token_id)).rowcount
            conn.execute("DELETE FROM browser_sessions WHERE token_id=?", (token_id,))
            conn.execute("""UPDATE auth_pairings SET revoked_at=? WHERE parent_id=? AND consumed_at IS NULL AND revoked_at IS NULL""",
                         (int(time.time()), token_id))
        return changed

    def revoke(self, token_id: str) -> dict:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute("SELECT 1 FROM auth_tokens WHERE id=?", (token_id,)).fetchone():
                raise AuthError(404, "token not found")
            self._revoke_grants(conn, [token_id])
            conn.commit()
            return {"id": token_id, "revoked": True}


    @staticmethod
    def _member_public(row: sqlite3.Row) -> dict:
        return {"id": row["id"], "name": row["name"], "admin": bool(row["admin"]), "created_at": row["created_at"]}

    @staticmethod
    def _project_scope(principal: dict, project: str) -> None:
        if principal["role"] != "admin" and principal["project"] != project:
            raise AuthError(403, "credential is not scoped to this project")

    @staticmethod
    def _require_project(conn: sqlite3.Connection, project: str) -> None:
        if not isinstance(project, str) or not conn.execute("SELECT 1 FROM workboard_projects WHERE id=?", (project,)).fetchone():
            raise AuthError(404, "project not found")

    @staticmethod
    def _manager(principal: dict) -> bool:
        # Legacy scoped owners retain their existing task/routing powers,
        # but do not silently acquire member/credential issuance privileges.
        # Explicit profile adoption is required for the new owner control plane.
        return principal["role"] == "admin" or (principal["role"] == "owner" and principal.get("credential_kind") == "human")

    @staticmethod
    def _require_manager(principal: dict, project: str) -> None:
        Auth._project_scope(principal, project)
        if not Auth._manager(principal):
            raise AuthError(403, "project owner or administrator permission required")

    @staticmethod
    def _require_human(principal: dict) -> None:
        if principal.get("credential_kind") != "human":
            raise AuthError(403, "a human member profile is required")

    @staticmethod
    def _member_id(value: object) -> str:
        if not isinstance(value, str) or not MEMBER_RE.fullmatch(value):
            raise AuthError(400, "invalid member id")
        return value

    @staticmethod
    def _token_id(value: object) -> str:
        if not isinstance(value, str) or not TOKEN_ID_RE.fullmatch(value):
            raise AuthError(400, "invalid credential id")
        return value

    @staticmethod
    def _pairing_id(value: object) -> str:
        if not isinstance(value, str) or not PAIRING_RE.fullmatch(value):
            raise AuthError(400, "invalid pairing id")
        return value

    @staticmethod
    def _member_role(value: object, principal: dict) -> str:
        if not isinstance(value, str) or value not in PROJECT_ROLES:
            raise AuthError(400, "member role must be owner, agent or viewer")
        if value == "owner" and principal["role"] != "admin":
            raise AuthError(403, "only an administrator can grant the owner role")
        return value

    def _credential_view(self, conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
        result = self.public(row)
        grant = conn.execute("""SELECT g.*,m.name AS member_name FROM auth_credential_grants g
                                JOIN auth_members m ON m.id=g.member_id WHERE g.token_id=?""", (row["id"],)).fetchone()
        result.update(kind=grant["kind"] if grant else "legacy",
                      member_id=grant["member_id"] if grant else None,
                      member_name=grant["member_name"] if grant else None,
                      parent_id=grant["parent_id"] if grant else None,
                      machine_label=grant["machine_label"] if grant else None,
                      machine_kind=grant["machine_kind"] if grant else None)
        return result

    def _profile_result(self, conn: sqlite3.Connection, principal: dict) -> dict:
        token = conn.execute("SELECT * FROM auth_tokens WHERE id=?", (principal["id"],)).fetchone()
        current = self.principal_for_row(conn, token)
        member = None
        memberships = []
        if current.get("member_id"):
            member = self._member_public(self._active_member(conn, current["member_id"]))
            # A scoped token describes its exact granted project; the human
            # profile may list its memberships, but none expands this bearer.
            sql = "SELECT * FROM auth_member_projects WHERE member_id=?"
            params = [member["id"]]
            if current.get("credential_kind") == "runner":
                sql += " AND project_id=?"
                params.append(current["project"])
            memberships = [{"project_id": r["project_id"], "role": r["role"], "active": r["revoked_at"] is None}
                           for r in conn.execute(sql + " ORDER BY project_id", params)]
        return {"member": member, "credential": self._credential_view(conn, token), "memberships": memberships}

    def profile(self, principal: dict, method: str, body: dict) -> dict:
        if method not in ("GET", "POST", "PATCH"):
            raise AuthError(405, "method not allowed")
        with self.connect() as conn:
            conn.execute("BEGIN" if method == "GET" else "BEGIN IMMEDIATE")
            current = self.fresh_principal(conn, principal)
            if method == "GET":
                if body:
                    raise AuthError(400, "profile read accepts no body")
                return self._profile_result(conn, current)
            _fields(body, {"name"})
            name = _member_name(body.get("name"))
            if current.get("credential_kind") == "runner":
                raise AuthError(403, "runner credentials cannot create or edit member profiles")
            if method == "PATCH":
                self._require_human(current)
                conn.execute("UPDATE auth_members SET name=? WHERE id=?", (name, current["member_id"]))
            elif current.get("member_id"):
                # An exact retry is safe; renaming is an explicit separate
                # operation instead of an accidental second profile.
                prior = self._active_member(conn, current["member_id"])
                if prior["name"] != name:
                    raise AuthError(409, "profile already exists; edit its name explicitly")
                return self._profile_result(conn, current)
            else:
                has_runners = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='workboard_runners'").fetchone()
                if has_runners and conn.execute("SELECT 1 FROM workboard_runners WHERE credential_id=? LIMIT 1", (current["id"],)).fetchone():
                    raise AuthError(409, "registered legacy runner credentials cannot be adopted as a human profile")
                if conn.execute("SELECT count(*) FROM auth_members WHERE revoked_at IS NULL").fetchone()[0] >= MEMBER_LIMIT:
                    raise AuthError(429, "member profile capacity reached")
                mid = "member_" + secrets.token_hex(16)
                now = utc_now()
                conn.execute("INSERT INTO auth_members(id,name,admin,created_at) VALUES(?,?,?,?)",
                             (mid, name, int(current["role"] == "admin"), now))
                if current["role"] != "admin":
                    self._require_project(conn, current["project"])
                    conn.execute("INSERT INTO auth_member_projects(member_id,project_id,role,created_at) VALUES(?,?,?,?)",
                                 (mid, current["project"], current["role"], now))
                conn.execute("INSERT INTO auth_credential_grants(token_id,member_id,kind) VALUES(?,?,'human')",
                             (current["id"], mid))
            result = self._profile_result(conn, current)
            conn.commit()
            return result

    def _member_view(self, conn: sqlite3.Connection, member: sqlite3.Row,
                     project: str, manager: bool = True) -> dict:
        grant = conn.execute("SELECT * FROM auth_member_projects WHERE project_id=? AND member_id=?",
                             (project, member["id"])).fetchone()
        active = member["revoked_at"] is None and (bool(member["admin"]) or (grant is not None and grant["revoked_at"] is None))
        result = {"id": member["id"], "name": member["name"], "role": "admin" if member["admin"] else grant["role"] if grant else None,
                  "active": bool(active), "created_at": member["created_at"]}
        if manager:
            result["credential_count"] = conn.execute("""SELECT count(*) FROM auth_credential_grants g JOIN auth_tokens t
                ON t.id=g.token_id WHERE g.member_id=? AND t.project=? AND t.revoked_at IS NULL""", (member["id"], project)).fetchone()[0]
            result["runner_count"] = conn.execute("""SELECT count(*) FROM auth_credential_grants g JOIN auth_tokens t
                ON t.id=g.token_id WHERE g.member_id=? AND g.kind='runner' AND t.project=? AND t.revoked_at IS NULL""",
                                                   (member["id"], project)).fetchone()[0]
        return result

    def _member_list(self, conn: sqlite3.Connection, project: str, principal: dict) -> dict:
        manager = self._manager(principal)
        rows = conn.execute("""SELECT DISTINCT m.* FROM auth_members m LEFT JOIN auth_member_projects p
            ON p.member_id=m.id AND p.project_id=? WHERE m.admin=1 OR p.member_id IS NOT NULL ORDER BY m.name,m.id""", (project,))
        members = [self._member_view(conn, row, project, manager) for row in rows]
        return {"members": [m for m in members if manager or m["active"]], "can_manage": manager}

    def _member_capacity(self, conn: sqlite3.Connection) -> None:
        if conn.execute("SELECT count(*) FROM auth_members WHERE revoked_at IS NULL").fetchone()[0] >= MEMBER_LIMIT:
            raise AuthError(429, "member profile capacity reached")

    def _credential_capacity(self, conn: sqlite3.Connection, member_id: str, project: str) -> None:
        if conn.execute("""SELECT count(*) FROM auth_credential_grants g JOIN auth_tokens t ON t.id=g.token_id
            WHERE g.member_id=? AND t.project=? AND t.revoked_at IS NULL""", (member_id, project)).fetchone()[0] >= CREDENTIAL_LIMIT:
            raise AuthError(429, "member project credential capacity reached")

    def _human_credential(self, conn: sqlite3.Connection, member: sqlite3.Row, project: str, role: str, name: object = None) -> dict:
        self._credential_capacity(conn, member["id"], project)
        result = self._insert(conn, _member_name(name) if name is not None else member["name"], role, project)
        conn.execute("INSERT INTO auth_credential_grants(token_id,member_id,kind) VALUES(?,?,'human')", (result["id"], member["id"]))
        return {**self._credential_view(conn, conn.execute("SELECT * FROM auth_tokens WHERE id=?", (result["id"],)).fetchone()),
                "token": result["token"]}

    def _revocable_member_scope(self, conn: sqlite3.Connection, project: str, mid: str, principal: dict) -> tuple[sqlite3.Row, sqlite3.Row]:
        member = conn.execute("SELECT * FROM auth_members WHERE id=?", (mid,)).fetchone()
        grant = conn.execute("SELECT * FROM auth_member_projects WHERE member_id=? AND project_id=?", (mid, project)).fetchone()
        if member is None or grant is None:
            raise AuthError(404, "project member not found")
        if member["admin"] or (principal["role"] != "admin" and (grant["role"] == "owner" or principal.get("member_id") == mid)):
            raise AuthError(403, "administrator permission required to manage this membership")
        return member, grant

    def project_members(self, project: str, tail: list[str], method: str, body: dict, principal: dict) -> dict:
        with self.connect() as conn:
            conn.execute("BEGIN" if method == "GET" else "BEGIN IMMEDIATE")
            current = self.fresh_principal(conn, principal)
            self._project_scope(current, project)
            self._require_project(conn, project)
            if method == "GET" and not tail:
                return self._member_list(conn, project, current)
            self._require_manager(current, project)
            if method == "POST" and not tail:
                _fields(body, {"name", "member_id", "role"})
                role = self._member_role(body.get("role"), current)
                if ("name" in body) == ("member_id" in body):
                    raise AuthError(400, "provide either a new member name or an existing member id")
                if "member_id" in body:
                    if current["role"] != "admin":
                        raise AuthError(403, "administrator permission required to grant an existing identity another project")
                    mid = self._member_id(body["member_id"])
                    member = conn.execute("SELECT * FROM auth_members WHERE id=? AND revoked_at IS NULL", (mid,)).fetchone()
                    if member is None:
                        raise AuthError(404, "member not found")
                    if member["admin"]:
                        raise AuthError(409, "global administrators already have project access")
                    if self._membership(conn, mid, project):
                        raise AuthError(409, "member already has this project grant; issue a scoped credential instead")
                else:
                    self._member_capacity(conn)
                    mid = "member_" + secrets.token_hex(16)
                    conn.execute("INSERT INTO auth_members(id,name,created_at) VALUES(?,?,?)",
                                 (mid, _member_name(body.get("name")), utc_now()))
                    member = conn.execute("SELECT * FROM auth_members WHERE id=?", (mid,)).fetchone()
                conn.execute("""INSERT INTO auth_member_projects(member_id,project_id,role,created_at) VALUES(?,?,?,?)
                    ON CONFLICT(member_id,project_id) DO UPDATE SET role=excluded.role,revoked_at=NULL""",
                             (mid, project, role, utc_now()))
                credential = self._human_credential(conn, member, project, role)
                result = {"member": self._member_view(conn, member, project), "credential": credential}
                conn.commit()
                return result
            if len(tail) == 1 and method in ("PATCH", "DELETE"):
                mid = self._member_id(tail[0])
                member, grant = self._revocable_member_scope(conn, project, mid, current)
                count = 0
                if method == "PATCH":
                    _fields(body, {"role"})
                    role = self._member_role(body.get("role"), current)
                    if grant["revoked_at"] is not None:
                        raise AuthError(409, "membership is revoked; grant it explicitly again")
                    if role != grant["role"]:
                        # Changing role must never silently expand an old
                        # bearer. All scoped credentials are revoked; issue a
                        # new human credential only after explicit request.
                        ids = [r[0] for r in conn.execute("""SELECT t.id FROM auth_tokens t JOIN auth_credential_grants g
                            ON g.token_id=t.id WHERE g.member_id=? AND t.project=?""", (mid,project))]
                        count = self._revoke_grants(conn, ids)
                        conn.execute("UPDATE auth_member_projects SET role=? WHERE member_id=? AND project_id=?",
                                     (role, mid, project))
                else:
                    _fields(body, set())
                    conn.execute("UPDATE auth_member_projects SET revoked_at=COALESCE(revoked_at,?) WHERE member_id=? AND project_id=?",
                                 (utc_now(), mid, project))
                    ids = [r[0] for r in conn.execute("""SELECT t.id FROM auth_tokens t JOIN auth_credential_grants g
                        ON g.token_id=t.id WHERE g.member_id=? AND t.project=?""", (mid,project))]
                    count = self._revoke_grants(conn, ids)
                result = {"member": self._member_view(conn, member, project), "revoked_credentials": count}
                conn.commit()
                return result
            if len(tail) == 2 and tail[1] == "credentials" and method == "POST":
                mid = self._member_id(tail[0])
                _fields(body, {"name"})
                member = conn.execute("SELECT * FROM auth_members WHERE id=? AND revoked_at IS NULL", (mid,)).fetchone()
                grant = self._membership(conn, mid, project)
                if member is None or grant is None or member["admin"]:
                    raise AuthError(404, "active project member not found")
                if grant["role"] == "owner" and current["role"] != "admin":
                    raise AuthError(403, "administrator permission required to issue owner credentials")
                credential = self._human_credential(conn, member, project, grant["role"], body.get("name"))
                result = {"member": self._member_view(conn, member, project), "credential": credential}
                conn.commit()
                return result
            raise AuthError(404, "route not found")

    def project_credentials(self, project: str, tail: list[str], method: str, body: dict, principal: dict) -> dict:
        with self.connect() as conn:
            conn.execute("BEGIN" if method == "GET" else "BEGIN IMMEDIATE")
            current = self.fresh_principal(conn, principal, allow_runner=False)
            self._project_scope(current, project)
            self._require_project(conn, project)
            manager = self._manager(current)
            if method == "GET" and not tail:
                sql = """SELECT t.* FROM auth_tokens t JOIN auth_credential_grants g ON g.token_id=t.id WHERE t.project=?"""
                params = [project]
                if not manager:
                    sql += " AND g.member_id=?"
                    params.append(current.get("member_id"))
                return {"credentials": [self._credential_view(conn, row) for row in conn.execute(sql + " ORDER BY t.created_at,t.id", params)],
                        "can_manage": manager}
            if method == "DELETE" and len(tail) == 1:
                _fields(body, set())
                tid = self._token_id(tail[0])
                row = conn.execute("""SELECT t.*,g.member_id,g.kind FROM auth_tokens t JOIN auth_credential_grants g ON g.token_id=t.id
                    WHERE t.id=? AND t.project=?""", (tid, project)).fetchone()
                if row is None:
                    raise AuthError(404, "project credential not found")
                own = current.get("credential_kind") == "human" and current.get("member_id") == row["member_id"]
                if not manager and not own:
                    raise AuthError(403, "not permitted to revoke this credential")
                if row["role"] == "owner" and current["role"] != "admin" and not own:
                    raise AuthError(403, "administrator permission required to revoke another owner credential")
                count = self._revoke_grants(conn, [tid])
                conn.commit()
                return {"id": tid, "revoked": True, "revoked_credentials": count}
            raise AuthError(404, "route not found")

    def _pairing_view(self, conn: sqlite3.Connection, row: sqlite3.Row, now: int) -> dict:
        member = conn.execute("SELECT name FROM auth_members WHERE id=?", (row["member_id"],)).fetchone()
        status = ("consumed" if row["consumed_at"] is not None else
                  "cancelled" if row["revoked_at"] is not None else "expired" if row["expires_at"] <= now else "pending")
        child = conn.execute("SELECT revoked_at FROM auth_tokens WHERE id=?", (row["child_id"],)).fetchone() if row["child_id"] else None
        return {"id":row["id"], "member_id":row["member_id"], "member_name":member["name"] if member else "Member",
                "label":row["label"], "kind":row["kind"], "created_at":_utc(row["created_at"]),
                "expires_at":_utc(row["expires_at"]), "status":status, "child_id":row["child_id"],
                "child_revoked": bool(child and child["revoked_at"] is not None)}

    @staticmethod
    def _pairing_owner(principal: dict) -> bool:
        return principal.get("credential_kind") == "human" and principal["role"] in ("admin","owner","agent")

    def project_pairings(self, project: str, tail: list[str], method: str, body: dict, principal: dict) -> dict:
        with self.connect() as conn:
            conn.execute("BEGIN" if method == "GET" else "BEGIN IMMEDIATE")
            current = self.fresh_principal(conn, principal, allow_runner=False)
            self._project_scope(current, project)
            self._require_project(conn, project)
            now = int(time.time())
            manager = self._manager(current)
            if method == "GET" and not tail:
                sql = "SELECT * FROM auth_pairings WHERE project_id=?"
                params = [project]
                if not manager:
                    sql += " AND member_id=?"
                    params.append(current.get("member_id"))
                rows = conn.execute(sql + " ORDER BY created_at DESC,id LIMIT 256", params)
                return {"pairings":[self._pairing_view(conn, r, now) for r in rows], "can_create":self._pairing_owner(current)}
            if method == "POST" and not tail:
                self._require_human(current)
                if not self._pairing_owner(current):
                    raise AuthError(403, "member role cannot pair agent machines")
                _fields(body, {"label","kind","ttl_seconds"})
                label = _machine_label(body.get("label"))
                kind = body.get("kind")
                ttl = body.get("ttl_seconds",PAIRING_TTL)
                if not isinstance(kind,str) or kind not in ("cli","t3"):
                    raise AuthError(400, "kind must be cli or t3")
                if type(ttl) is not int or not 60 <= ttl <= PAIRING_MAX_TTL:
                    raise AuthError(400, "pairing lifetime must be 60 to 900 seconds")
                if conn.execute("""SELECT count(*) FROM auth_pairings WHERE parent_id=? AND consumed_at IS NULL
                    AND revoked_at IS NULL AND expires_at>?""", (current["id"],now)).fetchone()[0] >= PAIRING_LIMIT:
                    raise AuthError(429, "too many pending pairings; cancel or let old pairings expire")
                if conn.execute("SELECT count(*) FROM auth_pairings WHERE parent_id=?", (current["id"],)).fetchone()[0] >= 1024:
                    raise AuthError(429, "pairing history limit reached; rotate the human credential")
                self._credential_capacity(conn,current["member_id"],project)
                code = "awp_" + random_credential_payload()
                pid = "pair_" + secrets.token_hex(16)
                conn.execute("""INSERT INTO auth_pairings(id,digest,parent_id,member_id,project_id,label,kind,created_at,expires_at)
                    VALUES(?,?,?,?,?,?,?,?,?)""", (pid,hash_token(code),current["id"],current["member_id"],project,label,kind,now,now+ttl))
                result = {"pairing":self._pairing_view(conn,conn.execute("SELECT * FROM auth_pairings WHERE id=?",(pid,)).fetchone(),now),
                          "code":code}
                conn.commit()
                return result
            if method == "DELETE" and len(tail)==1:
                _fields(body,set())
                pid = self._pairing_id(tail[0])
                row = conn.execute("SELECT * FROM auth_pairings WHERE id=? AND project_id=?",(pid,project)).fetchone()
                if row is None or (not manager and (current.get("credential_kind")!="human" or current.get("member_id")!=row["member_id"])):
                    raise AuthError(404, "pairing not found")
                if row["consumed_at"] is not None:
                    raise AuthError(409,"pairing was consumed; revoke the issued machine credential instead")
                conn.execute("UPDATE auth_pairings SET revoked_at=COALESCE(revoked_at,?) WHERE id=?", (now,pid))
                result = {"pairing":self._pairing_view(conn,conn.execute("SELECT * FROM auth_pairings WHERE id=?",(pid,)).fetchone(),now)}
                conn.commit()
                return result
            raise AuthError(404, "route not found")

    def redeem_pairing(self, body: dict) -> dict:
        _fields(body, {"code"})
        code = body.get("code")
        if not isinstance(code,str) or not PAIR_CODE_RE.fullmatch(code):
            raise AuthError(401, "pairing code is invalid, expired or no longer available")
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            row = conn.execute("""SELECT * FROM auth_pairings WHERE digest=? AND expires_at>? AND consumed_at IS NULL AND revoked_at IS NULL""",
                               (hash_token(code),now)).fetchone()
            if row is None:
                raise AuthError(401, "pairing code is invalid, expired or no longer available")
            parent_row = conn.execute("SELECT * FROM auth_tokens WHERE id=?",(row["parent_id"],)).fetchone()
            try:
                parent = self.principal_for_row(conn,parent_row,allow_runner=False)
                if not self._pairing_owner(parent) or parent.get("member_id")!=row["member_id"]:
                    raise AuthError(401,"parent is no longer authorized")
                self._project_scope(parent,row["project_id"])
                self._require_project(conn,row["project_id"])
            except AuthError:
                raise AuthError(401,"pairing code is invalid, expired or no longer available") from None
            self._credential_capacity(conn,row["member_id"],row["project_id"])
            child = self._insert(conn,row["label"],"agent",row["project_id"])
            conn.execute("""INSERT INTO auth_credential_grants(token_id,member_id,kind,parent_id,machine_label,machine_kind)
                VALUES(?,?,'runner',?,?,?)""",(child["id"],row["member_id"],row["parent_id"],row["label"],row["kind"]))
            changed = conn.execute("""UPDATE auth_pairings SET consumed_at=?,child_id=? WHERE id=? AND consumed_at IS NULL AND revoked_at IS NULL""",
                                   (now,child["id"],row["id"])).rowcount
            if changed != 1:
                raise AuthError(401,"pairing code is invalid, expired or no longer available")
            result = {"credential":{**self._credential_view(conn,conn.execute("SELECT * FROM auth_tokens WHERE id=?",(child["id"],)).fetchone()),
                                    "token":child["token"]},
                      "pairing":self._pairing_view(conn,conn.execute("SELECT * FROM auth_pairings WHERE id=?",(row["id"],)).fetchone(),now)}
            conn.commit()
            return result

    def reserve_request(self, principal: str, key: str, fingerprint: str) -> tuple[int, dict] | None:
        if not KEY_RE.fullmatch(key) or OAUTH_SECRET.search(key):
            raise AuthError(400, "Idempotency-Key must have 1–128 safe characters")
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM request_fences WHERE principal=? AND key=?", (principal, key)).fetchone()
            if row:
                if row["fingerprint"] != fingerprint:
                    raise AuthError(409, "Idempotency-Key was already used for a different request")
                if row["status"] == -1:
                    raise AuthError(409, "idempotency receipt expired; inspect current state before retrying")
                if row["status"] is None:
                    # Fail closed after a process crash: the domain transaction
                    # may have committed; never silently repeat it.
                    raise AuthError(409, "request is pending or outcome is unknown; inspect current state before retrying")
                return int(row["status"]), json.loads(row["response"])
            # Retain fingerprints as tombstones forever. Compact response
            # data after 30 days, but never silently accept reuse of a key.
            # Pending/uncertain rows remain fenced indefinitely.
            conn.execute("UPDATE request_fences SET status=-1,response=NULL WHERE principal=? AND status>=100 AND created_at<?",
                         (principal, int(time.time()) - 30 * 24 * 3600))
            if conn.execute("SELECT count(*) FROM request_fences WHERE principal=?", (principal,)).fetchone()[0] >= 10000:
                raise AuthError(429, "connector member receipt quota reached; inspect existing requests" if principal.startswith("oauth-member:") else "idempotency receipt quota reached; ask an administrator to rotate this scoped token")
            conn.execute("INSERT INTO request_fences(principal,key,fingerprint,created_at) VALUES(?,?,?,?)",
                         (principal, key, fingerprint, int(time.time())))
            conn.commit()
            return None

    def complete_request(self, principal: str, key: str, status: int, response: dict) -> None:
        payload = json.dumps(scrub_oauth(response), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        with self.connect() as conn:
            # One writer owns this reservation; avoid changing completed results.
            count = conn.execute(
                "UPDATE request_fences SET status=?, response=? WHERE principal=? AND key=? AND status IS NULL",
                (status, payload, principal, key),
            ).rowcount
            if count != 1:
                raise RuntimeError("request reservation vanished")
