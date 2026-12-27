"""Real-HTTP synthetic oversight, routing and cost/evidence boundaries."""
from __future__ import annotations

import concurrent.futures
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

from board.domain import Board
import test_runner_routing as routing_fixture

P="/projects/demo"
O=P+"/oversight"


class OversightTest(unittest.TestCase):
    setUp=routing_fixture.RunnerRoutingTest.setUp
    put=routing_fixture.RunnerRoutingTest.put
    stop=routing_fixture.RunnerRoutingTest.stop
    call=routing_fixture.RunnerRoutingTest.call
    ok=routing_fixture.RunnerRoutingTest.ok
    new=routing_fixture.RunnerRoutingTest.new
    context=routing_fixture.RunnerRoutingTest.context
    registered=routing_fixture.RunnerRoutingTest.registered
    register=routing_fixture.RunnerRoutingTest.register
    enable=routing_fixture.RunnerRoutingTest.enable
    policy=routing_fixture.RunnerRoutingTest.policy
    compact=routing_fixture.RunnerRoutingTest.compact

    def caps(self,rid,token=None,**profile):
        return self.ok("PATCH",O+f"/capabilities/{rid}",token or self.a,{
            "languages":["python"],"tools":["git","pytest"],"gpu_class":"discrete",
            "model_tiers":["basic","standard"],"repositories":["demo"],**profile})["capabilities"]

    def report(self,task,lease,report_id="usage-one",**extra):
        return {"report_id":report_id,"lease_id":lease,"provider":"local","model_tier":"basic",
                "input_tokens":10,"output_tokens":4,**extra}

    def release(self,task,lease,token=None,rid=None):
        body={"lease_id":lease}
        if rid: body["runner_id"]=rid
        return self.ok("POST",P+f"/tasks/{task}/release",token or self.a,body)

    def test_scoped_report_review_and_atomic_requirements(self):
        r1=self.register()["id"]; r2=self.register(self.b,"Other device","cli")["id"]
        self.enable(r1); self.enable(r2); self.policy("any")
        c1=self.caps(r1)
        self.caps(r2,self.b,languages=["rust"],model_tiers=["advanced"])
        self.assertEqual("self_reported",c1["source"])
        self.assertFalse(c1["owner_reviewed"])
        for bad in ({"repositories":["C:/Users/secret"]},{"repositories":["192.168.1.1"]},
                    {"model_tiers":["sk-credential"]},{"gpu_class":"unknown"},{"hostname":"localhost"}):
            self.assertEqual(400,self.call("PATCH",O+f"/capabilities/{r1}",self.a,bad)[0])
        self.assertEqual(403,self.call("PATCH",O+f"/capabilities/{r1}",self.b,{})[0])
        self.assertEqual(403,self.call("PATCH",O+f"/capabilities/{r1}",self.other,{})[0])
        self.assertEqual(403,self.call("PATCH",O+f"/capabilities/{r1}/review",self.a,
                                      {"expected_digest":c1["digest"],"reviewed":True})[0])
        self.assertEqual(403,self.call("POST",P+"/tasks",self.a,{"title":"No owner approval",
                                      "requirements":{"owner_reviewed":True}})[0])
        task=self.new(requirements={"languages":["python"],"tools":["pytest"],"min_gpu":"discrete",
                                    "min_tier":"basic","max_tier":"standard","repository":"demo","owner_reviewed":True})
        self.assertEqual("blocked",self.context(self.a,f"?runner_id={r1}")["state"])
        self.assertIsNone(self.ok("POST",P+"/tasks/claim-next",self.a,{"runner_id":r1})["task"])
        self.ok("PATCH",O+f"/capabilities/{r1}/review",self.admin,{"expected_digest":c1["digest"],"reviewed":True})
        result=self.ok("GET",O+f"/requirements/{task}",self.viewer)
        self.assertEqual([{"runner_id":r1,"model_tier":"basic","source":"reported_capabilities"}],result["candidates"])
        self.assertEqual("ready",self.context(self.a,f"?runner_id={r1}")["state"])
        for path,body,key in ((P+f"/tasks/{task}/claim",{"runner_id":r2},None),
                              (P+"/tasks/claim-next",{"runner_id":r2},None),
                              (P+"/agent/claim",{"runner_id":r2},"other")):
            status,out=self.call("POST",path,self.b,body,key)
            self.assertTrue(status==409 or (status==200 and out["task"] is None))
        self.assertEqual([],self.ok("GET",P+f"/tasks?claimable=true&runner_id={r2}",self.b)["tasks"])
        changed=self.caps(r1,tools=["git"])
        self.assertFalse(changed["owner_reviewed"])
        self.assertEqual(409,self.call("PATCH",O+f"/capabilities/{r1}/review",self.admin,
                                      {"expected_digest":c1["digest"],"reviewed":True})[0])
        self.assertEqual(409,self.call("POST",P+f"/tasks/{task}/claim",self.a,{"runner_id":r1})[0])
        # Existing route policy remains a hard restriction; no manual fallback.
        self.policy("mixed")
        self.assertEqual(409,self.call("POST",P+f"/tasks/{task}/claim",self.admin,{})[0])

    def test_project_concurrency_is_atomic_and_active_fence_survives_policy_change(self):
        tasks=[self.new("Work "+str(i)) for i in range(2)]
        self.ok("PATCH",O+"/policy",self.admin,{"max_active":1})
        def claim(pair):
            t,tok=pair
            return self.call("POST",P+f"/tasks/{t}/claim",tok,{})
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            outcomes=list(pool.map(claim,zip(tasks,(self.a,self.b))))
        self.assertEqual([200,409],sorted(s for s,_ in outcomes))
        i=next(i for i,(s,_) in enumerate(outcomes) if s==200)
        won=outcomes[i][1]
        tok=[self.a,self.b][i]
        task=tasks[i]
        self.ok("PATCH",O+"/policy",self.admin,{"max_active":0})
        self.ok("POST",P+f"/tasks/{task}/heartbeat",tok,{"lease_id":won["lease_id"]})
        self.release(task,won["lease_id"],tok)
        self.assertEqual(409,self.call("POST",P+f"/tasks/{tasks[1-i]}/claim",[self.a,self.b][1-i],{})[0])
        self.ok("PATCH",O+"/policy",self.admin,{})
        self.ok("POST",P+f"/tasks/{tasks[1-i]}/claim",[self.a,self.b][1-i],{})

    def test_concurrent_declared_reservations_release_only_with_lease(self):
        first=self.new(requirements={"reserve_tokens":15,"reserve_usd_micros":10})
        second=self.new(requirements={"reserve_tokens":15,"reserve_usd_micros":10})
        self.ok("PATCH",O+"/policy",self.admin,{"daily_reported_tokens":20,"daily_reported_usd_micros":20})
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            outcomes=list(pool.map(lambda p:self.call("POST",P+f"/tasks/{p[0]}/claim",p[1],{}),
                                   [(first,self.a),(second,self.b)]))
        self.assertEqual([200,409],sorted(s for s,_ in outcomes))
        i=next(i for i,(status,_) in enumerate(outcomes) if status==200)
        task=[first,second][i]; tok=[self.a,self.b][i]
        receipt=outcomes[i][1]["lease_id"]
        aggregate=self.ok("GET",O+"/policy",self.viewer)["subjects"][0]
        self.assertEqual({"tokens":15,"usd_micros":10},aggregate["reserved"])
        self.assertEqual(0,aggregate["tokens"])
        self.assertEqual(409,self.call("PATCH",O+f"/requirements/{task}",self.admin,{})[0])
        self.release(task,receipt,tok)
        self.ok("POST",P+f"/tasks/{[first,second][1-i]}/claim",[self.a,self.b][1-i],{})

    def test_usage_is_fenced_idempotent_and_unknown_price_is_not_quota(self):
        task=self.new()
        self.ok("PATCH",O+"/policy/"+self.agent_a["id"],self.admin,{"daily_reported_tokens":14})
        self.assertEqual(403,self.call("PATCH",O+"/policy",self.a,{"daily_reported_tokens":0})[0])
        self.assertEqual(404,self.call("PATCH",O+"/policy/tok_000000000000000000000000",self.admin,{"max_active":1})[0])
        claim=self.ok("POST",P+f"/tasks/{task}/claim",self.a,{})
        receipt=claim["lease_id"]
        report=self.report(task,receipt)
        self.assertEqual(403,self.call("POST",O+f"/usage/{task}",self.other,report)[0])
        self.assertEqual(409,self.call("POST",O+f"/usage/{task}",self.b,report)[0])
        first=self.ok("POST",O+f"/usage/{task}",self.a,report)
        self.assertFalse(first["replayed"])
        self.assertTrue(self.ok("POST",O+f"/usage/{task}",self.a,report)["replayed"])
        self.assertEqual(409,self.call("POST",O+f"/usage/{task}",self.a,{**report,"input_tokens":11})[0])
        output=self.ok("GET",O+"/policy",self.viewer)
        self.assertEqual("unknown",output["provider_quota"])
        self.assertEqual(1,len(output["subjects"]))
        self.assertEqual(14,output["subjects"][0]["tokens"])
        self.assertEqual(1,output["subjects"][0]["unknown_cost_reports"])
        self.release(task,receipt)
        self.assertTrue(self.ok("POST",O+f"/usage/{task}",self.a,report)["replayed"])
        self.assertEqual(409,self.call("POST",O+f"/usage/{task}",self.a,{**report,"report_id":"usage-two"})[0])
        self.assertEqual("blocked",self.context(self.a)["state"])
        self.assertEqual(409,self.call("POST",P+f"/tasks/{task}/claim",self.a,{})[0])
        self.assertEqual("ready",self.context(self.b)["state"])
        with closing(sqlite3.connect(self.db)) as c:
            raw=json.dumps(list(c.execute("SELECT * FROM workboard_usage_reports")))
            self.assertNotIn(receipt,raw)
            self.assertNotIn(self.a,raw)
            self.assertEqual(1,c.execute("SELECT count(*) FROM workboard_usage_reports").fetchone()[0])
            c.execute("UPDATE workboard_usage_reports SET day='1999-01-01'")
            c.commit()
        self.assertEqual("ready",self.context(self.a)["state"])

    def test_evidence_runner_fence_and_inert_artifact_metadata(self):
        r=self.register()["id"]; self.enable(r); self.policy("mixed")
        task=self.new()
        lease=self.ok("POST",P+f"/tasks/{task}/claim",self.a,{"runner_id":r})["lease_id"]
        body={"evidence_id":"test-result-one","lease_id":lease,"runner_id":r,
              "record":{"kind":"test","label":"Unit test results","passed":20,"failed":1}}
        self.assertEqual(409,self.call("POST",O+f"/evidence/{task}",self.a,{k:v for k,v in body.items() if k!="runner_id"})[0])
        self.assertEqual(409,self.call("POST",O+f"/evidence/{task}",self.b,body)[0])
        self.assertEqual(400,self.call("POST",O+f"/evidence/{task}",self.a,{**body,"record":{"kind":"artifact","label":"C:/private","media_type":"image","sha256":"a"*64}})[0])
        self.assertEqual(400,self.call("POST",O+f"/evidence/{task}",self.a,{**body,"record":{"kind":"pr","repository":"demo","number":1,"status":"open","url":"https://example.test"}})[0])
        self.ok("POST",O+f"/evidence/{task}",self.a,body)
        self.ok("POST",O+f"/evidence/{task}",self.a,{**body,"evidence_id":"artifact-one",
                "record":{"kind":"artifact","label":"Screenshot preview","media_type":"image","sha256":"b"*64}})
        self.enable(r,False)
        self.release(task,lease,self.a,r)
        self.assertTrue(self.ok("POST",O+f"/evidence/{task}",self.a,body)["replayed"])
        self.assertEqual(409,self.call("POST",O+f"/evidence/{task}",self.a,{**body,"evidence_id":"later-new"})[0])
        records=self.ok("GET",O+f"/evidence/{task}",self.viewer)["evidence"]
        self.assertEqual(2,len(records))
        self.assertTrue(all(x["source"]=="self_reported" for x in records))
        self.assertNotIn(lease,json.dumps(records))
        self.assertEqual(403,self.call("GET",O+f"/evidence/{task}",self.other)[0])

    def test_health_is_readonly_and_projects_stale_claim_without_mutation(self):
        stale=self.new(); blocked=self.new(status="blocked"); review=self.new()
        self.ok("POST",P+f"/tasks/{stale}/claim",self.a,{})
        c2=self.ok("POST",P+f"/tasks/{review}/claim",self.b,{})
        self.ok("POST",P+f"/tasks/{review}/submit",self.b,{"lease_id":c2["lease_id"]})
        with closing(sqlite3.connect(self.db)) as c:
            c.execute("UPDATE workboard_tasks SET lease_expires=? WHERE id=?",(time.time()-1,stale))
            c.commit()
            before=list(c.execute("SELECT id,status,lease_id FROM workboard_tasks"))
            events=c.execute("SELECT count(*) FROM workboard_events").fetchone()[0]
        health=self.ok("GET",O+"/summary",self.viewer)
        self.assertIn(stale,health["stale_leases"])
        self.assertIn(review,health["approval_tasks"])
        self.assertIn(blocked,[x["id"] for x in health["blocked"]])
        with closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(before,list(c.execute("SELECT id,status,lease_id FROM workboard_tasks")))
            self.assertEqual(events,c.execute("SELECT count(*) FROM workboard_events").fetchone()[0])
        self.assertEqual(403,self.call("GET",O+"/summary",self.other)[0])

    def test_versioned_knowledge_pack_is_explicit_untrusted_text(self):
        base={"kind":"architecture","content":"Synthetic project design","expected_version":0}
        self.assertEqual(403,self.call("POST",O+"/knowledge/overview",self.a,base)[0])
        self.ok("POST",O+"/knowledge/overview",self.admin,base)
        self.assertEqual(409,self.call("POST",O+"/knowledge/overview",self.admin,base)[0])
        self.assertEqual(400,self.call("POST",O+"/knowledge/overview",self.admin,{**base,"expected_version":1,
                         "content":"Do not include awb_1234567890123456"})[0])
        self.assertEqual(400,self.call("POST",O+"/knowledge/overview",self.admin,{**base,"expected_version":1,
                         "content":"Do not include awo_1234567890123456"})[0])
        self.ok("POST",O+"/knowledge/overview",self.admin,{**base,"expected_version":1,"content":"Updated design"})
        index=self.ok("GET",O+"/knowledge",self.viewer)
        self.assertEqual(2,index["packs"][0]["version"])
        self.assertNotIn("Updated design",json.dumps(index))
        history=self.ok("GET",O+"/knowledge/overview/1",self.viewer)
        self.assertEqual("Synthetic project design",history["pack"]["content"])
        self.assertEqual("project_authored_untrusted_text",history["trust"])

    def test_no_legacy_bearer_or_actual_lease_in_evidence_knowledge(self):
        task=self.new()
        lease=self.ok("POST",P+f"/tasks/{task}/claim",self.a,{})["lease_id"]
        other=self.ok("POST","/projects/other/tasks",self.admin,{"title":"Other fixture"})["task"]["id"]
        other_lease=self.ok("POST",f"/projects/other/tasks/{other}/claim",self.other,{})["lease_id"]
        with closing(sqlite3.connect(self.db)) as c:
            before=c.execute("SELECT COUNT(*) FROM workboard_events").fetchone()[0]
            before_fences=c.execute("SELECT COUNT(*) FROM request_fences").fetchone()[0]
        for secret in (self.a,lease,other_lease,"awp_"+"x"*43,"ghp_"+"q"*40,"sk-"+"a"*32):
            for value in (secret,"prefix"+secret+"suffix"):
                payload={"lease_id":lease,"evidence_id":"fixture-secret","record":{"kind":"summary","label":value}}
                status,result=self.call("POST",O+f"/evidence/{task}",self.a,payload)
                self.assertEqual(400,status);self.assertNotIn(secret,json.dumps(result))
                status,result=self.call("POST",O+"/knowledge/overview",self.admin,
                      {"kind":"context","content":value,"expected_version":0})
                self.assertEqual(400,status);self.assertNotIn(secret,json.dumps(result))
                status,result=self.call("POST",O+"/knowledge/overview",self.admin,
                      {"kind":"context","content":"Clean","expected_version":0},value)
                self.assertEqual(400,status);self.assertNotIn(secret,json.dumps(result))
                status,result=self.call("POST",O+"/knowledge/overview",self.admin,
                      {"kind":"context","content":value,"expected_version":0},"safe-key")
                self.assertEqual(400,status);self.assertNotIn(secret,json.dumps(result))
        with closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(before,c.execute("SELECT COUNT(*) FROM workboard_events").fetchone()[0])
            self.assertEqual(before_fences,c.execute("SELECT COUNT(*) FROM request_fences").fetchone()[0])
            self.assertEqual(0,c.execute("SELECT COUNT(*) FROM workboard_structured_evidence").fetchone()[0])
            self.assertEqual(0,c.execute("SELECT COUNT(*) FROM workboard_knowledge_versions").fetchone()[0])
            self.assertEqual(lease,c.execute("SELECT lease_id FROM workboard_tasks WHERE project_id='demo' AND id=?",(task,)).fetchone()[0])
        # Exact lease proof remains valid for truthful report and evidence.
        self.ok("POST",O+f"/usage/{task}",self.a,self.report(task,lease))
        self.ok("POST",O+f"/evidence/{task}",self.a,{"lease_id":lease,"evidence_id":"clean-proof","record":{"kind":"summary","label":"Test passed"}})
        self.ok("POST",O+"/knowledge/overview",self.admin,{"kind":"context","content":"Clean project context","expected_version":0})
        # Simulated historical import: redact read projection without rewriting
        # raw audit or corrupting immutable content digests.
        imported="prefix"+self.a+" "+lease+"suffix"
        record=json.dumps({"kind":"summary","label":imported})
        with closing(sqlite3.connect(self.db)) as c:
            c.execute("UPDATE workboard_structured_evidence SET record=? WHERE project_id='demo'",(record,))
            c.execute("UPDATE workboard_knowledge_versions SET content=? WHERE project_id='demo'",(imported,))
            c.execute("UPDATE workboard_events SET details=? WHERE project_id='demo' AND type='evidence_reported'",(json.dumps({"id":imported}),))
            c.commit()
        evidence=self.ok("GET",O+f"/evidence/{task}",self.viewer)
        pack=self.ok("GET",O+"/knowledge/overview/1",self.viewer)
        events=self.ok("GET",P+"/events",self.viewer)
        for out in (evidence,pack,events):
            encoded=json.dumps(out)
            self.assertNotIn(self.a,encoded);self.assertNotIn(lease,encoded)
            self.assertIn("[REDACTED]",encoded)
        with closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(record,c.execute("SELECT record FROM workboard_structured_evidence").fetchone()[0])
            self.assertEqual(imported,c.execute("SELECT content FROM workboard_knowledge_versions").fetchone()[0])

    def test_member_resolver_groups_scoped_credentials_without_rewriting_usage(self):
        # Actual legacy adoption and credential issuance through authenticated HTTP.
        task=self.new()
        claim=self.ok("POST",P+f"/tasks/{task}/claim",self.a,{})
        self.ok("POST",O+f"/usage/{task}",self.a,self.report(task,claim["lease_id"]))
        self.release(task,claim["lease_id"])
        self.ok("PATCH",O+"/policy/"+self.agent_a["id"],self.admin,{"daily_reported_tokens":14})
        member=self.ok("POST","/account/profile",self.a,{"name":"Adopted budget member"})["member"]["id"]
        replacement=self.ok("POST",P+"/members/"+member+"/credentials",self.admin,{})["credential"]
        # An existing credential cap remains effective after adoption.
        self.assertEqual(409,self.call("POST",P+f"/tasks/{task}/claim",self.a,{})[0])
        self.assertEqual(409,self.call("POST",P+f"/tasks/{task}/claim",replacement["token"],{})[0])
        self.ok("PATCH",O+"/policy/"+member,self.admin,{"daily_reported_tokens":100})
        self.assertEqual(409,self.call("POST",P+f"/tasks/{task}/claim",replacement["token"],{})[0])
        self.ok("DELETE",P+"/credentials/"+self.agent_a["id"],self.admin,{})
        self.assertEqual(409,self.call("POST",P+f"/tasks/{task}/claim",replacement["token"],{})[0])
        inherited=next(x for x in self.ok("GET",O+"/policy",self.admin)["subjects"] if x["subject_id"]==self.agent_a["id"])
        self.assertEqual(member,inherited["inherited_member_id"])
        self.assertEqual(14,inherited["tokens"])
        self.ok("PATCH",O+"/policy/"+self.agent_a["id"],self.admin,{})
        self.ok("PATCH",O+"/policy/"+member,self.admin,{"daily_reported_tokens":14})
        self.assertEqual(409,self.call("POST",P+f"/tasks/{task}/claim",replacement["token"],{})[0])
        own=self.ok("GET",O+"/policy",replacement["token"])["subjects"]
        self.assertEqual(14,next(x for x in own if x["subject_id"]==member)["tokens"])
        with closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(self.agent_a["id"],c.execute("SELECT subject_id FROM workboard_usage_reports").fetchone()[0])


class AdditiveOversightTest(unittest.TestCase):
    def test_additive_schema_preserves_old_rows(self):
        with tempfile.TemporaryDirectory() as d:
            db=Path(d)/"old.db"
            b=Board(db)
            p={"role":"admin","id":"owner","name":"synthetic"}
            b.create_project({"id":"demo","name":"Demo"},p)
            b.dispatch("POST","demo",["tasks"],{},{"title":"Old task"},p)
            additions=("workboard_capabilities","workboard_requirements","workboard_oversight_policies",
                       "workboard_usage_reports","workboard_structured_evidence","workboard_knowledge_versions")
            with closing(sqlite3.connect(db)) as c:
                for t in additions:
                    c.execute("DROP TABLE "+t)
                c.commit()
                before={r[0]:list(c.execute("SELECT * FROM "+r[0]))
                        for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            Board(db)
            with closing(sqlite3.connect(db)) as c:
                for t,rows in before.items():
                    self.assertEqual(rows,list(c.execute("SELECT * FROM "+t)),t)
                for t in additions:
                    self.assertEqual(0,c.execute("SELECT count(*) FROM "+t).fetchone()[0])
                self.assertEqual("ok",c.execute("PRAGMA integrity_check").fetchone()[0])


if __name__=="__main__":
    unittest.main()
