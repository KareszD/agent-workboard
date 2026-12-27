"""Isolated OAuth 2.1 grant core; NOT a public server or a Workboard session provider.

An integrating server must authenticate its own browser session, verify CSRF,
and pass a trusted member principal and a live authorization callback. This
module never mints, stores, forwards or returns a Workboard bearer.
"""
from __future__ import annotations

import base64
import hashlib
import re
import secrets
import sqlite3
import time
from dataclasses import dataclass
from contextlib import contextmanager
from urllib.parse import urlsplit, urlencode
from .secret_guard import BOARD_CREDENTIAL, random_credential_payload

READ = "workboard:read"
WRITE = "workboard:request"
CONVERSATION_READ = "workboard:conversation.read"
CONVERSATION_WRITE = "workboard:conversation.write"
SCOPES = frozenset((READ, WRITE, CONVERSATION_READ, CONVERSATION_WRITE))
UV = re.compile(r"[A-Za-z0-9._~-]{43,128}\Z")
CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}\Z")
KEY = re.compile(r"[A-Za-z0-9_-]{43}\Z")
ID = re.compile(r"[A-Za-z0-9_.:-]{1,120}\Z")


class OAuthError(Exception):
    """Fixed OAuth error codes only; never includes request material."""
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def hash_key(value):
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def s256(verifier):
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def HTTPS(uri):
    if not isinstance(uri, str) or BOARD_CREDENTIAL.search(uri) or any(ord(c) < 33 or ord(c) > 126 for c in uri):
        raise ValueError("fixed HTTPS URI required")
    p = urlsplit(uri)
    if p.scheme != "https" or not p.hostname or p.username or p.password or p.query or p.fragment:
        raise ValueError("fixed HTTPS URI required")
    return uri


@dataclass(frozen=True)
class Principal:
    # Produced solely by the integrating board's verified member/session layer.
    member_id: str
    credential_id: str
    project: str


@dataclass(frozen=True)
class Client:
    client_id: str
    redirect_uri: str
    label: str
    scopes: frozenset = frozenset((READ,))


class GrantStore:
    """Small SQLite persistence and one-use consent/code exchanges.

    All public methods which accept a Principal are internal trusted calls,
    not JSON request handlers. authorize(principal, scopes) must revalidate
    active membership, credential and project permission on *every* invocation.
    """
    def __init__(self, path, *, issuer, resource, clients, authorize, now=time.time):
        self.path = path
        self.issuer = HTTPS(issuer)
        issuer_path=urlsplit(self.issuer).path
        if issuer_path and not re.fullmatch(r"(?:/[A-Za-z0-9][A-Za-z0-9_-]{0,62}){1,4}",issuer_path):
            raise ValueError("issuer must have a canonical configured prefix")
        self.resource = HTTPS(resource)
        self.clients = {}
        for c in clients:
            if not isinstance(c.client_id,str) or not ID.fullmatch(c.client_id) or BOARD_CREDENTIAL.search(c.client_id) or not isinstance(c.label,str) or not c.label or BOARD_CREDENTIAL.search(c.label) or len(c.label) > 100 or not c.scopes <= SCOPES or READ not in c.scopes or (CONVERSATION_WRITE in c.scopes and not {WRITE, CONVERSATION_READ} <= c.scopes):
                raise ValueError("invalid preregistered client")
            HTTPS(c.redirect_uri)
            if c.client_id in self.clients:
                raise ValueError("duplicate registered client")
            self.clients[c.client_id] = c
        self.authorize = authorize
        self.now = now
        with self.db() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS oauth_consent(
                digest TEXT PRIMARY KEY, client TEXT NOT NULL, redirect TEXT NOT NULL,
                resource TEXT NOT NULL, scopes TEXT NOT NULL, challenge TEXT NOT NULL,
                state TEXT NOT NULL, member TEXT NOT NULL, credential TEXT NOT NULL,
                project TEXT NOT NULL, session_digest TEXT NOT NULL, expires REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS oauth_grants(
                id TEXT PRIMARY KEY, client TEXT NOT NULL, member TEXT NOT NULL,
                credential TEXT NOT NULL, project TEXT NOT NULL, resource TEXT NOT NULL,
                scopes TEXT NOT NULL, expires REAL NOT NULL, revoked INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS oauth_codes(
                digest TEXT PRIMARY KEY, grant_id TEXT NOT NULL, redirect TEXT NOT NULL,
                challenge TEXT NOT NULL, expires REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS oauth_access(
                digest TEXT PRIMARY KEY, grant_id TEXT NOT NULL, expires REAL NOT NULL
            );
            """)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def protected_resource(self):
        # Minimal initial scope; write is a separate explicit step-up grant.
        return {"resource": self.resource, "authorization_servers": [self.issuer],
                "bearer_methods_supported": ["header"], "scopes_supported": [READ]}

    def metadata(self):
        return {"issuer": self.issuer, "authorization_endpoint": self.issuer + "/oauth/authorize",
                "token_endpoint": self.issuer + "/oauth/token",
                "revocation_endpoint": self.issuer + "/oauth/revoke",
                "authorization_response_iss_parameter_supported": True,
                "response_types_supported": ["code"], "response_modes_supported": ["query"],
                "grant_types_supported": ["authorization_code"], "token_endpoint_auth_methods_supported": ["none"],
                "revocation_endpoint_auth_methods_supported": ["none"],
                "code_challenge_methods_supported": ["S256"], "scopes_supported": sorted(SCOPES)}

    def allowed(self, principal, scopes):
        if not isinstance(principal, Principal) or not all(isinstance(v, str) and ID.fullmatch(v)
                for v in (principal.member_id, principal.credential_id, principal.project)):
            return False
        return self.authorize(principal, frozenset(scopes)) is True

    def registered(self, client_id, redirect=None):
        c = self.clients.get(client_id) if isinstance(client_id, str) else None
        if not c or (redirect is not None and redirect != c.redirect_uri):
            raise OAuthError("invalid_client")
        return c

    def scopes(self, value, client):
        if not isinstance(value, str) or len(value) > 100:
            raise OAuthError("invalid_scope")
        items = value.split(" ")
        result = frozenset(items)
        if (len(result) != len(items) or READ not in result or not result <= client.scopes
                or (CONVERSATION_WRITE in result and not {WRITE, CONVERSATION_READ} <= result)):
            raise OAuthError("invalid_scope")
        return result

    @staticmethod
    def scope_string(scopes):
        return " ".join(sorted(scopes))

    def cleanup(self, db, now):
        for table in ("oauth_consent", "oauth_codes", "oauth_access"):
            db.execute(f"DELETE FROM {table} WHERE expires<=?", (now,))
        # Revocations retained until grant expiry, then no access can survive.
        db.execute("DELETE FROM oauth_grants WHERE expires<=?", (now,))

    def validate_request(self, params):
        """Validate registered authorization request before any login prompt.

        """
        required = {"response_type", "client_id", "redirect_uri", "resource", "scope",
                    "state", "code_challenge", "code_challenge_method"}
        if not isinstance(params, dict) or set(params) != required:
            raise OAuthError("invalid_request")
        if not isinstance(params["redirect_uri"], str) or not params["redirect_uri"]:
            raise OAuthError("invalid_request")
        c = self.registered(params["client_id"], params["redirect_uri"])
        scope = self.scopes(params["scope"], c)
        if (params["response_type"] != "code" or params["resource"] != self.resource
                or params["code_challenge_method"] != "S256"
                or not isinstance(params["code_challenge"], str)
                or not CHALLENGE.fullmatch(params["code_challenge"])
                or not isinstance(params["state"], str) or BOARD_CREDENTIAL.search(params["state"]) or not re.fullmatch(r"[A-Za-z0-9._~-]{16,512}", params["state"])):
            raise OAuthError("invalid_request")
        return c, scope

    def begin(self, params, *, principal, browser_session_binding):
        c, scope = self.validate_request(params)
        if not isinstance(browser_session_binding,str) or not KEY.fullmatch(browser_session_binding):
            raise OAuthError("invalid_request")
        if not self.allowed(principal, scope):
            raise OAuthError("access_denied")
        now = self.now()
        key = "awq_" + random_credential_payload()
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            self.cleanup(db, now)
            if db.execute("SELECT COUNT(*) FROM oauth_consent").fetchone()[0] >= 1000:
                raise OAuthError("temporarily_unavailable")
            db.execute("INSERT INTO oauth_consent VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (
                hash_key(key), c.client_id, c.redirect_uri, self.resource,
                self.scope_string(scope), params["code_challenge"], params["state"],
                principal.member_id, principal.credential_id, principal.project,
                hash_key(browser_session_binding), now+300))
        return {"consent_id": key, "client": c.label, "resource": self.resource,
                "project": principal.project, "scopes": sorted(scope), "expires_in": 300}

    def consent(self, consent_id, *, principal, browser_session_binding, approve):
        if not isinstance(consent_id, str) or not consent_id.startswith("awq_") or not KEY.fullmatch(consent_id[4:]) or type(approve) is not bool:
            raise OAuthError("invalid_request")
        if not isinstance(browser_session_binding, str) or not KEY.fullmatch(browser_session_binding):
            raise OAuthError("invalid_request")
        now = self.now()
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM oauth_consent WHERE digest=? AND expires>?", (hash_key(consent_id), now)).fetchone()
            if not row or row["resource"] != self.resource or self.principal(row) != principal or row["session_digest"] != hash_key(browser_session_binding):
                raise OAuthError("access_denied")
            c = self.registered(row["client"], row["redirect"])
            scope = self.scopes(row["scopes"], c)
            db.execute("DELETE FROM oauth_consent WHERE digest=?", (hash_key(consent_id),))
            result = {"state": row["state"], "iss": self.issuer}
            count=db.execute("SELECT COUNT(*) FROM oauth_grants WHERE member=? AND project=? AND revoked=0 AND expires>?",(principal.member_id,principal.project,now)).fetchone()[0]
            total=db.execute("SELECT COUNT(*) FROM oauth_grants WHERE revoked=0 AND expires>?",(now,)).fetchone()[0]
            if approve and (count>=32 or total>=10000):
                result["error"]="temporarily_unavailable"
            elif not approve or not self.allowed(principal, scope):
                result["error"] = "access_denied"
            else:
                code, grant = "awc_" + random_credential_payload(), random_credential_payload()
                db.execute("INSERT INTO oauth_grants VALUES(?,?,?,?,?,?,?,?,0)", (
                    grant, c.client_id, principal.member_id, principal.credential_id,
                    principal.project, self.resource, row["scopes"], now+3600))
                db.execute("INSERT INTO oauth_codes VALUES(?,?,?,?,?)", (
                    hash_key(code), grant, c.redirect_uri, row["challenge"], now+120))
                result["code"] = code
        return c.redirect_uri + "?" + urlencode(result)

    @staticmethod
    def principal(row):
        return Principal(row["member"], row["credential"], row["project"])

    def exchange(self, params):
        if not isinstance(params, dict) or set(params) != {"grant_type","client_id","code","redirect_uri","code_verifier","resource"}:
            raise OAuthError("invalid_request")
        if not isinstance(params["redirect_uri"], str) or not params["redirect_uri"]:
            raise OAuthError("invalid_request")
        c = self.registered(params["client_id"], params["redirect_uri"])
        if (params["grant_type"] != "authorization_code" or params["resource"] != self.resource
                or not isinstance(params["code"], str) or not params["code"].startswith("awc_") or not KEY.fullmatch(params["code"][4:])
                or not isinstance(params["code_verifier"], str) or BOARD_CREDENTIAL.search(params["code_verifier"]) or not UV.fullmatch(params["code_verifier"])):
            raise OAuthError("invalid_grant")
        now = self.now()
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT g.*,c.redirect,c.challenge FROM oauth_codes c JOIN oauth_grants g ON g.id=c.grant_id
                                WHERE c.digest=? AND c.expires>? AND g.expires>? AND g.revoked=0""",
                             (hash_key(params["code"]), now, now)).fetchone()
            if (not row or row["client"] != c.client_id or row["redirect"] != c.redirect_uri
                    or row["resource"] != self.resource
                    or not secrets.compare_digest(row["challenge"], s256(params["code_verifier"]))
                    or not self.allowed(self.principal(row), self.scopes(row["scopes"], c))):
                raise OAuthError("invalid_grant")
            db.execute("DELETE FROM oauth_codes WHERE digest=?", (hash_key(params["code"]),))
            token = "awo_" + random_credential_payload()
            ttl = min(900, int(row["expires"]-now))
            if ttl < 1:
                raise OAuthError("invalid_grant")
            db.execute("INSERT INTO oauth_access VALUES(?,?,?)", (hash_key(token), row["id"], now+ttl))
        return {"access_token": token, "token_type": "Bearer", "expires_in": ttl, "scope": row["scopes"]}

    def introspect(self, token, *, resource, required_scope=READ):
        """Internal resource-server lookup only; no public grant enumeration."""
        if (not isinstance(token, str) or not token.startswith("awo_") or not KEY.fullmatch(token[4:])
                or resource != self.resource or required_scope not in SCOPES):
            raise OAuthError("invalid_token")
        now = self.now()
        with self.db() as db:
            row = db.execute("""SELECT g.* FROM oauth_access a JOIN oauth_grants g ON g.id=a.grant_id
                                WHERE a.digest=? AND a.expires>? AND g.expires>? AND g.revoked=0""",
                             (hash_key(token), now, now)).fetchone()
        if not row or row["resource"] != resource:
            raise OAuthError("invalid_token")
        c = self.registered(row["client"])
        scope = self.scopes(row["scopes"], c)
        if not self.allowed(self.principal(row), scope):
            raise OAuthError("invalid_token")
        if required_scope not in scope:
            raise OAuthError("insufficient_scope")
        return {"principal": self.principal(row), "client_id": c.client_id,
                "scope": scope, "grant_id": row["id"]}

    def revoke_token(self, token, *, client_id):
        """RFC 7009-style client-scoped opaque revocation; no existence oracle."""
        c = self.registered(client_id)
        if not isinstance(token, str) or not token.startswith("awo_") or not KEY.fullmatch(token[4:]):
            return
        with self.db() as db:
            db.execute("""UPDATE oauth_grants SET revoked=1 WHERE client=? AND resource=? AND id IN
                        (SELECT grant_id FROM oauth_access WHERE digest=?)""", (c.client_id, self.resource, hash_key(token)))

    def list_member(self, principal):
        if not self.allowed(principal, (READ,)):
            raise OAuthError("access_denied")
        now=self.now()
        with self.db() as db:
            rows = db.execute("""SELECT g.*, (SELECT MAX(a.expires) FROM oauth_access a WHERE a.grant_id=g.id) AS access_expires,
                                    EXISTS(SELECT 1 FROM oauth_codes c WHERE c.grant_id=g.id AND c.expires>?) AS pending_code
                                 FROM oauth_grants g WHERE g.member=? AND g.project=? AND g.resource=? AND g.expires>?
                                 ORDER BY g.expires DESC LIMIT 100""",
                              (now,principal.member_id,principal.project,self.resource,now)).fetchall()
        # A grant row is not a live connection. Check its original credential,
        # registered client, granted scope and issued access expiry. No provider
        # query, token value, parent credential id or session is disclosed.
        valid={}
        result=[]
        for row in rows:
            p=self.principal(row)
            if row["revoked"]:
                state="revoked"
            else:
                key=(p,row["client"],row["scopes"])
                if key not in valid:
                    try:
                        valid[key]=self.allowed(p,self.scopes(row["scopes"],self.registered(row["client"])))
                    except OAuthError:
                        valid[key]=False
                if not valid[key]:
                    state="credential_invalid"
                elif row["access_expires"] is not None and row["access_expires"]>now:
                    state="access_issued"
                elif row["pending_code"]:
                    state="awaiting_exchange"
                else:
                    state="access_expired"
            output={k:row[k] for k in ("id","client","scopes","expires","revoked","access_expires")}
            output["state"]=state
            result.append(output)
        return result

    def revoke_member(self, grant_id, *, principal):
        """Owner UI must verify its browser member/session/CSRF before this call."""
        if not isinstance(grant_id, str) or not KEY.fullmatch(grant_id) or not isinstance(principal, Principal):
            raise OAuthError("invalid_request")
        with self.db() as db:
            db.execute("UPDATE oauth_grants SET revoked=1 WHERE id=? AND member=? AND project=? AND resource=?",
                       (grant_id, principal.member_id, principal.project, self.resource))
