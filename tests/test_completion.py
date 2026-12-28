"""Completion modes on an actual isolated HTTP server, never a live board."""
import json
import sqlite3
import time
import unittest
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor

import test_agent_autonomy as fixture

P = "/projects/demo"
POLICY = P + "/completion-policy"
BULK = P + "/tasks/complete-bulk"

class CompletionTest(unittest.TestCase):
    setUp = fixture.AgentAutonomyTest.setUp
    put = fixture.AgentAutonomyTest.put
    stop = fixture.AgentAutonomyTest.stop
    call = fixture.AgentAutonomyTest.call
    ok = fixture.AgentAutonomyTest.ok
    new = fixture.AgentAutonomyTest.new

    def setmode(self, mode):
        return self.ok("PATCH", POLICY, self.admin, {"mode": mode})["completion_policy"]

    def task(self, task):
        return self.ok("GET", P + "/tasks/" + task, self.viewer)["task"]

    def action(self, task, action, actor, body=None, key=None):
        return self.ok("POST", P + "/tasks/" + task + "/" + action, actor, body or {}, key)

    def events(self, typ):
        return [r for r in self.ok("GET", P+"/events?limit=100", self.viewer)["events"] if r["type"]==typ]

    def test_default_and_optional_review_note(self):
        a = self.new()
        receipt = self.action(a,"claim",self.a)
        self.assertEqual(self.ok("GET", POLICY, self.a)["completion_policy"]["mode"],"review_required")
        self.assertEqual(self.call("POST",P+"/tasks/"+a+"/complete",self.a,{"lease_id":receipt["lease_id"]})[0],403)
        self.action(a,"submit",self.a,{"lease_id":receipt["lease_id"],"summary":"Actual work"})
        self.action(a,"approve",self.admin,{})
        self.assertEqual(self.task(a)["review_evidence"]["decision"]["note"],"")
        self.assertNotIn("direct_completion",self.task(a))
        self.assertEqual(len(self.events("approved")),1)

    def test_project_policy_scope_and_own_receipt(self):
        for actor in (self.a,self.viewer,self.other):
            self.assertEqual(self.call("PATCH",POLICY,actor,{"mode":"project_agents"})[0],403)
        self.assertEqual(self.call("GET",POLICY,self.other)[0],403)
        self.assertEqual(self.call("PATCH",POLICY,self.admin,{"mode":"whatever"})[0],400)
        self.setmode("own_claims")
        a,b = self.new(),self.new()
        rec = self.action(a,"claim",self.a)
        self.assertEqual(self.call("POST",P+"/tasks/"+a+"/complete",self.b,{"lease_id":rec["lease_id"]})[0],409)
        self.assertEqual(self.call("POST",BULK,self.a,{"task_ids":[a,b],"leases":{a:{"lease_id":rec["lease_id"]}}})[0],403)
        self.assertEqual(self.task(a)["status"],"in_progress")
        self.assertEqual(self.task(b)["status"],"ready")
        res=self.action(a,"complete",self.a,{"lease_id":rec["lease_id"]})
        self.assertEqual(res["task"]["direct_completion"]["method"],"agent_claimed")
        self.assertEqual(res["task"]["status"],"done")
        self.assertIsNone(res["task"]["claim"])
        self.assertIsNone(res["task"]["review_evidence"])
        self.assertNotIn(rec["lease_id"],json.dumps(res))
        self.assertEqual(self.call("POST",P+"/tasks/"+a+"/heartbeat",self.a,{"lease_id":rec["lease_id"]})[0],409)
        self.assertEqual(self.ok("GET","/projects/other/completion-policy",self.other)["completion_policy"]["mode"],"review_required")

    def test_project_wide_dependency_atomicity_holds_and_scope(self):
        self.setmode("project_agents")
        first=self.new("Prerequisite")
        second=self.new("Dependent",depends_on=[first])
        held=self.new("Held",owner_hold=True)
        distant=self.ok("POST","/projects/other/tasks",self.admin,{"title":"Unrelated"})["task"]["id"]
        self.assertEqual(self.call("POST",BULK,self.a,{"task_ids":[second]})[0],409)
        self.assertEqual(self.call("POST",BULK,self.a,{"task_ids":[first,second,held]})[0],409)
        self.assertEqual(self.task(first)["status"],"ready")
        self.assertEqual(self.call("POST",BULK,self.a,{"task_ids":[held],"override_holds":True})[0],403)
        self.assertEqual(self.call("POST","/projects/other/tasks/complete-bulk",self.a,{"task_ids":[distant]})[0],403)
        res=self.ok("POST",BULK,self.a,{"task_ids":[second,first],"note":"Optional actual note"},"batch-direct")
        self.assertEqual(res["completed"],[first,second])
        self.assertEqual(self.ok("POST",BULK,self.a,{"task_ids":[second,first],"note":"Optional actual note"},"batch-direct"),res)
        self.assertEqual(self.task(second)["direct_completion"]["method"],"agent_project")
        self.assertEqual(len(self.events("completed_direct")),2)
        self.assertEqual(self.ok("POST",BULK,self.a,{"task_ids":[first,second]})["count"],0)
        self.assertEqual(len(self.events("completed_direct")),2)
        self.ok("POST",BULK,self.admin,{"task_ids":[held],"override_holds":True})
        self.assertFalse(self.task(held)["owner_hold"])
        self.assertTrue(next(e for e in self.events("completed_direct") if e["task_id"]==held)["details"]["hold_overridden"])

    def test_owner_override_and_concurrency_audit_not_review(self):
        self.setmode("project_agents")
        a=self.new(); rec=self.action(a,"claim",self.a)
        self.assertEqual(self.call("POST",BULK,self.b,{"task_ids":[a]})[0],409)
        self.assertEqual(self.call("POST",BULK,self.b,{"task_ids":[a],"override_active":True})[0],403)
        self.assertEqual(self.call("POST",BULK,self.admin,{"task_ids":[a]})[0],409)
        res=self.ok("POST",BULK,self.admin,{"task_ids":[a],"override_active":True})
        self.assertEqual(res["completed"],[a])
        self.assertEqual(self.call("POST",P+"/tasks/"+a+"/submit",self.a,{"lease_id":rec["lease_id"]})[0],409)
        ev=self.events("completed_direct")[0]
        self.assertTrue(ev["details"]["lease_overridden"])
        self.assertEqual(ev["details"]["previous_worker"],"A")
        b=self.new()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(lambda token:self.call("POST",BULK,token,{"task_ids":[b]}),[self.a,self.b]))
        self.assertEqual(sorted(r[1]["count"] for r in results),[0,1])
        self.assertEqual(len(self.events("completed_direct")),2)
        self.assertEqual(len(self.events("approved")),0)
        overview=self.ok("GET",P+"/overview",self.viewer)
        self.assertEqual(overview["contributions"]["approved_done"],0)
        self.assertEqual(overview["contributions"]["direct_done"],2)
        self.assertEqual(sum(r["direct_done"] for r in overview["flow"]["buckets"]),2)
        metrics=self.ok("GET",P+"/overview/metrics",self.viewer)
        self.assertEqual(metrics["throughput"]["approved_attempts"],0)
        self.assertEqual(metrics["throughput"]["direct_completions"],2)

    def test_workflow_gates_are_never_directly_completed(self):
        from test_workflow_engine import BODY
        self.setmode("project_agents")
        run=self.ok("POST",P+"/workflows/runs",self.admin,BODY)["run"]
        gate=next(x["task_id"] for x in run["steps"] if x["role"]=="gate")
        first=next(x["task_id"] for x in run["steps"] if x["key"]=="implement")
        free=self.new()
        for actor in (self.a,self.admin):
            self.assertEqual(self.call("POST",BULK,actor,{"task_ids":[free,gate,first]})[0],409)
        self.assertEqual(self.task(free)["status"],"ready")
        receipt=self.action(first,"claim",self.a)
        self.assertEqual(self.call("POST",P+"/tasks/"+first+"/complete",self.a,{"lease_id":receipt["lease_id"]})[0],409)
        self.assertEqual(self.task(first)["status"],"in_progress")

    def test_additive_schema_preserves_old_records_and_default_policy(self):
        from board.domain import Board
        task=self.new(); self.action(task,"claim",self.a)
        with closing(sqlite3.connect(self.db)) as c,c:
            # Simulate the immediately prior schema on this disposable DB only.
            c.execute("DROP INDEX workboard_completion_event_task")
            c.execute("DROP TABLE workboard_direct_completions")
            c.execute("DROP TABLE workboard_completion_policies")
            names=[r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            before={name:c.execute(f'SELECT * FROM "{name}" ORDER BY rowid').fetchall() for name in names}
            old_schema=c.execute("SELECT type,name,sql FROM sqlite_master ORDER BY name").fetchall()
        Board(self.db)
        with closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(before,{name:c.execute(f'SELECT * FROM "{name}" ORDER BY rowid').fetchall() for name in names})
            self.assertTrue(set(old_schema)<=set(c.execute("SELECT type,name,sql FROM sqlite_master ORDER BY name")))
            self.assertEqual(c.execute("SELECT count(*) FROM workboard_completion_policies").fetchone()[0],0)
        self.assertEqual(self.ok("GET",POLICY,self.a)["completion_policy"]["mode"],"review_required")

    def test_owner_scope_and_cli_without_note(self):
        import os, subprocess, sys
        from pathlib import Path
        owner=self.server.auth.create_token("Owner","owner","demo")["token"]
        self.ok("PATCH",POLICY,owner,{"mode":"project_agents"})
        self.assertEqual(self.call("PATCH","/projects/other/completion-policy",owner,{"mode":"project_agents"})[0],403)
        self.assertEqual(self.ok("GET",P+"/agent/context",self.a)["completion_policy"],"project_agents")
        root=Path(__file__).resolve().parents[1]
        env={k:v for k,v in os.environ.items() if not k.startswith("BOARD_")}
        env.update(BOARD_URL=self.base.removesuffix("/api/v1"),BOARD_TOKEN=self.a,BOARD_PROJECT="demo")
        a,b=self.new(),self.new()
        result=subprocess.run([sys.executable,"-B",str(root/"boardctl.py"),"complete-bulk",a,b],env=env,cwd=root,capture_output=True,text=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(set(json.loads(result.stdout)["completed"]),{a,b})
        review=self.new(); receipt=self.action(review,"claim",self.a)
        self.action(review,"submit",self.a,{"lease_id":receipt["lease_id"],"summary":"Actual work"})
        env["BOARD_TOKEN"]=owner
        result=subprocess.run([sys.executable,"-B",str(root/"boardctl.py"),"approve",review],env=env,cwd=root,capture_output=True,text=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(self.task(review)["review_evidence"]["decision"]["note"],"")

    def test_independent_workflow_gate_approval_note_also_optional(self):
        from test_workflow_engine import BODY
        run=self.ok("POST",P+"/workflows/runs",self.admin,BODY)["run"]
        for step in run["steps"]:
            if step["role"]=="gate":continue
            task=step["task_id"]
            actor=self.server.auth.create_token("Independent fixture "+step["key"],"agent","demo")["token"]
            receipt=self.action(task,"claim",actor)
            self.action(task,"submit",actor,{"lease_id":receipt["lease_id"],"summary":"Actual fixture evidence"})
            proof=self.task(task)["workflow"]
            self.action(task,"approve",self.admin,{"expected_attempt":proof["attempt"],"expected_submission_id":proof["submission_id"]})
        result=self.ok("POST",P+"/workflows/runs/"+run["id"]+"/steps/owner-approval/decision",self.admin,{"decision":"approve","expected_attempt":1})
        gate=next(x["task_id"] for x in run["steps"] if x["role"]=="gate")
        self.assertEqual(self.task(gate)["review_evidence"]["decision"]["note"],"")

    def test_registered_runner_cannot_bypass_binding_and_approval(self):
        self.setmode("project_agents")
        task=self.new()
        runner=self.ok("POST",P+"/runners/register",self.a,{"label":"Synthetic desktop","kind":"cli","ready":True,"reason":"ready"})["runner"]["id"]
        self.assertEqual(self.call("POST",BULK,self.a,{"task_ids":[task]})[0],403)
        self.assertEqual(self.call("POST",BULK,self.b,{"task_ids":[task],"runner_id":runner})[0],403)
        self.assertEqual(self.call("POST",BULK,self.a,{"task_ids":[task],"runner_id":runner})[0],409)
        self.ok("PATCH",P+"/runners/"+runner,self.admin,{"enabled":True})
        self.ok("POST",BULK,self.a,{"task_ids":[task],"runner_id":runner})
        task=self.new()
        self.ok("PATCH",P+"/routing",self.admin,{"mode":"mixed","runner_id":None})
        receipt=self.action(task,"claim",self.a,{"runner_id":runner})
        self.assertEqual(self.call("POST",P+"/tasks/"+task+"/complete",self.a,{"lease_id":receipt["lease_id"]})[0],409)
        self.action(task,"complete",self.a,{"lease_id":receipt["lease_id"],"runner_id":runner})
        self.assertEqual(self.task(task)["direct_completion"]["method"],"agent_claimed")

    def test_direct_note_does_not_disappear_when_comment_updates_task(self):
        task=self.new()
        self.ok("POST",BULK,self.admin,{"task_ids":[task],"note":"Original transition note"})
        self.action(task,"comments",self.a,{"body":"A later factual comment"})
        self.assertEqual(self.task(task)["direct_completion"]["note"],"Original transition note")

    def test_approval_evidence_preserved_and_expired_receipt(self):
        self.setmode("project_agents")
        a=self.new(); rec=self.action(a,"claim",self.a)
        evidence=self.action(a,"submit",self.a,{"lease_id":rec["lease_id"],"summary":"Existing work","evidence":["test results"]})["task"]["review_evidence"]
        self.ok("POST",BULK,self.b,{"task_ids":[a]})
        self.assertEqual(self.task(a)["review_evidence"],evidence)
        self.assertEqual(len(self.events("approved")),0)
        b=self.new(); rec=self.action(b,"claim",self.a)
        with closing(sqlite3.connect(self.db)) as c,c:
            c.execute("UPDATE workboard_tasks SET lease_expires=? WHERE project_id='demo' AND id=?",(time.time()-1,b))
        self.assertEqual(self.call("POST",P+"/tasks/"+b+"/complete",self.a,{"lease_id":rec["lease_id"]})[0],409)
        self.assertEqual(self.task(b)["status"],"ready")

import test_browser_sessions as browser_fixture

class CompletionCSRF(unittest.TestCase):
    setUp=browser_fixture.BrowserSessions.setUp
    req=browser_fixture.BrowserSessions.req
    issue=browser_fixture.BrowserSessions.issue

    def test_policy_and_bulk_require_same_origin_cookie_and_identity(self):
        p="/projects/"+self.projects[0]
        cookie,_=self.issue(self.admin)
        code, result, _=self.req("POST",p+"/tasks",{"title":"Disposable task"},cookie=cookie,identity=self.admin_id,browser=True)
        self.assertEqual(code,201)
        task=result["task"]["id"]
        for method,path,body in (("PATCH",p+"/completion-policy",{"mode":"project_agents"}),
                                 ("POST",p+"/tasks/complete-bulk",{"task_ids":[task]})):
            self.assertIn(self.req(method,path,body,cookie=cookie)[0],(400,403))
            self.assertIn(self.req(method,path,body,cookie=cookie,identity=self.admin_id,browser=True,origin="https://example.invalid")[0],(400,403))
            self.assertIn(self.req(method,path,body,cookie=cookie,identity="tok_"+"0"*24,browser=True)[0],(401,403,409))
            self.assertEqual(self.req(method,path,body,cookie=cookie,identity=self.admin_id,browser=True)[0],200)
        self.assertEqual(self.req("GET",p+"/tasks/"+task,token=self.admin)[1]["task"]["status"],"done")

if __name__ == "__main__":
    unittest.main()
