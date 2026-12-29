"""Small, authenticated, same-origin HTTP API and static UI server."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import mimetypes
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http import HTTPStatus
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from . import __version__
from .auth import Auth, AuthError, SESSION_RE, SESSION_IDLE
from .domain import Board, BoardError, _number
from .secret_guard import contains_oauth_secret, scrub_oauth
from .maintenance import UpdateGate, PROTOCOL as UPDATE_PROTOCOL

MAX_BODY = 1024 * 1024
WEBHOOK_BODY_DEADLINE = 30.0
WEBHOOK_SLOTS = 8
STATIC_SUFFIXES = {".html", ".css", ".js", ".svg", ".png", ".webp", ".ico", ".woff2", ".json"}
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; "
    "frame-ancestors 'none'; form-action 'self'"
)


SESSION_COOKIE = "awb_session"
BROWSER_HEADER = "X-Workboard-Browser"
IDENTITY_HEADER = "X-Workboard-Identity"
TOKEN_ID = re.compile(r"tok_[a-f0-9]{24}\Z")


def browser_authority(value: str, scheme: str) -> tuple[str, int, bool]:
    """Strict canonical host/port, never a forwarded scheme or authority."""
    if (not isinstance(value, str) or not value or len(value) > 512 or not value.isascii()
            or any(c.isspace() or ord(c) < 33 or ord(c) == 127 for c in value)
            or any(c in value for c in "/\\@?#%")):
        raise ValueError("invalid authority")
    u = urlsplit("//" + value)
    name = u.hostname
    port = u.port
    if not name or u.username is not None or u.password is not None or u.path or u.query or u.fragment:
        raise ValueError("invalid authority")
    try:
        addr = ipaddress.ip_address(name)
        host = f"[{addr.compressed}]" if addr.version == 6 else addr.compressed
        loopback = addr.is_loopback
    except ValueError:
        if (len(name) > 253 or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                                      for part in name.split("."))):
            raise ValueError("invalid hostname") from None
        host, loopback = name, name == "localhost"
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("invalid port")
    if value.lower() != host + (f":{port}" if port is not None else ""):
        raise ValueError("noncanonical authority")
    return host, port if port is not None else 443 if scheme == "https" else 80, loopback


def browser_origin_parts(value: str) -> tuple[str, tuple[str, int, bool]]:
    if (not isinstance(value, str) or not value or len(value) > 600 or not value.isascii()
            or any(c.isspace() or ord(c) < 33 or ord(c) == 127 for c in value)):
        raise ValueError("invalid origin")
    u = urlsplit(value)
    if (u.scheme not in {"http", "https"} or not value.startswith(u.scheme + "://")
            or not u.netloc or u.username is not None or u.password is not None
            or u.path or u.query or u.fragment or value != u.scheme + "://" + u.netloc):
        raise ValueError("invalid origin")
    return u.scheme, browser_authority(u.netloc, u.scheme)


def browser_cookie_header(secret: str | None, meta: dict | None, scheme: str) -> str:
    if secret is not None and not SESSION_RE.fullmatch(secret):
        raise ValueError("invalid browser session")
    result = f"{SESSION_COOKIE}={secret or ''}; Path=/api/v1/; HttpOnly; SameSite=Strict"
    if scheme == "https":
        result += "; Secure"
    if secret is None:
        result += "; Max-Age=0"
    elif meta and meta["persistent"]:
        seconds = max(0, min(SESSION_IDLE, int(meta["expires_at"]) - int(time.time())))
        result += f"; Max-Age={seconds}"
    return result


class WorkboardServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], db: str | Path, web_dir: str | Path):
        self.board = Board(str(db))
        self.auth = Auth(db)
        self.update = UpdateGate(self.board)
        self.web_dir = Path(web_dir).resolve()
        self.connections = threading.BoundedSemaphore(64)
        # Unauthenticated admitted webhook bodies may consume only a small
        # fraction of global sockets; ordinary traffic retains headroom.
        self.webhook_slots = threading.BoundedSemaphore(WEBHOOK_SLOTS)
        self.agent_condition = threading.Condition()
        self.agent_generation = 0
        self.agent_waiters: set[str] = set()
        # Bounded global pairing redemption budget; no IP address, code or
        # credential is retained in this ephemeral rate limiter.
        self.pairing_attempts: list[float] = []
        from .mcp_hosted import startup
        self.hosted_mcp = startup(self, address, db)
        super().__init__(address, Handler)

    def admit_pairing_attempt(self):
        # Caller holds update.lock, which serializes authenticated mutations.
        now = time.monotonic()
        self.pairing_attempts[:] = [at for at in self.pairing_attempts if now - at < 60]
        if len(self.pairing_attempts) >= 120:
            raise AuthError(429, "pairing redemption capacity reached; retry later")
        self.pairing_attempts.append(now)

    def signal_agent_change(self):
        with self.agent_condition:
            self.agent_generation += 1
            self.agent_condition.notify_all()

    def register_agent_wait(self, identity: str):
        with self.agent_condition:
            if identity in self.agent_waiters or len(self.agent_waiters) >= 8:
                raise AuthError(429, "agent wait capacity reached; retry with backoff")
            self.agent_waiters.add(identity)

    def unregister_agent_wait(self, identity: str):
        with self.agent_condition:
            self.agent_waiters.discard(identity)

    def serve_forever(self, poll_interval=0.5):
        self.update.start(self.shutdown)
        try:
            super().serve_forever(poll_interval)
        finally:
            self.update.stop()

    def process_request(self, request, client_address):
        if not self.connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.connections.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connections.release()


def unique_pairs(items: list[tuple[str, object]]) -> dict:
    obj = {}
    for key, value in items:
        if key in obj:
            raise ValueError(f"duplicate JSON key {key}")
        obj[key] = value
    return obj


def reject_constant(value: str):
    raise ValueError("nonfinite JSON value")


def validate_unicode(value):
    if isinstance(value, str):
        value.encode("utf-8", errors="strict")
    elif isinstance(value, dict):
        for k, v in value.items():
            validate_unicode(k)
            validate_unicode(v)
    elif isinstance(value, list):
        for item in value:
            validate_unicode(item)


class Handler(BaseHTTPRequestHandler):
    server: WorkboardServer
    server_version = "AgentWorkboard"
    sys_version = ""
    protocol_version = "HTTP/1.0"

    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def log_message(self, fmt, *args):
        # Do not log request paths/headers/bodies or bearer tokens.
        return

    def headers_common(self, content_type: str, length: int, *, auth_challenge: bool = False):
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        if auth_challenge:
            self.send_header("WWW-Authenticate", 'Bearer realm="agent-workboard"')

    def respond(self, status: int, data: dict, *, set_cookie: str | None = None):
        payload = json.dumps(scrub_oauth(data), ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        self._api_response_status = status
        self.send_response(status)
        self.headers_common("application/json; charset=utf-8", len(payload), auth_challenge=status == 401)
        if set_cookie is not None:
            self.send_header("Set-Cookie", set_cookie)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def fail(self, status: int, message: str):
        self.respond(status, {"error": message})

    def send_error(self, code, message=None, explain=None):
        # Include the same security headers even for parser errors/unsupported
        # methods. Do not echo malformed request-line or header contents.
        try:
            phrase = HTTPStatus(code).phrase
        except ValueError:
            phrase = "request error"
        self.fail(code, phrase)

    def read_body(self) -> dict:
        if self.headers.get("Transfer-Encoding"):
            raise AuthError(400, "Transfer-Encoding is not supported")
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) > 1:
            raise AuthError(400, "ambiguous Content-Length")
        raw_length = lengths[0] if lengths else "0"
        if not re.fullmatch(r"[0-9]{1,10}", raw_length):
            raise AuthError(400, "invalid Content-Length")
        length = int(raw_length)
        if length > MAX_BODY:
            raise AuthError(413, "request exceeds 1 MiB")
        if length == 0:
            return {}
        if len(self.headers.get_all("Content-Type", [])) != 1 or self.headers.get_content_type() != "application/json":
            raise AuthError(415, "Content-Type must be application/json")
        try:
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError("short body")
            obj = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_pairs, parse_constant=reject_constant)
            validate_unicode(obj)
        except (UnicodeError, ValueError, RecursionError):
            raise AuthError(400, "invalid JSON body") from None
        if not isinstance(obj, dict):
            raise AuthError(400, "JSON object required")
        if contains_oauth_secret(obj):
            raise AuthError(400,"OAuth credentials belong only in the connector authorization flow")
        return obj

    def request_origin(self):
        # No CORS. An Origin, when supplied, must match the request authority.
        # Explicit bearer clients without Origin retain their original contract.
        origins = self.headers.get_all("Origin", [])
        hosts = self.headers.get_all("Host", [])
        if len(origins) > 1 or len(hosts) > 1:
            raise AuthError(400, "ambiguous origin or host")
        if origins:
            try:
                scheme, authority = browser_origin_parts(origins[0])
                if not hosts or browser_authority(hosts[0], scheme) != authority:
                    raise ValueError()
            except ValueError:
                raise AuthError(403, "cross-origin browser requests are disabled") from None

    def browser_origin(self) -> str:
        # A cookie is an ambient browser credential. Require an exact Origin
        # and a non-simple custom header on every browser-auth mutation or
        # session endpoint, including login (which prevents login CSRF).
        origins = self.headers.get_all("Origin", [])
        hosts = self.headers.get_all("Host", [])
        marker = self.headers.get_all(BROWSER_HEADER, [])
        if len(origins) != 1 or len(hosts) != 1 or marker != ["1"]:
            raise AuthError(403, "same-origin browser authorization required")
        try:
            scheme, authority = browser_origin_parts(origins[0])
            if browser_authority(hosts[0], scheme) != authority:
                raise ValueError()
            configured = os.getenv("BOARD_BROWSER_ORIGIN")
            if configured and browser_origin_parts(configured) != (scheme, authority):
                raise ValueError()
            # Plaintext browser mode is restricted to the exact externally
            # loopback authority. A local Docker port or reverse proxy can
            # reach the backend through a non-loopback peer; the actual
            # browser cannot forge its Origin/Host to a remote HTTP origin.
            # Do not infer the browser scheme from X-Forwarded-* headers.
            if scheme == "http" and not authority[2]:
                raise ValueError()
        except ValueError:
            raise AuthError(403, "browser sign-in requires HTTPS or an approved loopback origin") from None
        return scheme

    def authorization_header(self) -> str | None:
        headers = self.headers.get_all("Authorization", [])
        if len(headers) > 1:
            raise AuthError(401, "ambiguous authorization")
        return headers[0] if headers else None

    def session_cookie(self) -> str | None:
        headers = self.headers.get_all("Cookie", [])
        if len(headers) > 1 or (headers and len(headers[0]) > 8192):
            raise AuthError(400, "ambiguous browser cookie")
        values = []
        if headers:
            for pair in headers[0].split(";"):
                name, sep, value = pair.strip().partition("=")
                if name.strip() == SESSION_COOKIE:
                    if not sep or name != SESSION_COOKIE:
                        raise AuthError(400, "invalid browser cookie")
                    values.append(value)
        if len(values) > 1:
            raise AuthError(400, "ambiguous browser cookie")
        return values[0] if values else None

    def identity_header(self) -> str | None:
        ids = self.headers.get_all(IDENTITY_HEADER, [])
        if len(ids) > 1 or (ids and not TOKEN_ID.fullmatch(ids[0])):
            raise AuthError(400, "invalid browser identity")
        return ids[0] if ids else None

    def parse_target(self) -> tuple[list[str], dict[str, list[str]]]:
        if len(self.path) > 8192:
            raise AuthError(414, "request target too long")
        try:
            parsed = urlsplit(self.path)
            if parsed.scheme or parsed.netloc or parsed.fragment or not parsed.path.startswith("/"):
                raise ValueError()
            if re.search(r"%(?![0-9a-fA-F]{2})|%2f|%5c|%00", parsed.path, re.I):
                raise ValueError()
            path = unquote(parsed.path, errors="strict")
            if "\\" in path or any(ord(c) < 32 or ord(c) == 127 for c in path):
                raise ValueError()
            parts = path.split("/")[1:]
            if parts and not parts[-1]:
                parts.pop()
            if any(not p or p in {".", ".."} or any(ch in p for ch in ':<>|?*"') or p.endswith((".", " ")) for p in parts):
                raise ValueError()
            query = parse_qs(parsed.query, max_num_fields=64, keep_blank_values=False, errors="strict")
        except (ValueError, UnicodeError):
            raise AuthError(400, "invalid request target") from None
        return parts, query

    def static(self, parts: list[str]):
        if self.command not in {"GET", "HEAD"}:
            raise AuthError(405, "method not allowed")
        if parts in (["oauth.html"],["oauth.js"]):
            raise AuthError(404,"Not found")
        base = self.server.web_dir
        target = (base.joinpath(*(parts or ["index.html"]))).resolve()
        if (not target.is_relative_to(base) or any(p.startswith(".") for p in parts)
                or target.suffix.lower() not in STATIC_SUFFIXES or not target.is_file()):
            raise AuthError(404, "not found")
        # No directory listings and no serving from the data/repository root.
        payload = target.read_bytes()
        content = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if target.suffix.lower() == ".js":
            content = "text/javascript"
        if content.startswith("text/") or content == "application/json":
            content += "; charset=utf-8"
        self.send_response(200)
        self.headers_common(content, len(payload))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def principal(self) -> tuple[dict, dict | None]:
        # Presence (even a malformed/empty bearer) wins over any cookie.
        authorization = self.authorization_header()
        if authorization is not None:
            return self.server.auth.authenticate(authorization), None
        principal, session = self.server.auth.authenticate_session(self.session_cookie())
        identity = self.identity_header()
        if self.command in {"POST", "PATCH", "DELETE"}:
            self.browser_origin()
            if identity != principal["id"]:
                raise AuthError(409, "browser identity changed; refresh before modifying the board")
        elif identity is not None and identity != principal["id"]:
            raise AuthError(409, "browser identity changed; refresh the current session")
        return principal, session

    def browser_session(self, action: str, query: dict, body: dict):
        if self.command != "POST":
            raise AuthError(405, "method not allowed")
        if query:
            raise AuthError(400, "browser session endpoints do not accept query parameters")
        scheme = self.browser_origin()
        authorization = self.authorization_header()
        secret = self.session_cookie()
        identity = self.identity_header()
        auth = self.server.auth
        if action == "login":
            if set(body) != {"remember"} or type(body["remember"]) is not bool:
                raise AuthError(400, "remember must be a boolean")
            new_secret, me, session = auth.issue_session(authorization, secret, body["remember"], identity)
            return self.respond(200, {"me": me, "session": session},
                                set_cookie=browser_cookie_header(new_secret, session, scheme))
        if authorization is not None:
            raise AuthError(400, "session management requires a browser cookie, not a bearer")
        if action == "logout":
            if body:
                raise AuthError(400, "logout accepts an empty JSON object")
            auth.logout_session(secret, identity)
            return self.respond(200, {"ok": True},
                                set_cookie=browser_cookie_header(None, None, scheme))
        if action == "renew":
            if set(body) not in (set(), {"remember"}) or ("remember" in body and type(body["remember"]) is not bool):
                raise AuthError(400, "renew accepts an optional boolean remember")
            me, session = auth.renew_session(secret, identity, body.get("remember"))
            return self.respond(200, {"me": me, "session": session},
                                set_cookie=browser_cookie_header(secret, session, scheme))
        raise AuthError(404, "route not found")

    def authorized(self, method: str, parts: list[str], query: dict, body: dict, principal: dict) -> tuple[int, dict]:
        auth, board = self.server.auth, self.server.board
        if parts == ["me"] and method == "GET":
            return 200, principal
        if parts == ["account", "profile"]:
            if query:
                raise AuthError(400, "profile does not accept query parameters")
            return 200, auth.profile(principal, method, body)
        if parts == ["update", "status"] and method == "GET":
            return 200, self.server.update.status(principal)
        if parts == ["update", "install"] and method == "POST":
            auth.require_admin(principal)
            return 202, self.server.update.install(principal, body)
        if parts == ["update", "cancel"] and method == "POST":
            auth.require_admin(principal)
            return 202, self.server.update.cancel(principal, body)
        if parts == ["version"] and method == "GET":
            from .version import get_version
            return 200, get_version(check=False)
        if parts == ["version", "check"] and method == "POST":
            if principal.get("role") not in {"admin", "owner"}:
                raise AuthError(403, "owner or administrator permission required")
            if query or set(body) - {"mode"} or body.get("mode", "manual") not in ("manual", "automatic"):
                raise AuthError(400, "version check accepts only manual or automatic mode")
            from .version import get_version
            # Empty POST remains the established explicit manual API. The
            # browser daily wake sends automatic mode to keep the shared TTL.
            return 200, get_version(check=True, manual=body.get("mode", "manual") == "manual")
        if parts == ["projects"]:
            if method == "GET":
                return 200, board.projects(principal)
            if method == "POST":
                auth.require_admin(principal)
                return 201, board.create_project(body, principal)
        if parts == ["tokens"]:
            auth.require_admin(principal)
            if method == "GET":
                return 200, auth.list_tokens()
            if method == "POST":
                role, project = body.get("role"), body.get("project")
                if role != "admin" and (not isinstance(project, str) or not board.has_project(project)):
                    raise AuthError(400, "existing project required for scoped token")
                return 201, auth.create_token(body.get("name"), role, project)
        if len(parts) == 2 and parts[0] == "tokens" and method == "DELETE":
            auth.require_admin(principal)
            return 200, auth.revoke(parts[1])
        if len(parts) >= 2 and parts[0] == "projects":
            project, tail = parts[1], parts[2:]
            if principal["role"] != "admin" and principal["project"] != project:
                raise AuthError(403, "token is not scoped to this project")
            if not board.has_project(project):
                raise AuthError(404, "project not found")
            if tail and tail[0] in ("members", "credentials", "pairings"):
                if query:
                    raise AuthError(400, "member control endpoints do not accept query parameters")
                if tail[0] == "members":
                    result = auth.project_members(project, tail[1:], method, body, principal)
                elif tail[0] == "credentials":
                    result = auth.project_credentials(project, tail[1:], method, body, principal)
                else:
                    result = auth.project_pairings(project, tail[1:], method, body, principal)
                return (201 if method == "POST" else 200), result
            if principal["role"] == "viewer" and method != "GET":
                raise AuthError(403, "viewer tokens are read-only")
            result = board.dispatch(method, project, tail, query, body, principal)
            status = 201 if method == "POST" and tail == ["tasks"] else 200
            return status, result
        raise AuthError(404, "route not found")

    def receive_github_webhook(self, parts: list[str], query: dict):
        from . import github_events
        if self.command != "POST" or len(parts) != 4 or parts[:2] != ["github", "webhook"]:
            raise AuthError(404, "Route not found")
        if query or self.path != "/api/v1/" + "/".join(parts):
            raise AuthError(400, "Webhook target must be canonical")
        self.close_connection=True
        if any(self.headers.get_all(k, []) for k in ("Cookie", "Origin", "Authorization", "Transfer-Encoding", "Content-Encoding", "Expect", "Trailer", "TE")):
            raise AuthError(400, "Webhook requires a direct unencoded signed delivery")
        lengths=self.headers.get_all("Content-Length",[])
        if len(lengths)!=1 or not re.fullmatch(r"[0-9]{1,10}",lengths[0]):
            raise AuthError(400,"Invalid webhook Content-Length")
        length=int(lengths[0])
        if length>MAX_BODY:
            raise AuthError(413,"Webhook body exceeds limit")
        if length==0 or len(self.headers.get_all("Content-Type",[]))!=1 or self.headers.get_content_type()!="application/json":
            raise AuthError(415,"Webhook requires a JSON body")
        github_events.validate_headers(self.headers)
        # Reject disabled/unknown mappings before consuming a body. This first
        # check is not authorization: the current mapping is loaded again
        # under the final mutation gate after the untrusted body has arrived.
        github_events.mapping(self.server.board,parts[2],parts[3])
        if not self.server.webhook_slots.acquire(blocking=False):
            raise AuthError(429,"Webhook intake capacity reached; retry later")
        try:
            deadline=time.monotonic()+WEBHOOK_BODY_DEADLINE
            raw=bytearray()
            try:
                while len(raw)<length:
                    remaining=deadline-time.monotonic()
                    if remaining<=0:
                        raise TimeoutError()
                    self.connection.settimeout(min(remaining,15.0))
                    # read1 performs at most one raw socket read, so a sender
                    # cannot reset the total deadline by trickling bytes.
                    chunk=self.rfile.read1(min(65536,length-len(raw)))
                    if not chunk:
                        raise AuthError(400,"Incomplete webhook body")
                    raw.extend(chunk)
                if time.monotonic()>=deadline:
                    raise TimeoutError()
            except TimeoutError:
                raise AuthError(408,"Webhook body deadline exceeded") from None
            finally:
                self.connection.settimeout(15)
            with self.server.update.lock:
                self.server.update.assert_admission("POST",parts)
                # Revalidate exact operator config at the authorization
                # linearization point. Removed/rotated mappings fail closed.
                repo=github_events.mapping(self.server.board,parts[2],parts[3])
                status,result=github_events.receive(self.server.board,parts[2],parts[3],repo,self.headers,bytes(raw))
            if result.get("accepted") and not result.get("replayed"):
                self.server.signal_agent_change()
            return self.respond(status,result)
        finally:
            self.server.webhook_slots.release()

    def handle_api(self, parts: list[str], query: dict):
        method = self.command
        if parts[:1] == ["github"]:
            return self.receive_github_webhook(parts, query)
        if method in {"GET", "HEAD"} and (self.headers.get("Transfer-Encoding") or self.headers.get("Content-Length", "0") != "0"):
            raise AuthError(400, "GET and HEAD requests must not carry a body")
        body = self.read_body() if method in {"POST", "PATCH", "DELETE"} else {}
        if method == "GET" and len(parts) == 4 and parts[0] == "projects" and parts[2:] == ["agent", "wait"]:
            return self.agent_wait(parts, query)
        if len(parts) == 4 and parts[0] == "projects" and parts[2:] == ["events", "wait"]:
            if method != "GET":
                raise AuthError(405, "event wait requires GET")
            # A private gateway may bypass its serialization lock only for
            # this exact, reviewed query-only route. Reject normalized aliases.
            if urlsplit(self.path).path != f"/api/v1/projects/{parts[1]}/events/wait":
                raise AuthError(404, "event wait requires the canonical route")
            return self.event_wait(parts, query)
        # Hold the gate across authentication, domain transactions (including
        # GET expiration/worker updates), replay receipts and the HTTP result.
        # The supervisor ACK can never overlap a user transaction.
        try:
            with self.server.update.lock:
                return self.handle_api_locked(parts, query, method, body)
        finally:
            preview = method == "POST" and len(parts) == 4 and parts[0] == "projects" and parts[2:] == ["workflows", "preview"]
            if not preview and method in {"POST", "PATCH", "DELETE"} and 200 <= getattr(self, "_api_response_status", 0) < 300:
                self.server.signal_agent_change()

    @staticmethod
    def _agent_drain(snapshot: dict, draining: bool) -> dict:
        result = {**snapshot, "draining": draining}
        if draining and result["state"] != "active":
            result.update(state="draining", next_task=None)
        return result

    def agent_wait(self, parts: list[str], query: dict):
        """Long poll without occupying the update gate or a DB transaction.

        A readonly marker/snapshot plus a condition notification on committed
        requests avoids repeated model calls, claim races and receipt churn.
        Clock-based expiry, revoked credentials and maintenance are rechecked
        at least every second, even without HTTP write notifications.
        """
        gate, board = self.server.update, self.server.board
        registered = None
        snapshot = None
        marker = None
        since = None
        deadline = None
        try:
            while True:
                # Take a generation snapshot BEFORE checking the board; a
                # commit racing between the snapshot and sleeping then wakes
                # us immediately. Never hold the condition while entering gate.
                with self.server.agent_condition:
                    generation = self.server.agent_generation
                if not gate.lock.acquire(timeout=1):
                    raise AuthError(503, "board busy; retry agent wait with backoff")
                try:
                    gate.assert_admission("GET", parts)
                    principal, _ = self.principal()
                    if principal["role"] not in {"admin", "owner", "agent"}:
                        raise AuthError(403, "agent permissions required")
                    if principal["role"] != "admin" and principal["project"] != parts[1]:
                        raise AuthError(403, "token is not scoped to this project")
                    if registered is None:
                        # Validate before reserving a wait slot; unauthenticated
                        # requests cannot consume the dedicated wait capacity.
                        board._agent_filters(query, waiting=True)
                        timeout = _number(query.get("timeout", ["10"])[0], "timeout", 0, 10)
                        since = _number(query["since"][0], "since", 0, 999999999999) if "since" in query else None
                        deadline = time.monotonic() + timeout
                        self.server.register_agent_wait(principal["id"])
                        registered = principal["id"]
                    elif principal["id"] != registered:
                        raise AuthError(409, "agent identity changed while waiting")
                    fresh, new_marker = board.agent_snapshot(parts[1], query, principal, waiting=True, previous=marker)
                    marker_changed = marker is not None and new_marker != marker
                    if fresh is not None:
                        snapshot, marker = fresh, new_marker
                    if since is None:
                        since = snapshot["cursor"]
                    if since > snapshot["cursor"]:
                        raise BoardError(400, "since exceeds the current project cursor")
                    result = self._agent_drain(snapshot, gate.claims_paused())
                    state = result["state"]
                    outcome = (state if state in {"ready", "active", "draining"} else
                               "changed" if snapshot["cursor"] != since or marker_changed else
                               "timeout" if time.monotonic() >= deadline else None)
                    if outcome:
                        result["outcome"] = outcome
                        return self.respond(200, result)
                finally:
                    gate.lock.release()
                with self.server.agent_condition:
                    self.server.agent_condition.wait_for(
                        lambda: self.server.agent_generation != generation,
                        timeout=max(0, min(1.0, deadline - time.monotonic())),
                    )
        finally:
            if registered is not None:
                self.server.unregister_agent_wait(registered)

    def event_wait(self, parts: list[str], query: dict):
        """Deterministic project event wait shares the agent wait capacity.

        Each iteration has a short auth/gate/read snapshot. No lock or
        SQL transaction survives sleeping; recheck revocation and maintenance
        at least every second, plus immediate committed-change notification.
        """
        from .collaboration import event_snapshot, feed_parameters
        gate, board = self.server.update, self.server.board
        registered = None
        deadline = None
        try:
            while True:
                with self.server.agent_condition:
                    generation = self.server.agent_generation
                if not gate.lock.acquire(timeout=1):
                    raise AuthError(503, "board busy; retry event wait with backoff")
                try:
                    gate.assert_admission("GET", parts)
                    principal, _ = self.principal()
                    if principal["role"] not in {"admin", "owner", "agent", "viewer"}:
                        raise AuthError(403, "project permissions required")
                    if principal["role"] != "admin" and principal["project"] != parts[1]:
                        raise AuthError(403, "token is not scoped to this project")
                    if registered is not None and principal["id"] != registered:
                        raise AuthError(409, "event identity changed while waiting")
                    result = event_snapshot(board, parts[1], query, principal, waiting=True)
                    if registered is None:
                        _, _, timeout = feed_parameters(query, waiting=True)
                        deadline = time.monotonic() + timeout
                        self.server.register_agent_wait(principal["id"])
                        registered = principal["id"]
                    draining = gate.claims_paused()
                    outcome = ("draining" if draining else "events" if result["events"] else
                               "timeout" if time.monotonic() >= deadline else None)
                    if outcome:
                        result.update(outcome=outcome, draining=draining)
                        return self.respond(200, result)
                finally:
                    gate.lock.release()
                with self.server.agent_condition:
                    self.server.agent_condition.wait_for(
                        lambda: self.server.agent_generation != generation,
                        timeout=max(0, min(1.0, deadline - time.monotonic())),
                    )
        finally:
            if registered is not None:
                self.server.unregister_agent_wait(registered)

    def handle_api_locked(self, parts: list[str], query: dict, method: str, body: dict):
        gate = self.server.update
        if method in {"GET", "HEAD"} and parts == ["health"]:
            gate.assert_admission(method, parts)
            qid = gate.current_quiesce_id()
            return self.respond(200, {
                "status": "ok",
                "version": __version__,
                "setup_required": self.server.auth.setup_required(),
                "setup_allowed": len(os.getenv("BOARD_SETUP_TOKEN", "")) >= 16 and not gate.is_frozen(),
                "managed": gate.managed,
                "update_protocol": UPDATE_PROTOCOL if gate.managed else None,
                "maintenance": gate.is_frozen(),
                "quiesced": qid is not None,
                "quiesce_id": qid,
                "hosted_mcp": ({"resource":self.server.hosted_mcp.resource,"project":self.server.hosted_mcp.only_project} if self.server.hosted_mcp is not None else None),
            })
        if parts == ["setup"] and method == "POST":
            gate.assert_admission(method, parts)
            result = self.server.auth.network_setup(body.get("name", "owner"), body.get("setup_token"),
                                                     os.getenv("BOARD_SETUP_TOKEN"))
            return self.respond(201, result)
        # Maintenance is deliberately public via /health: reject frozen
        # domain routes even before auth, proving a candidate cannot admit
        # user traffic while the supervisor is verifying it. No data leaks.
        if gate.is_frozen():
            gate.assert_admission(method, parts)
        if len(parts) == 2 and parts[0] == "session" and parts[1] in {"login", "logout", "renew"}:
            gate.assert_admission(method, parts)
            return self.browser_session(parts[1], query, body)
        if parts == ["pairings", "redeem"]:
            gate.assert_admission(method, parts)
            if method != "POST" or query:
                raise AuthError(405, "pairing redemption requires POST without query parameters")
            # The one-time code is the entire authorization. Reject ambient
            # credentials, and never cache the plaintext issued child bearer.
            if self.authorization_header() is not None or self.session_cookie() is not None:
                raise AuthError(403, "redeem a pairing code from the local machine without a browser session or bearer")
            self.server.admit_pairing_attempt()
            return self.respond(201, self.server.auth.redeem_pairing(body))
        principal, browser_session = self.principal()
        gate.assert_admission(method, parts)
        if method == "HEAD":
            raise AuthError(405, "method not allowed")
        if parts == ["me"] and method == "GET" and browser_session is not None:
            return self.respond(200, {**principal, "session": browser_session})
        if method == "GET" and len(parts) == 4 and parts[0] == "projects" and parts[2:] == ["agent", "context"]:
            result, _ = self.server.board.agent_snapshot(parts[1], query, principal)
            return self.respond(200, self._agent_drain(result, gate.claims_paused()))
        if method == "GET" and parts[:1] == ["projects"] and (
            (len(parts) == 3 and parts[2] == "routing") or (len(parts) == 4 and parts[2] == "runners")
        ):
            return self.respond(200, self.server.board.runner_snapshot(parts[1], parts[2:], query, principal))
        runner_report = method == "POST" and parts[:1] == ["projects"] and (
            (len(parts) == 4 and parts[2:] == ["runners", "register"]) or
            (len(parts) == 5 and parts[2] == "runners" and parts[4] in ("heartbeat", "sharing-consent"))
        )
        oversight_report = (len(parts) == 5 and parts[0] == "projects" and parts[2] == "oversight"
                            and ((method == "PATCH" and parts[3] == "capabilities")
                                 or (method == "POST" and parts[3] in ("usage", "evidence", "execution"))))
        if (runner_report or oversight_report) and browser_session is not None:
            raise AuthError(403, "Local runner reporting requires an explicit scoped bearer")
        # Avoid allocating durable replay slots for unauthorised scopes.
        if parts[:1] == ["projects"] and len(parts) >= 2:
            if principal["role"] != "admin" and principal["project"] != parts[1]:
                raise AuthError(403, "token is not scoped to this project")
        self_security = parts == ["account", "profile"] or (
            method == "DELETE" and len(parts) == 4 and parts[0] == "projects" and parts[2] == "credentials"
            and principal.get("credential_kind") == "human"
        )
        if method in {"POST", "PATCH", "DELETE"} and principal["role"] == "viewer" and not self_security:
            raise AuthError(403, "viewer tokens are read-only")
        # Stable replay fence for mutations. Token secrets and setup responses
        # are intentionally never persisted in the replay table.
        keys = self.headers.get_all("Idempotency-Key", [])
        if len(keys) > 1:
            raise AuthError(400, "ambiguous Idempotency-Key")
        oversight_route=len(parts)>=3 and parts[0]=="projects" and parts[2]=="oversight"
        oversight_receipts=()
        if oversight_route and (keys or method in ("POST","PATCH")):
            # Reject secret-shaped metadata and keys before any durable replay
            # reservation. Domain repeats the check in its own transaction;
            # this preflight is query-only under the existing update gate.
            from . import oversight
            conn=self.server.board._connect()
            try:
                conn.execute("PRAGMA query_only=ON")
                conn.execute("BEGIN")
                oversight_receipts=oversight.validate_metadata(conn,parts[3:],method,body,keys)
            finally:
                conn.close()
        # Register is idempotent by unique scoped credential; heartbeat
        # coalesces one row. Never fill durable mutation fences with presence.
        auth_control = len(parts) >= 3 and parts[0] == "projects" and parts[2] in ("members", "credentials", "pairings")
        # Member invites/pairing creation return one-time secrets; workflow
        # preview is genuinely read-only. Neither allocates replay receipts.
        workflow_preview = method == "POST" and len(parts) == 4 and parts[0] == "projects" and parts[2:] == ["workflows", "preview"]
        # Task messages have a stronger same-transaction message_key receipt.
        # Do not create a second generic request fence that could get stuck
        # on a lost response after the message committed.
        task_message = method == "POST" and len(parts) == 5 and parts[0] == "projects" and parts[2] == "tasks" and parts[4] == "messages"
        # Overview mutations have their own bounded, project-scoped record IDs.
        overview_route = len(parts)>=3 and parts[0]=="projects" and parts[2]=="overview"
        key = keys[0] if keys and not runner_report and not oversight_report and not auth_control and not workflow_preview and not task_message and not overview_route and method in {"POST", "PATCH", "DELETE"} and parts[:1] == ["projects"] else None
        agent_action = method == "POST" and len(parts) == 4 and parts[0] == "projects" and parts[2:] in (
            ["agent", "claim"], ["agent", "renew"],
        )
        if agent_action and key is None:
            raise AuthError(400, "Idempotency-Key required for agent mutations")
        claim_action = method == "POST" and parts[:1] == ["projects"] and (
            (len(parts) == 4 and parts[2:] in (["agent", "claim"], ["tasks", "claim-next"])) or
            (len(parts) == 5 and parts[2] == "tasks" and parts[4] == "claim")
        )
        if key is not None:
            # Independent review is an explicit new mutation boundary: do
            # not let a mistaken credential or lease receipt become durable
            # replay metadata before the domain's note/identity checks.
            from . import independent_review
            if len(parts) >= 3 and parts[0] == "projects" and independent_review.is_route(parts[2:]):
                conn = self.server.board._connect()
                try:
                    conn.execute("PRAGMA query_only=ON")
                    conn.execute("BEGIN")
                    independent_review.validate_replay_key(conn, key)
                finally:
                    conn.close()
            fingerprint = hashlib.sha256(json.dumps([method, parts, query, body], ensure_ascii=False,
                                                      sort_keys=True, separators=(",", ":"),
                                                      allow_nan=False).encode("utf-8")).hexdigest()
            cached = self.server.auth.reserve_request(principal["id"], key, fingerprint)
            if cached:
                if (agent_action or claim_action) and cached[0] == 200:
                    # Historical claims cannot bypass a current receipt fence.
                    # Existing exact active work is not a new dispatch: policy
                    # changes/disable must not erase or strand that receipt.
                    data = cached[1]
                    if claim_action and data.get("task"):
                        self.server.board.validate_active_receipt(parts[1], data["task"]["id"], data["lease_id"],
                                                                  principal, body.get("runner_id"))
                    elif agent_action and parts[3] == "renew":
                        self.server.board.validate_active_receipt(parts[1], body["id"], body["lease_id"],
                                                                  principal, body.get("runner_id"))
                if oversight_route:
                    # Historical pre-hardening cached payloads are subject
                    # to the same current visible metadata projection.
                    from . import oversight
                    return self.respond(cached[0],oversight.public_value(cached[1],oversight_receipts))
                return self.respond(*cached)
        try:
            status, data = self.authorized(method, parts, query, body, principal)
        except (AuthError, BoardError) as exc:
            status, data = exc.status, {"error": str(exc)}
        if key is not None:
            self.server.auth.complete_request(principal["id"], key, status, data)
        return self.respond(status, data)

    def dispatch(self):
        try:
            parts, query = self.parse_target()
            if (parts[:1] == [".well-known"] or
                    parts[:3] in (["api", "v1", "oauth"], ["api", "v1", "mcp"])):
                if self.server.hosted_mcp is None:
                    raise AuthError(404,"Not found")
                return self.server.hosted_mcp.handle(self, parts, query)
            if parts == ["health"]:
                return self.handle_api(parts, query)
            if parts[:2] == ["api", "v1"]:
                self.request_origin()
                return self.handle_api(parts[2:], query)
            if parts[:1] == ["api"]:
                raise AuthError(404, "API route not found")
            return self.static(parts)
        except (AuthError, BoardError) as exc:
            try:
                return self.fail(exc.status, str(exc))
            except (ConnectionError, TimeoutError):
                # A disconnected partial-body client must not print socket
                # addresses or traceback/path details to server logs.
                return
        except (ConnectionError, TimeoutError):
            return
        except Exception as exc:
            # A fenced mutation may have succeeded before an unexpected error.
            # Do not return stack traces, database paths, or request contents.
            print(f"Unhandled request error: {type(exc).__name__}", file=sys.stderr)
            return self.fail(500, "internal error; inspect current state before retrying")

    do_GET = dispatch
    do_HEAD = dispatch
    do_POST = dispatch
    do_PATCH = dispatch
    do_DELETE = dispatch

    def do_OPTIONS(self):
        self.fail(405, "cross-origin requests are disabled")
