"""Scoped local runner CLI, real disposable board; no actual providers or remote launch."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import boardctl
from board import runnerclient
from board.http import WorkboardServer

ROOT = Path(__file__).resolve().parents[1]


class RunnerClientTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="workboard-runner-client-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "board.sqlite3"
        self.server = WorkboardServer(("127.0.0.1", 0), self.db, ROOT / "web")
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.admin = self.server.auth.init("fixture-owner")["token"]
        self.a = boardctl.Client(self.url, self.admin, "demo")
        self.a.request("POST", "/projects", {"id": "demo", "name": "Synthetic"})
        self.first = self.issue("fixture-agent-a")
        self.second = self.issue("fixture-agent-b")
        self.manual = self.issue("fixture-manual")

    def issue(self, name):
        return self.a.request("POST", "/tokens", {"name": name, "role": "agent", "project": "demo"})[0]

    def cli(self, token, *args, expected=0, lease=None):
        env = dict(os.environ, BOARD_URL=self.url, BOARD_PROJECT="demo", BOARD_TOKEN=token,
                   PYTHONIOENCODING="utf-8")
        env.pop("BOARD_LEASE", None)
        if lease:
            env["BOARD_LEASE"] = lease
        p = subprocess.run([sys.executable, "-B", str(ROOT / "boardctl.py"), *args], env=env,
                           capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(p.returncode, expected, f"Unexpected CLI exit: {args[:2]}")
        payload = p.stdout if expected == 0 else p.stderr
        self.assertNotIn(token, payload)
        return json.loads(payload)

    def enroll(self, credential, state, label, kind="cli", extra=()):
        return self.cli(credential["token"], "runner", "register", "--state", str(state),
                        "--kind", kind, "--label", label, "--participate", *extra)

    def approve(self, rid, enabled=True):
        self.a.request("PATCH", "/projects/demo/runners/" + rid, {"enabled": enabled})

    def route(self, mode, rid=None):
        self.a.request("PATCH", "/projects/demo/routing", {"mode": mode, "runner_id": rid})

    def add(self):
        return self.a.request("POST", "/projects/demo/tasks", {"title": "Synthetic task",
                       "touches": ["src/a.py"]})[0]["task"]["id"]

    def show(self, task):
        return self.a.request("GET", "/projects/demo/tasks/" + task)[0]["task"]

    def fences(self, principal):
        with closing(sqlite3.connect(self.db)) as db:
            return db.execute("SELECT COUNT(*) FROM request_fences WHERE principal=?", (principal,)).fetchone()[0]

    def test_scoped_pinned_routing_and_terminal_release(self):
        sa, sb = self.root / "a.json", self.root / "b.json"
        ar = self.enroll(self.first, sa, "Fixture A")
        br = self.enroll(self.second, sb, "Fixture B")
        a, b = ar["runner"]["id"], br["runner"]["id"]
        self.assertNotEqual(a, b)
        self.assertFalse(ar["runner"]["enabled"])
        task = self.add()
        self.cli(self.first["token"], "--runner-state", str(sa), "claim-compact", expected=4)
        self.approve(a)
        self.approve(b)
        self.route("pinned", a)
        self.assertIsNone(self.cli(self.second["token"], "--runner-state", str(sb), "claim-compact")["task"])
        self.assertIsNone(self.cli(self.manual["token"], "claim-next")["task"])
        self.cli(self.first["token"], "claim-next", expected=4)
        claimed = self.cli(self.first["token"], "--runner-state", str(sa), "wait-claim", "--wait-seconds", "2")
        self.assertEqual(claimed["task"]["id"], task)
        self.assertEqual(claimed["runner_id"], a)
        lease = claimed["lease_id"]
        self.approve(a, False)
        self.assertEqual(self.cli(self.first["token"], "--runner-state", str(sa), "hook", "before-edit", task,
                 lease=lease)["state"], "active")
        self.cli(self.first["token"], "hook", "pause", task, "--note", "No runner fence", lease=lease, expected=4)
        parked = self.cli(self.first["token"], "--runner-state", str(sa), "hook", "pause", task,
                          "--note", "Synthetic stopped worker", "--status", "blocked", lease=lease)
        self.assertEqual(parked["state"], "blocked")
        self.assertEqual(self.show(task)["status"], "blocked")

    def test_registration_heartbeat_no_fences_and_duplicate_state(self):
        state = self.root / "a.json"
        first = self.enroll(self.first, state, "Fixture A")
        rid = first["runner"]["id"]
        self.assertEqual(self.fences(self.first["id"]), 0)
        self.cli(self.first["token"], "runner", "register", "--state", str(self.root / "duplicate.json"),
                 "--kind", "cli", "--label", "Fixture A", "--participate", expected=4)
        self.cli(self.second["token"], "runner", "status", "--state", str(state), expected=5)
        watched = self.cli(self.first["token"], "runner", "watch", "--state", str(state),
                           "--interval", "1", "--max-seconds", "1")
        self.assertGreaterEqual(watched["heartbeats"], 1)
        self.assertEqual(watched["runner"]["id"], rid)
        self.assertEqual(self.fences(self.first["id"]), 0)
        self.cli(self.first["token"], "runner", "disable", "--state", str(state))
        status = self.cli(self.first["token"], "runner", "status", "--state", str(state))
        self.assertFalse(status["local"]["participating"])
        self.assertFalse(status["runner"]["reported_ready"])
        self.assertNotIn(self.first["token"], state.read_text())
        self.assertEqual(self.fences(self.first["id"]), 0)

    def test_registration_lost_response_reuses_identity(self):
        c = boardctl.Client(self.url, self.first["token"], "demo")
        path = self.root / "lost.json"
        args = boardctl.parser().parse_args(["runner", "register", "--state", str(path),
                   "--kind", "cli", "--label", "Fixture Lost", "--participate"])
        original = c.request
        def lose(method, route, *a, **k):
            result = original(method, route, *a, **k)
            if method == "POST" and route.endswith("/register"):
                raise boardctl.BoardError("Synthetic lost registration", exit_code=3)
            return result
        with patch.object(c, "request", lose):
            with self.assertRaises(boardctl.BoardError):
                runnerclient.execute(args, c)
        self.assertNotIn("runner_id", json.loads(path.read_text()))
        recovered = runnerclient.execute(args, c)["runner"]["id"]
        routing = self.a.request("GET", "/projects/demo/routing")[0]
        self.assertEqual([r["id"] for r in routing["runners"]], [recovered])
        self.assertEqual(self.fences(self.first["id"]), 0)

    def test_t3_unreachable_no_claim_and_local_opt_out_without_network(self):
        state = self.root / "t3.json"
        extra = ("--t3", sys.executable, "--base-dir", str(self.root),
                 "--workflow", "fixture", "--configured")
        result = self.enroll(self.first, state, "Fixture T3", "t3", extra)
        self.assertFalse(result["runner"]["reported_ready"])
        self.assertTrue(result["local"]["installed"])
        self.assertFalse(result["local"]["server_online"])
        rid = result["runner"]["id"]
        self.approve(rid)
        self.route("mixed")
        task = self.add()
        self.cli(self.first["token"], "--runner-state", str(state), "t3", "run",
                 "--t3", sys.executable, "--base-dir", str(self.root), "--workflow", "fixture",
                 "--state", str(self.root / "run.json"), "--authorize-start", expected=4)
        self.assertEqual(self.show(task)["status"], "ready")
        self.assertNotIn(str(self.root), state.read_text())
        c = boardctl.Client(self.url, self.first["token"], "demo")
        args = boardctl.parser().parse_args(["runner", "disable", "--state", str(state)])
        with patch.object(c, "request", side_effect=boardctl.BoardError("Offline", exit_code=3)):
            with self.assertRaises(boardctl.BoardError):
                runnerclient.execute(args, c)
        self.assertFalse(json.loads(state.read_text())["participate"])

    def test_probe_concurrent_disable_never_reports_stale_ready(self):
        c = boardctl.Client(self.url, self.first["token"], "demo")
        state = self.root / "slow.json"
        flags = ["--t3", sys.executable, "--base-dir", str(self.root), "--workflow", "fixture", "--configured"]
        reg = boardctl.parser().parse_args(["runner", "register", "--state", str(state),
                    "--kind", "t3", "--label", "Fixture Slow", "--participate", *flags])
        ready = ({"ready": True, "reason": "ready"}, {"kind": "t3", "participating": True})
        with patch("board.runnerclient.probe", return_value=ready):
            runnerclient.execute(reg, c)
        started, go = threading.Event(), threading.Event()
        out = []
        def slow(config, participate):
            started.set()
            go.wait(5)
            return ready[0].copy(), ready[1].copy()
        heartbeat = boardctl.parser().parse_args(["runner", "heartbeat", "--state", str(state), *flags])
        disable = boardctl.parser().parse_args(["runner", "disable", "--state", str(state)])
        def pulse():
            try:
                out.append(runnerclient.execute(heartbeat, boardctl.Client(self.url, self.first["token"], "demo")))
            except Exception as exc:
                out.append(exc)
        with patch("board.runnerclient.probe", side_effect=slow):
            thread = threading.Thread(target=pulse)
            thread.start()
            self.assertTrue(started.wait(5))
            runnerclient.execute(disable, c)
            self.assertFalse(json.loads(state.read_text())["participate"])
            go.set()
            thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(out), 1)
        self.assertIsInstance(out[0], dict)
        self.assertFalse(out[0]["runner"]["reported_ready"])
        self.assertEqual(out[0]["runner"]["reason"], "local_disabled")

    def test_no_ip_or_credential_label(self):
        state = self.root / "bad.json"
        for label in ("192.168.1.1", "awb_credential_shaped"):
            self.cli(self.first["token"], "runner", "register", "--state", str(state),
                     "--kind", "cli", "--label", label, expected=2)
        self.assertFalse(state.exists())


if __name__ == "__main__":
    unittest.main()
