"""Synthetic flow metrics, using the actual project and usage schemas."""
import json
import sqlite3
import unittest
from contextlib import closing
import test_agent_autonomy as fixture
from unittest.mock import patch

from board import flow_metrics, oversight
from board.domain import BoardError, _SCHEMA, _iso
from board.overview import actor_key

NOW = 1800000000.0
START = NOW - 86400


class FlowMetricsTest(unittest.TestCase):
    def setUp(self):
        c = self.c = sqlite3.connect(":memory:")
        self.addCleanup(c.close)
        c.row_factory = sqlite3.Row
        c.executescript(_SCHEMA + oversight.SCHEMA)
        for p in ("demo", "other"):
            c.execute("INSERT INTO workboard_projects VALUES(?,?,?,?,?,?)", (p,p,"",_iso(START-2000),_iso(NOW),100))
        self.seq = 0

    def task(self, name, status="ready", *, p="demo", created=START-1000, expiry=None):
        self.seq += 1
        active = ("private-lease", "private-agent", "private-worker", expiry, NOW-100) if status == "in_progress" else (None,)*5
        self.c.execute("""INSERT INTO workboard_tasks(project_id,id,sequence,title,status,created_at,updated_at,
                       lease_id,agent_id,worker,lease_expires,heartbeat) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (p,name,self.seq,"private title",status,_iso(created),_iso(NOW),*active))
        self.event(name,"task_created",created,{"title":"private title","priority":"P2"},p=p)
        return name

    def event(self, tid, typ, at, details, *, actor="private-agent",p="demo", raw=False):
        self.c.execute("""INSERT INTO workboard_events(project_id,task_id,type,actor_id,actor,at,details)
                          VALUES(?,?,?,?,?,?,?)""", (p,tid,typ,actor,"private label",_iso(at) if not isinstance(at,str) else at,
                          details if raw else json.dumps(details)))

    def claim(self, tid, at, *, expiry=None, **kw):
        self.event(tid,"claimed",at,{"lease_expires":_iso(expiry if expiry is not None else at+1000)},**kw)

    def submit(self, tid, at, *, kind="review", **kw):
        self.event(tid,"submitted",at,{"review_kind":kind,"submitted_at":_iso(at)},**kw)

    def decide(self, tid, at, typ="approved", **kw):
        self.event(tid,typ,at,{"note":"private review note"},actor="private-owner",**kw)

    def report(self, tid, at, *, rid="r1", cost=None, provider="openai", tier="standard", p="demo", input_tokens=7, output_tokens=3, actor="private-agent"):
        self.c.execute("""INSERT INTO workboard_usage_reports VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (p,tid,actor,"private-subject",rid,"private-digest","private-fingerprint",flow_metrics._day(at),_iso(at),
                        input_tokens,output_tokens,cost,provider,tier))
        self.event(tid,"usage_reported",at,{"id":rid},p=p,actor=actor)

    def metrics(self):
        return flow_metrics.snapshot(self.c,"demo",NOW)

    def test_empty_unknown_and_readonly(self):
        self.c.commit()
        before = list(self.c.iterdump())
        m = self.metrics()
        self.assertEqual(list(self.c.iterdump()),before)
        self.assertEqual(m["window_hours"],24)
        self.assertEqual(m["throughput"]["submitted_attempts"],0)
        self.assertEqual(m["latency"]["claim_to_submit"],{"median_seconds":None,"samples":0})
        self.assertIsNone(m["usage"]["input_tokens"])
        self.assertIsNone(m["usage"]["known_usd_micros"])
        self.assertEqual(m["usage"]["coverage"],{"submitted_attempts":0,"with_report":0})
        self.assertIsNone(m["queues"]["active"]["oldest_age_seconds"])
        self.assertEqual(m["by_actor"], {"available": True, "actor_count": 0, "omitted_actors": 0, "rows": []})

    def test_native_attempts_window_and_rework(self):
        t=self.task("t","done")
        self.claim(t,START-200,expiry=START+500)
        self.submit(t,START)
        self.decide(t,START+60,"rework_requested")
        self.claim(t,START+70,expiry=START+800)
        self.submit(t,START+470,kind="playtest")
        self.decide(t,START+670)
        q=self.task("earlier","done",created=START-5000)
        self.claim(q,START-1000)
        self.submit(q,START-100)
        self.decide(q,START+100)
        m=self.metrics()
        self.assertEqual(m["throughput"]["submitted_attempts"],2)
        self.assertEqual(m["throughput"]["approved_attempts"],2)
        self.assertEqual(m["throughput"]["rework_attempts"],1)
        self.assertEqual(m["latency"]["claim_to_submit"],{"median_seconds":300,"samples":2})
        self.assertEqual(m["latency"]["submit_to_decision"],{"median_seconds":200,"samples":3})

    def test_canceled_reset_actor_and_malformed_never_pair(self):
        for typ in ("lease_revoked","lease_expired","released","workflow_step_reopened","task_playtest"):
            t=self.task(typ,"review")
            self.claim(t,START+1)
            self.event(t,typ,START+2,{"status":"ready","legacy_import":typ=="task_playtest"})
            self.submit(t,START+3)
            self.decide(t,START+4)
        t=self.task("bad","done")
        self.claim(t,START+1)
        self.submit(t,START+3,actor="someone-else")
        self.decide(t,START+4)
        t=self.task("bad-json","done")
        self.claim(t,START+1)
        self.event(t,"heartbeat",START+2,"not-json",raw=True)
        self.submit(t,START+3)
        self.decide(t,START+4)
        t=self.task("reversed","done")
        self.claim(t,START+10)
        self.submit(t,START+3)
        self.decide(t,START+4)
        t=self.task("expired","done")
        self.claim(t,START+1,expiry=START+2)
        self.submit(t,START+3)
        self.decide(t,START+4)
        m=self.metrics()
        self.assertEqual(m["throughput"]["submitted_attempts"],0)
        self.assertEqual(m["throughput"]["approved_attempts"],0)
        self.assertGreater(m["quality"]["excluded_events"],0)
        self.assertEqual(m["queues"]["review"]["attributed_count"],0)

    def test_age_attribution_and_status_edits(self):
        ready=self.task("ready",created=NOW-1000)
        self.event(ready,"task_edited",NOW-1,{"fields":["title"]})
        blocked=self.task("blocked","blocked",created=NOW-500)
        self.event(blocked,"task_edited",NOW-20,{"fields":["status"]})
        old=self.task("old-blocked","blocked",created=NOW-1000)
        self.claim(old,NOW-800)
        self.event(old,"released",NOW-700,{"status":"blocked"})
        active=self.task("active","in_progress",created=NOW-3000,expiry=NOW+600)
        self.claim(active,NOW-2000,expiry=NOW-500)
        self.event(active,"heartbeat",NOW-600,{"lease_expires":_iso(NOW+600)})
        stale=self.task("stale","in_progress",created=NOW-2000,expiry=NOW-1)
        self.claim(stale,NOW-800,expiry=NOW-1)
        review=self.task("review","review",created=NOW-2000)
        self.claim(review,NOW-500)
        self.submit(review,NOW-300)
        q=self.metrics()["queues"]
        self.assertEqual(q["ready"],{"count":1,"attributed_count":1,"oldest_age_seconds":1000})
        self.assertEqual(q["blocked"],{"count":2,"attributed_count":1,"oldest_age_seconds":700})
        self.assertEqual(q["active"]["oldest_age_seconds"],2000)
        self.assertEqual(q["stale"]["oldest_age_seconds"],800)
        self.assertEqual(q["review"]["oldest_age_seconds"],300)

    def test_usage_partial_pricing_coverage_and_scope(self):
        t=self.task("reported","done")
        self.claim(t,START+100)
        self.report(t,START+101,rid="first",cost=0)
        self.report(t,START+102,rid="second",provider="anthropic",tier="basic")
        self.submit(t,START+102) # same-millisecond ID order is valid
        self.decide(t,START+105)
        q=self.task("unreported","review")
        self.claim(q,START+100)
        self.submit(q,START+200)
        o=self.task("outside","review",p="other")
        self.claim(o,START+100,p="other")
        self.report(o,START+101,rid="other",cost=100000,p="other")
        self.submit(o,START+200,p="other")
        # Valid rows outside the rolling window are excluded even on same day.
        t=self.task("before","ready")
        self.claim(t,START-10)
        self.report(t,START-1,rid="old",cost=100000)
        self.event(t,"released",START,{"status":"ready"})
        m=self.metrics()
        u=m["usage"]
        self.assertEqual(u["coverage"],{"submitted_attempts":2,"with_report":1})
        self.assertEqual((u["reports"],u["input_tokens"],u["output_tokens"],u["known_usd_micros"],u["priced_reports"],u["unpriced_reports"]),(2,14,6,0,1,1))
        self.assertEqual([g["provider"] for g in u["groups"]],["anthropic","openai"])
        self.assertIsNone(u["groups"][0]["known_usd_micros"])
        self.assertNotIn("private", json.dumps(m))
        self.assertEqual(m["queues"]["review"]["count"],1)

    def test_workflow_gates_separate_and_reset(self):
        t=self.task("gate","done")
        self.event(t,"workflow_gate_rework",START+10,{"run_id":"run","step_key":"gate","previous_attempt":1})
        self.event(t,"workflow_gate_approved",START+20,{"run_id":"run","step_key":"gate","attempt":2})
        m=self.metrics()
        self.assertEqual(m["throughput"],{"submitted_attempts":0,"approved_attempts":0,"rework_attempts":0,
                                         "workflow_gate_approvals":1,"workflow_gate_reworks":1,"direct_completions":0})
        self.assertIsNone(m["latency"]["submit_to_decision"]["median_seconds"])

    def test_actor_breakdown_matches_exact_attempts_and_usage_without_raw_identity(self):
        first = self.task("first", "done")
        self.claim(first, START-80, expiry=START+500)
        self.report(first, START+5, rid="private-a-report", cost=0, input_tokens=11, output_tokens=3)
        self.submit(first, START+20)
        self.decide(first, START+35, "rework_requested")
        self.claim(first, START+40, actor="private-second")
        self.report(first, START+50, rid="private-b-report", actor="private-second", input_tokens=30, output_tokens=4)
        self.submit(first, START+60, actor="private-second")
        self.decide(first, START+100)
        # Approval can arrive in-window for an older submission: the original
        # submitter receives the decision, not its manager nor a new submission.
        older = self.task("older", "done", created=START-2000)
        self.claim(older, START-500, actor="private-agent")
        self.submit(older, START-100, actor="private-agent")
        self.decide(older, START+110)
        # Reported usage not tied to submitted attempts is not fabricated
        # coverage. It is still real reported consumption in the same window.
        active = self.task("active", "ready")
        self.claim(active, START+120, actor="private-spent")
        self.report(active, START+130, rid="private-c-report", actor="private-spent", cost=25, input_tokens=0, output_tokens=0)
        self.event(active, "released", START+140, {"status":"ready"}, actor="private-spent")
        unreported = self.task("unreported", "review")
        self.claim(unreported, START+150, actor="private-unreported")
        self.submit(unreported, START+160, actor="private-unreported")
        direct = self.task("direct", "done")
        self.event(direct, "completed_direct", START+180, {"method":"owner_marked"}, actor="private-owner")
        gate = self.task("gate", "done")
        self.event(gate, "workflow_gate_approved", START+190, {"run_id":"run", "step_key":"gate", "attempt":1}, actor="private-gate")
        other = self.task("other", "review", p="other")
        self.claim(other, START+200, p="other")
        self.report(other, START+210, rid="private-foreign", p="other", cost=99999)
        self.submit(other, START+220, p="other")
        m = self.metrics()
        by_actor = m["by_actor"]
        rows = {r["actor_key"]:r for r in by_actor["rows"]}
        self.assertEqual(by_actor["actor_count"], 5)
        self.assertEqual(by_actor["omitted_actors"], 0)
        self.assertTrue(by_actor["available"])
        a, b, spent, missing, owner = (rows[actor_key("demo", x)] for x in (
            "private-agent", "private-second", "private-spent", "private-unreported", "private-owner"))
        self.assertEqual(a["throughput"], {"submitted_attempts":1,"approved_attempts":1,"rework_attempts":1,"direct_completions":0})
        self.assertEqual(b["throughput"], {"submitted_attempts":1,"approved_attempts":1,"rework_attempts":0,"direct_completions":0})
        self.assertEqual(a["latency"]["claim_to_submit"], {"median_seconds":100,"samples":1})
        self.assertEqual(a["latency"]["submit_to_decision"], {"median_seconds":112.5,"samples":2})
        self.assertEqual(a["usage"]["coverage"], {"submitted_attempts":1,"with_report":1})
        self.assertEqual((a["usage"]["input_tokens"],a["usage"]["output_tokens"],a["usage"]["known_usd_micros"],a["usage"]["priced_reports"]),(11,3,0,1))
        self.assertEqual(b["usage"]["coverage"], {"submitted_attempts":1,"with_report":1})
        self.assertIsNone(b["usage"]["known_usd_micros"])
        self.assertEqual(b["usage"]["unpriced_reports"], 1)
        self.assertEqual(spent["usage"]["coverage"], {"submitted_attempts":0,"with_report":0})
        self.assertEqual((spent["usage"]["input_tokens"],spent["usage"]["known_usd_micros"]),(0,25))
        self.assertEqual(missing["usage"]["coverage"], {"submitted_attempts":1,"with_report":0})
        self.assertIsNone(missing["usage"]["input_tokens"])
        self.assertEqual(owner["throughput"], {"submitted_attempts":0,"approved_attempts":0,"rework_attempts":0,"direct_completions":1})
        self.assertNotIn(actor_key("demo", "private-gate"), rows)
        self.assertNotIn(actor_key("other", "private-agent"), rows)
        for k in a["throughput"]:
            self.assertEqual(sum(r["throughput"][k] for r in rows.values()),m["throughput"][k])
        for k in ("reports", "priced_reports", "unpriced_reports", "input_tokens", "output_tokens", "known_usd_micros"):
            self.assertEqual(sum(r["usage"][k] or 0 for r in rows.values()),m["usage"][k])
        self.assertEqual(sum(r["usage"]["coverage"]["with_report"] for r in rows.values()),m["usage"]["coverage"]["with_report"])
        self.assertEqual([r["last_at"] for r in by_actor["rows"]], sorted((r["last_at"] for r in by_actor["rows"]),reverse=True))
        self.assertNotIn("private", json.dumps(m))

    def test_actor_caps_explicit_never_hide_or_truncate_project_totals(self):
        for i in range(3):
            t=self.task(str(i), "review")
            actor=f"private-{i}"
            self.claim(t,START+10+i,actor=actor)
            self.submit(t,START+20+i,actor=actor)
        exact = self.metrics()
        with patch.object(flow_metrics,"MAX_ACTOR_ROWS",2):
            m = self.metrics()
            self.assertEqual(m["by_actor"]["actor_count"],3)
            self.assertEqual(m["by_actor"]["omitted_actors"],1)
            self.assertEqual([r["actor_key"] for r in m["by_actor"]["rows"]],
                             [actor_key("demo","private-2"),actor_key("demo","private-1")])
            self.assertEqual({k:v for k,v in m.items() if k!="by_actor"}, {k:v for k,v in exact.items() if k!="by_actor"})
        with patch.object(flow_metrics,"MAX_ACTOR_ANALYSIS",2):
            m = self.metrics()
            self.assertEqual(m["by_actor"],{"available":False,"actor_count":None,"omitted_actors":None,"rows":[],"reason":"capacity"})
            self.assertEqual({k:v for k,v in m.items() if k!="by_actor"}, {k:v for k,v in exact.items() if k!="by_actor"})

    def test_actor_presentation_timeout_preserves_validated_project_totals(self):
        tid = self.task("time", "review")
        self.claim(tid, START+10)
        self.submit(tid, START+20)
        exact = self.metrics()
        with patch.object(flow_metrics, "_actor_result", side_effect=BoardError(503, "test presentation limit")):
            m = self.metrics()
        self.assertEqual(m["by_actor"], {"available":False,"actor_count":None,"omitted_actors":None,"rows":[],"reason":"time_budget"})
        self.assertEqual({k:v for k,v in m.items() if k!="by_actor"}, {k:v for k,v in exact.items() if k!="by_actor"})

    def test_nontext_actor_row_is_excluded_not_exposed(self):
        tid = self.task("bad-actor","done")
        blob=sqlite3.Binary(b"private-binary-actor")
        self.claim(tid,START+10,actor=blob)
        self.submit(tid,START+20,actor=blob)
        self.decide(tid,START+30)
        m=self.metrics()
        self.assertGreater(m["quality"]["excluded_events"],0)
        self.assertEqual(m["throughput"]["submitted_attempts"],0)
        self.assertEqual(m["by_actor"]["rows"],[])
        self.assertNotIn("private",json.dumps(m))

    def test_limit_no_partial_totals(self):
        self.task("a")
        self.task("b")
        with patch.object(flow_metrics,"MAX_TASKS",1):
            with self.assertRaises(BoardError) as err:
                self.metrics()
        self.assertEqual(err.exception.status,503)
        with patch.object(flow_metrics,"MAX_EVENTS",1):
            with self.assertRaises(BoardError) as err:
                self.metrics()
        self.assertEqual(err.exception.status,503)
        self.assertEqual(self.metrics()["queues"]["ready"]["count"],2)


class MetricsHttpTest(unittest.TestCase):
    setUp = fixture.AgentAutonomyTest.setUp
    put = fixture.AgentAutonomyTest.put
    stop = fixture.AgentAutonomyTest.stop
    call = fixture.AgentAutonomyTest.call
    ok = fixture.AgentAutonomyTest.ok
    new = fixture.AgentAutonomyTest.new

    def test_project_readonly_scope_and_native_usage(self):
        base = "/projects/demo"
        path = base + "/overview/metrics"
        tid = self.new()
        receipt = self.ok("POST",base+"/tasks/"+tid+"/claim",self.a,{})["lease_id"]
        report = {"report_id":"synthetic-report", "lease_id":receipt, "provider":"local",
                  "model_tier":"basic", "input_tokens":8, "output_tokens":2}
        self.ok("POST",base+"/oversight/usage/"+tid,self.a,report)
        self.ok("POST",base+"/tasks/"+tid+"/submit",self.a,{"lease_id":receipt,"summary":"Synthetic proof"})
        self.ok("POST",base+"/tasks/"+tid+"/approve",self.admin,{})
        with closing(sqlite3.connect(self.db.resolve().as_uri()+"?mode=ro",uri=True)) as c:
            before = list(c.iterdump())
            m = self.ok("GET",path,self.viewer)
            self.assertEqual(list(c.iterdump()),before)
        self.assertEqual(m["throughput"]["submitted_attempts"],1)
        self.assertEqual(m["throughput"]["approved_attempts"],1)
        self.assertEqual(m["usage"]["coverage"],{"submitted_attempts":1,"with_report":1})
        self.assertEqual(m["usage"]["input_tokens"],8)
        self.assertIsNone(m["usage"]["known_usd_micros"])
        self.assertEqual(m["by_actor"]["actor_count"],1)
        row=m["by_actor"]["rows"][0]
        live=self.ok("GET",base+"/overview/live",self.viewer)
        self.assertEqual(row["actor_key"],live["workers"][0]["key"])
        worker=self.ok("GET",base+"/workers",self.viewer)["workers"][0]
        self.assertEqual(worker["actor_key"],row["actor_key"])
        self.assertEqual(worker["id"],self.agent_a["id"])
        self.assertEqual(row["throughput"],{"submitted_attempts":1,"approved_attempts":1,"rework_attempts":0,"direct_completions":0})
        self.assertEqual(row["usage"]["coverage"],{"submitted_attempts":1,"with_report":1})
        self.assertNotIn(receipt,json.dumps(m))
        self.assertEqual(self.call("GET",path,self.other)[0],403)
        self.assertEqual(self.call("GET",path)[0],401)
        self.assertEqual(self.call("GET",path+"?project=other",self.a)[0],404)

    def test_worker_mission_references_distinguish_same_name_without_new_activity(self):
        base="/projects/demo"
        a=self.server.auth.create_token("Same measured label","agent","demo")
        b=self.server.auth.create_token("Same measured label","agent","demo")
        self.assertEqual(self.ok("GET",base+"/workers",self.viewer)["workers"],[])
        for actor in (a,b):
            task=self.new();lease=self.ok("POST",base+"/tasks/"+task+"/claim",actor["token"],{})["lease_id"]
            self.ok("POST",base+"/tasks/"+task+"/submit",actor["token"],{"lease_id":lease,"summary":"Independent synthetic result"})
        workers_path=base+"/workers"
        with closing(sqlite3.connect(self.db.resolve().as_uri()+"?mode=ro",uri=True)) as c:
            before=list(c.iterdump());workers=self.ok("GET",workers_path,self.viewer)["workers"]
            metrics=self.ok("GET",base+"/overview/metrics",self.viewer)
            self.assertEqual(list(c.iterdump()),before)
        byid={r["id"]:r for r in workers}
        self.assertEqual(set(byid),{a["id"],b["id"]})
        self.assertEqual(byid[a["id"]]["name"],byid[b["id"]]["name"])
        expected={actor_key("demo",v["id"]) for v in (a,b)}
        self.assertEqual(len(expected),2)
        self.assertEqual({r["actor_key"] for r in workers},expected)
        self.assertEqual({r["actor_key"] for r in metrics["by_actor"]["rows"]},expected)
        self.assertTrue(all(r["throughput"]["submitted_attempts"]==1 for r in metrics["by_actor"]["rows"]))
        self.assertNotIn(a["token"],json.dumps(workers));self.assertNotIn(b["token"],json.dumps(workers))
        self.assertEqual(self.call("GET",workers_path,self.other)[0],403)
        self.assertEqual(self.call("GET",workers_path)[0],401)


if __name__ == "__main__":
    unittest.main()
