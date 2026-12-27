"""T3 bridge entrypoint tests. Fake T3, real disposable Workboard; no provider calls."""
import base64
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import boardctl
from board.http import WorkboardServer
from board import t3bridge, runnerclient

ROOT = Path(__file__).resolve().parents[1]
RUN_ID = "0123456789abcdef0123456789abcdef"


class FakeT3:
    behavior = "complete"
    starts = []
    calls = []
    runs = {}
    lost_once = False

    def __init__(self, args):
        self.exe = Path(args.t3)
        self.base = Path(args.base_dir)
        self.workflow = args.workflow

    @classmethod
    def reset(cls):
        cls.behavior = "complete"
        cls.starts = []
        cls.calls = []
        cls.runs = {}
        cls.lost_once = False

    def version(self):
        self.calls.append("version")
        return "t3 v0.1.17"

    def list(self):
        self.calls.append("list")
        return []

    def data(self, status):
        result = {"summary": "Synthetic actual returned result", "evidence": ["Fixture verified"],
                  "review_kind": "review"} if status == "completed" else None
        if self.behavior == "bad":
            result = None
        return {"run": {"runId": RUN_ID, "workflow": self.workflow, "version": 1,
                        "status": status, "result": result,
                        "endedAt": "2026-12-27T00:00:00Z" if status in t3bridge.TERMINAL else None},
                "steps": [{"status": "running", "endedAt": None}] if self.behavior == "active-step" else []}

    def start(self, key, payload):
        self.calls.append("start")
        self.starts.append((key, payload))
        if key not in self.runs:
            self.runs[key] = "completed" if self.behavior in {"complete", "lost", "bad", "active-step"} else "running"
        if self.behavior == "lost" and not type(self).lost_once:
            type(self).lost_once = True
            raise t3bridge.BridgeError("Synthetic lost start response.", exit_code=3)
        return self.data(self.runs[key])

    def show(self, run_id):
        self.calls.append("show")
        return self.data(next(iter(self.runs.values())))

    def cancel(self, run_id):
        self.calls.append("cancel")
        if self.behavior == "uncertain-stop":
            raise t3bridge.BridgeError("Synthetic lost cancellation.", exit_code=3)
        for key in self.runs:
            self.runs[key] = "cancelled"
        return self.data("cancelled")


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="workboard-t3-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / "run.json"
        self.server = WorkboardServer(("127.0.0.1", 0), self.root / "board.sqlite3", ROOT / "web")
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.admin = self.server.auth.init("synthetic-owner")["token"]
        self.a = boardctl.Client(url, self.admin, "demo")
        self.a.request("POST", "/projects", {"id": "demo", "name": "Synthetic"})
        self.agent = self.a.request("POST", "/tokens", {"name": "synthetic-agent", "role": "agent", "project": "demo"})[0]["token"]
        self.c = boardctl.Client(url, self.agent, "demo")
        self.patch = patch("board.t3bridge.T3", FakeT3)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        FakeT3.reset()
        self.runner_state = self.root / "runner.json"
        reg_args = boardctl.parser().parse_args(["runner", "register", "--state", str(self.runner_state),
            "--kind", "t3", "--label", "Fixture T3", "--participate", "--configured",
            "--t3", sys.executable, "--base-dir", str(self.root), "--workflow", "agent-workboard-smoke"])
        self.runner_id = runnerclient.execute(reg_args, self.c)["runner"]["id"]
        self.a.request("PATCH", "/projects/demo/runners/" + self.runner_id, {"enabled": True})
        self.a.request("PATCH", "/projects/demo/routing", {"mode": "mixed", "runner_id": None})
        FakeT3.reset()

    def add(self, text="Literal & % ! ; | $(nothing) fixture text"):
        return self.a.request("POST", "/projects/demo/tasks", {"title": "Synthetic task",
                       "description": text, "touches": ["src/a.py"]})[0]["task"]["id"]

    def show(self, task):
        return self.a.request("GET", "/projects/demo/tasks/" + task)[0]["task"]

    def bridge(self, action, *extra, client=None, authorize=True):
        args = ["--runner-state", str(self.runner_state), "t3", action, "--t3", sys.executable, "--base-dir", str(self.root),
                "--workflow", "agent-workboard-smoke"]
        if action in {"run", "resume", "status", "stop"}:
            args += ["--state", str(self.state)]
        if action in {"run", "resume"}:
            args += ["--wait-seconds", "1", "--max-seconds", "1", "--poll-seconds", "1"]
            if authorize:
                args.append("--authorize-start")
        args += list(extra)
        parsed = boardctl.parser().parse_args(args)
        return t3bridge.execute(parsed, client or self.c)

    def test_opt_in_terminal_counter_is_fenced_not_a_test_result(self):
        task=self.add()
        self.assertEqual(self.bridge("run","--report-terminal")["stage"],"review")
        data=self.a.request("GET","/projects/demo/overview/live")[0]
        e=[e for e in data["events"] if e["type"]=="execution_reported"]
        self.assertEqual(len(e),1)
        self.assertEqual((e[0]["task_id"],e[0]["steps"]),(task,[{"action":"workflow","count":1,"outcome":"completed"}]))
        self.assertNotIn("Literal",json.dumps(data))

    def test_explicit_run_and_review(self):
        task = self.add()
        plan = self.bridge("plan")
        self.assertEqual(plan["candidate"]["id"], task)
        self.assertEqual(self.show(task)["status"], "ready")
        self.assertEqual(FakeT3.starts, [])
        with self.assertRaises(t3bridge.BridgeError):
            self.bridge("run", authorize=False)
        with self.assertRaises(t3bridge.BridgeError):
            self.bridge("run", client=self.a)
        self.assertEqual(FakeT3.starts, [])
        result = self.bridge("run")
        self.assertEqual(result["stage"], "review")
        self.assertEqual(self.show(task)["status"], "review")
        self.assertEqual(len(FakeT3.starts), 1)
        key, payload = FakeT3.starts[0]
        self.assertTrue(key.startswith("awb-t3-"))
        raw = base64.urlsafe_b64decode(payload["brief_b64"] + "=" * (-len(payload["brief_b64"]) % 4))
        brief = json.loads(raw)
        self.assertEqual(brief["id"], task)
        self.assertIn("Literal & %", brief["description"])
        self.assertNotIn(self.agent.encode(), raw)
        self.assertNotIn("claim", brief)
        saved = self.state.read_text(encoding="utf-8")
        self.assertNotIn(self.agent, saved)
        self.assertNotIn("Literal", saved)
        self.assertNotIn("lease_id", saved)
        self.assertEqual(self.bridge("resume")["stage"], "review")
        self.assertEqual(len(FakeT3.starts), 1)
        self.assertIn("T3 workflow run " + RUN_ID, self.show(task)["review_evidence"]["evidence"])

    def test_lost_start_exact_replay_and_stale_stop(self):
        task = self.add()
        FakeT3.behavior = "lost"
        with self.assertRaises(t3bridge.BridgeError):
            self.bridge("run")
        self.assertEqual(self.show(task)["status"], "in_progress")
        self.assertEqual(json.loads(self.state.read_text())["stage"], "start_pending")
        self.assertEqual(self.bridge("resume")["stage"], "review")
        self.assertEqual(len(FakeT3.starts), 2)
        self.assertEqual(FakeT3.starts[0], FakeT3.starts[1])
        self.assertEqual(len(FakeT3.runs), 1)
        self.assertEqual(self.show(task)["status"], "review")

    def test_lost_start_after_revocation_never_relaunches(self):
        task = self.add()
        FakeT3.behavior = "lost"
        with self.assertRaises(t3bridge.BridgeError):
            self.bridge("run")
        self.a.request("POST", "/projects/demo/tasks/" + task + "/revoke", {"note": "Fixture owner revoked"})
        with self.assertRaises((boardctl.BoardError, t3bridge.BridgeError)):
            self.bridge("resume")
        with self.assertRaises(t3bridge.BridgeError):
            self.bridge("stop")
        self.assertEqual(len(FakeT3.starts), 1)
        self.assertEqual(self.show(task)["status"], "ready")

    def test_terminal_cancel_and_unknown_cancel(self):
        task = self.add()
        FakeT3.behavior = "running"
        result = self.bridge("run")
        self.assertEqual(result["stage"], "blocked")
        self.assertEqual(self.show(task)["status"], "blocked")
        self.assertIn("cancel", FakeT3.calls)
        FakeT3.reset()
        self.state = self.root / "second.json"
        second = self.add()
        FakeT3.behavior = "uncertain-stop"
        with self.assertRaises(t3bridge.BridgeError):
            self.bridge("run")
        self.assertEqual(self.show(second)["status"], "in_progress")
        self.assertEqual(json.loads(self.state.read_text())["stage"], "running")
        FakeT3.behavior = "running"
        self.assertEqual(self.bridge("stop")["stage"], "blocked")
        self.assertEqual(self.show(second)["status"], "blocked")

    def test_secret_in_brief_no_dispatch(self):
        task = self.add("Accidentally pasted active credential: " + self.agent)
        result = self.bridge("run")
        self.assertEqual(result["stage"], "blocked")
        self.assertEqual(FakeT3.starts, [])
        self.assertEqual(self.show(task)["status"], "blocked")

    def test_terminal_run_with_active_step_never_releases(self):
        task = self.add()
        FakeT3.behavior = "active-step"
        with self.assertRaises(t3bridge.BridgeError):
            self.bridge("run")
        self.assertEqual(self.show(task)["status"], "in_progress")
        self.assertEqual(json.loads(self.state.read_text())["run_id"], RUN_ID)
        self.assertEqual(len(FakeT3.starts), 1)

    def test_owner_pauses_admission_during_t3_run(self):
        task = self.add()
        FakeT3.behavior = "running"
        start = FakeT3.start
        admin = self.a
        runner_id = self.runner_id
        def disable_after_start(fake, key, payload):
            result = start(fake, key, payload)
            admin.request("PATCH", "/projects/demo/runners/" + runner_id, {"enabled": False})
            FakeT3.runs[key] = "completed"
            return result
        with patch.object(FakeT3, "start", disable_after_start):
            self.assertEqual(self.bridge("run")["stage"], "review")
        self.assertNotIn("cancel", FakeT3.calls)
        self.assertEqual(self.show(task)["status"], "review")

    def test_bad_result_never_review(self):
        task = self.add()
        FakeT3.behavior = "bad"
        self.assertEqual(self.bridge("run")["stage"], "blocked")
        self.assertEqual(self.show(task)["status"], "blocked")

    def test_lost_review_reconciles(self):
        task = self.add()
        original = self.c.request
        def lose_after_submit(method, path, *args, **kwargs):
            result = original(method, path, *args, **kwargs)
            if path.endswith("/submit") and method == "POST":
                raise boardctl.BoardError("Synthetic response lost", exit_code=3)
            return result
        with patch.object(self.c, "request", lose_after_submit):
            with self.assertRaises(boardctl.BoardError):
                self.bridge("run")
        self.assertEqual(self.show(task)["status"], "review")
        self.assertEqual(json.loads(self.state.read_text())["stage"], "review_pending")
        self.assertEqual(self.bridge("resume")["stage"], "review")
        self.assertEqual(len(FakeT3.starts), 1)
        self.assertEqual(self.show(task)["status"], "review")


class NativeTransportTests(unittest.TestCase):
    def test_shell_free_and_secret_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = boardctl.parser().parse_args(["t3", "doctor", "--t3", sys.executable,
                    "--base-dir", tmp, "--workflow", "approved"])
            with patch.dict(os.environ, {"BOARD_TOKEN": "fixture-secret", "BOARD_LEASE": "fixture-lease",
                                        "OPENAI_API_KEY": "provider-secret", "ANTHROPIC_API_KEY": "provider-secret"}):
                t3 = t3bridge.T3(args)
                def run(cmd, **kwargs):
                    self.assertFalse(kwargs["shell"])
                    self.assertEqual(kwargs["cwd"], Path(tmp).resolve())
                    for key in ("BOARD_TOKEN", "BOARD_LEASE", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
                        self.assertNotIn(key, kwargs["env"])
                    self.assertIn("--input", cmd)
                    self.assertEqual(json.loads(cmd[cmd.index("--input")+1])["brief_b64"], "YWJjZA")
                    kwargs["stdout"].write(json.dumps({"run": {"runId": RUN_ID}}).encode())
                    return subprocess.CompletedProcess(cmd, 0)
                with patch("board.t3bridge.subprocess.run", run):
                    t3.start("fixed-key", {"schema": 1, "task_id": "T-1", "brief_b64": "YWJjZA"})
            wrapper = Path(tmp) / "t3.cmd"
            wrapper.write_text("echo unsafe")
            args.t3 = str(wrapper)
            with self.assertRaises(t3bridge.BridgeError):
                t3bridge.T3(args)

    def test_template_parity(self):
        p = subprocess.run([sys.executable, "-B", str(ROOT / "boardctl.py"), "t3", "template"],
                           capture_output=True, text=True, encoding="utf-8", timeout=10)
        self.assertEqual(p.returncode, 0)
        self.assertEqual(p.stdout, (ROOT / "docs/integrations/t3/agent-workboard.ts").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
