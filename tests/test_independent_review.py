"""Actual local HTTP decisions for independent scoped agent review. No live service."""
from __future__ import annotations

import concurrent.futures
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path

import test_agent_autonomy as fixture
from board.overview import actor_key
import test_member_control as browser_fixture

P = "/projects/demo"
GRANTS = P + "/review-delegations"
ROOT = Path(__file__).resolve().parents[1]


class IndependentReviewTest(unittest.TestCase):
    setUp = fixture.AgentAutonomyTest.setUp
    put = fixture.AgentAutonomyTest.put
    stop = fixture.AgentAutonomyTest.stop
    call = fixture.AgentAutonomyTest.call
    ok = fixture.AgentAutonomyTest.ok
    new = fixture.AgentAutonomyTest.new
    browser = browser_fixture.MemberControlTest.browser
    login = browser_fixture.MemberControlTest.login

    def path(self, task):
        return P + "/tasks/" + task

    def grant(self, actor, enabled=True, token=None):
        return self.call("PATCH", GRANTS, token or self.admin, {"credential_id": actor["id"], "enabled": enabled})

    def submit(self, task, actor=None, kind="review"):
        token = actor or self.a
        lease = self.ok("POST", self.path(task)+"/claim", token, {})["lease_id"]
        return self.ok("POST", self.path(task)+"/submit", token,
                       {"lease_id": lease, "summary": "Synthetic independently inspectable submission",
                        "evidence": ["Verified synthetic fixture"], "commit_sha": "a"*40, "review_kind": kind})["task"]

    def ref(self, task, token=None):
        return self.ok("GET", self.path(task)+"/independent-review", token or self.b)

    def decide(self, task, ref, token=None, action="approve", note="", key=None, **extra):
        return self.call("POST", self.path(task)+"/independent-review", token or self.b,
                         {"decision": action, "expected_submission_id": ref["submission_id"],
                          "expected_review_digest": ref["review_digest"], "note": note, **extra}, key)

    def dump(self):
        with closing(sqlite3.connect(self.db.resolve().as_uri()+"?mode=ro",uri=True)) as c:
            return list(c.iterdump())

    def cli(self, token, *args, ok=True):
        env = {k:v for k,v in os.environ.items() if not k.startswith("BOARD_")}
        env.update(BOARD_URL=self.base.removesuffix("/api/v1"), BOARD_PROJECT="demo", BOARD_TOKEN=token)
        result=subprocess.run([sys.executable,"-B",str(ROOT/"boardctl.py"),*args],cwd=ROOT,env=env,capture_output=True,text=True,timeout=20)
        self.assertEqual(result.returncode==0,ok,"Explicit local CLI outcome differs; output not echoed")
        self.assertFalse(token in result.stdout or token in result.stderr)
        return json.loads(result.stdout) if ok else None

    def test_default_opt_in_real_approval_and_attribution(self):
        task=self.new();original=self.submit(task);dependent=self.new("Depends",depends_on=[task])
        route=self.path(task)+"/independent-review"
        self.assertEqual(self.call("GET",route,self.b)[0],403)
        self.assertEqual(self.call("GET",GRANTS,self.viewer)[0],403)
        self.assertEqual(self.call("GET",GRANTS,self.other)[0],403)
        self.assertEqual(self.call("GET",GRANTS)[0],401)
        self.assertEqual(self.ok("GET",GRANTS,self.b),{"can_manage":False,"can_review":False})
        self.assertEqual(self.grant(self.agent_b,token=self.a)[0],403)
        self.assertEqual(self.grant(self.agent_b)[0],200)
        self.assertEqual(self.ok("GET",GRANTS,self.b),{"can_manage":False,"can_review":True})
        self.assertEqual(self.grant(self.agent_a)[0],200)
        self.assertEqual(self.call("GET",route,self.a)[0],403)
        before=self.dump();ref=self.ref(task);self.assertEqual(self.dump(),before)
        self.assertEqual(ref["submitter_key"],actor_key("demo",self.agent_a["id"]))
        self.assertEqual(ref["commit_sha"],"a"*40)
        self.assertRegex(ref["review_digest"],r"^[a-f0-9]{64}$")
        self.assertNotIn(self.agent_a["id"],json.dumps(ref))
        self.assertEqual(self.decide(task,ref,token=self.a)[0],403)
        self.assertEqual(self.call("POST",self.path(task)+"/approve",self.b,{"note":"Not a manager"})[0],403)
        self.assertEqual(self.decide(task,ref,token=self.other)[0],403)
        status,receipt=self.decide(task,ref,key="explicit-review-idempotency")
        self.assertEqual(status,200);self.assertEqual(receipt["status"],"done")
        final=self.ok("GET",self.path(task),self.admin)["task"]
        self.assertEqual(final["status"],"done");self.assertIsNone(final.get("direct_completion"))
        evidence=dict(final["review_evidence"]);decision=evidence.pop("decision")
        self.assertEqual(evidence,original["review_evidence"])
        self.assertEqual(decision["method"],"delegated_agent_review");self.assertEqual(decision["reviewer"],"B")
        self.assertEqual(decision["reviewer_key"],actor_key("demo",self.agent_b["id"]))
        self.assertEqual(decision["submission_id"],ref["submission_id"]);self.assertEqual(decision["review_digest"],ref["review_digest"])
        self.assertEqual(decision["note"],"")
        self.assertTrue(self.ok("GET",self.path(dependent),self.admin)["task"]["claimable"])
        metrics=self.ok("GET",P+"/overview/metrics",self.viewer)
        self.assertEqual(metrics["throughput"]["approved_attempts"],1);self.assertEqual(metrics["throughput"]["direct_completions"],0)
        self.assertEqual(metrics["by_actor"]["rows"][0]["actor_key"],actor_key("demo",self.agent_a["id"]))
        with closing(sqlite3.connect(self.db)) as c:
            rows=c.execute("SELECT actor_id,details FROM workboard_events WHERE project_id='demo' AND task_id=? AND type='approved'",(task,)).fetchall()
        self.assertEqual(len(rows),1);self.assertEqual(rows[0][0],self.agent_b["id"]);self.assertEqual(json.loads(rows[0][1])["method"],"delegated_agent_review")
        self.assertEqual(self.decide(task,ref,key="explicit-review-idempotency")[0],200)
        self.assertEqual(self.decide(task,ref)[0],409)
        self.assertEqual(self.ok("GET",P+"/completion-policy",self.admin)["completion_policy"]["mode"],"review_required")
        self.assertEqual(self.grant(self.agent_b,False)[0],200)
        self.assertFalse(self.ok("GET",GRANTS,self.b)["can_review"])

    def test_stale_reference_rework_and_revocation(self):
        self.assertEqual(self.grant(self.agent_b)[0],200)
        task=self.new();self.submit(task);old=self.ref(task)
        self.assertEqual(self.decide(task,old,action="rework")[0],400)
        self.assertEqual(self.decide(task,old,note=self.a)[0],400)
        self.assertEqual(self.decide(task,old,runner_id=[])[0],400)
        self.assertEqual(self.decide(task,{**old,"review_digest":"0"*64})[0],409)
        self.assertEqual(self.decide(task,old,action="rework",note="Actual synthetic check needs correction")[0],200)
        self.assertEqual(self.ok("GET",self.path(task),self.admin)["task"]["status"],"ready")
        self.submit(task);fresh=self.ref(task)
        self.assertNotEqual(old["submission_id"],fresh["submission_id"]);self.assertNotEqual(old["review_digest"],fresh["review_digest"])
        self.assertEqual(self.decide(task,old)[0],409)
        self.assertEqual(self.grant(self.agent_b,False)[0],200)
        self.assertEqual(self.decide(task,fresh)[0],403)
        self.assertEqual(self.ok("GET",self.path(task),self.admin)["task"]["status"],"review")
        # Original manager workflow remains available without delegated fields.
        self.assertEqual(self.call("POST",self.path(task)+"/approve",self.admin,{"note":"Ordinary manager review"})[0],200)

    def test_no_scope_escalation_or_nonordinary_workflow_decisions(self):
        self.assertEqual(self.grant(self.agent_b)[0],200)
        other=self.ok("GET","/me",self.other);viewer=self.ok("GET","/me",self.viewer);admin=self.ok("GET","/me",self.admin)
        for actor in (other,viewer,admin,{"id":"tok_"+"f"*24}):self.assertEqual(self.grant(actor)[0],403)
        owner=self.server.auth.create_token("Owner elsewhere","owner","other")
        self.assertEqual(self.grant(self.agent_a,token=owner["token"])[0],403)
        human=self.ok("POST",P+"/members",self.admin,{"name":"Human contributor","role":"agent"})["credential"]
        self.assertEqual(self.grant(human)[0],403)
        ready=self.new();self.assertEqual(self.call("GET",self.path(ready)+"/independent-review",self.b)[0],409)
        play=self.new();self.submit(play,kind="playtest");self.assertEqual(self.call("GET",self.path(play)+"/independent-review",self.b)[0],409)
        held=self.new();self.submit(held)
        with closing(sqlite3.connect(self.db)) as c:
            c.execute("UPDATE workboard_tasks SET owner_hold=1 WHERE project_id='demo' AND id=?",(held,));c.commit()
        self.assertEqual(self.call("GET",self.path(held)+"/independent-review",self.b)[0],409)
        prerequisite=self.new();self.submit(prerequisite);self.ok("POST",self.path(prerequisite)+"/approve",self.admin,{})
        dep=self.new("Needs actual dependency",depends_on=[prerequisite]);self.submit(dep)
        with closing(sqlite3.connect(self.db)) as c:
            c.execute("UPDATE workboard_tasks SET status='blocked' WHERE project_id='demo' AND id=?",(prerequisite,));c.commit()
        self.assertEqual(self.call("GET",self.path(dep)+"/independent-review",self.b)[0],409)
        legacy=self.new();self.submit(legacy)
        with closing(sqlite3.connect(self.db)) as c:
            c.execute("DELETE FROM workboard_events WHERE project_id='demo' AND task_id=? AND type='submitted'",(legacy,));c.commit()
        self.assertEqual(self.call("GET",self.path(legacy)+"/independent-review",self.b)[0],409)
        run=self.ok("POST",P+"/workflows/runs",self.admin,{"template_id":"quality-pipeline","version":1,"run_key":"delegated-test"})["run"]
        first=next(s["task_id"] for s in run["steps"] if s["role"]!="gate" and s.get("can_claim"))
        self.submit(first)
        self.assertEqual(self.call("GET",self.path(first)+"/independent-review",self.b)[0],409)
        self.assertEqual(self.call("POST",self.path(first)+"/independent-review",self.b,{"decision":"approve","expected_submission_id":1,"expected_review_digest":"0"*64})[0],409)
        self.assertEqual(self.ok("GET",self.path(first),self.admin)["task"]["status"],"review")

    def test_secret_keys_rejected_before_durable_replay_fence(self):
        submitted=self.new(); self.submit(submitted)
        active=self.new("Separate active task")
        lease=self.ok("POST",self.path(active)+"/claim",self.a,{})["lease_id"]
        grant={"credential_id":self.agent_b["id"],"enabled":True}
        secret_cases=(("actual scoped bearer",self.b),("session shape","aws_"+"X"*43),
                      ("pairing shape","awp_"+"X"*43),("actual active lease",lease))
        before=self.dump()
        for label,key in secret_cases:
            with self.subTest(route="grant",kind=label):
                self.assertEqual(self.call("PATCH",GRANTS,self.admin,grant,key)[0],400)
        self.assertEqual(self.dump(),before,"Rejected keys must not allocate a grant or a durable replay fence")
        self.assertEqual(self.call("PATCH",GRANTS,self.admin,grant,"review-grant-safe-01")[0],200)
        ref=self.ref(submitted)
        before=self.dump()
        for label,key in secret_cases:
            with self.subTest(route="decision",kind=label):
                self.assertEqual(self.decide(submitted,ref,key=key)[0],400)
        self.assertEqual(self.dump(),before,"Rejected keys must not create a decision or a durable replay fence")
        self.assertEqual(self.decide(submitted,ref,key="review-decision-safe-01")[0],200)
        self.assertEqual(self.decide(submitted,ref,key="review-decision-safe-01")[0],200)
        with closing(sqlite3.connect(self.db)) as db:
            # Only the two controlled safe replay keys, not secrets.
            found=db.execute("SELECT key FROM request_fences WHERE key IN (?,?) ORDER BY key",
                             ("review-grant-safe-01","review-decision-safe-01")).fetchall()
            self.assertEqual(found,[("review-decision-safe-01",),("review-grant-safe-01",)])
            n=db.execute("SELECT COUNT(*) FROM workboard_events WHERE project_id='demo' AND task_id=? AND type='approved'",(submitted,)).fetchone()[0]
            self.assertEqual(n,1)
        self.assertEqual(self.ok("GET",self.path(active),self.admin)["task"]["status"],"in_progress")

    def test_browser_identity_and_csrf_grant_guard(self):
        admin_cookie, admin_id = self.login(self.admin)
        reviewer_cookie, reviewer_id = self.login(self.b)
        body = {"credential_id": self.agent_b["id"], "enabled": True}
        before = self.ok("GET", GRANTS, self.admin)
        self.assertEqual(self.browser("PATCH", GRANTS, body, cookie=admin_cookie, identity=admin_id, csrf=False)[0],403)
        self.assertEqual(self.browser("PATCH", GRANTS, body, cookie=reviewer_cookie, identity=reviewer_id)[0],403)
        self.assertEqual(self.browser("PATCH", GRANTS, body, cookie=admin_cookie, identity=reviewer_id)[0],409)
        self.assertEqual(self.ok("GET", GRANTS, self.admin),before)
        granted = self.browser("PATCH", GRANTS, body, cookie=admin_cookie, identity=admin_id)
        self.assertEqual(granted[0],200)
        self.assertEqual(granted[1],body)
        self.assertEqual(self.browser("GET",GRANTS,cookie=reviewer_cookie,identity=reviewer_id)[1],
                         {"can_manage":False,"can_review":True})
        # A stale credential can never alter this owner's grant, even when
        # requesting the opposite permission to a previously observed value.
        body["enabled"] = False
        self.assertEqual(self.browser("PATCH", GRANTS, body, cookie=reviewer_cookie, identity=admin_id)[0],409)
        self.assertTrue(self.ok("GET",GRANTS,self.b)["can_review"])
        self.assertEqual(self.browser("PATCH", GRANTS, body, cookie=admin_cookie, identity=admin_id)[0],200)
        self.assertFalse(self.ok("GET",GRANTS,self.b)["can_review"])

    def test_registered_runner_binding_and_revoked_parent(self):
        human=self.ok("POST",P+"/members",self.admin,{"name":"Reviewer human","role":"agent"})["credential"]
        pair=self.ok("POST",P+"/pairings",human["token"],{"label":"Review runner","kind":"cli","ttl_seconds":300})
        child=self.ok("POST","/pairings/redeem",None,{"code":pair["code"]})["credential"]
        runner=self.ok("POST",P+"/runners/register",child["token"],{"label":"Review runner","kind":"cli","ready":True,"reason":"ready"})["runner"]
        self.assertEqual(self.grant(child)[0],200)
        task=self.new();self.submit(task);ref=self.ref(task,child["token"])
        self.assertEqual(self.decide(task,ref,token=child["token"])[0],403)
        self.assertEqual(self.decide(task,ref,token=child["token"],runner_id=runner["id"])[0],409)
        self.ok("PATCH",P+"/runners/"+runner["id"],self.admin,{"enabled":True})
        self.assertEqual(self.decide(task,ref,token=child["token"],runner_id="runner_"+"a"*32)[0],403)
        self.assertEqual(self.decide(task,ref,token=child["token"],runner_id=runner["id"])[0],200)
        other=self.new();self.submit(other);ref2=self.ref(other,child["token"])
        self.assertEqual(self.call("DELETE","/tokens/"+human["id"],self.admin)[0],200)
        self.assertEqual(self.decide(other,ref2,token=child["token"],runner_id=runner["id"])[0],401)
        self.assertEqual(self.ok("GET",self.path(other),self.admin)["task"]["status"],"review")

    def test_concurrent_distinct_reviewers_one_decision_and_cli_guard(self):
        c=self.server.auth.create_token("B","agent","demo")
        self.assertEqual(self.grant(self.agent_b)[0],200);self.assertEqual(self.grant(c)[0],200)
        task=self.new();self.submit(task);ref=self.cli(self.b,"independent-review",task)
        self.assertEqual(ref,self.ref(task,c["token"]))
        self.cli(self.b,"independent-review",task,"--decision","approve",ok=False)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures=[pool.submit(self.decide,task,ref,token=t) for t in (self.b,c["token"])]
            results=sorted(f.result()[0] for f in futures)
        self.assertEqual(results,[200,409])
        with closing(sqlite3.connect(self.db)) as db:
            n=db.execute("SELECT COUNT(*) FROM workboard_events WHERE project_id='demo' AND task_id=? AND type='approved'",(task,)).fetchone()[0]
        self.assertEqual(n,1)
        task2=self.new();self.submit(task2);ref2=self.cli(self.b,"independent-review",task2)
        receipt=self.cli(self.b,"independent-review",task2,"--decision","approve","--expected-submission-id",str(ref2["submission_id"]),"--expected-review-digest",ref2["review_digest"],"--confirm")
        self.assertEqual(receipt["status"],"done")


if __name__ == "__main__":
    unittest.main()
