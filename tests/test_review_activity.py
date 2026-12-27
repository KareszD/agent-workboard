"""Synthetic contract for the read-only review queue and task activity routes."""
from __future__ import annotations

import json
import sqlite3
import sys
import time
import unittest
import uuid
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # for tests.<module> runs
from test_security import LocalServer

# Receipt-shaped (43 characters, mixed case) but never issued by anything.
FAKE_RECEIPT = "Ab3" + "x" * 40
FAKE_TOKEN = "awb_" + "Cd4" + "y" * 40


class ReviewActivityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = LocalServer()
        cls.server.env["BOARD_UPDATE_CHECKS"] = "off"
        cls.server.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.close()

    def setUp(self):
        self.project, self.other = ("p-" + uuid.uuid4().hex[:12] for _ in range(2))
        for project in (self.project, self.other):
            self.ok("POST", "/projects", self.server.admin, {"id": project, "name": "Synthetic"})
        self.prefix = "/projects/" + self.project
        self.owner, self.agent, self.viewer = (
            self.server.provision(f"synthetic-{role}", role, self.project)["token"]
            for role in ("owner", "agent", "viewer"))
        self.outsider = self.server.provision("synthetic-outsider", "owner", self.other)["token"]

    def request(self, method, path, token=None, body=None):
        key = "test-" + uuid.uuid4().hex if method in ("POST", "PATCH", "DELETE") else None
        status, data, _ = self.server.request(method, path, body, token, key)
        return status, data

    def ok(self, method, path, token=None, body=None):
        status, data = self.request(method, path, token, body)
        self.assertIn(status, (200, 201), f"{method} {path}: {data}")
        return data

    def post(self, path, body, token=None):
        return self.ok("POST", self.prefix + path, token or self.owner, body)

    def get(self, path, token=None):
        return self.ok("GET", self.prefix + path, token or self.viewer)

    def new(self, title, **fields):
        return self.post("/tasks", {"title": title, **fields})["task"]["id"]

    def claim(self, task_id, **body):
        return self.post(f"/tasks/{task_id}/claim", body, self.agent)["lease_id"]

    def submit(self, task_id, lease=None, **fields):
        lease = lease or self.claim(task_id)
        self.post(f"/tasks/{task_id}/submit",
                  {"lease_id": lease, "summary": "Done " + task_id, **fields}, self.agent)
        return lease

    def timeline(self, task_id, query=""):
        return self.get(f"/tasks/{task_id}/activity{query}")["events"]

    def sql(self, statement, params=()):
        with closing(sqlite3.connect(self.server.db, timeout=10)) as c, c:
            return c.execute(statement, params).fetchall()

    def dump(self):
        with closing(sqlite3.connect(self.server.db, timeout=10)) as c:
            return "\n".join(c.iterdump())

    def inject(self, task_id, kind, actor="Synthetic", details=None):
        self.sql("""INSERT INTO workboard_events(project_id,task_id,type,actor_id,actor,at,details)
                    VALUES(?,?,?,?,?,?,?)""",
                 (self.project, task_id, kind, "tok_synthetic", actor, "2030-01-01T00:00:00.000Z",
                  json.dumps(details or {})))

    def test_authentication_scope_and_missing_resources(self):
        task = self.new("Visible")
        paths = (self.prefix + "/review", self.prefix + f"/tasks/{task}/activity")
        for path in paths:
            self.assertEqual(401, self.request("GET", path)[0])
            self.assertEqual(401, self.request("GET", path, FAKE_TOKEN)[0])
            self.assertEqual(403, self.request("GET", path, self.outsider)[0])
            for token in (self.viewer, self.agent, self.owner, self.server.admin):
                self.ok("GET", path, token)
        admin = self.server.admin
        self.assertEqual(404, self.request("GET", "/projects/no-such-project/review", admin)[0])
        self.assertEqual(404, self.request("GET", self.prefix + "/tasks/T-99/activity", self.viewer)[0])
        # Same task id in a different project is a different (missing) task.
        self.assertEqual(404, self.request("GET", f"/projects/{self.other}/tasks/{task}/activity", admin)[0])
        self.assertEqual(400, self.request("GET", self.prefix + "/tasks/nope/activity", self.viewer)[0])

    def test_review_queue_order_bounds_and_full_views(self):
        first, ready, second, active, done = (
            self.new(name, priority=priority) for name, priority in
            (("A", "P0"), ("B", "P1"), ("C", "P3"), ("D", "P2"), ("E", "P2")))
        self.submit(second, evidence=["12 tests passed"], commit_sha="a1b2c3d")
        time.sleep(0.01)
        self.submit(first, review_kind="playtest", evidence={"steps": ["open", "save"]})
        self.submit(done)
        self.post(f"/tasks/{done}/approve", {})
        self.claim(active)
        # A later comment must not move the oldest submission down the queue.
        self.post(f"/tasks/{second}/comments", {"body": "Looking"})

        queue = self.get("/review")
        self.assertEqual({"project", "tasks", "total"}, set(queue))
        self.assertEqual((self.project, 2), (queue["project"], queue["total"]))
        self.assertEqual([second, first], [t["id"] for t in queue["tasks"]])
        for task in queue["tasks"]:
            self.assertEqual(self.get("/tasks/" + task["id"])["task"], task)
            self.assertLessEqual(
                {"summary", "evidence", "submitted_by", "submitted_at", "commit_sha", "branch", "review_kind"},
                set(task["review_evidence"]))
        self.assertEqual(["12 tests passed"], queue["tasks"][0]["review_evidence"]["evidence"])
        self.assertEqual("playtest", queue["tasks"][1]["status"])

        for query, expected in (("?limit=1", [second]), ("?limit=1&offset=1", [first]),
                                ("?offset=2", []), ("?limit=100&unknown=1", [second, first])):
            page = self.get("/review" + query)
            self.assertEqual((expected, 2), ([t["id"] for t in page["tasks"]], page["total"]), query)
        for query in ("?limit=0", "?limit=101", "?limit=x", "?offset=-1", "?offset=1.5"):
            self.assertEqual(400, self.request("GET", self.prefix + "/review" + query, self.viewer)[0], query)

        # The returned ids drive the unchanged decision routes.
        self.post(f"/tasks/{second}/approve", {})
        self.post(f"/tasks/{first}/rework", {"note": "Again"})
        self.assertEqual({"project": self.project, "tasks": [], "total": 0}, self.get("/review"))
        self.assertEqual(ready, self.get("/tasks/" + ready)["task"]["id"])

    def test_credentials_and_receipts_are_redacted_only_in_new_views(self):
        holder, task = self.new("Holder"), self.new("Leaky")
        live = self.claim(holder)
        lease = self.claim(task)
        harmless = ["feat/task-activity-timeline-and-review-queue",
                    "test_review_queue_order_bounds_and_evidence", "0123456789abcdef" * 4,
                    "Fix bearer token/authorization handling",
                    "RenderPlayerInventoryPanelWhenBackpackOpens"]
        self.submit(task, lease, evidence=[live, lease, FAKE_TOKEN, *harmless,
                                           "Authorization: Bearer Abc123def456ghi789jkl"])
        queue = self.get("/review")
        self.assertEqual(["[REDACTED]"] * 3 + harmless + ["Authorization: [REDACTED]"],
                         queue["tasks"][0]["review_evidence"]["evidence"])
        text = json.dumps([queue, self.get(f"/tasks/{task}/activity")])
        for secret in (live, lease, FAKE_TOKEN):
            self.assertNotIn(secret, text)
        self.assertNotIn('"lease_id"', text)
        # Task detail keeps its established contract.
        self.assertIn(FAKE_TOKEN, self.get("/tasks/" + task)["task"]["review_evidence"]["evidence"])

    def test_views_never_write_or_reap_expired_leases(self):
        submitted, stale = self.new("Submitted"), self.new("Stale")
        self.submit(submitted)
        self.claim(stale, lease_seconds=1)
        time.sleep(1.1)
        before = self.dump()
        for token in (self.viewer, self.agent, self.owner):
            self.get("/review", token)
            self.get(f"/tasks/{stale}/activity", token)
        self.assertEqual(before, self.dump())
        self.assertEqual([("in_progress",)], self.sql(
            "SELECT status FROM workboard_tasks WHERE project_id=? AND id=?", (self.project, stale)))

    def test_writes_are_rejected_without_side_effects(self):
        task = self.new("Read only")
        count = "SELECT count(*) FROM workboard_events WHERE project_id=?"
        before = self.sql(count, (self.project,))
        for path in (self.prefix + "/review", self.prefix + f"/tasks/{task}/activity"):
            for method in ("POST", "PATCH", "DELETE"):
                self.assertEqual(405, self.request(method, path, self.owner)[0], method)
                self.assertEqual(403, self.request(method, path, self.viewer)[0], method)
            self.assertEqual(405, self.request("HEAD", path, self.owner)[0])
        self.assertEqual(before, self.sql(count, (self.project,)))

    def test_timeline_lifecycle_summaries(self):
        task = self.new("Lifecycle")
        self.ok("PATCH", f"{self.prefix}/tasks/{task}", self.owner, {"owner_hold": True})
        self.ok("PATCH", f"{self.prefix}/tasks/{task}", self.owner, {"owner_hold": False, "title": "Renamed"})
        lease = self.claim(task)
        self.post(f"/tasks/{task}/heartbeat", {"lease_id": lease}, self.agent)
        self.post(f"/tasks/{task}/checkpoint", {"lease_id": lease, "note": "Halfway"}, self.agent)
        self.post(f"/tasks/{task}/release",
                  {"lease_id": lease, "status": "blocked", "note": "Waiting\non input"}, self.agent)
        self.ok("PATCH", f"{self.prefix}/tasks/{task}", self.owner, {"status": "ready"})
        self.submit(task)
        self.post(f"/tasks/{task}/rework", {"note": "Again"})
        self.submit(task, review_kind="playtest")
        self.post(f"/tasks/{task}/approve", {})
        self.post(f"/tasks/{task}/comments", {"body": "Thanks"})

        data = self.get(f"/tasks/{task}/activity")
        self.assertEqual({"project", "task_id", "events"}, set(data))
        self.assertEqual((self.project, task), (data["project"], data["task_id"]))
        events = data["events"]
        self.assertEqual([
            "Comment added", "Approved", "Submitted for playtest", "Claimed", "Requested rework",
            "Submitted for review", "Claimed", "Task edited: status", "Released as blocked: Waiting on input",
            "Checkpoint saved", "Claimed", "Task edited: title, owner hold", "Owner hold changed",
            "Task created",
        ], [e["summary"] for e in events])
        self.assertEqual([e["id"] for e in events], sorted((e["id"] for e in events), reverse=True))
        for event in events:
            self.assertEqual({"id", "type", "actor", "at", "summary"}, set(event))
            self.assertTrue(event["at"].endswith("Z"))
        self.assertEqual("synthetic-owner", events[-1]["actor"])
        self.assertNotIn("heartbeat", [e["type"] for e in events])
        # The raw audit feed is untouched and still records renewals.
        self.assertIn("heartbeat", [e["type"] for e in self.get("/events")["events"]])

    def test_timeline_bounds_and_untrusted_rows(self):
        task = self.new("Bounds")
        for _ in range(55):
            self.inject(task, "commented")
        self.assertEqual(50, len(self.timeline(task)))
        self.assertEqual(56, len(self.timeline(task, "?limit=100")))
        self.assertEqual(1, len(self.timeline(task, "?limit=1")))
        for query in ("?limit=0", "?limit=101", "?limit=x"):
            path = f"{self.prefix}/tasks/{task}/activity{query}"
            self.assertEqual(400, self.request("GET", path, self.viewer)[0], query)

        self.inject(task, "future_thing", actor=FAKE_TOKEN, details={"note": FAKE_RECEIPT})
        self.inject(task, "released", actor=FAKE_RECEIPT,
                    details={"note": "key " + FAKE_TOKEN[:20] + "\u200b" + FAKE_TOKEN[20:] + " " + "word " * 100})
        self.inject(task, "execution_reported")
        self.inject(task, "heartbeat")
        released, unknown = self.timeline(task, "?limit=2")
        self.assertEqual(("future_thing", "Task activity", "Unknown"),
                         (unknown["type"], unknown["summary"], unknown["actor"]))
        self.assertEqual("Unknown", released["actor"])
        self.assertTrue(released["summary"].startswith("Released: key [REDACTED] word"))
        self.assertEqual(200, len(released["summary"]))
        self.assertNotIn(FAKE_TOKEN[:20], json.dumps([released, unknown]))


if __name__ == "__main__":
    unittest.main()
