"""Loopback-only authenticated Streamable HTTP MCP. No public listener or OAuth service."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import sys
import threading
import time
from pathlib import Path

if __package__ in (None, ""):
    root = Path(__file__).resolve().parents[1]
    sys.path[:] = [p for p in sys.path if Path(p or ".").resolve() != root / "board"]
    sys.path.insert(0, str(root))

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import boardctl
from board import mcp
from board.secret_guard import random_credential_payload

TOKEN = re.compile(r"awb_[A-Za-z0-9_-]{43}\Z")
SESSION = re.compile(r"[A-Za-z0-9_-]{43}\Z")
MAX_SESSIONS = 128
SESSION_SECONDS = 1800
MAX_CONNECTIONS = 8
SUPPORTED = [mcp.MODERN, *mcp.LEGACY]


def digest(value):
    return hashlib.sha256(value.encode("ascii")).hexdigest()


class HttpServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 16

    def __init__(self, port, url, project, *, allow_write=False):
        self.url = boardctl.safe_url(url)
        boardctl.identifier(project, "project")
        self.project = project
        self.allow_write = allow_write
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self.sessions = {}
        self.lock = threading.Lock()
        super().__init__(("127.0.0.1", port), Handler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = f"http://{self.host}"

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            # Reject overload without starting another worker or waiting for input.
            try:
                request.settimeout(0.1)
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\n"
                                b"Content-Length: 0\r\nRetry-After: 1\r\n\r\n")
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()

    def handle_error(self, request, address):
        # Never log potentially private request material.
        pass

    def prune(self):
        now = time.monotonic()
        for key in list(self.sessions):
            if self.sessions[key][3] <= now:
                del self.sessions[key]

    def start_session(self, token, version):
        with self.lock:
            self.prune()
            if len(self.sessions) >= MAX_SESSIONS:
                return None
            value = random_credential_payload()
            self.sessions[digest(value)] = (digest(token), version, False,
                                             time.monotonic() + SESSION_SECONDS)
            return value

    def session(self, value, token, *, initialize=False, delete=False):
        if not value or not SESSION.fullmatch(value):
            return None
        with self.lock:
            self.prune()
            key = digest(value)
            record = self.sessions.get(key)
            if not record or not secrets.compare_digest(record[0], digest(token)):
                return None
            if delete:
                del self.sessions[key]
            else:
                record = (record[0], record[1], record[2] or initialize,
                          time.monotonic() + SESSION_SECONDS)
                self.sessions[key] = record
            return record


def accepted(header, expected):
    for entry in header.split(","):
        parts = [p.strip() for p in entry.split(";")]
        if parts[0].lower() == expected:
            try:
                q = [float(p[2:]) for p in parts[1:] if p.startswith("q=")]
                if not q or (len(q) == 1 and 0 < q[0] <= 1):
                    return True
            except ValueError:
                pass
    return False


def decoded_name(value):
    if value.startswith("=?base64?") and value.endswith("?="):
        return base64.b64decode(value[9:-2], validate=True).decode("utf-8")
    if any(ord(c) < 32 or ord(c) > 126 for c in value) or value != value.strip():
        raise ValueError("invalid name header")
    return value


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "WorkboardMCP"
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(5)
        # Entire request duration budget prevents indefinite trickle headers.
        self.timer = threading.Timer(45, self.abort_socket)
        self.timer.daemon = True
        self.timer.start()

    def abort_socket(self):
        try:
            import socket
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def finish(self):
        self.timer.cancel()
        super().finish()

    def send_error(self, code, message=None, explain=None):
        # BaseHTTPRequestHandler includes malformed request text in its HTML
        # response by default. Never reflect potentially sensitive HTTP data.
        self.send(code)

    def log_message(self, fmt, *args):
        pass

    def send(self, code, body=None, headers=None):
        self.close_connection = True
        data = mcp.compact_json(body).encode("utf-8") if body is not None else b""
        self.send_response(code)
        self.send_header("Connection", "close")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if data:
            self.send_header("Content-Type", "application/json")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if data:
            self.wfile.write(data)

    def error(self, code, rpc=-32600, text="Invalid request", ident=None, data=None, headers=None):
        self.send(code, mcp.Server.error(ident, rpc, text, data), headers)

    def boundary(self):
        security = ("Host", "Origin", "Authorization", "Content-Length", "Content-Type",
                    "Accept", "MCP-Protocol-Version", "Mcp-Method", "Mcp-Name",
                    "Mcp-Session-Id", "Transfer-Encoding", "Content-Encoding", "Expect")
        if any(len(self.headers.get_all(k, [])) > 1 for k in security):
            self.error(400)
            return False
        if self.headers.get("Host") != self.server.host:
            self.error(403)
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin != self.server.origin:
            self.error(403)
            return False
        if self.path != "/mcp":
            self.error(404)
            return False
        if any(k in self.headers for k in ("Cookie", "Transfer-Encoding", "Content-Encoding", "Expect",
                                            "Forwarded", "X-Forwarded-Host", "X-Forwarded-For")):
            self.error(400)
            return False
        return True

    def handle_expect_100(self):
        self.error(417)
        return False

    def auth(self):
        value = self.headers.get("Authorization", "")
        token = value[7:] if value[:7].lower() == "bearer " else ""
        if not TOKEN.fullmatch(token):
            self.error(401, text="Scoped bearer required", headers={"WWW-Authenticate": "Bearer"})
            return None
        try:
            bridge = mcp.Bridge(boardctl.Client(self.server.url, token, self.server.project, timeout=8),
                                allow_write=self.server.allow_write)
            bridge.identity()
            return token, bridge
        except boardctl.BoardError as exc:
            status = 401 if exc.status == 401 else 403 if exc.status == 403 else 503
        except mcp.ToolFailure:
            status = 403
        self.error(status, text="Scoped board authorization unavailable",
                   headers={"WWW-Authenticate": "Bearer"} if status == 401 else None)
        return None

    def no_method(self):
        if self.boundary() and self.auth():
            self.error(405, headers={"Allow": "POST, DELETE"})

    do_GET = do_HEAD = do_OPTIONS = do_PUT = do_PATCH = no_method

    def do_DELETE(self):
        if not self.boundary():
            return
        auth = self.auth()
        if auth is None:
            return
        token, _ = auth
        if self.headers.get("MCP-Protocol-Version") not in mcp.LEGACY:
            self.error(405, headers={"Allow": "POST"})
            return
        if self.server.session(self.headers.get("Mcp-Session-Id"), token, delete=True) is None:
            self.error(404)
        else:
            self.send(204)

    def do_POST(self):
        if not self.boundary():
            return
        if self.headers.get("Content-Type", "").lower() not in ("application/json", "application/json; charset=utf-8"):
            self.error(415)
            return
        accept = self.headers.get("Accept", "")
        if not all(accepted(accept, t) for t in ("application/json", "text/event-stream")):
            self.error(406)
            return
        raw_length = self.headers.get("Content-Length", "")
        if not re.fullmatch(r"[0-9]{1,9}", raw_length):
            self.error(411)
            return
        length = int(raw_length)
        if length == 0 or length > mcp.MAX_LINE:
            self.error(413)
            return
        auth = self.auth()
        if auth is None:
            return
        token, bridge = auth
        try:
            raw = self.rfile.read(length)
            if len(raw) != length:
                self.error(400)
                return
            message = json.loads(raw.decode("utf-8"), object_pairs_hook=mcp.unique_object,
                                 parse_constant=mcp.reject_constant)
        except (ValueError, UnicodeError, RecursionError, OSError):
            self.error(400, -32700, "Parse error")
            return
        if (not isinstance(message, dict) or message.get("jsonrpc") != "2.0"
                or not isinstance(message.get("method"), str)):
            self.error(400)
            return
        ident = message.get("id")
        if "id" in message and (type(ident) not in (int, str)
                or isinstance(ident, str) and (len(ident) > 120 or mcp.CREDENTIAL.search(ident)
                                               or token in ident)):
            self.error(400)
            return
        method = message["method"]
        params = message.get("params", {})
        meta = params.get("_meta", {}) if isinstance(params, dict) else {}
        requested = meta.get("io.modelcontextprotocol/protocolVersion") if isinstance(meta, dict) else None
        version = self.headers.get("MCP-Protocol-Version")
        sid = self.headers.get("Mcp-Session-Id")
        dispatcher = mcp.Server(bridge)
        if method == "initialize":
            if requested is not None or sid is not None or version not in (None, *mcp.LEGACY):
                self.error(400, ident=ident)
                return
            response = dispatcher.dispatch(message)
            if response is None or "result" not in response:
                self.send(400, response)
                return
            session = self.server.start_session(token, dispatcher.legacy_version)
            if session is None:
                self.error(503, headers={"Retry-After": "30"})
                return
            self.send(200, response, {"Mcp-Session-Id": session})
            return
        if requested is not None or version == mcp.MODERN or method == "server/discover":
            if sid is not None:
                self.error(400, -32020, "Header mismatch", ident)
                return
            if not isinstance(requested, str) or not version or version != requested:
                self.error(400, -32020, "Header mismatch", ident)
                return
            if version != mcp.MODERN:
                self.error(400, -32022, "Unsupported protocol version", ident, {"supported": SUPPORTED})
                return
            if self.headers.get("Mcp-Method") != method:
                self.error(400, -32020, "Header mismatch", ident)
                return
            names = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}
            if method in names:
                try:
                    name = decoded_name(self.headers.get("Mcp-Name", ""))
                except (ValueError, UnicodeError):
                    name = None
                if not name or not isinstance(params, dict) or name != params.get(names[method]):
                    self.error(400, -32020, "Header mismatch", ident)
                    return
            elif "Mcp-Name" in self.headers:
                self.error(400, -32020, "Header mismatch", ident)
                return
        else:
            if version not in mcp.LEGACY:
                self.error(400, -32022, "Unsupported protocol version", ident, {"supported": SUPPORTED})
                return
            record = self.server.session(sid, token)
            if record is None:
                self.error(404, ident=ident)
                return
            if record[1] != version:
                self.error(400, ident=ident)
                return
            dispatcher.legacy_version, dispatcher.legacy_initialized = record[1:3]
            if method == "notifications/initialized" and "id" not in message and isinstance(params, dict):
                self.server.session(sid, token, initialize=True)
                self.send(202)
                return
        # Notifications cannot trigger writes. No subscriptions or SSE.
        response = dispatcher.dispatch(message)
        if response is None:
            self.send(202)
            return
        code = response.get("error", {}).get("code")
        status = 404 if version == mcp.MODERN and code == -32601 else 400 if code in (-32022, -32020) else 200
        self.send(status, response)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--url", default=os.environ.get("BOARD_URL", boardctl.DEFAULT_URL))
    p.add_argument("--project", default=os.environ.get("BOARD_PROJECT"), required=not bool(os.environ.get("BOARD_PROJECT")))
    p.add_argument("--port", type=int, default=8766)
    p.add_argument("--allow-write", action="store_true")
    args = p.parse_args(argv)
    try:
        # No process-wide token or lease can be inherited for authentication.
        server = HttpServer(args.port, args.url, args.project, allow_write=args.allow_write)
        with server:
            print(f"Loopback MCP: {server.origin}/mcp", file=sys.stderr, flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, boardctl.BoardError):
        print("HTTP MCP startup failed; check trusted local URL, project, and port.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
