"""CLI transport tests with a synthetic loopback HTTP server; never use production."""
import json
import os
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import boardctl

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "fixture-agent-token-not-a-real-credential"
LEASE = "fixture-lease-not-a-real-receipt"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def send_json(self, status, value, headers=None):
        data = json.dumps(value).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def perform(self):
        amount = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(amount)) if amount else None
        parsed = urlsplit(self.path)
        self.server.observed.append((self.command, parsed.path, parse_qs(parsed.query),
                                     self.headers.get("Authorization"),
                                     self.headers.get("Idempotency-Key"), body))
        p = parsed.path
        if p == "/api/v1/health":
            self.send_json(200, {"ok": True})
        elif p == "/api/v1/me":
            self.send_json(200, {"name": "fixture", "role": "agent", "project": "demo"})
        elif p.endswith("/stats"):
            self.send_json(200, {"total": 1})
        elif p.endswith("/tasks"):
            self.send_json(200, {"tasks": [{
                "id": "T-1", "title": "Synthetic", "description": "LONG BRIEF",
                "status": "ready", "priority": "P1", "claimable": True, "touches": ["src/a.py"]
            }], "total": 1})
        elif p.endswith("/claim-next"):
            self.send_json(200, {"task": {"id": "T-1"}, "lease_id": LEASE, "lease_expires": "future"})
        elif p.endswith("/heartbeat"):
            self.send_json(409, {"error": "Conflicting fixture " + TOKEN + " " + LEASE})
        elif p == "/api/v1/redirect":
            self.send_json(302, {"error": "redirect"}, {"Location": self.server.target_url})
        else:
            self.send_json(404, {"error": "Unknown test route"})

    do_GET = perform
    do_POST = perform


class CliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.server.observed = []
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        # Cross-origin redirect: a second loopback server must receive zero requests.
        cls.target = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.target.observed = []
        cls.server.target_url = f"http://127.0.0.1:{cls.target.server_address[1]}/sink"
        for server in (cls.server, cls.target):
            threading.Thread(target=server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        for server in (cls.server, cls.target):
            server.shutdown()
            server.server_close()

    def setUp(self):
        self.server.observed.clear()
        self.target.observed.clear()

    def cli(self, *args, token=TOKEN, **kwargs):
        env = os.environ.copy()
        env.update(BOARD_URL=self.url, BOARD_PROJECT="demo", BOARD_TOKEN=token)
        env.pop("BOARD_LEASE", None)
        return subprocess.run([sys.executable, "-B", str(ROOT / "boardctl.py"), *args],
                              env=env, cwd=ROOT, capture_output=True, text=True,
                              timeout=8, **kwargs)

    def test_offline_guide(self):
        p = self.cli("guide", token="")
        self.assertEqual(p.returncode, 0)
        self.assertIn("claim", json.loads(p.stdout))
        self.assertEqual(self.server.observed, [])

    def test_public_health_never_sends_token(self):
        p = self.cli("health")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.server.observed[-1][3], None)

    def test_doctor(self):
        p = self.cli("doctor")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["identity"]["role"], "agent")
        self.assertEqual([x[1] for x in self.server.observed],
                         ["/api/v1/health", "/api/v1/me", "/api/v1/projects/demo/stats"])

    def test_next_compact_and_claimable(self):
        p = self.cli("next", "--limit", "3")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("LONG BRIEF", p.stdout)
        request = self.server.observed[-1]
        self.assertEqual(request[2]["claimable"], ["true"])
        self.assertEqual(request[2]["status"], ["ready"])
        self.assertEqual(request[2]["limit"], ["3"])
        self.assertEqual(request[3], "Bearer " + TOKEN)
        self.assertTrue(json.loads(p.stdout)["tasks"][0]["claimable"])

    def test_include_blocked_and_full(self):
        p = self.cli("next", "--include-blocked", "--full")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("LONG BRIEF", p.stdout)
        self.assertNotIn("claimable", self.server.observed[-1][2])

    def test_claim_next_with_stable_request_id(self):
        p = self.cli("--request-id", "fixture-claim-1", "claim-next", "--lease-seconds", "900")
        self.assertEqual(p.returncode, 0, p.stderr)
        a = json.loads(p.stdout)
        self.assertEqual(a["lease_id"], LEASE)
        self.assertEqual(a["request_id"], "fixture-claim-1")
        request = self.server.observed[-1]
        self.assertEqual(request[0:2], ("POST", "/api/v1/projects/demo/tasks/claim-next"))
        self.assertEqual(request[4], "fixture-claim-1")
        self.assertEqual(request[5]["lease_seconds"], 900)

    def test_conflict_error_no_secret(self):
        p = self.cli("heartbeat", "T-1", "--lease", LEASE)
        self.assertEqual(p.returncode, 4)
        self.assertNotIn(TOKEN, p.stderr)
        self.assertNotIn(LEASE, p.stderr)
        error = json.loads(p.stderr)
        self.assertEqual(error["status"], 409)
        self.assertTrue(error["request_id"])

    def test_missing_lease_stops_locally(self):
        p = self.cli("heartbeat", "T-1")
        self.assertEqual(p.returncode, 2)
        self.assertEqual(self.server.observed, [])

    def test_redirect_never_forwards_auth(self):
        c = boardctl.Client(self.url, TOKEN, "demo")
        with self.assertRaises(boardctl.BoardError) as err:
            c.request("GET", "/redirect")
        self.assertEqual(err.exception.status, 302)
        self.assertIn("Redirect refused", str(err.exception))
        self.assertEqual(self.target.observed, [])

    def test_remote_plain_http_rejected(self):
        for url in ("http://example.test", "https://user:pass@example.test", "http://127.0.0.1:8765?x=y"):
            with self.subTest(url=url), self.assertRaises(boardctl.BoardError):
                boardctl.Client(url, TOKEN, "demo")

    def test_compact_task_preserves_false_and_no_fence(self):
        t = boardctl.compact_task({"id": "T-1", "claimable": False,
                                  "claim": {"worker": "worker", "lease_id": LEASE}})
        self.assertIs(t["claimable"], False)
        self.assertNotIn("lease_id", t["claim"])



class IntegratedCliSelectionTests(unittest.TestCase):
    def test_claim_next_filters_hold_revocation_and_empty(self):
        # Actual backend, isolated temporary database and synthetic credentials.
        import tempfile
        from board.http import WorkboardServer

        with tempfile.TemporaryDirectory(prefix="workboard-cli-selection-") as tmp:
            server = WorkboardServer(("127.0.0.1", 0), Path(tmp) / "board.sqlite3", ROOT / "web")
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            url = f"http://127.0.0.1:{server.server_address[1]}"
            admin = server.auth.init("integration-admin")["token"]

            def run(token, *args, expected=0, lease=None):
                env = os.environ.copy()
                env.update(BOARD_URL=url, BOARD_PROJECT="integration", BOARD_TOKEN=token)
                env.pop("BOARD_LEASE", None)
                if lease:
                    env["BOARD_LEASE"] = lease
                result = subprocess.run([sys.executable, "-B", str(ROOT / "boardctl.py"), *args],
                                        env=env, cwd=ROOT, capture_output=True, text=True, timeout=15)
                # stdout may contain newly issued credentials, so never include raw output.
                self.assertEqual(result.returncode, expected, f"CLI command failed: {args[0]}")
                return json.loads(result.stdout if expected == 0 else result.stderr)

            try:
                run(admin, "project-create", "integration", "Synthetic integration")
                worker = run(admin, "token-create", "integration-agent", "--role", "agent")
                token, token_id = worker["token"], worker["id"]
                parent = run(admin, "add", "Implement importer", "--priority", "P1",
                             "--feature", "import", "--touches", "src/import")["task"]["id"]
                dependent = run(admin, "add", "Use importer", "--priority", "P0",
                                "--feature", "import", "--depends-on", parent,
                                "--touches", "src/use.py")["task"]["id"]
                held = run(admin, "add", "Owner-held", "--priority", "P0", "--hold",
                           "--feature", "import")["task"]["id"]
                overlap = run(admin, "add", "Overlap", "--priority", "P2",
                              "--feature", "import", "--touches", "src/import/parser.py")["task"]["id"]
                candidates = run(token, "next")
                self.assertEqual({x["id"] for x in candidates["tasks"]}, {parent, overlap})
                all_ready = run(token, "next", "--include-blocked")
                self.assertEqual({x["id"] for x in all_ready["tasks"]}, {parent, dependent, held, overlap})
                claim = run(token, "--request-id", "integration-first-claim", "claim-next",
                            "--feature", "import", "--priority", "P1")
                self.assertEqual(claim["task"]["id"], parent)
                lease = claim["lease_id"]
                empty = run(token, "claim-next", "--feature", "import")
                self.assertIsNone(empty["task"])
                self.assertIsNone(empty["lease_id"])
                self.assertIsNone(empty["lease_expires"])
                self.assertEqual(run(token, "next")["total"], 0)

                run(token, "note", parent, "Synthetic reviewer notes")
                run(admin, "revoke", parent, "--note", "Synthetic stale worker recovery")
                run(token, "heartbeat", parent, expected=4, lease=lease)
                again = run(token, "claim-next", "--feature", "import", "--priority", "P1")
                self.assertEqual(again["task"]["id"], parent)
                self.assertNotEqual(again["lease_id"], lease)
                run(token, "submit", parent, "--summary", "Synthetic implementation", "--evidence",
                    "Synthetic proof", lease=again["lease_id"])
                run(admin, "approve", parent, "--note", "Synthetic acceptance")
                next_ids = {t["id"] for t in run(token, "next")["tasks"]}
                self.assertEqual(next_ids, {dependent, overlap})
                run(admin, "edit", held, "--unhold")
                self.assertEqual({t["id"] for t in run(token, "next")["tasks"]},
                                 {dependent, held, overlap})
                events = run(token, "events", "--since", "0", "--limit", "3")
                self.assertTrue(events["events"])
                run(admin, "token-revoke", str(token_id))
                run(token, "me", expected=5)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=3)


if __name__ == "__main__":
    unittest.main()

