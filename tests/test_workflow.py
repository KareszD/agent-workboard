"""Synthetic workflow regression tests; never uses a live board or credentials."""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from board.domain import Board, BoardError


def principal(id_: str, role: str, project: str | None = "demo") -> dict:
    return {"id": id_, "name": id_.capitalize(), "role": role, "project": project}


ADMIN = principal("admin", "admin", None)
OWNER = principal("owner", "owner")
ALPHA = principal("alpha", "agent")
BETA = principal("beta", "agent")
VIEWER = principal("viewer", "viewer")


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "board.sqlite3"
        self.board = Board(self.path)
        self.board.create_project({"id": "demo", "name": "Synthetic workflow"}, ADMIN)

    def tearDown(self):
        self.temp.cleanup()

    def call(self, method, tail, body=None, who=OWNER, query=None, project="demo"):
        return self.board.dispatch(method, project, tail.split("/") if tail else [],
                                   query or {}, body or {}, who)

    def new(self, title, who=OWNER, **fields):
        return self.call("POST", "tasks", {"title": title, **fields}, who)["task"]

    def task(self, task_id, who=OWNER):
        return self.call("GET", f"tasks/{task_id}", who=who)["task"]

    def action(self, task_id, action, who, **fields):
        return self.call("POST", f"tasks/{task_id}/{action}", fields, who)

    def assert_error(self, status, fun, *args, **kwargs):
        with self.assertRaises(BoardError) as ctx:
            fun(*args, **kwargs)
        self.assertEqual(status, ctx.exception.status, str(ctx.exception))

    def test_dependency_lock_checkpoint_review_rework_and_persistence(self):
        a = self.new("Build API", priority="P0", touches=["src/api"])
        b = self.new("Write API client", priority="P1", depends_on=[a["id"]], touches=["src/client.py"])
        c = self.new("Update API docs", who=BETA, touches=["SRC/API/readme.md"])
        d = self.new("Independent docs", touches=["src/api-other.md"], owner_hold=True)
        self.assertEqual("T-1", a["id"])
        self.assertTrue(a["claimable"])
        self.assertFalse(b["claimable"])
        self.assertFalse(d["claimable"])

        receipt = self.call("POST", "tasks/claim-next", {"branch": "work/api", "lease_seconds": 120}, ALPHA)
        self.assertEqual(a["id"], receipt["task"]["id"])
        lease = receipt["lease_id"]
        self.assertEqual("in_progress", receipt["task"]["status"])
        self.assertNotIn(lease, json.dumps(self.task(a["id"], BETA)))
        self.assertFalse(self.task(c["id"])["claimable"])
        self.assertTrue(self.task(c["id"])["lock_conflicts"])
        self.assert_error(409, self.action, c["id"], "claim", BETA)
        self.assert_error(409, self.action, a["id"], "heartbeat", BETA, lease_id=lease)
        self.assert_error(403, self.action, a["id"], "approve", ALPHA)
        self.assertEqual(0, self.call("GET", "tasks", query={"claimable":["true"]})["total"])

        checkpoint = self.action(a["id"], "checkpoint", ALPHA, lease_id=lease,
                                 note="API routed", commit_sha="a1b2c3d")
        self.assertEqual("API routed", checkpoint["task"]["checkpoint"]["note"])
        self.assertEqual("work/api", checkpoint["task"]["checkpoint"]["branch"])
        heart = self.action(a["id"], "heartbeat", ALPHA, lease_id=lease, lease_seconds=180)
        self.assertEqual(lease, heart["lease_id"])
        self.assertEqual(1, self.call("GET", "stats")["active_leases"])
        worker = self.call("GET", "workers")["workers"][0]
        self.assertEqual(a["id"], worker["current_task"])

        submission = self.action(a["id"], "submit", ALPHA, lease_id=lease,
                                 summary="Ready for review", evidence=["synthetic test result"])
        self.assertEqual("review", submission["task"]["status"])
        self.assertTrue(self.task(c["id"])["claimable"])
        self.assertFalse(self.task(b["id"])["claimable"])
        rework = self.action(a["id"], "rework", OWNER, note="Improve boundary validation")
        self.assertEqual("ready", rework["task"]["status"])
        self.assertEqual("rework", rework["task"]["review_evidence"]["decision"]["status"])
        next_receipt = self.action(a["id"], "claim", BETA, branch="work/rework")
        next_lease = next_receipt["lease_id"]
        self.assertNotEqual(lease, next_lease)
        self.assert_error(409, self.action, a["id"], "submit", ALPHA, lease_id=lease)
        self.assertEqual("API routed", next_receipt["task"]["checkpoint"]["note"])

        self.action(a["id"], "submit", BETA, lease_id=next_lease, summary="Reworked", review_kind="playtest")
        self.assertEqual("playtest", self.task(a["id"])["status"])
        done = self.action(a["id"], "approve", OWNER, note="Owner verified synthetic workflow")
        self.assertEqual("done", done["task"]["status"])
        self.assertTrue(self.task(b["id"])["claimable"])
        self.call("PATCH", f"tasks/{d['id']}", {"owner_hold": False})
        self.assertTrue(self.task(d["id"])["claimable"])

        report = self.call("GET", "stats")
        self.assertEqual(4, report["total"])
        self.assertEqual(3, report["ready_unlocked"])
        self.assertEqual(0, report["active_leases"])
        self.assertEqual(1, report["done"])
        self.call("POST", f"tasks/{a['id']}/comments", {"body": "Additional notes"}, BETA)

        # A completely new connection/server object must see durable state.
        self.board = Board(self.path)
        persisted = self.task(a["id"])
        self.assertEqual("done", persisted["status"])
        self.assertEqual("Additional notes", persisted["notes"][-1]["body"])
        event_types = [e["type"] for e in self.call("GET", "events")["events"]]
        for kind in ("task_created", "claimed", "checkpoint", "heartbeat", "submitted",
                     "rework_requested", "approved", "commented"):
            self.assertIn(kind, event_types)
        self.assertNotIn(lease, json.dumps(self.call("GET", "events")))
        cursor = self.call("GET", "events", query={"since":["0"],"limit":["2"]})
        self.assertEqual(2, len(cursor["events"]))
        self.assertEqual(sorted(e["id"] for e in cursor["events"]), [e["id"] for e in cursor["events"]])

    def test_revoke_release_and_expiry_fences(self):
        task = self.new("Stale lease", touches=["lib"])
        with patch("board.domain.time.time", return_value=2000000000.0):
            old = self.action(task["id"], "claim", ALPHA, lease_seconds=2)["lease_id"]
        with patch("board.domain.time.time", return_value=2000000002.1):
            # A failed operation must still persist expiry cleanup.
            self.assert_error(409, self.action, task["id"], "submit", ALPHA, lease_id=old)
            self.assertEqual("ready", self.task(task["id"])["status"])
            new = self.action(task["id"], "claim", BETA)["lease_id"]
            self.assert_error(409, self.action, task["id"], "release", ALPHA, lease_id=old)
            self.action(task["id"], "revoke", OWNER, note="Owner revoked the stale worker")
            recent = self.action(task["id"], "claim", ALPHA)["lease_id"]
            self.assert_error(409, self.action, task["id"], "heartbeat", BETA, lease_id=new)
            self.action(task["id"], "release", ALPHA, lease_id=recent, status="blocked", note="Waiting on a decision")
            self.assertEqual("blocked", self.task(task["id"])["status"])
            self.call("PATCH", f"tasks/{task['id']}", {"status":"ready"})
            self.assertTrue(self.task(task["id"])["claimable"])

    def test_atomic_claim_and_component_lock_names(self):
        a = self.new("A", touches=["src/api"])
        b = self.new("B", touches=["SRC\\api\\route.py"])
        c = self.new("C", touches=["src/api2"])
        barrier = threading.Barrier(2)
        def attempt(task, user):
            barrier.wait(timeout=5)
            try:
                return self.action(task["id"], "claim", user)["lease_id"]
            except BoardError as exc:
                return exc.status
        with ThreadPoolExecutor(max_workers=2) as pool:
            list_ = [pool.submit(attempt, a, ALPHA), pool.submit(attempt, b, BETA)]
            results = [f.result(timeout=12) for f in list_]
        self.assertEqual(1, sum(isinstance(x, str) for x in results))
        self.assertEqual(1, results.count(409))
        self.assertTrue(self.task(c["id"])["claimable"])
        self.assertEqual(1, self.call("GET", "stats")["active_leases"])

    def test_direct_state_changes_are_not_review_shortcuts(self):
        t = self.new("Task")
        self.assert_error(400, self.call, "PATCH", f"tasks/{t['id']}", {"status": "done"})
        self.assert_error(403, self.call, "PATCH", f"tasks/{t['id']}", {"title": "Changed"}, ALPHA)
        self.assert_error(403, self.call, "POST", "tasks", {"title": "Viewer cannot create"}, VIEWER)
        self.assert_error(409, self.action, t["id"], "approve", OWNER)
        self.assertEqual("ready", self.task(t["id"])["status"])


if __name__ == "__main__":
    unittest.main()

