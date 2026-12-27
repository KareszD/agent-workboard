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


ROLES = {"admin", "owner", "agent", "viewer"}
TOKEN_RE = re.compile(r"^awb_[A-Za-z0-9_-]{43}$")
SESSION_RE = re.compile(r"^aws_[A-Za-z0-9_-]{43}$")
SESSION_DAY = 24 * 60 * 60
SESSION_IDLE = 90 * SESSION_DAY
SESSION_RENEW = 30 * SESSION_DAY
SESSION_ABSOLUTE = 365 * SESSION_DAY
SESSION_LIMIT = 32
KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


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
    return name.strip()


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("ascii")).hexdigest()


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
        token = "awb_" + secrets.token_urlsafe(32)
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
            return self.public(row)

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
    def _session_result(row: sqlite3.Row) -> tuple[dict, dict]:
        return Auth.public(row), Auth._session_meta(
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
            return self._session_result(row)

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
            # A change in one tab must not silently overwrite a different
            # identity that another tab just installed in the shared cookie.
            if expected_identity is not None:
                old = self._session_row(conn, previous_digest, now) if previous_digest else None
                if old is None or old["id"] != expected_identity:
                    raise AuthError(409, "browser identity changed; refresh before switching")
            # Only a successfully authenticated login can prune expired rows
            # or revoke the previous browser session. Keep all other devices.
            conn.execute("DELETE FROM browser_sessions WHERE expires_at<=?", (now,))
            if previous_digest:
                conn.execute("DELETE FROM browser_sessions WHERE digest=?", (previous_digest,))
            count = conn.execute("SELECT count(*) FROM browser_sessions WHERE token_id=?",
                                 (token["id"],)).fetchone()[0]
            if count >= SESSION_LIMIT:
                raise AuthError(409, "browser session limit reached; sign out on another browser")
            secret = "aws_" + secrets.token_urlsafe(32)
            expires = now + (SESSION_IDLE if remember else SESSION_DAY)
            conn.execute("""INSERT INTO browser_sessions
                (digest,token_id,created_at,expires_at,persistent) VALUES (?,?,?,?,?)""",
                         (hash_token(secret), token["id"], now, expires, int(remember)))
            conn.commit()
            return secret, self.public(token), self._session_meta(now, expires, remember)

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
            created, expires = row["session_created_at"], row["session_expires_at"]
            prior = bool(row["session_persistent"])
            persistent = prior if remember is None else remember
            if (remember is not None and persistent != prior) or (persistent and expires - now <= SESSION_RENEW):
                expires = min(now + (SESSION_IDLE if persistent else SESSION_DAY), created + SESSION_ABSOLUTE)
                conn.execute("UPDATE browser_sessions SET expires_at=?,persistent=? WHERE digest=?",
                             (expires, int(persistent), digest))
            conn.commit()
            return self.public(row), self._session_meta(created, expires, persistent)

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

    def revoke(self, token_id: str) -> dict:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM auth_tokens WHERE id=?", (token_id,)).fetchone()
            if row is None:
                raise AuthError(404, "token not found")
            if row["revoked_at"] is None:
                if row["role"] == "admin" and conn.execute(
                    "SELECT count(*) FROM auth_tokens WHERE role='admin' AND revoked_at IS NULL"
                ).fetchone()[0] <= 1:
                    raise AuthError(409, "cannot revoke the final active administrator")
                conn.execute("UPDATE auth_tokens SET revoked_at=? WHERE id=?", (utc_now(), token_id))
            conn.execute("DELETE FROM browser_sessions WHERE token_id=?", (token_id,))
            conn.commit()
            return {"id": token_id, "revoked": True}

    def reserve_request(self, principal: str, key: str, fingerprint: str) -> tuple[int, dict] | None:
        if not KEY_RE.fullmatch(key):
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
                raise AuthError(429, "idempotency receipt quota reached; ask an administrator to rotate this scoped token")
            conn.execute("INSERT INTO request_fences(principal,key,fingerprint,created_at) VALUES(?,?,?,?)",
                         (principal, key, fingerprint, int(time.time())))
            conn.commit()
            return None

    def complete_request(self, principal: str, key: str, status: int, response: dict) -> None:
        payload = json.dumps(response, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        with self.connect() as conn:
            # One writer owns this reservation; avoid changing completed results.
            count = conn.execute(
                "UPDATE request_fences SET status=?, response=? WHERE principal=? AND key=? AND status IS NULL",
                (status, payload, principal, key),
            ).rowcount
            if count != 1:
                raise RuntimeError("request reservation vanished")
