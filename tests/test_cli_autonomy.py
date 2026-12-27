"""Autonomy CLI entrypoints, using only fake credentials and temporary boards."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from board.http import WorkboardServer

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "boardctl.py"


class AutonomyCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="workboard-autonomy-cli-")
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "board.sqlite3"
        self.server = WorkboardServer(("127.0.0.1", 0), self.db, ROOT / "web")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.admin = self.server.auth.init("synthetic-owner")["token"]
        self.cli(self.admin, "project-create", "demo", "Synthetic demo")
        self.cli(self.admin, "project-create", "other", "Other project")
        agent = self.cli(self.admin, "token-create", "synthetic-agent", "--role", "agent")
        self.worker, self.worker_id = agent["token"], agent["id"]
        self.viewer = self.cli(self.admin, "token-create", "synthetic-viewer", "--role", "viewer")["token"]

    def invoke(self, token, *args, lease=None, project="demo"):
        env = dict(os.environ, BOARD_URL=self.url, BOARD_PROJECT=project, BOARD_TOKEN=token,
                   PYTHONIOENCODING="utf-8")
        env.pop("BOARD_LEASE", None)
        if lease is not None:
            env["BOARD_LEASE"] = lease
        return subprocess.run([sys.executable, "-B", str(CLI), *args], env=env, cwd=ROOT,
                              capture_output=True, text=True, encoding="utf-8", timeout=25)

    def cli(self, token, *args, lease=None, project="demo", expected=0, raw=False):
        p = self.invoke(token, *args, lease=lease, project=project)
        self.assertEqual(p.returncode, expected, f"Unexpected exit for {args[0]}")
        payload = p.stdout if expected == 0 else p.stderr
        self.assertNotIn(token, payload) if token else None
        return payload if raw else json.loads(payload)

    def worker_fences(self):
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute("SELECT COUNT(*) FROM request_fences WHERE principal=?", (self.worker_id,)).fetchone()[0]

    def test_idle_wait_scope_offline_skill(self):
        skill = self.cli("", "skill", raw=True)
        self.assertEqual(skill, (ROOT / "skills/agent-workboard/SKILL.md").read_text(encoding="utf-8"))
        self.assertTrue(skill.startswith("---\nname: agent-workboard\n"))
        before = self.worker_fences()
        start = time.monotonic()
        idle = self.cli(self.worker, "wait-claim", "--wait-seconds", "1")
        self.assertGreaterEqual(time.monotonic() - start, .75)
        self.assertIsNone(idle["task"])
        self.assertEqual(idle["outcome"], "timeout")
        self.assertEqual(self.worker_fences(), before)
        self.cli(self.worker, "context", project="other", expected=5)
        self.cli(self.worker, "wait", "--timeout", "11", expected=2)
        self.cli(self.worker, "wait-claim", "--wait-seconds", "901", expected=2)

    def test_wait_wakes_on_new_eligible_work(self):
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.cli, self.worker, "wait-claim", "--wait-seconds", "6",
                                 "--feature", "arrival")
            # Leave enough time for the subprocess to enter a read-only wait.
            time.sleep(.5)
            self.assertEqual(self.worker_fences(), 0)
            task = self.cli(self.admin, "add", "Arrives during wait", "--feature", "arrival")["task"]["id"]
            receipt = future.result(timeout=12)
        self.assertEqual(receipt["task"]["id"], task)
        self.assertEqual(self.worker_fences(), 1)
        self.assertLess(time.monotonic() - started, 7.5)

    def test_compact_claim_resume_hooks_and_expiry(self):
        # A long synthetic brief/comment history produces a large full view.
        task_id = self.cli(self.admin, "add", "Synthetic importer", "--kind", "code",
                           "--description", "A precise observable acceptance criterion. " * 200,
                           "--touches", "src/importer.py")["task"]["id"]
        for n in range(8):
            self.cli(self.admin, "note", task_id, f"Historical note {n}: " + "Synthetic prior evidence. " * 100)
        full = self.cli(self.worker, "show", task_id, raw=True)
        small = self.cli(self.worker, "context", raw=True)
        self.assertLess(len(small), len(full) // 10)
        state = json.loads(small)
        self.assertEqual(state["state"], "ready")
        self.assertNotIn("lease_id", small)
        self.cli(self.viewer, "wait-claim", "--wait-seconds", "2", expected=5)
        claimed = self.cli(self.worker, "--request-id", "synthetic-claim", "wait-claim", "--wait-seconds", "2",
                           "--kind", "code")
        self.assertEqual(claimed["task"]["id"], task_id)
        lease = claimed["lease_id"]
        recovered = self.cli(self.worker, "--request-id", "synthetic-claim", "claim-compact", "--kind", "code")
        self.assertEqual(recovered["lease_id"], lease)
        active = self.cli(self.worker, "wait-claim", "--wait-seconds", "2")
        self.assertEqual(active["state"], "active")
        self.assertIsNone(active["task"])
        self.assertNotIn(lease, json.dumps(active))
        guard = self.cli(self.worker, "hook", "before-edit", task_id, lease=lease)
        self.assertEqual(guard["state"], "active")
        self.assertNotIn(lease, json.dumps(guard))
        self.cli(self.worker, "--request-id", "stale-guard", "hook", "before-edit", task_id,
                 lease=lease, expected=2)
        result = self.cli(self.worker, "lease-watch", task_id, "--lease-seconds", "9", "--interval", "1",
                          "--max-seconds", "2", lease=lease)
        self.assertEqual(result["state"], "watch-ended")
        self.assertTrue(result["stop_editing"])
        self.assertGreaterEqual(result["renewals"], 1)
        saved = self.cli(self.worker, "hook", "checkpoint", task_id,
                         "--note", "Synthetic intermediate progress", lease=lease)
        self.assertTrue(saved["checkpointed"])
        self.assertEqual(self.cli(self.worker, "show", task_id)["task"]["status"], "in_progress")
        pause = self.cli(self.worker, "--request-id", "synthetic-pause", "hook", "pause", task_id,
                         "--note", "Synthetic checkpoint", lease=lease)
        self.assertEqual(pause["state"], "ready")
        self.assertEqual(self.cli(self.worker, "show", task_id)["task"]["checkpoint"]["note"], "Synthetic checkpoint")
        self.cli(self.worker, "hook", "before-edit", task_id, lease=lease, expected=4)
        self.cli(self.worker, "--request-id", "synthetic-claim", "claim-compact", "--kind", "code", expected=4)
        new_lease = self.cli(self.worker, "claim-compact", "--lease-seconds", "1")["lease_id"]
        time.sleep(1.25)
        self.cli(self.worker, "lease-watch", task_id, "--lease-seconds", "9", "--interval", "1",
                 "--max-seconds", "2", lease=new_lease, expected=4)
        lease = self.cli(self.worker, "claim-compact")["lease_id"]
        submitted = self.cli(self.worker, "hook", "review", task_id, "--summary", "Synthetic actual result",
                             "--evidence", "Synthetic runner verified fixture", lease=lease)
        self.assertEqual(submitted["state"], "review")
        self.cli(self.worker, "approve", task_id, "--note", "No self approval", expected=5)
        self.assertEqual(self.cli(self.admin, "show", task_id)["task"]["status"], "review")


class FailClosedFixture(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def send_json(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.server.calls.append(("GET", self.path))
        self.send_json(200, {"cursor": 8, "state": "ready", "draining": False})

    def do_POST(self):
        self.server.calls.append(("POST", self.path))
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if self.path.endswith("/claim"):
            # Lost response after possible mutation: no second POST allowed.
            self.close_connection = True
            return
        if self.path.endswith("/checkpoint"):
            self.send_json(409, {"error": "Checkpoint rejected"})
            return
        self.send_json(503, {"error": "Board is draining"})


class FailClosedTransportTests(unittest.TestCase):
    def test_uncertain_claim_checkpoint_failure_and_drain(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), FailClosedFixture)
        server.calls = []
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        env = dict(os.environ, BOARD_URL=f"http://127.0.0.1:{server.server_address[1]}",
                   BOARD_TOKEN="fake-token-for-fixture", BOARD_PROJECT="demo", BOARD_LEASE="fake-lease")

        def run(*args):
            return subprocess.run([sys.executable, "-B", str(CLI), *args], env=env,
                                  capture_output=True, text=True, timeout=15)

        p = run("--request-id", "uncertain-claim", "wait-claim", "--wait-seconds", "2")
        self.assertEqual(p.returncode, 3)
        self.assertEqual(json.loads(p.stderr)["request_id"], "uncertain-claim")
        self.assertEqual(sum(m == "POST" for m, path in server.calls), 1)
        server.calls.clear()
        p = run("hook", "pause", "T-1", "--note", "fixture")
        self.assertEqual(p.returncode, 4)
        self.assertEqual(len(server.calls), 1)
        self.assertTrue(server.calls[0][1].endswith("/checkpoint"))
        server.calls.clear()
        p = run("lease-watch", "T-1", "--lease-seconds", "9", "--interval", "1", "--max-seconds", "5")
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(json.loads(p.stderr)["status"], 503)
        self.assertEqual(len(server.calls), 1)
        self.assertNotIn("fake-lease", p.stderr)


if __name__ == "__main__":
    unittest.main()
