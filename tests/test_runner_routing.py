"""Synthetic real-HTTP runner routing and additive migration tests."""
from __future__ import annotations

import concurrent.futures
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

import test_agent_autonomy as fixture
from board.domain import Board

P = "/projects/demo"


class RunnerRoutingTest(unittest.TestCase):
    # Reuse the disposable real HTTP fixture without inheriting/rerunning its
    # other test cases; no production board data or credentials are read.
    setUp = fixture.AgentAutonomyTest.setUp
    put = fixture.AgentAutonomyTest.put
    stop = fixture.AgentAutonomyTest.stop
    call = fixture.AgentAutonomyTest.call
    ok = fixture.AgentAutonomyTest.ok
    new = fixture.AgentAutonomyTest.new
    context = fixture.AgentAutonomyTest.context
    registered = fixture.AgentAutonomyTest.registered

    def register(self, token=None, label="Synthetic workstation", kind="t3"):
        return self.ok("POST", P + "/runners/register", token or self.a,
                       {"label": label, "kind": kind, "ready": True, "reason": "ready"})["runner"]

    def enable(self, rid, enabled=True):
        return self.ok("PATCH", P + f"/runners/{rid}", self.admin, {"enabled": enabled})["runner"]

    def policy(self, mode, rid=None):
        return self.ok("PATCH", P + "/routing", self.admin, {"mode": mode, "runner_id": rid})

    def heartbeat(self, rid, token=None, ready=True, reason="ready", key=None):
        return self.ok("POST", P + f"/runners/{rid}/heartbeat", token or self.a,
                       {"ready": ready, "reason": reason}, key)["runner"]

    def get_registry(self, token=None):
        return self.ok("GET", P + "/routing", token or self.admin)

    def route_context(self, rid=None, token=None):
        return self.context(token, f"?runner_id={rid}" if rid else "")

    def compact(self, token, key, rid=None):
        body = {"runner_id": rid} if rid else {}
        return self.call("POST", P + "/agent/claim", token, body, key)

    def counts(self):
        with closing(sqlite3.connect(self.db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            return tuple(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                         for table in ("workboard_events", "workboard_workers", "request_fences", "workboard_tasks"))

    def test_scoped_registration_pending_coalesced_presence_and_privacy(self):
        body = {"label": "Synthetic KD", "kind": "t3", "ready": True, "reason": "ready"}
        for token, status in ((None, 401), (self.admin, 403), (self.viewer, 403), (self.other, 403)):
            self.assertEqual(status, self.call("POST", P + "/runners/register", token, body)[0])
        for bad in ("C:/secret", "192.168.1.1", "awb_credential", "aws_session", "tok_metadata"):
            self.assertEqual(400, self.call("POST", P + "/runners/register", self.a, {**body,"label":bad})[0])
        for bad in ({"ready":False}, {"reason":"unknown"}, {"kind":"arbitrary"}, {"ready":1}, {"host":"hidden"}):
            self.assertEqual(400, self.call("POST", P + "/runners/register", self.a, {**body,**bad})[0])
        initial = self.ok("POST", P + "/runners/register", self.a, body, "register-key")["runner"]
        self.assertRegex(initial["id"], r"^runner_[a-f0-9]{32}$")
        self.assertEqual("pending", initial["status"])
        self.assertTrue(initial["online"])
        self.assertFalse(initial["enabled"])
        self.assertEqual(initial["id"], self.ok("POST", P + "/runners/register", self.a, body, "repeat-key")["runner"]["id"])
        self.assertEqual(409, self.call("POST", P + "/runners/register", self.a, {**body,"label":"Other PC"})[0])
        self.assertEqual(409, self.call("POST", P + "/runners/register", self.a, {**body,"kind":"cli"})[0])
        rid = initial["id"]
        before = self.counts()
        for i in range(5):
            self.heartbeat(rid, key=f"presence-{i}")
        self.assertEqual(before, self.counts(), "Presence allocated events, worker rows or replay fences")
        self.assertEqual(403, self.call("POST", P + f"/runners/{rid}/heartbeat", self.b,
                                       {"ready":True,"reason":"ready"})[0])
        self.assertEqual(403, self.call("PATCH", P + f"/runners/{rid}", self.a, {"enabled":True})[0])
        owner_view = self.get_registry()
        viewer_view = self.get_registry(self.viewer)
        self.assertTrue(owner_view["can_manage"])
        self.assertFalse(viewer_view["can_manage"])
        self.assertEqual("manual", owner_view["policy"]["mode"])
        self.assertFalse(viewer_view["runners"][0]["owned"])
        self.assertNotIn(self.a, json.dumps(viewer_view))
        self.assertNotIn(self.agent_a["id"], json.dumps(viewer_view))
        self.assertEqual(before, self.counts())

    def test_manual_mixed_pinned_and_task_overrides_no_bypass(self):
        r1 = self.register()["id"]
        r2 = self.register(self.b, "Friend workstation", "cli")["id"]
        manual = self.server.auth.create_token("Manual", "agent", "demo")["token"]
        task = self.new("Synthetic route task")
        self.assertEqual(409, self.call("PATCH", P + "/routing", self.admin,
                                       {"mode":"pinned","runner_id":r1})[0])
        self.enable(r1)
        self.enable(r2)
        self.assertEqual("blocked", self.route_context(r1)["state"])
        self.assertEqual(409, self.compact(self.a,"omitted")[0])
        self.assertEqual(409, self.call("POST", P + "/tasks/claim-next", self.a, {})[0])
        self.assertEqual(409, self.call("POST", P + f"/tasks/{task}/claim", self.a, {})[0])
        self.assertEqual("ready", self.context(manual)["state"])
        self.assertEqual(403, self.call("PATCH", P + "/routing", self.a, {"mode":"any"})[0])
        self.policy("mixed")
        receipt = self.compact(self.a,"mixed",r1)[1]
        self.assertEqual(task, receipt["task"]["id"])
        self.assertEqual(r1, receipt["runner_id"])
        self.assertEqual(r1, receipt["task"]["claim"]["runner_id"])
        self.ok("POST", P + f"/tasks/{task}/release", self.a,
                {"lease_id":receipt["lease_id"],"runner_id":r1})
        self.policy("pinned", r1)
        self.assertEqual("blocked", self.route_context(r2,self.b)["state"])
        self.assertEqual(403, self.call("GET", P + f"/agent/context?runner_id={r1}", self.b)[0])
        self.assertEqual(409, self.call("POST", P + f"/tasks/{task}/claim", self.b, {"runner_id":r2})[0])
        self.assertEqual(409, self.call("POST", P + f"/tasks/{task}/claim", manual, {})[0])
        self.assertIsNone(self.ok("POST", P + "/tasks/claim-next", manual, {})["task"])
        self.assertEqual([], self.ok("GET", P + "/tasks?claimable=true", manual)["tasks"])
        self.assertEqual([task], [t["id"] for t in self.ok("GET", P + f"/tasks?claimable=true&runner_id={r1}", self.a)["tasks"]])
        override = self.new("Manual exception", routing={"mode":"manual","runner_id":None})
        self.assertEqual(403, self.call("POST", P + "/tasks", manual,
                                      {"title":"Unauthorized override","routing":{"mode":"manual"}})[0])
        self.assertEqual(403, self.call("PATCH", P + f"/tasks/{task}/routing", manual, {"mode":"manual"})[0])
        self.assertEqual([override], [t["id"] for t in self.ok("GET", P + "/tasks?claimable=true", manual)["tasks"]])
        manual_claim = self.ok("POST", P + "/tasks/claim-next", manual, {})
        self.assertEqual(override, manual_claim["task"]["id"])
        self.assertEqual(409, self.call("PATCH", P + f"/tasks/{override}/routing", self.admin, {"mode":"inherit"})[0])
        self.ok("POST", P + f"/tasks/{override}/release", manual, {"lease_id":manual_claim["lease_id"]})
        changed = self.ok("PATCH", P + f"/tasks/{override}/routing", self.admin, {"mode":"inherit"})["task"]
        self.assertTrue(changed["routing"]["inherited"])
        self.assertEqual("pinned", changed["routing"]["mode"])
        self.policy("any")
        # A registered CLI worker is valid in approved-runner-only mode.
        self.assertEqual(200, self.compact(self.b,"cli-any",r2)[0])

    def test_pinned_offline_and_unready_never_fall_back(self):
        r1 = self.register()["id"]
        r2 = self.register(self.b,"Friend workstation")["id"]
        self.enable(r1)
        self.enable(r2)
        self.policy("pinned", r1)
        task = self.new()
        # Simulate lease-independent clock expiry on this disposable registry.
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("UPDATE workboard_runners SET last_seen=? WHERE id=?", (time.time()-91,r1))
            conn.commit()
        offline = self.ok("GET", P + f"/runners/{r1}", self.admin)["runner"]
        self.assertEqual("offline", offline["status"])
        self.assertFalse(offline["online"])
        self.assertTrue(offline["reported_ready"])
        remote = self.route_context(r2,self.b)
        self.assertEqual("blocked", remote["state"])
        self.assertIsNone(remote["next_task"])
        status = self.route_context(r1)
        self.assertIn("Runner is offline", status["routing"]["blocked_by"])
        visible = self.ok("GET", P + f"/tasks/{task}", self.admin)["task"]
        self.assertIn("Runner is offline", visible["routing"]["blocked_by"])
        self.assertEqual(409, self.compact(self.a,"offline",r1)[0])
        self.assertIsNone(self.compact(self.b,"no-fallback",r2)[1]["task"])
        not_ready = self.heartbeat(r1,ready=False,reason="workflow_unavailable")
        self.assertTrue(not_ready["online"])
        self.assertEqual("online_not_ready", not_ready["status"])
        context = self.route_context(r1)
        self.assertEqual("blocked", context["state"])
        # Presence-only change (no project event) must wake read-only wait.
        before = self.counts()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.call, "GET", P + f"/agent/wait?runner_id={r1}&since={context['cursor']}&timeout=6", self.a)
            self.registered(self.agent_a["id"])
            self.heartbeat(r1)
            code, result = future.result(timeout=3)
        self.assertEqual(200, code)
        self.assertEqual("ready", result["outcome"])
        self.assertEqual(task, result["next_task"]["id"])
        self.assertEqual(context["cursor"], result["cursor"])
        self.assertEqual(before, self.counts(), "Read-only wait or presence changed history/fences/workers")

    def test_disabled_active_receipt_continues_no_new_claim_and_revocation(self):
        rid = self.register()["id"]
        self.enable(rid)
        self.policy("pinned",rid)
        task = self.new()
        self.new("Second task")
        receipt = self.compact(self.a,"exact-claim",rid)[1]
        self.assertEqual(task, receipt["task"]["id"])
        body = {"id":task,"lease_id":receipt["lease_id"],"runner_id":rid,"lease_seconds":120}
        self.enable(rid,False)
        self.policy("manual")
        active = self.route_context(rid)
        self.assertEqual("active", active["state"])
        self.assertEqual(rid, active["active"][0]["runner_id"])
        self.assertEqual(receipt, self.compact(self.a,"exact-claim",rid)[1])
        self.assertEqual(409, self.compact(self.a,"new-claim",rid)[0])
        self.assertEqual(409, self.call("POST", P + f"/tasks/{task}/heartbeat", self.a,
                                       {"lease_id":receipt["lease_id"]})[0])
        self.assertEqual(409, self.call("POST", P + "/agent/renew", self.a,
                                       {**body,"runner_id":"runner_"+"1"*32},"wrong")[0])
        self.ok("POST", P + "/agent/renew", self.a, body, "exact-renew")
        self.ok("POST", P + f"/tasks/{task}/checkpoint", self.a,
                {"lease_id":receipt["lease_id"],"runner_id":rid,"note":"Preserved while disabled"})
        self.ok("POST", P + f"/tasks/{task}/submit", self.a,
                {"lease_id":receipt["lease_id"],"runner_id":rid,"summary":"Review candidate"})
        self.assertEqual(409, self.compact(self.a,"exact-claim",rid)[0])
        self.assertEqual(409, self.call("POST", P + "/agent/renew", self.a, body, "exact-renew")[0])
        self.assertEqual(409, self.compact(self.a,"omitted-new")[0])
        self.assertEqual(403, self.call("POST", P + f"/tasks/{task}/approve", self.a, {})[0])
        self.enable(rid)
        self.policy("pinned",rid)
        self.ok("DELETE", "/tokens/" + self.agent_a["id"], self.admin)
        revoked = self.ok("GET", P + f"/runners/{rid}", self.admin)["runner"]
        self.assertEqual("revoked", revoked["status"])
        self.assertFalse(revoked["enabled"])
        self.assertEqual("pinned", self.get_registry()["policy"]["mode"])
        self.assertEqual(409, self.call("PATCH", P + f"/runners/{rid}", self.admin, {"enabled":True})[0])
        self.assertEqual(401, self.call("POST", P + f"/runners/{rid}/heartbeat", self.a,
                                       {"ready":True,"reason":"ready"})[0])
        self.assertEqual(409, self.call("POST", P + f"/tasks/{task}/claim", self.b, {})[0])
        self.assertEqual([], self.ok("GET", P + "/tasks?claimable=true", self.b)["tasks"])

    def test_existing_unbound_lease_registration_does_not_allow_second_claim(self):
        first = self.new("Legacy first")
        self.new("Second")
        old = self.ok("POST", P + f"/tasks/{first}/claim", self.a, {}, "legacy")
        rid = self.register()["id"]
        self.enable(rid)
        self.policy("mixed")
        self.assertEqual(first, self.ok("GET", P + f"/runners/{rid}", self.admin)["runner"]["active_task_id"])
        self.assertEqual(409, self.call("POST", P + "/tasks/claim-next", self.a, {"runner_id":rid})[0])
        self.assertEqual(old, self.ok("POST", P + f"/tasks/{first}/claim", self.a, {}, "legacy"))
        # Original exact, unbound receipt remains usable without runner id.
        self.ok("POST", P + f"/tasks/{first}/release", self.a, {"lease_id":old["lease_id"]})
        self.assertEqual(409, self.call("POST", P + f"/tasks/{first}/claim", self.a, {}, "legacy")[0])
        self.assertEqual(200, self.compact(self.a,"new-bound",rid)[0])

    def test_cross_project_and_concurrent_claim_isolation(self):
        rid = self.register()["id"]
        self.enable(rid)
        self.policy("mixed")
        other = self.ok("POST", "/projects/other/runners/register", self.other,
                        {"label":"Other project runner","kind":"t3","ready":True,"reason":"ready"})["runner"]["id"]
        self.assertEqual(403, self.call("GET", P + "/routing", self.other)[0])
        self.assertEqual(403, self.call("GET", "/projects/other/runners/" + other, self.a)[0])
        self.assertEqual(409, self.call("PATCH", P + "/routing", self.admin, {"mode":"pinned","runner_id":other})[0])
        self.assertEqual(403, self.call("POST", P + "/runners/" + other + "/heartbeat", self.a,
                                       {"ready":True,"reason":"ready"})[0])
        first = self.new("One")
        self.new("Two")
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            direct = pool.submit(self.call, "POST", P + f"/tasks/{first}/claim", self.a, {"runner_id":rid})
            compact = pool.submit(self.compact, self.a, "parallel",rid)
            statuses = sorted([direct.result()[0],compact.result()[0]])
        self.assertEqual([200,409],statuses)
        self.assertEqual(1,self.route_context(rid)["active_count"])
        self.assertEqual(1,len(self.get_registry()["runners"]))


class AdditiveMigrationTest(unittest.TestCase):
    def test_new_registry_tables_do_not_rewrite_old_task_records(self):
        with tempfile.TemporaryDirectory(prefix="runner-migration-") as directory:
            path = Path(directory) / "old.sqlite3"
            board = Board(path)
            admin = {"id":"admin","name":"Admin","role":"admin","project":None}
            board.create_project({"id":"demo","name":"Old synthetic board"},admin)
            board.dispatch("POST","demo",["tasks"],{},{"title":"Existing work"},admin)
            # Emulate the exact absence of additive tables in 0.2.4; leave
            # every original table/row/index untouched.
            additions = ("workboard_runner_claims","workboard_task_routes","workboard_project_routes","workboard_runners")
            with closing(sqlite3.connect(path)) as c:
                for table in additions:
                    c.execute("DROP TABLE " + table)
                c.commit()
                before = {name: tuple(c.execute("SELECT * FROM " + name))
                          for name, in c.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")}
            migrated = Board(path)
            with closing(sqlite3.connect(path)) as c:
                for name, rows in before.items():
                    self.assertEqual(rows,tuple(c.execute("SELECT * FROM " + name)),name)
                for table in additions:
                    self.assertEqual(0,c.execute("SELECT count(*) FROM " + table).fetchone()[0])
            self.assertEqual({"mode":"manual","runner_id":None},migrated.runner_snapshot("demo",["routing"],{},admin)["policy"])
            self.assertEqual("ready",migrated.agent_snapshot("demo",{},admin)[0]["state"])


if __name__ == "__main__":
    unittest.main()
