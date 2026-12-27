"""Integrated paired-member claim/usage and private sharing gates."""
import concurrent.futures
import json
import sqlite3
import unittest
from contextlib import closing

import test_member_control as fixture

P="/projects/demo"
O=P+"/oversight"


class OversightMemberTest(unittest.TestCase):
    setUp=fixture.MemberControlTest.setUp
    put=fixture.MemberControlTest.put
    stop=fixture.MemberControlTest.stop
    call=fixture.MemberControlTest.call
    ok=fixture.MemberControlTest.ok
    adopt=fixture.MemberControlTest.adopt
    add_member=fixture.MemberControlTest.add_member
    pair=fixture.MemberControlTest.pair
    redeem=fixture.MemberControlTest.redeem
    runner=fixture.MemberControlTest.runner
    enable=fixture.MemberControlTest.enable
    task=fixture.MemberControlTest.task
    login=fixture.MemberControlTest.login
    browser=fixture.MemberControlTest.browser

    def child(self,parent,label):
        child=self.redeem(self.pair(parent["token"],label,"cli"))
        rid=self.runner(child)["id"]
        self.enable(rid)
        self.ok("PATCH",O+"/capabilities/"+rid,child["token"],{"model_tiers":["basic","standard"],"languages":["python"]})
        return child,rid

    def test_adopted_exhausted_cap_applies_to_rotation_and_paired_child(self):
        old=self.agent_a
        task=self.task(self.admin,"Legacy reported task")["id"]
        lease=self.ok("POST",P+f"/tasks/{task}/claim",old["token"],{})["lease_id"]
        report={"lease_id":lease,"report_id":"legacy-usage","provider":"local",
                "model_tier":"basic","input_tokens":10,"output_tokens":4,"reported_usd_micros":7}
        self.ok("POST",O+f"/usage/{task}",old["token"],report)
        self.ok("POST",P+f"/tasks/{task}/release",old["token"],{"lease_id":lease})
        self.ok("PATCH",O+"/policy/"+old["id"],self.admin,{"daily_reported_tokens":14})
        member=self.adopt(old["token"],"Legacy budget member")["member"]
        parent=self.ok("POST",P+"/members/"+member["id"]+"/credentials",self.admin,{})["credential"]
        child,rid=self.child(parent,"Fixture inherited")
        attributed=self.task(parent["token"],"Member-owned candidate")["id"]
        self.ok("PATCH",P+"/routing",self.admin,{"mode":"mixed"})
        self.ok("DELETE",P+"/credentials/"+old["id"],self.admin,{})
        self.ok("PATCH",O+"/policy/"+member["id"],self.admin,{"daily_reported_tokens":100})
        for credential,body in ((parent,{}),(child,{"runner_id":rid})):
            self.assertEqual(409,self.call("POST",P+f"/tasks/{attributed}/claim",credential["token"],body)[0])
            self.assertIsNone(self.ok("POST",P+"/tasks/claim-next",credential["token"],body)["task"])
            self.assertIsNone(self.ok("POST",P+"/agent/claim",credential["token"],body,"inherited-"+credential["id"])["task"])
            suffix="?runner_id="+rid if body else ""
            self.assertEqual("blocked",self.ok("GET",P+"/agent/context"+suffix,credential["token"])["state"])
        subject=self.ok("GET",O+"/policy",child["token"])["subjects"]
        self.assertNotIn(old["id"],json.dumps(subject))
        effective=next(x for x in subject if x["subject_id"]==member["id"])
        self.assertEqual(14,effective["policy"]["daily_reported_tokens"])
        inherited=next(x for x in self.ok("GET",O+"/policy",self.admin)["subjects"] if x["subject_id"]==old["id"])
        self.assertEqual((member["id"],14,7),(inherited["inherited_member_id"],inherited["tokens"],inherited["reported_usd_micros"]))
        self.assertEqual("inherited_member_aggregate",inherited["limit_basis"])
        self.assertEqual([],self.ok("GET",O+"/requirements/"+attributed,self.viewer)["candidates"])
        # Unrelated member / legacy credential is unconstrained, and cannot
        # clear the inherited cap; owner can explicitly remove the old policy.
        self.assertEqual(403,self.call("PATCH",O+"/policy/"+old["id"],self.b,{})[0])
        other_lease=self.ok("POST",P+f"/tasks/{task}/claim",self.b,{})["lease_id"]
        self.ok("POST",P+f"/tasks/{task}/release",self.b,{"lease_id":other_lease})
        self.ok("PATCH",O+"/policy/"+old["id"],self.admin,{})
        self.assertEqual(200,self.call("POST",P+f"/tasks/{attributed}/claim",child["token"],{"runner_id":rid})[0])

    def test_inherited_active_and_reservation_limits_are_atomic(self):
        old=self.agent_a
        self.ok("PATCH",O+"/policy/"+old["id"],self.admin,{"max_active":1,"daily_reported_tokens":15,"daily_reported_usd_micros":15})
        member=self.adopt(old["token"],"Legacy concurrency member")["member"]
        parent=self.ok("POST",P+"/members/"+member["id"]+"/credentials",self.admin,{})["credential"]
        stable=next(r for r in self.ok("GET",O+"/policy",self.admin)["subjects"] if r["subject_id"]==member["id"])
        self.assertIsNone(stable["policy"]["max_active"])
        self.assertEqual(1,stable["effective_policy"]["max_active"])
        self.assertEqual(1,stable["inherited_policy_count"])
        a,r1=self.child(parent,"Fixture first inherited")
        b,r2=self.child(parent,"Fixture second inherited")
        tasks=[self.task(parent["token"],"Member scope "+str(i))["id"] for i in range(2)]
        for t in tasks:
            self.ok("PATCH",O+"/requirements/"+t,self.admin,{"reserve_tokens":10,"reserve_usd_micros":10})
        self.ok("PATCH",P+"/routing",self.admin,{"mode":"any"})
        pairs=list(zip(tasks,(a,b),(r1,r2)))
        def claim(pair):
            t,child,rid=pair
            return self.call("POST",P+f"/tasks/{t}/claim",child["token"],{"runner_id":rid})
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            outcomes=list(pool.map(claim,pairs))
        self.assertEqual([200,409],sorted(s for s,_ in outcomes))
        i=next(i for i,(status,_) in enumerate(outcomes) if status==200)
        task,child,rid=pairs[i]
        lease=outcomes[i][1]["lease_id"]
        # Existing lease continues despite inherited exhaustion; reservation
        # is released only after the actual lease ends.
        self.ok("POST",P+f"/tasks/{task}/heartbeat",child["token"],{"lease_id":lease,"runner_id":rid})
        inherited=next(x for x in self.ok("GET",O+"/policy",self.admin)["subjects"] if x["subject_id"]==old["id"])
        self.assertEqual(1,inherited["active"])
        self.assertEqual({"tokens":10,"usd_micros":10},inherited["reserved"])
        self.ok("POST",P+f"/tasks/{task}/release",child["token"],{"lease_id":lease,"runner_id":rid})
        self.assertEqual(200,claim(pairs[1-i])[0])

    def test_paired_concurrency_attribution_reporting_and_revocation(self):
        member,parent=self.add_member("Fixture owner","owner")
        a,r1=self.child(parent,"Fixture first")
        b,r2=self.child(parent,"Fixture second")
        self.ok("PATCH",P+"/routing",self.admin,{"mode":"any"})
        self.ok("PATCH",O+"/policy/"+member["id"],self.admin,{"max_active":1,"daily_reported_tokens":30})
        tasks=[self.task(parent["token"],"Fixture task "+str(i),requirements={"min_tier":"basic","reserve_tokens":10})["id"] for i in range(2)]
        pairs=list(zip(tasks,(a,b),(r1,r2)))
        def claim(pair):
            t,child,rid=pair
            return self.call("POST",P+f"/tasks/{t}/claim",child["token"],{"runner_id":rid})
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            outcomes=list(pool.map(claim,pairs))
        self.assertEqual([200,409],sorted(s for s,_ in outcomes))
        i=next(i for i,(s,_) in enumerate(outcomes) if s==200)
        task,child,rid=pairs[i]
        other_task,other,other_rid=pairs[1-i]
        lease=outcomes[i][1]["lease_id"]
        report={"lease_id":lease,"runner_id":rid,"report_id":"actual-usage","provider":"local",
                "model_tier":"basic","input_tokens":10,"output_tokens":5}
        self.assertEqual(409,self.call("PATCH",O+"/policy/"+child["id"],self.admin,{"max_active":2})[0])
        self.assertEqual(409,self.call("POST",O+f"/usage/{task}",other["token"],report)[0])
        self.ok("POST",O+f"/usage/{task}",child["token"],report)
        own=self.ok("GET",O+"/policy",other["token"])
        self.assertEqual({member["id"],"*"},set(r["subject_id"] for r in own["subjects"]))
        ledger=next(r for r in own["subjects"] if r["subject_id"]==member["id"])
        self.assertEqual(15,ledger["tokens"]);self.assertEqual(1,ledger["active"])
        self.assertEqual(10,ledger["reserved"]["tokens"])
        viewer=self.ok("GET",O+"/policy",self.viewer)
        self.assertEqual(["*"],[r["subject_id"] for r in viewer["subjects"]])
        self.ok("PATCH",O+"/policy/"+member["id"],self.admin,{"max_active":0,"daily_reported_tokens":30})
        self.ok("POST",P+f"/tasks/{task}/heartbeat",child["token"],{"lease_id":lease,"runner_id":rid})
        self.assertTrue(self.ok("POST",O+f"/usage/{task}",child["token"],report)["replayed"])
        self.ok("POST",P+f"/tasks/{task}/release",child["token"],{"lease_id":lease,"runner_id":rid})
        self.assertEqual(409,claim((other_task,other,other_rid))[0])
        self.ok("PATCH",O+"/policy/"+member["id"],self.admin,{"max_active":1,"daily_reported_tokens":20})
        self.assertEqual(409,claim((other_task,other,other_rid))[0])
        self.ok("PATCH",O+"/policy/"+member["id"],self.admin,{"max_active":1,"daily_reported_tokens":30})
        self.assertEqual(200,claim((other_task,other,other_rid))[0])
        self.ok("DELETE","/tokens/"+parent["id"],self.admin)
        self.assertEqual(401,self.call("GET",O+"/policy",other["token"])[0])
        self.assertEqual(401,self.call("POST",O+f"/usage/{task}",child["token"],report)[0])
        with closing(sqlite3.connect(self.db)) as c:
            records=list(c.execute("SELECT actor_id,subject_id,input_tokens,output_tokens FROM workboard_usage_reports"))
            self.assertEqual([(child["id"],member["id"],10,5)],records)
            self.assertNotIn(lease,"\n".join(c.iterdump()).split("workboard_usage_reports")[-1])

    def test_private_sharing_and_browser_reporting_boundaries(self):
        alice,ap=self.add_member("Fixture requester","owner")
        bob,bp=self.add_member("Fixture runner owner","agent")
        child,rid=self.child(bp,"Fixture private")
        self.ok("PATCH",P+"/routing",self.admin,{"mode":"any"})
        t=self.task(ap["token"],"Private candidate",requirements={"languages":["python"]})["id"]
        get=lambda:self.ok("GET",O+"/requirements/"+t,self.viewer)["candidates"]
        self.assertEqual([],get())
        self.assertEqual(409,self.call("POST",P+f"/tasks/{t}/claim",child["token"],{"runner_id":rid})[0])
        share=self.ok("PATCH",P+"/runners/"+rid+"/sharing",bp["token"],{"mode":"members","member_ids":[alice["id"]],"include_unattributed":False})["runner"]["sharing"]
        self.assertEqual([],get())
        self.ok("POST",P+"/runners/"+rid+"/sharing-consent",child["token"],{"generation":share["generation"],"allow":True})
        self.assertEqual([rid],[x["runner_id"] for x in get()])
        cookie,identity=self.login(bp["token"])
        self.assertEqual(403,self.browser("PATCH",O+"/capabilities/"+rid,{"model_tiers":["advanced"]},cookie=cookie,identity=identity)[0])
        lease=self.ok("POST",P+f"/tasks/{t}/claim",child["token"],{"runner_id":rid})["lease_id"]
        report={"lease_id":lease,"runner_id":rid,"evidence_id":"actual-test","record":{"kind":"summary","label":"Fixture proof"}}
        self.assertEqual(403,self.browser("POST",O+"/evidence/"+t,report,cookie=cookie,identity=identity)[0])
        self.ok("POST",O+"/evidence/"+t,child["token"],report)
        # Shared access revoked mid-lease: reporting still allowed for already
        # active work; a new claim is denied after release.
        self.ok("PATCH",P+"/runners/"+rid+"/sharing",bp["token"],{"mode":"private","member_ids":[],"include_unattributed":False})
        self.assertTrue(self.ok("POST",O+"/evidence/"+t,child["token"],report)["replayed"])
        self.ok("POST",P+f"/tasks/{t}/release",child["token"],{"lease_id":lease,"runner_id":rid})
        self.assertEqual([],get())
        self.assertEqual(409,self.call("POST",P+f"/tasks/{t}/claim",child["token"],{"runner_id":rid})[0])


    def test_workflow_independence_preserved_in_claim_and_recommendation(self):
        # Legacy registered workers are valid on unattributed workflow tasks,
        # but an upstream implementation credential cannot critique itself.
        runners=[]
        for token in (self.a,self.b):
            r=self.ok("POST",P+"/runners/register",token,{"label":"Fixture workflow runner","kind":"cli","ready":True,"reason":"ready"})["runner"]["id"]
            self.enable(r)
            self.ok("PATCH",O+"/capabilities/"+r,token,{"model_tiers":["basic"]})
            runners.append(r)
        self.ok("PATCH",P+"/routing",self.admin,{"mode":"any"})
        run=self.ok("POST",P+"/workflows/runs",self.admin,{"template_id":"quality-pipeline","version":1,"run_key":"fixture-oversight-run"})["run"]
        ids={s["key"]:s["task_id"] for s in run["steps"]}
        build,critic=ids["implement"],ids["critic"]
        self.ok("PATCH",O+"/requirements/"+critic,self.admin,{"min_tier":"basic"})
        claim=self.ok("POST",P+f"/tasks/{build}/claim",self.a,{"runner_id":runners[0]})
        self.ok("POST",P+f"/tasks/{build}/submit",self.a,{"runner_id":runners[0],"lease_id":claim["lease_id"],"summary":"Actual fixture implementation"})
        meta=self.ok("GET",P+f"/tasks/{build}",self.admin)["task"]["workflow"]
        self.ok("POST",P+f"/tasks/{build}/approve",self.admin,{"note":"Fixture independent review","expected_attempt":meta["attempt"],"expected_submission_id":meta["submission_id"]})
        get=lambda:self.ok("GET",O+"/requirements/"+critic,self.viewer)["candidates"]
        self.assertEqual([runners[1]],[r["runner_id"] for r in get()])
        self.assertEqual(409,self.call("POST",P+f"/tasks/{critic}/claim",self.a,{"runner_id":runners[0]})[0])
        self.assertIsNone(self.ok("POST",P+"/agent/claim",self.a,{"runner_id":runners[0],"kind":"workflow_critic"},"fixture-no-self-review")["task"])
        self.ok("PATCH",P+"/workflows/runs/"+run["id"]+"/hold",self.admin,{"hold":True,"reason":"Fixture hold"})
        self.assertEqual([],get())
        self.ok("PATCH",P+"/workflows/runs/"+run["id"]+"/hold",self.admin,{"hold":False,"reason":"Fixture resume"})
        self.assertEqual([runners[1]],[r["runner_id"] for r in get()])
        self.assertEqual(200,self.call("POST",P+f"/tasks/{critic}/claim",self.b,{"runner_id":runners[1]})[0])


if __name__=="__main__":
    unittest.main()
