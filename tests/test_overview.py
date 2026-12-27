"""Synthetic actual HTTP overview and migration safety assertions."""
import json
import sqlite3
import time
import unittest
from contextlib import closing
from unittest.mock import patch

import test_agent_autonomy as fixture
from board.domain import _iso
from board import overview

P="/projects/demo"
O=P+"/overview"

class OverviewTest(unittest.TestCase):
    setUp=fixture.AgentAutonomyTest.setUp
    put=fixture.AgentAutonomyTest.put
    stop=fixture.AgentAutonomyTest.stop
    call=fixture.AgentAutonomyTest.call
    ok=fixture.AgentAutonomyTest.ok
    new=fixture.AgentAutonomyTest.new

    def snapshot(self):
        with closing(sqlite3.connect(self.db.resolve().as_uri()+"?mode=ro",uri=True)) as c:
            return {t:tuple(c.execute("SELECT * FROM "+t+" ORDER BY rowid"))
                    for t, in c.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")}

    def action(self,tid,action,token,body=None):
        return self.ok("POST",P+"/tasks/"+tid+"/"+action,token,body or {})

    def history(self,tid,typ,actor,label,details,at=None):
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("INSERT INTO workboard_events(project_id,task_id,type,actor_id,actor,at,details) VALUES(?,?,?,?,?,?,?)",
                      ("demo",tid,typ,actor,label,at or _iso(),json.dumps(details)))

    def submit(self,tid,token,evidence=None):
        receipt=self.action(tid,"claim",token)
        self.action(tid,"submit",token,{"lease_id":receipt["lease_id"],"summary":"Verified result","evidence":evidence or []})
        return receipt

    def test_native_final_submitter_approval_dedupe_and_history_separate(self):
        tid=self.new(kind="code")
        self.submit(tid,self.a)
        self.action(tid,"rework",self.admin,{"note":"Needs correction"})
        self.submit(tid,self.a)
        self.action(tid,"rework",self.admin,{"note":"Needs correction"})
        self.submit(tid,self.b)
        self.action(tid,"approve",self.admin)
        accepted=self.new(kind="research")
        self.submit(accepted,self.a)
        self.action(accepted,"approve",self.admin)
        old=self.new(kind="task")
        self.history(old,"task_playtest","legacy-a","Legacy worker",{"legacy_import":True})
        self.history(old,"task_playtest","legacy-a","Legacy worker",{"legacy_import":True})
        self.history(old,"task_done","legacy-owner","Owner",{"legacy_import":True})
        self.history(old,"run_receipt","legacy-owner","Owner",{"legacy_import":True,"note":"Gemini success"})
        before=self.snapshot()
        o=self.ok("GET",O,self.viewer)
        self.assertEqual(before,self.snapshot())
        self.assertEqual(o["contributions"]["submitted_cards"],3)
        self.assertEqual(o["contributions"]["approved_done"],2)
        self.assertEqual(o["contributions"]["legacy_playtest_cards"],1)
        self.assertEqual(o["contributions"]["legacy_events"]["task_done"],1)
        a,b=[next(x for x in o["contributions"]["actors"] if x["label"]==n) for n in ("A","B")]
        self.assertEqual((a["submitted_cards"],a["approved_done"],a["categories"]["research"]),(2,1,1))
        self.assertEqual((b["submitted_cards"],b["approved_done"]),(1,1))
        self.assertEqual(o["consultations"]["batches"],0)
        self.assertEqual(o["consultations"]["legacy_unclassified_receipts"],1)
        self.assertEqual(sum(r["submitted"] for r in o["flow"]["buckets"]),4)
        self.assertEqual(sum(r["approved"] for r in o["flow"]["buckets"]),2)
        self.assertEqual(sum(r["rework"] for r in o["flow"]["buckets"]),2)
        self.assertEqual(sum(r["legacy_done"] for r in o["flow"]["buckets"]),1)
        self.assertEqual(self.call("GET",O,self.other)[0],403)
        self.assertEqual(self.call("GET",O)[0],401)
        self.assertEqual(self.call("GET",O+"?all=1",self.a)[0],404)
        self.assertNotIn(self.a,json.dumps(o))

    def test_current_stale_active_and_colliding_names_read_only(self):
        a,b=[self.new(kind="task") for _ in range(2)]
        one=self.action(a,"claim",self.a)
        self.action(b,"claim",self.b)
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("UPDATE workboard_tasks SET lease_expires=? WHERE project_id=? AND id=?",(time.time()-1,"demo",a))
            c.execute("UPDATE workboard_workers SET name='Same name' WHERE project_id='demo'")
        before=self.snapshot()
        o=self.ok("GET",O,self.a)
        self.assertEqual(before,self.snapshot())
        self.assertEqual(o["project_status"]["active_leases"],1)
        self.assertEqual(o["project_status"]["stale_leases"],1)
        w=o["workers"]["items"]
        self.assertEqual({x["status"] for x in w},{"active","stale"})
        self.assertNotEqual(w[0]["key"],w[1]["key"])
        self.assertNotIn(one["lease_id"],json.dumps(o))
        self.assertTrue(all(x["label"]=="Same name" for x in w))
        actor=o["contributions"]["actors"][0]
        self.assertEqual((actor["active_now"],actor["submitted_cards"]),(1,0))
        self.assertEqual(actor["key"],next(x["key"] for x in w if x["status"]=="active"))

    def test_explicit_consultation_batch_scope_and_replay(self):
        tid=self.new()
        body={"id":"batch-0001","provider":"gemini","task_id":tid,"successful":2,"truncated":1,"failed":1,"source":"Owner reviewed local batch log"}
        for token,status in ((self.a,403),(self.viewer,403),(self.other,403),(None,401)):
            before=self.snapshot();self.assertEqual(self.call("POST",O+"/consultations",token,body)[0],status);self.assertEqual(before,self.snapshot())
        self.assertFalse(self.ok("POST",O+"/consultations",self.admin,body)["replayed"])
        before=self.snapshot()
        self.assertTrue(self.ok("POST",O+"/consultations",self.admin,body)["replayed"])
        self.assertEqual(before,self.snapshot())
        self.assertEqual(self.call("POST",O+"/consultations",self.admin,{**body,"failed":2})[0],409)
        self.assertEqual(self.call("POST",O+"/consultations",self.admin,{**body,"id":"batch-0002","source":"awb_"+"A"*43})[0],400)
        self.assertEqual(self.call("POST",O+"/consultations",self.admin,{**body,"id":"batch-0003","successful":True})[0],400)
        data=self.ok("GET",O,self.viewer)["consultations"]
        self.assertEqual(data["batches"],1)
        self.assertEqual(data["recent"][0]["source"],body["source"])
        self.assertEqual(data["recent"][0]["task_id"],tid)
        self.assertEqual(data["providers"],[{"provider":"gemini","batches":1,"successful":2,"truncated":1,"failed":1}])
        self.assertEqual(self.ok("GET","/projects/other/overview",self.other)["consultations"]["batches"],0)

    def test_curated_existing_link_attachment_and_no_fetch(self):
        tid=self.new()
        url="https://example.com/evidence"
        self.submit(tid,self.a,[url])
        self.action(tid,"approve",self.admin)
        body={"id":"progress-0001","task_id":tid,"kind":"link","reference":url,"caption":"Reviewed scene"}
        for ref in ("https://example.com/not-submitted","http://example.com/x","https://user@example.com/x","https://example.com/x?token=123","https://127.0.0.1/x","https://0x7f.0x0.0x0.0x1/x","https://localhost./x","https://2130706433/x","javascript:alert(1)"):
            before=self.snapshot();self.assertEqual(self.call("POST",O+"/progress",self.admin,{**body,"reference":ref})[0],400);self.assertEqual(before,self.snapshot())
        for token in (self.a,self.viewer,self.other):
            self.assertEqual(self.call("POST",O+"/progress",token,body)[0],403)
        self.assertFalse(self.ok("POST",O+"/progress",self.admin,body)["replayed"])
        self.assertTrue(self.ok("POST",O+"/progress",self.admin,body)["replayed"])
        other=self.ok("POST","/projects/other/tasks",self.other,{"title":"Other"})["task"]["id"]
        attach={"id":"progress-0002","task_id":tid,"kind":"attachment","reference":"legacy-123","caption":"Selected photo"}
        self.assertEqual(self.call("POST",O+"/progress",self.admin,attach)[0],400)
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("CREATE TABLE legacy_attachments(project_id TEXT,id INTEGER,task_id TEXT,mime TEXT)")
            c.executemany("INSERT INTO legacy_attachments VALUES(?,?,?,?)",[
                ("other",124,other,"image/png"),("demo",123,tid,"image/png"),("demo",125,tid,"video/mp4")])
        self.assertEqual(self.call("POST",O+"/progress",self.admin,{**attach,"reference":"legacy-124"})[0],400)
        self.assertEqual(self.call("POST",O+"/progress",self.admin,{**attach,"reference":"legacy-125"})[0],400)
        self.assertFalse(self.ok("POST",O+"/progress",self.admin,attach)["replayed"])
        overview_data=self.ok("GET",O,self.viewer)
        items=overview_data["progress"]
        self.assertEqual(overview_data["suggested_images"],[])
        self.assertEqual({(p["kind"],p["reference"]) for p in items},{("link",url),("attachment","legacy-123")})
        self.assertEqual(self.call("DELETE",O+"/progress/progress-0002",self.viewer,{})[0],403)
        self.assertTrue(self.ok("DELETE",O+"/progress/progress-0002",self.admin,{})["removed"])
        final=self.ok("GET",O,self.viewer)
        self.assertEqual(len(final["progress"]),1)
        self.assertEqual(final["suggested_images"][0]["reference"],"legacy-123")
        before=self.snapshot()
        self.assertEqual(self.call("DELETE",O+"/progress/awb_"+"A"*43,self.admin,{})[0],400)
        self.assertEqual(before,self.snapshot())
        with closing(sqlite3.connect(self.db)) as c, c:self.assertEqual(c.execute("SELECT count(*) FROM legacy_attachments").fetchone()[0],3)

    def test_workflow_gate_rework_once_and_final_approval_attribution(self):
        W=P+"/workflows"
        definition={"id":"simple","version":1,"title":"Simple","steps":[{"key":"build","role":"implement","title":"Build"},{"key":"accept","role":"gate","title":"Accept","depends_on":["build"]}]}
        self.ok("POST",W+"/templates",self.admin,definition)
        run=self.ok("POST",W+"/runs",self.admin,{"template_id":"simple","version":1,"run_key":"overview-fixture"})["run"]
        tid=next(x["task_id"] for x in run["steps"] if x["key"]=="build")
        def finish(token):
            self.submit(tid,token)
            meta=self.ok("GET",P+"/tasks/"+tid,self.admin)["task"]["workflow"]
            self.action(tid,"approve",self.admin,{"expected_attempt":meta["attempt"],"expected_submission_id":meta["submission_id"]})
        finish(self.a)
        self.assertEqual(self.ok("GET",O,self.viewer)["contributions"]["approved_done"],1)
        route=W+"/runs/"+run["id"]+"/steps/accept/decision"
        self.ok("POST",route,self.admin,{"decision":"rework","expected_attempt":1,"rework_step":"build","note":"Needs another pass"})
        o=self.ok("GET",O,self.viewer)
        self.assertEqual(o["contributions"]["approved_done"],0)
        self.assertEqual(sum(r["rework"] for r in o["flow"]["buckets"]),1)
        self.assertEqual(sum(r["gate_rework"] for r in o["flow"]["buckets"]),1)
        finish(self.b)
        self.ok("POST",route,self.admin,{"decision":"approve","expected_attempt":2,"note":"Final decision"})
        o=self.ok("GET",O,self.viewer)
        self.assertEqual(o["project_status"]["by_status"]["done"],2)
        self.assertEqual(o["contributions"]["approved_done"],1)
        self.assertEqual(sum(r["approved"] for r in o["flow"]["buckets"]),2)
        self.assertEqual(sum(r["gate_approved"] for r in o["flow"]["buckets"]),1)
        self.assertEqual(next(x for x in o["contributions"]["actors"] if x["label"]=="B")["approved_done"],1)

    def test_secret_redaction_before_truncation(self):
        token="awb_"+"A"*43
        tid=self.new(title="X"*150+token)
        claim=self.action(tid,"claim",self.a)
        self.history(tid,"task_playtest","legacy-a","Y"*110+token,{"legacy_import":True})
        data=json.dumps(self.ok("GET",O,self.viewer))
        self.assertNotIn("awb_",data)
        self.assertNotIn(claim["lease_id"],data)

    def test_full_history_pagination_and_capacity_fail_closed(self):
        old=self.new(kind="unknown")
        at=_iso(time.time()-60)
        with closing(sqlite3.connect(self.db)) as c, c:
            c.executemany("INSERT INTO workboard_events(project_id,task_id,type,actor_id,actor,at,details) VALUES(?,?,?,?,?,?,?)",
                [("demo",old,"task_playtest","legacy-a","Old",at,"{\"legacy_import\":true}")]*600)
        o=self.ok("GET",O,self.viewer)
        self.assertEqual(o["contributions"]["legacy_events"]["task_playtest"],600)
        self.assertEqual(o["contributions"]["legacy_playtest_cards"],1)
        before=self.snapshot()
        with patch.object(overview,"MAX_ROWS",100):
            self.assertEqual(self.call("GET",O,self.viewer)[0],503)
        with patch.object(overview,"ANALYSIS_SECONDS",-1):
            self.assertEqual(self.call("GET",O,self.viewer)[0],503)
        self.assertEqual(before,self.snapshot())

if __name__=="__main__":unittest.main()
