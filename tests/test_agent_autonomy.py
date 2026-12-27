"""Synthetic tests for compact, read-only coordination and fenced automation."""
from __future__ import annotations

import concurrent.futures
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from board.http import WorkboardServer
from board.maintenance import HEARTBEAT_TIMEOUT
from scripts.supervisor import _HEARTBEAT_SECS, atomic_json

ROOT = Path(__file__).resolve().parents[1]
P = "/projects/demo"


class _FixtureHeartbeat:
    """Synthetic supervisor for a real managed child, including slow CI tests."""

    def __init__(self, path):
        self.path = path
        self.done = threading.Event()
        self.error = None
        self.thread = threading.Thread(target=self.loop, name="fixture-supervisor", daemon=True)
        self.beat()
        self.thread.start()

    def beat(self):
        atomic_json(self.path, {"instance_id": "test-instance", "at": time.time()})

    def loop(self):
        while not self.done.wait(_HEARTBEAT_SECS):
            try:
                self.beat()
            except Exception as error:
                # The fixture must not silently look like a lost supervisor.
                # Preserve the actual managed-child shutdown policy and fail
                # teardown loudly, without printing paths or control contents.
                self.error = type(error).__name__
                return

    def stop(self):
        self.done.set()
        self.thread.join(timeout=3)
        if self.thread.is_alive():
            raise AssertionError("Synthetic supervisor heartbeat did not stop")
        if self.error:
            raise AssertionError("Synthetic supervisor heartbeat failed: " + self.error)


class AgentAutonomyTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="workboard-agent-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db = self.root / "board.sqlite3"
        self.controls = self.root / "control"
        self.controls.mkdir()
        self.put("managed.json", {"schema": 1, "instance_id": "test-instance"})
        self.fixture_supervisor = _FixtureHeartbeat(self.controls / "heartbeat.json")
        self.addCleanup(self.fixture_supervisor.stop)
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("BOARD_")}
        env["BOARD_MANAGED_DIR"] = str(self.controls)
        with patch.dict(os.environ, env, clear=True):
            self.server = WorkboardServer(("127.0.0.1", 0), self.db, ROOT / "web")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)
        self.base = f"http://127.0.0.1:{self.server.server_port}/api/v1"
        self.admin = self.server.auth.init("Synthetic owner")["token"]
        self.ok("POST", "/projects", self.admin, {"id": "demo", "name": "Demo"})
        self.ok("POST", "/projects", self.admin, {"id": "other", "name": "Other"})
        self.agent_a = self.server.auth.create_token("A", "agent", "demo")
        self.agent_b = self.server.auth.create_token("B", "agent", "demo")
        self.a, self.b = self.agent_a["token"], self.agent_b["token"]
        self.viewer = self.server.auth.create_token("Viewer", "viewer", "demo")["token"]
        self.other = self.server.auth.create_token("Other", "agent", "other")["token"]

    def put(self, name, data):
        atomic_json(self.controls / name, data)

    def stop(self):
        # Keep the fake supervisor alive until serving stops. On a genuine
        # watchdog shutdown the server thread may already have returned.
        if self.thread.is_alive():
            self.server.shutdown()
        self.thread.join(timeout=3)
        self.server.server_close()
        if self.thread.is_alive():
            raise AssertionError("Synthetic board listener did not stop")
        # Actual serve_forever sets the gate monitor stop event. Join before
        # temporary control files are removed (Windows can hold read handles).
        monitor = self.server.update.thread
        if monitor is not None:
            monitor.join(timeout=3)
            if monitor.is_alive():
                raise AssertionError("Synthetic board watchdog did not stop")

    def call(self, method, path, token=None, body=None, key=None):
        headers = {"Accept": "application/json"}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        if key is not None:
            headers["Idempotency-Key"] = key
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=14) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.loads(error.read())

    def ok(self, method, path, token=None, body=None, key=None):
        status, response = self.call(method, path, token, body, key)
        self.assertIn(status, (200, 201), f"{method} {path}: {status}; {response.get('error', '')}")
        return response

    def new(self, title="Synthetic task", **fields):
        return self.ok("POST", P + "/tasks", self.admin, {"title": title, **fields})["task"]["id"]

    def context(self, token=None, query=""):
        return self.ok("GET", P + "/agent/context" + query, token or self.a)

    def claim(self, token, key, **body):
        return self.ok("POST", P + "/agent/claim", token, body, key)

    def snapshot(self):
        with closing(sqlite3.connect(self.db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            return {table: tuple(conn.execute(f"SELECT * FROM {table} ORDER BY 1,2"))
                    for table in ("workboard_tasks", "workboard_events", "workboard_workers",
                                  "workboard_comments", "request_fences", "auth_tokens",
                                  "browser_sessions")}

    def registered(self, identity):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            with self.server.agent_condition:
                if identity in self.server.agent_waiters:
                    return
            time.sleep(.01)
        self.fail("Synthetic waiter did not register")

    def test_managed_fixture_survives_real_heartbeat_expiry_window(self):
        task = self.new()
        original = self.snapshot()
        # This is deliberately longer than the real child watchdog deadline.
        # A one-shot synthetic heartbeat used to orphan the listener here,
        # turning the next real HTTP GET into a queued socket timeout.
        time.sleep(HEARTBEAT_TIMEOUT + 0.5)
        self.assertTrue(self.fixture_supervisor.thread.is_alive())
        self.assertTrue(self.server.update.heartbeat_valid())
        self.assertTrue(self.thread.is_alive())
        self.assertEqual(task, self.ok("GET", P + "/tasks/" + task, self.admin)["task"]["id"])
        self.assertEqual(original, self.snapshot())

    def test_idle_context_and_wait_are_readonly_and_scoped(self):
        self.new(owner_hold=True)
        before = self.snapshot()
        context = self.context()
        self.assertEqual("blocked", context["state"])
        self.assertIsNone(context["next_task"])
        self.assertEqual([], context["active"])
        output = self.ok("GET", P + f"/agent/wait?since={context['cursor']}&timeout=0", self.a)
        self.assertEqual("timeout", output["outcome"])
        self.assertTrue(before == self.snapshot(), "GET coordination changed database rows")
        for route in ("/agent/context", "/agent/wait?timeout=0"):
            self.assertEqual(401, self.call("GET", P + route)[0])
            self.assertEqual(403, self.call("GET", P + route, self.viewer)[0])
            self.assertEqual(403, self.call("GET", P + route, self.other)[0])
        for route in ("/agent/context?timeout=1", "/agent/wait?timeout=11",
                      "/agent/context?kind=a&kind=b", "/agent/wait?since=999999999999",
                      "/agent/wait?bogus=1", "/agent/wait?timeout=-1"):
            self.assertEqual(400, self.call("GET", P + route, self.a)[0])
        self.assertEqual(400, self.call("POST", P + "/agent/claim", self.a, {})[0])
        self.assertTrue(before == self.snapshot(), "Denied/failing read changed rows")

    def test_wait_wakes_after_commit_without_blocking_ordinary_requests(self):
        context = self.context()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.call, "GET", P + f"/agent/wait?timeout=6&since={context['cursor']}", self.a)
            self.registered(self.agent_a["id"])
            start = time.monotonic()
            task = self.new()
            self.assertLess(time.monotonic() - start, 3, "Wait blocked a task creation")
            status, response = future.result(timeout=3)
        self.assertEqual(200, status)
        self.assertEqual("ready", response["outcome"])
        self.assertEqual(task, response["next_task"]["id"])
        self.assertGreater(response["cursor"], context["cursor"])
        self.assertFalse(self.server.agent_waiters)

    def test_other_project_events_do_not_advance_cursor_or_wake(self):
        context = self.context()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.call, "GET", P + f"/agent/wait?timeout=2&since={context['cursor']}", self.a)
            self.registered(self.agent_a["id"])
            self.ok("POST", "/projects/other/tasks", self.admin, {"title": "Unrelated"})
            status, result = future.result(timeout=4)
        self.assertEqual(200, status)
        self.assertEqual("timeout", result["outcome"])
        self.assertEqual(context["cursor"], result["cursor"])

    def test_revocation_rechecked_while_waiting_and_same_token_slot_cap(self):
        context = self.context()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.call, "GET", P + f"/agent/wait?timeout=6&since={context['cursor']}", self.a)
            self.registered(self.agent_a["id"])
            self.assertEqual(429, self.call("GET", P + "/agent/wait?timeout=0", self.a)[0])
            self.ok("DELETE", "/tokens/" + self.agent_a["id"], self.admin)
            status, result = future.result(timeout=3)
        self.assertEqual(401, status)
        self.assertNotIn("cursor", result)
        self.assertFalse(self.server.agent_waiters)

    def test_global_wait_slots_leave_headroom_for_mutations(self):
        agents = [self.server.auth.create_token("Waiter " + str(i), "agent", "demo") for i in range(9)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(self.call, "GET", P + "/agent/wait?timeout=6", agent["token"])
                       for agent in agents[:8]]
            for agent in agents[:8]:
                self.registered(agent["id"])
            self.assertEqual(429, self.call("GET", P + "/agent/wait?timeout=1", agents[8]["token"])[0])
            self.new()
            for future in futures:
                status, result = future.result(timeout=3)
                self.assertEqual(200, status)
                self.assertEqual("ready", result["outcome"])
        self.assertFalse(self.server.agent_waiters)

    def test_concurrent_compact_claims_preserve_one_lease_per_credential(self):
        self.new("First eligible")
        self.new("Second eligible")
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(self.call, "POST", P + "/agent/claim", self.a, {}, "race-" + str(i))
                     for i in range(2)]
            statuses = sorted(f.result()[0] for f in calls)
        self.assertEqual([200, 409], statuses)
        self.assertEqual(1, self.context(self.a)["active_count"])
        self.assertEqual("ready", self.context(self.b)["state"])

    def test_expiry_projected_without_db_write_then_atomic_claim_reaps(self):
        task = self.new(touches=["src/parser"])
        receipt = self.claim(self.a, "a-initial", lease_seconds=1)
        self.assertEqual(task, receipt["task"]["id"])
        before = self.snapshot()
        context = self.context(self.b)
        self.assertEqual("idle", context["state"])
        status, result = self.call("GET", P + f"/agent/wait?timeout=4&since={context['cursor']}", self.b)
        self.assertEqual(200, status)
        self.assertEqual("ready", result["outcome"])
        self.assertEqual(task, result["next_task"]["id"])
        self.assertGreaterEqual(result["expired_projected"], 1)
        self.assertEqual(context["cursor"], result["cursor"])
        self.assertTrue(before == self.snapshot(), "Read-only wait reaped an expired lease")
        new = self.claim(self.b, "b-takeover", lease_seconds=60)
        self.assertEqual(task, new["task"]["id"])
        self.assertNotEqual(receipt["lease_id"], new["lease_id"])
        self.assertEqual(409, self.call("POST", P + "/agent/claim", self.a,
                                       {"lease_seconds": 1}, "a-initial")[0])

    def test_compact_claim_resume_and_renew_replay_fences(self):
        task = self.new(description="Full acceptance criteria", kind="verify", model_hint="D2")
        old = self.ok("POST", P + f"/tasks/{task}/claim", self.a, {"branch": "old-primary"})
        self.ok("POST", P + f"/tasks/{task}/checkpoint", self.a,
                {"lease_id": old["lease_id"], "note": "resume exact note " * 100, "commit_sha": "abc1234"})
        self.ok("POST", P + f"/tasks/{task}/submit", self.a,
                {"lease_id": old["lease_id"], "summary": "complete summary", "evidence": "X" * 5500})
        self.ok("POST", P + f"/tasks/{task}/rework", self.admin, {"note": "Important new instruction"})
        for i in range(5):
            self.ok("POST", P + f"/tasks/{task}/comments", self.admin, {"body": str(i) * 2000})

        context = self.context(self.b, "?kind=verify&model_hint=D2")
        self.assertEqual(task, context["next_task"]["id"])
        receipt = self.claim(self.b, "b-claim", kind="verify", model_hint="D2")
        compact = receipt["task"]
        self.assertEqual("Full acceptance criteria", compact["description"])
        self.assertEqual(("resume exact note " * 100).strip(), compact["checkpoint"]["note"])
        self.assertEqual(3, len(compact["notes"]))
        self.assertEqual(3, compact["notes_omitted"])
        self.assertTrue(all(n["body_truncated"] and len(n["body"]) == 1200 for n in compact["notes"]))
        self.assertEqual("Important new instruction", compact["review_evidence"]["decision"]["note"])
        self.assertEqual("complete summary", compact["review_evidence"]["summary"])
        self.assertTrue(compact["evidence_omitted"])
        self.assertNotIn("evidence", compact["review_evidence"])
        full = self.ok("GET", P + f"/tasks/{task}", self.b)["task"]
        self.assertEqual(6, len(full["notes"]))
        self.assertEqual("X" * 5500, full["review_evidence"]["evidence"])
        self.assertEqual(2000, len(full["notes"][-1]["body"]))
        self.new("Unrelated second task")
        active = self.context(self.b)
        self.assertEqual("active", active["state"])
        self.assertIsNone(active["next_task"])
        self.assertTrue(active["active"][0]["checkpoint"]["note_truncated"])
        self.assertNotIn(receipt["lease_id"], json.dumps(active))
        self.assertEqual(409, self.call("POST", P + "/agent/claim", self.b, {}, "b-second")[0])

        body = {"id": task, "lease_id": receipt["lease_id"], "lease_seconds": 90}
        renewed = self.ok("POST", P + "/agent/renew", self.b, body, "b-renew")
        self.assertEqual({"id", "state", "lease_expires"}, set(renewed))
        self.assertEqual(renewed, self.ok("POST", P + "/agent/renew", self.b, body, "b-renew"))
        self.assertEqual(409, self.call("POST", P + "/agent/renew", self.a, body, "a-wrong")[0])
        self.ok("POST", P + f"/tasks/{task}/release", self.b, {"lease_id": receipt["lease_id"]})
        self.assertEqual(409, self.call("POST", P + "/agent/renew", self.b, body, "b-renew")[0])
        self.assertEqual(409, self.call("POST", P + "/agent/claim", self.b,
                                       {"kind":"verify","model_hint":"D2"}, "b-claim")[0])

    def test_new_claim_respects_overlap_owner_hold_and_dependencies(self):
        first = self.new("First", priority="P0", touches=["src/api"])
        overlap = self.new("Overlap", priority="P1", touches=["SRC/API/client.py"])
        dependency = self.new("Dependency", priority="P1", depends_on=[first])
        held = self.new("Held", owner_hold=True, priority="P0")
        a = self.claim(self.a, "a-first")
        self.assertEqual(first, a["task"]["id"])
        self.assertEqual("blocked", self.context(self.b)["state"])
        self.assertIsNone(self.claim(self.b, "b-empty")["task"])
        self.ok("POST", P + f"/tasks/{first}/submit", self.a,
                {"lease_id": a["lease_id"], "summary": "Candidate"})
        self.assertEqual(403, self.call("POST", P + f"/tasks/{first}/approve", self.a, {})[0])
        self.assertEqual(overlap, self.context(self.b)["next_task"]["id"])
        self.ok("POST", P + f"/tasks/{first}/approve", self.admin, {"note": "Verified synthetic"})
        self.assertEqual(overlap, self.claim(self.b, "b-overlap")["task"]["id"])
        self.assertEqual(dependency, self.context(self.a)["next_task"]["id"])
        self.assertNotEqual(held, self.context(self.a)["next_task"]["id"])

    def test_managed_drain_stops_new_claim_and_automated_renew_but_allows_release(self):
        task = self.new()
        receipt = self.claim(self.a, "a-start")
        self.put("request.json", {"id": "synthetic-request", "target_version": "0.2.3"})
        active = self.context(self.a)
        self.assertEqual("active", active["state"])
        self.assertTrue(active["draining"])
        self.assertEqual("draining", self.context(self.b)["state"])
        body = {"id":task,"lease_id":receipt["lease_id"],"lease_seconds":60}
        self.assertEqual(503, self.call("POST", P + "/agent/renew", self.a, body, "a-renew")[0])
        self.assertEqual(503, self.call("POST", P + "/agent/claim", self.b, {}, "b-claim")[0])
        self.assertEqual(503, self.call("POST", P + "/agent/claim", self.a, {}, "a-start")[0])
        self.ok("POST", P + f"/tasks/{task}/heartbeat", self.a,
                {"lease_id":receipt["lease_id"],"lease_seconds":60})
        result = self.ok("GET", P + "/agent/wait", self.b)
        self.assertEqual("draining", result["outcome"])
        self.ok("POST", P + f"/tasks/{task}/release", self.a, {"lease_id":receipt["lease_id"]})
        self.put("quiesce.json", {"id": "synthetic-request"})
        self.assertEqual(503, self.call("GET", P + "/agent/wait?timeout=0", self.b)[0])
        self.assertEqual(503, self.call("GET", P + "/agent/context", self.b)[0])
        self.assertTrue((self.controls / "quiesced.json").exists())


if __name__ == "__main__":
    unittest.main()
