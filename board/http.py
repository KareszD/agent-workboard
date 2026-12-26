"""Small, authenticated, same-origin HTTP API and static UI server."""
from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http import HTTPStatus
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from . import __version__
from .auth import Auth, AuthError
from .domain import Board, BoardError
from .maintenance import UpdateGate, PROTOCOL as UPDATE_PROTOCOL

MAX_BODY = 1024 * 1024
STATIC_SUFFIXES = {".html", ".css", ".js", ".svg", ".png", ".webp", ".ico", ".woff2", ".json"}
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "font-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; "
    "frame-ancestors 'none'; form-action 'self'"
)


class WorkboardServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], db: str | Path, web_dir: str | Path):
        self.board = Board(str(db))
        self.auth = Auth(db)
        self.update = UpdateGate(self.board)
        self.web_dir = Path(web_dir).resolve()
        self.connections = threading.BoundedSemaphore(64)
        super().__init__(address, Handler)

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

    def respond(self, status: int, data: dict):
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.headers_common("application/json; charset=utf-8", len(payload), auth_challenge=status == 401)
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
        return obj

    def request_origin(self):
        # No cookie auth or CORS. Browser writes must come from this same
        # authority; scheme can be HTTPS when behind a TLS reverse proxy.
        origins = self.headers.get_all("Origin", [])
        hosts = self.headers.get_all("Host", [])
        if len(origins) > 1 or len(hosts) > 1:
            raise AuthError(400, "ambiguous origin or host")
        if origins:
            try:
                origin = urlsplit(origins[0])
            except ValueError:
                raise AuthError(403, "cross-origin browser requests are disabled") from None
            if (not hosts or origin.scheme not in {"http", "https"} or origin.netloc.lower() != hosts[0].lower()
                    or origin.username is not None or origin.password is not None or origin.path
                    or origin.query or origin.fragment):
                raise AuthError(403, "cross-origin browser requests are disabled")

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

    def principal(self):
        headers = self.headers.get_all("Authorization", [])
        if len(headers) > 1:
            raise AuthError(401, "ambiguous authorization")
        return self.server.auth.authenticate(headers[0] if headers else None)

    def authorized(self, method: str, parts: list[str], query: dict, body: dict, principal: dict) -> tuple[int, dict]:
        auth, board = self.server.auth, self.server.board
        if parts == ["me"] and method == "GET":
            return 200, principal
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
            from .version import get_version
            return 200, get_version(check=True)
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
            if principal["role"] == "viewer" and method != "GET":
                raise AuthError(403, "viewer tokens are read-only")
            result = board.dispatch(method, project, tail, query, body, principal)
            status = 201 if method == "POST" and tail == ["tasks"] else 200
            return status, result
        raise AuthError(404, "route not found")

    def handle_api(self, parts: list[str], query: dict):
        method = self.command
        if method in {"GET", "HEAD"} and (self.headers.get("Transfer-Encoding") or self.headers.get("Content-Length", "0") != "0"):
            raise AuthError(400, "GET and HEAD requests must not carry a body")
        body = self.read_body() if method in {"POST", "PATCH", "DELETE"} else {}
        # Hold the gate across authentication, domain transactions (including
        # GET expiration/worker updates), replay receipts and the HTTP result.
        # The supervisor ACK can never overlap a user transaction.
        with self.server.update.lock:
            return self.handle_api_locked(parts, query, method, body)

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
        principal = self.principal()
        gate.assert_admission(method, parts)
        if method == "HEAD":
            raise AuthError(405, "method not allowed")
        # Avoid allocating durable replay slots for unauthorised scopes.
        if parts[:1] == ["projects"] and len(parts) >= 2:
            if principal["role"] != "admin" and principal["project"] != parts[1]:
                raise AuthError(403, "token is not scoped to this project")
        if method in {"POST", "PATCH", "DELETE"} and principal["role"] == "viewer":
            raise AuthError(403, "viewer tokens are read-only")
        # Stable replay fence for mutations. Token secrets and setup responses
        # are intentionally never persisted in the replay table.
        keys = self.headers.get_all("Idempotency-Key", [])
        if len(keys) > 1:
            raise AuthError(400, "ambiguous Idempotency-Key")
        key = keys[0] if keys and method in {"POST", "PATCH", "DELETE"} and parts[:1] == ["projects"] else None
        if key is not None:
            fingerprint = hashlib.sha256(json.dumps([method, parts, query, body], ensure_ascii=False,
                                                      sort_keys=True, separators=(",", ":"),
                                                      allow_nan=False).encode("utf-8")).hexdigest()
            cached = self.server.auth.reserve_request(principal["id"], key, fingerprint)
            if cached:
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
            if parts == ["health"]:
                return self.handle_api(parts, query)
            if parts[:2] == ["api", "v1"]:
                self.request_origin()
                return self.handle_api(parts[2:], query)
            if parts[:1] == ["api"]:
                raise AuthError(404, "API route not found")
            return self.static(parts)
        except (AuthError, BoardError) as exc:
            return self.fail(exc.status, str(exc))
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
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
