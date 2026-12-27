"""Synthetic real-HTTP workflow tests. No production data, agents or provider calls."""
from __future__ import annotations

import concurrent.futures
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import test_agent_autonomy as fixture
from board.domain import Board, BoardError, _SCHEMA

P="/projects/demo"
W=P+"/workflows"
BODY={"template_id":"quality-pipeline","version":1,"run_key":"synthetic-run-01"}


class WorkflowEngineTest(unittest.TestCase):
    setUp=fixture.AgentAutonomyTest.setUp
    put=fixture.AgentAutonomyTest.put
    stop=fixture.AgentAutonomyTest.stop
    call=fixture.AgentAutonomyTest.call
    ok=fixture.AgentAutonomyTest.ok
    new=fixture.AgentAutonomyTest.new
    context=fixture.AgentAutonomyTest.context
    registered=fixture.AgentAutonomyTest.registered

    def snapshot(self):
        with closing(sqlite3.connect(self.db.resolve().as_uri()+"?mode=ro",uri=True)) as c:
            names=[r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            return {t:tuple(c.execute(f'SELECT * FROM "{t}" ORDER BY rowid')) for t in names}

    def start_run(self, **kw):
        return self.ok("POST",W+"/runs",self.admin,{**BODY,**kw})["run"]

    def get(self,rid,token=None):
        return self.ok("GET",W+"/runs/"+rid,token or self.admin)["run"]

    def tids(self,r):
        return {s["key"]:s["task_id"] for s in r["steps"]}

    def action(self,task,action,token,body=None):
        body=dict(body or {})
        if action in ("approve","rework"):
            meta=self.ok("GET",P+f"/tasks/{task}",token)["task"]["workflow"]
            body.update(expected_attempt=meta["attempt"],expected_submission_id=meta["submission_id"])
        return self.ok("POST",P+f"/tasks/{task}/{action}",token,body)

    def complete_step(self,tid,token=None,owner=None):
        token=token or self.a
        receipt=self.action(tid,"claim",token)
        self.action(tid,"submit",token,{"lease_id":receipt["lease_id"],"summary":"Verified synthetic evidence",
                                         "evidence":{"checks":["synthetic"]}})
        self.action(tid,"approve",owner or self.admin,{"note":"Reviewed synthetic result"})

    def decision(self,rid,key="owner-approval",decision="approve",attempt=1,token=None,**extra):
        return self.call("POST",W+f"/runs/{rid}/steps/{key}/decision",token or self.admin,
                         {"decision":decision,"note":"Explicit synthetic decision","expected_attempt":attempt,**extra})

    @staticmethod
    def simple(tid="simple",version=1):
        return {"id":tid,"version":version,"title":"Simple","steps":[
             {"key":"build","role":"implement","title":"Build"},
             {"key":"accept","role":"gate","title":"Accept","depends_on":["build"]}]}

    def test_preview_readonly_role_scope_and_dag(self):
        before=self.snapshot()
        listed=self.ok("GET",W+"/templates",self.viewer)
        self.assertEqual(["quality-pipeline"],[t["id"] for t in listed["templates"]])
        template=self.ok("GET",W+"/templates/quality-pipeline?version=1",self.a)["template"]
        preview=self.ok("POST",W+"/preview",self.admin,{"template_id":"quality-pipeline","version":1},"dry-preview-key")
        self.assertEqual(template["digest"],preview["template_digest"])
        self.assertFalse(preview["launches_models"])
        self.assertTrue(preview["requires_owner_approval"])
        by_key={s["key"]:s for s in preview["steps"]}
        self.assertEqual(["implement"],by_key["test"]["depends_on"])
        self.assertEqual(["implement"],by_key["critic"]["depends_on"])
        self.assertEqual({"test","critic"},set(by_key["fix"]["depends_on"]))
        self.assertTrue(by_key["owner-approval"]["task"]["owner_hold"])
        self.assertEqual(before,self.snapshot())
        self.assertEqual(409,self.call("POST",W+"/runs",self.admin,{**BODY,"template_digest":"0"*64})[0])
        self.assertEqual(before,self.snapshot())
        self.assertEqual(403,self.call("GET",W+"/templates",self.other)[0])
        self.assertEqual(401,self.call("GET",W+"/templates")[0])
        self.assertEqual(403,self.call("POST",W+"/preview",self.a,{"template_id":"quality-pipeline","version":1})[0])
        self.assertEqual(403,self.call("POST",W+"/runs",self.viewer,BODY)[0])
        self.assertEqual(403,self.call("POST",W+"/runs",self.a,BODY)[0])

    def test_template_validation_and_immutable_versions(self):
        bad=[]
        v=self.simple(); v["steps"][0]["depends_on"]=["accept"]; bad.append(v)
        v=self.simple(); v["steps"][1]["key"]="build"; bad.append(v)
        v=self.simple(); v["steps"][1]["depends_on"]=["build","build"]; bad.append(v)
        v=self.simple(); v["steps"][1]["depends_on"]=["missing"]; bad.append(v)
        v=self.simple(); v["steps"].append({"key":"other","title":"Disconnected"}); bad.append(v)
        v=self.simple(); v["steps"][1]["role"]="work"; bad.append(v)
        v=self.simple(); v["steps"][0]["role"]="critic"; bad.append(v)
        v=self.simple(); v["steps"][0]["touches"]=["../outside"]; bad.append(v)
        v=self.simple(); v["steps"][0]["command"]="do not execute"; bad.append(v)
        v=self.simple(); v["steps"][0]["routing"]="pinned"; bad.append(v)
        v=self.simple(); v["steps"][1]["model_hint"]="ignored?"; bad.append(v)
        v=self.simple(); v["steps"][0]["independent_from"]=["accept"]; bad.append(v)
        before=self.snapshot()
        for v in bad:
            self.assertEqual(400,self.call("POST",W+"/templates",self.admin,v)[0],v)
        self.assertEqual(before,self.snapshot())
        self.assertEqual(403,self.call("POST",W+"/templates",self.a,self.simple())[0])
        self.assertEqual(409,self.call("POST",W+"/templates",self.admin,self.simple("quality-pipeline"))[0])
        self.assertEqual(409,self.call("POST",W+"/templates",self.admin,self.simple(version=2))[0])
        v1=self.ok("POST",W+"/templates",self.admin,self.simple())
        self.assertFalse(v1["replayed"])
        self.assertTrue(self.ok("POST",W+"/templates",self.admin,self.simple())["replayed"])
        changed=self.simple(); changed["title"]="Changed"
        self.assertEqual(409,self.call("POST",W+"/templates",self.admin,changed)[0])
        changed["version"]=2
        self.ok("POST",W+"/templates",self.admin,changed)
        latest=self.ok("GET",W+"/templates/simple",self.admin)["template"]
        old=self.ok("GET",W+"/templates/simple?version=1",self.admin)["template"]
        self.assertEqual(2,latest["version"]); self.assertEqual("Simple",old["title"])
        self.assertEqual([2,1],[v["version"] for v in self.ok("GET",W+"/templates/simple/versions",self.viewer)["versions"]])
        r=self.start_run(template_id="simple",version=1)
        self.assertEqual(old["digest"],r["template_digest"])

    def test_atomic_duplicate_concurrency_and_rollback(self):
        before=self.snapshot()
        original=self.server.board._create_task
        calls=[]
        def fail_second(*args):
            calls.append(1)
            if len(calls)==2:
                raise BoardError(409,"Injected second-step failure")
            return original(*args)
        with patch.object(self.server.board,"_create_task",side_effect=fail_second):
            self.assertEqual(409,self.call("POST",W+"/runs",self.admin,BODY)[0])
        self.assertEqual(before,self.snapshot())
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            result=list(pool.map(lambda _:self.call("POST",W+"/runs",self.admin,BODY),range(8)))
        self.assertTrue(all(status==200 for status,_ in result),result)
        self.assertEqual(1,len({data["run"]["id"] for _,data in result}))
        self.assertEqual(1,sum(not data["replayed"] for _,data in result))
        r=result[0][1]["run"]
        self.assertEqual({"T-1","T-2","T-3","T-4","T-5"},set(self.tids(r).values()))
        self.assertEqual(409,self.call("POST",W+"/runs",self.admin,{**BODY,"title":"Changed"})[0])
        self.assertEqual(5,self.ok("GET",P+"/stats",self.admin)["total"])
        self.assertEqual("T-6",self.new("Ordinary next task"))
        self.assertEqual(1,self.ok("GET",W+"/runs",self.viewer)["total"])
        self.assertEqual(403,self.call("GET",W+"/runs/"+r["id"],self.other)[0])
        self.assertEqual(404,self.call("GET","/projects/other/workflows/runs/"+r["id"],self.admin)[0])

    def test_parallel_independent_workers_owner_gate_and_rework(self):
        r=self.start_run(); ids=self.tids(r); rid=r["id"]
        self.assertEqual(409,self.call("PATCH",P+"/tasks/"+ids["critic"],self.admin,{"depends_on":[]})[0])
        self.assertEqual(409,self.call("PATCH",P+"/tasks/"+ids["owner-approval"],self.admin,{"owner_hold":False})[0])
        self.assertEqual(409,self.call("POST",P+"/tasks/"+ids["owner-approval"]+"/claim",self.admin,{})[0])
        self.assertEqual(409,self.decision(rid)[0])
        first=self.action(ids["implement"],"claim",self.a)
        self.action(ids["implement"],"submit",self.a,{"lease_id":first["lease_id"],"summary":"Implement"})
        self.assertEqual(403,self.call("POST",P+"/tasks/"+ids["implement"]+"/approve",self.a,{"note":"Self"})[0])
        self.action(ids["implement"],"approve",self.admin,{"note":"Reviewed"})
        self.assertEqual(409,self.call("POST",P+"/tasks/"+ids["critic"]+"/claim",self.a,{})[0])
        self.assertIsNone(self.ok("POST",P+"/tasks/claim-next",self.a,{"kind":"workflow_critic"})["task"])
        self.assertIsNone(self.ok("POST",P+"/agent/claim",self.a,{"kind":"workflow_critic"},"critic-denied")["task"])
        self.assertIsNone(self.context(self.a,"?kind=workflow_critic")["next_task"])
        third=self.server.auth.create_token("C","agent","demo")["token"]
        t=self.action(ids["test"],"claim",self.b)
        c=self.action(ids["critic"],"claim",third)
        self.assertEqual("running",self.get(rid)["state"])
        self.action(ids["test"],"submit",self.b,{"lease_id":t["lease_id"],"summary":"Test"})
        self.action(ids["critic"],"submit",third,{"lease_id":c["lease_id"],"summary":"Critic"})
        self.action(ids["test"],"approve",self.admin,{"note":"Test accepted"})
        self.action(ids["critic"],"approve",self.admin,{"note":"Review accepted"})
        self.complete_step(ids["fix"])
        self.assertEqual("awaiting_owner",self.get(rid)["state"])
        self.assertEqual(403,self.decision(rid,token=self.b)[0])
        self.assertEqual(200,self.decision(rid,decision="rework",rework_step="fix")[0])
        after=self.get(rid)
        self.assertEqual(3,after["done_count"])
        self.assertEqual(2,next(s for s in after["steps"] if s["key"]=="fix")["attempt"])
        self.assertEqual(409,self.decision(rid)[0])
        self.complete_step(ids["fix"],self.b)
        self.assertEqual(200,self.decision(rid,attempt=2)[0])
        self.assertEqual("completed",self.get(rid)["state"])
        self.assertEqual(5,self.get(rid)["done_count"])
        self.assertEqual(409,self.decision(rid,attempt=2)[0])
        events=self.ok("GET",P+"/events?limit=250",self.viewer)["events"]
        kinds={e["type"] for e in events}
        self.assertTrue({"workflow_started","workflow_gate_rework","workflow_step_reopened","workflow_gate_approved"}<=kinds)

    def test_no_self_approval_and_explicit_gate_reviewer(self):
        self.ok("POST",W+"/templates",self.admin,self.simple())
        r=self.start_run(template_id="simple"); ids=self.tids(r); rid=r["id"]
        owner=self.server.auth.create_token("Another owner","owner","demo")["token"]
        claim=self.action(ids["build"],"claim",self.admin)
        self.action(ids["build"],"submit",self.admin,{"lease_id":claim["lease_id"],"summary":"Owner executed work"})
        self.assertEqual(403,self.call("POST",P+"/tasks/"+ids["build"]+"/approve",self.admin,{"note":"Self"})[0])
        self.action(ids["build"],"approve",owner,{"note":"Separate owner review"})
        self.assertEqual(403,self.decision(rid,key="accept")[0])
        self.assertEqual(200,self.decision(rid,key="accept",token=owner)[0])
        self.assertEqual("completed",self.get(rid)["state"])

    def test_hold_preserves_active_worker_and_wakes_wait(self):
        r=self.start_run(); ids=self.tids(r); rid=r["id"]
        receipt=self.action(ids["implement"],"claim",self.a)
        self.ok("PATCH",W+"/runs/"+rid+"/hold",self.admin,{"hold":True,"reason":"Pause new work"})
        self.assertEqual("held",self.get(rid)["state"])
        self.action(ids["implement"],"heartbeat",self.a,{"lease_id":receipt["lease_id"]})
        self.action(ids["implement"],"submit",self.a,{"lease_id":receipt["lease_id"],"summary":"Finish work"})
        self.action(ids["implement"],"approve",self.admin,{"note":"Reviewed"})
        self.assertIsNone(self.context(self.b)["next_task"])
        self.assertEqual(409,self.call("POST",P+"/tasks/"+ids["critic"]+"/claim",self.b,{})[0])
        before=self.snapshot()
        self.get(rid); self.ok("GET",W+"/runs",self.viewer)
        self.assertEqual(before,self.snapshot())
        cursor=self.context(self.b)["cursor"]
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            f=pool.submit(self.call,"GET",P+f"/agent/wait?since={cursor}&timeout=5",self.b)
            self.registered(self.agent_b["id"])
            self.ok("PATCH",W+"/runs/"+rid+"/hold",self.admin,{"hold":False,"reason":"Continue"})
            status,result=f.result(timeout=3)
        self.assertEqual(200,status)
        self.assertEqual("ready",result["outcome"])
        self.assertIn(result["next_task"]["id"],[ids["test"],ids["critic"]])

    def test_stale_review_proof_cannot_approve_later_submission(self):
        r=self.start_run(); tid=self.tids(r)["implement"]
        claim=self.action(tid,"claim",self.a)
        self.action(tid,"submit",self.a,{"lease_id":claim["lease_id"]})
        meta=self.ok("GET",P+"/tasks/"+tid,self.admin)["task"]["workflow"]
        proof={"expected_attempt":meta["attempt"],"expected_submission_id":meta["submission_id"]}
        self.assertEqual(400,self.call("POST",P+"/tasks/"+tid+"/approve",self.admin,{"note":"Missing proof"})[0])
        self.action(tid,"rework",self.admin,{"note":"Try again"})
        claim=self.action(tid,"claim",self.b)
        self.action(tid,"submit",self.b,{"lease_id":claim["lease_id"]})
        self.assertEqual(409,self.call("POST",P+"/tasks/"+tid+"/approve",self.admin,{**proof,"note":"Stale"})[0])
        self.action(tid,"approve",self.admin,{"note":"Current proof"})
        self.assertEqual("done",self.ok("GET",P+"/tasks/"+tid,self.admin)["task"]["status"])

    def test_rework_refuses_external_dependents(self):
        self.ok("POST",W+"/templates",self.admin,self.simple())
        r=self.start_run(template_id="simple"); ids=self.tids(r)
        self.complete_step(ids["build"])
        self.new("External downstream",depends_on=[ids["build"]])
        before=self.snapshot()
        self.assertEqual(409,self.decision(r["id"],key="accept",decision="rework",rework_step="build")[0])
        self.assertEqual(before,self.snapshot())

    def test_runner_bound_workflow_claim_and_independence(self):
        r=self.start_run(); ids=self.tids(r)
        def register(token,label):
            data=self.ok("POST",P+"/runners/register",token,
                         {"label":label,"kind":"cli","ready":True,"reason":"ready"})
            rid=data["runner"]["id"]
            self.ok("PATCH",P+"/runners/"+rid,self.admin,{"enabled":True})
            return rid
        ra,rb=register(self.a,"Machine A"),register(self.b,"Machine B")
        self.ok("PATCH",P+"/routing",self.admin,{"mode":"pinned","runner_id":ra})
        self.assertEqual(409,self.call("POST",P+"/tasks/"+ids["implement"]+"/claim",self.b,{"runner_id":rb})[0])
        receipt=self.action(ids["implement"],"claim",self.a,{"runner_id":ra})
        self.assertEqual(409,self.call("POST",P+"/tasks/"+ids["implement"]+"/submit",self.a,
                                      {"lease_id":receipt["lease_id"]})[0])
        self.action(ids["implement"],"submit",self.a,{"lease_id":receipt["lease_id"],"runner_id":ra})
        self.action(ids["implement"],"approve",self.admin)
        self.assertEqual(409,self.call("POST",P+"/tasks/"+ids["critic"]+"/claim",self.a,{"runner_id":ra})[0])
        self.ok("PATCH",P+"/routing",self.admin,{"mode":"mixed","runner_id":None})
        claim=self.action(ids["critic"],"claim",self.b,{"runner_id":rb})
        self.assertEqual(rb,claim["runner_id"])
        self.assertEqual(409,self.call("POST",P+"/tasks/"+ids["owner-approval"]+"/claim",self.b,
                                      {"runner_id":rb})[0])

    def test_rework_refuses_active_parallel_descendant(self):
        definition={"id":"parallel-gates","version":1,"title":"Parallel owner gate","steps":[
             {"key":"build","role":"implement","title":"Build"},
             {"key":"early","role":"gate","title":"Early approval","depends_on":["build"]},
             {"key":"parallel","role":"test","title":"Parallel","depends_on":["build"]},
             {"key":"final","role":"gate","title":"Final","depends_on":["early","parallel"]}]}
        self.ok("POST",W+"/templates",self.admin,definition)
        r=self.start_run(template_id="parallel-gates"); ids=self.tids(r)
        self.complete_step(ids["build"])
        receipt=self.action(ids["parallel"],"claim",self.b)
        before=self.snapshot()
        self.assertEqual(409,self.decision(r["id"],key="early",decision="rework",rework_step="build")[0])
        self.assertEqual(before,self.snapshot())
        self.action(ids["parallel"],"heartbeat",self.b,{"lease_id":receipt["lease_id"]})
        self.action(ids["parallel"],"release",self.b,{"lease_id":receipt["lease_id"]})
        self.assertEqual(200,self.decision(r["id"],key="early",decision="rework",rework_step="build")[0])

    def test_member_identity_is_not_same_as_owned_runner_identity(self):
        # Integrate the actual v0.3 authenticated identity/paired machine
        # entrypoints instead of synthetic principal dictionaries that would
        # bypass grant validation and private machine admission.
        one=self.ok("POST",P+"/members",self.admin,{"name":"Human owner A","role":"owner"})
        owner=one["credential"]["token"]; mid=one["member"]["id"]
        same=self.ok("POST",P+"/members/"+mid+"/credentials",self.admin,{})["credential"]["token"]
        different=self.ok("POST",P+"/members",self.admin,{"name":"Human owner B","role":"owner"})["credential"]["token"]
        def paired(parent,label):
            pairing=self.ok("POST",P+"/pairings",parent,{"label":label,"kind":"cli"})
            child=self.ok("POST","/pairings/redeem",None,{"code":pairing["code"]})["credential"]
            runner=self.ok("POST",P+"/runners/register",child["token"],{"label":label,"kind":"cli",
                     "ready":True,"reason":"ready"})["runner"]
            self.ok("PATCH",P+"/runners/"+runner["id"],self.admin,{"enabled":True})
            return child["token"],runner["id"]
        runner1,rid1=paired(owner,"Owner A runner one")
        runner2,rid2=paired(owner,"Owner A runner two")
        other_runner,other_id=paired(different,"Owner B private runner")
        self.ok("PATCH",P+"/routing",self.admin,{"mode":"mixed","runner_id":None})
        r=self.ok("POST",W+"/runs",owner,BODY)["run"]
        # Same human retry after token rotation must not create another DAG.
        self.assertEqual(r["id"],self.ok("POST",W+"/runs",same,BODY)["run"]["id"])
        ids=self.tids(r)
        for tid in ids.values():
            self.assertEqual(mid,self.ok("GET",P+"/tasks/"+tid,owner)["task"]["requester"]["member_id"])
        self.assertEqual(409,self.call("POST",P+f"/tasks/{ids['implement']}/claim",other_runner,{"runner_id":other_id})[0])
        self.assertEqual(409,self.call("POST",P+f"/tasks/{ids['implement']}/requester",different,{})[0])
        self.assertEqual(409,self.call("PATCH",P+f"/tasks/{ids['owner-approval']}/routing",owner,{"mode":"manual"})[0])
        receipt=self.action(ids["implement"],"claim",runner1,{"runner_id":rid1})
        self.action(ids["implement"],"submit",runner1,{"lease_id":receipt["lease_id"],"runner_id":rid1})
        # The human owner legitimately approves output from their own child.
        meta=self.ok("GET",P+f"/tasks/{ids['implement']}",owner)["task"]["workflow"]
        self.assertTrue(meta["can_approve"])
        self.assertFalse(self.ok("GET",P+f"/tasks/{ids['implement']}",runner1)["task"]["workflow"]["can_approve"])
        self.assertTrue(next(s for s in self.get(r["id"],owner)["steps"] if s["key"]=="implement")["can_approve"])
        self.action(ids["implement"],"approve",owner,{"note":"Reviewed child evidence"})
        self.assertEqual(409,self.call("POST",P+f"/tasks/{ids['critic']}/claim",runner1,{"runner_id":rid1})[0])
        # Another child execution credential can independently critique.
        self.assertIn("lease_id",self.action(ids["critic"],"claim",runner2,{"runner_id":rid2}))
        # Two tokens representing one human are not independent reviewers.
        self.ok("POST",W+"/templates",owner,self.simple())
        r2=self.ok("POST",W+"/runs",owner,{"template_id":"simple","version":1,"run_key":"synthetic-human-run"})["run"]
        ids2=self.tids(r2)
        receipt=self.action(ids2["build"],"claim",owner)
        self.action(ids2["build"],"submit",owner,{"lease_id":receipt["lease_id"]})
        meta=self.ok("GET",P+f"/tasks/{ids2['build']}",same)["task"]["workflow"]
        self.assertFalse(meta["can_approve"])
        self.assertTrue(meta["can_rework"])
        proof={"expected_attempt":meta["attempt"],"expected_submission_id":meta["submission_id"]}
        self.assertEqual(403,self.call("POST",P+f"/tasks/{ids2['build']}/approve",same,proof)[0])
        self.assertTrue(self.ok("GET",P+f"/tasks/{ids2['build']}",different)["task"]["workflow"]["can_approve"])
        self.action(ids2["build"],"approve",different,{"note":"Separate human review"})

    def test_legacy_adoption_preserves_independence_review_and_run_replay(self):
        old=self.server.auth.create_token("Legacy owner","owner","demo")
        other=self.ok("POST",P+"/members",self.admin,{"name":"Different human","role":"owner"})["credential"]
        definition=self.simple("adopted-independence")
        definition["steps"].insert(1,{"key":"critic","role":"critic","title":"Critic","depends_on":["build"],"independent_from":["build"]})
        definition["steps"][-1]["depends_on"]=["critic"]
        self.ok("POST",W+"/templates",self.admin,definition)
        body={"template_id":"adopted-independence","version":1,"run_key":"legacy-owner-run"}
        run=self.ok("POST",W+"/runs",old["token"],body)["run"]
        ids=self.tids(run)
        receipt=self.action(ids["build"],"claim",old["token"])
        self.action(ids["build"],"submit",old["token"],{"lease_id":receipt["lease_id"]})
        profile=self.ok("POST","/account/profile",old["token"],{"name":"Adopted owner"})
        mid=profile["member"]["id"]
        replacement=self.ok("POST",P+"/members/"+mid+"/credentials",self.admin,{})["credential"]
        token=replacement["token"]
        # Revocation must not erase the durable historical identity link.
        self.ok("DELETE",P+"/credentials/"+old["id"],self.admin,{})
        self.assertEqual(401,self.call("GET",W+"/runs/"+run["id"],old["token"])[0])
        replay=self.ok("POST",W+"/runs",token,body)
        self.assertTrue(replay["replayed"])
        self.assertEqual(run["id"],replay["run"]["id"])
        self.assertEqual(409,self.call("POST",W+"/runs",token,{**body,"title":"Different"})[0])
        meta=self.ok("GET",P+"/tasks/"+ids["build"],token)["task"]["workflow"]
        self.assertFalse(meta["can_approve"])
        self.assertFalse(next(x for x in self.get(run["id"],token)["steps"] if x["key"]=="build")["can_approve"])
        self.assertEqual(403,self.call("POST",P+"/tasks/"+ids["build"]+"/approve",token,
                         {"expected_attempt":meta["attempt"],"expected_submission_id":meta["submission_id"]})[0])
        self.action(ids["build"],"approve",other["token"],{"note":"Separate human reviewed"})
        self.assertEqual(409,self.call("POST",P+"/tasks/"+ids["critic"]+"/claim",token,{})[0])
        self.assertIsNone(self.ok("POST",P+"/tasks/claim-next",token,{"kind":"workflow_critic"})["task"])
        self.assertIsNone(self.ok("POST",P+"/agent/claim",token,{"kind":"workflow_critic"},"adopted-critic-denied")["task"])
        self.assertIsNone(self.context(token,"?kind=workflow_critic")["next_task"])
        self.complete_step(ids["critic"],self.a,other["token"])
        self.assertFalse(next(x for x in self.get(run["id"],token)["steps"] if x["key"]=="accept")["can_decide"])
        self.assertEqual(403,self.decision(run["id"],key="accept",token=token)[0])
        self.assertEqual(200,self.decision(run["id"],key="accept",token=other["token"])[0])
        # Identical local key used by a different member is a separate scope.
        distinct=self.ok("POST",W+"/runs",other["token"],body)
        self.assertFalse(distinct["replayed"])
        self.assertNotEqual(run["id"],distinct["run"]["id"])
        with closing(sqlite3.connect(self.db)) as c:
            audit=c.execute("SELECT credential_id,member_id FROM workboard_workflow_actors WHERE task_id=? AND action='submitted'",(ids["build"],)).fetchone()
        self.assertEqual((old["id"],""),audit)

    def test_mapped_gate_reviewer_public_member_and_exact_internal_audit(self):
        owner=self.ok("POST",P+"/members",self.admin,{"name":"Human gate reviewer","role":"owner"})
        credential=owner["credential"]
        member_id=owner["member"]["id"]
        self.ok("POST",W+"/templates",self.admin,self.simple())
        run=self.start_run(template_id="simple",run_key="gate-reviewer-privacy")
        ids=self.tids(run)
        self.complete_step(ids["build"])
        status,result=self.decision(run["id"],key="accept",token=credential["token"])
        self.assertEqual(200,status,result)
        for reader in (self.viewer,credential["token"]):
            task=self.ok("GET",P+"/tasks/"+ids["accept"],reader)["task"]
            step=next(x for x in self.get(run["id"],reader)["steps"] if x["key"]=="accept")
            for evidence in (task["review_evidence"],step["review_evidence"]):
                self.assertEqual(member_id,evidence["decision"]["reviewer_id"])
                self.assertEqual("Human gate reviewer",evidence["decision"]["reviewer"])
                self.assertNotIn(credential["id"],json.dumps(evidence))
            self.assertNotIn(credential["id"],json.dumps(task["notes"]))
            feed=self.ok("GET",P+"/events/feed?since=0&limit=100",reader)
            self.assertNotIn(credential["id"],json.dumps(feed))
        self.assertNotIn(credential["id"],json.dumps(result))
        with closing(sqlite3.connect(self.db)) as c:
            audit=c.execute("SELECT actor_id FROM workboard_events WHERE project_id=? AND task_id=? AND type='workflow_gate_approved'",
                            ("demo",ids["accept"])).fetchone()
        self.assertEqual((credential["id"],),audit)

    def test_frozen_run_digest_corruption_fails_closed(self):
        self.ok("POST",W+"/templates",self.admin,self.simple())
        run=self.start_run(template_id="simple",run_key="frozen-integrity-check")
        ids=self.tids(run)
        self.complete_step(ids["build"])
        with closing(sqlite3.connect(self.db)) as c:
            raw=c.execute("SELECT definition FROM workboard_workflow_runs WHERE id=?",(run["id"],)).fetchone()[0]
            modified=json.loads(raw); modified["title"]="Corrupted frozen definition"
            c.execute("UPDATE workboard_workflow_runs SET definition=? WHERE id=?",(json.dumps(modified),run["id"]))
            c.commit()
        self.assertEqual(409,self.call("GET",W+"/runs/"+run["id"],self.admin)[0])
        self.assertEqual(409,self.decision(run["id"],key="accept")[0])
        self.assertEqual("ready",self.ok("GET",P+"/tasks/"+ids["accept"],self.admin)["task"]["status"])

    def test_legacy_rows_preserved_by_additive_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            db=Path(tmp)/"legacy.sqlite"
            with closing(sqlite3.connect(db)) as c:
                c.executescript(_SCHEMA)
                c.execute("INSERT INTO workboard_projects VALUES(?,?,?,?,?,?)",("old","Old","","x","x",2))
                c.execute("INSERT INTO workboard_tasks(project_id,id,sequence,title,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                          ("old","T-1",1,"Retained","x","x"))
                c.commit()
                names=[r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")]
                snapshots={t:tuple(c.execute(f'SELECT * FROM "{t}"')) for t in names}
                schema={r[0]:r[1] for r in c.execute("SELECT name,sql FROM sqlite_master")}
            Board(db)
            with closing(sqlite3.connect(db)) as c:
                self.assertEqual(snapshots,{t:tuple(c.execute(f'SELECT * FROM "{t}"')) for t in names})
                self.assertEqual(schema,{r[0]:r[1] for r in c.execute("SELECT name,sql FROM sqlite_master") if r[0] in schema})
                for table in ("templates","runs","steps","actors"):
                    self.assertEqual(0,c.execute(f"SELECT count(*) FROM workboard_workflow_{table}").fetchone()[0])
                self.assertEqual([],c.execute("PRAGMA foreign_key_check").fetchall())


if __name__=="__main__":
    unittest.main()
