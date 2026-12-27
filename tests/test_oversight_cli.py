"""Run the actual boardctl entrypoint against disposable real HTTP."""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

import test_oversight as fixture
import test_github_events as git_fixture

ROOT=Path(__file__).resolve().parents[1]
P="/projects/demo"
O=P+"/oversight"


class OversightCliTest(unittest.TestCase):
    setUp=fixture.OversightTest.setUp
    put=fixture.OversightTest.put
    stop=fixture.OversightTest.stop
    call=fixture.OversightTest.call
    ok=fixture.OversightTest.ok
    new=fixture.OversightTest.new
    enable=fixture.OversightTest.enable
    policy=fixture.OversightTest.policy
    configure=git_fixture.GitDeliveryTest.configure
    workflow=git_fixture.GitDeliveryTest.workflow
    send=git_fixture.GitDeliveryTest.send

    def cli(self,token,*args,ok=True,lease=None,state=None):
        env={k:v for k,v in os.environ.items() if not k.upper().startswith("BOARD_")}
        env.update(BOARD_URL=self.base,BOARD_PROJECT="demo",BOARD_TOKEN=token)
        if lease:
            env["BOARD_LEASE"]=lease
        cmd=[sys.executable,str(ROOT/"boardctl.py")]
        if state:
            cmd+=["--runner-state",str(state)]
        cp=subprocess.run(cmd+list(args),cwd=ROOT,env=env,capture_output=True,text=True,timeout=20)
        self.assertEqual(ok,cp.returncode==0,cp.stderr)
        for secret in (token,lease):
            if secret:
                self.assertNotIn(secret,cp.stdout+cp.stderr)
        return json.loads(cp.stdout if ok else cp.stderr)

    def test_exact_runner_fences_and_retry(self):
        state=self.root/"synthetic-runner.json"
        reg=self.cli(self.a,"runner","register","--state",str(state),"--kind","cli",
                     "--label","Fixture runner","--participate")
        rid=json.loads(state.read_text(encoding="utf-8"))["runner_id"]
        self.enable(rid); self.policy("any")
        report=("oversight","capabilities-report","--gpu-class","cpu","--languages","python",
                "--tools","git,pytest","--model-tiers","basic,standard","--repositories","demo")
        self.cli(self.a,*report,ok=False)
        self.cli(self.b,*report,state=state,ok=False)
        caps=self.cli(self.a,*report,state=state)["capabilities"]
        self.assertEqual(["basic","standard"],caps["profile"]["model_tiers"])
        self.assertEqual("self_reported",caps["source"])
        self.cli(self.admin,"oversight","capabilities-review",rid,"--digest",caps["digest"],"--reviewed","yes")
        task=self.new(requirements={"owner_reviewed":True})
        # Obtain receipt directly to keep CLI claim output out of assertion logs.
        claim=self.ok("POST",P+f"/tasks/{task}/claim",self.a,{"runner_id":rid})
        receipt=claim["lease_id"]
        self.cli(self.a,"--request-id",self.a,"oversight","budget",ok=False)
        self.cli(self.a,"--request-id","prefix"+receipt+"suffix","oversight","budget",lease=receipt,ok=False)
        other_task=self.ok("POST","/projects/other/tasks",self.admin,{"title":"Other fixture"})["task"]["id"]
        other_lease=self.ok("POST",f"/projects/other/tasks/{other_task}/claim",self.other,{})["lease_id"]
        # The local client cannot know another project's copied receipt.
        # Server guard rejects the key and CLI must not echo it in the error.
        rejected=self.cli(self.a,"--request-id","prefix"+other_lease+"suffix","oversight","usage-report",
                          task,"--report-id","other-secret","--provider","unknown","--model-tier","basic",
                          "--input-tokens","1","--output-tokens","0",lease=receipt,state=state,ok=False)
        self.assertNotIn(other_lease,json.dumps(rejected))
        self.cli(self.a,"oversight","evidence-report",task,"--evidence-id","secret-proof","summary",
                 "--label","prefix"+receipt+"suffix",lease=receipt,state=state,ok=False)
        usage=("oversight","usage-report",task,"--report-id","fixture-usage","--provider","unknown",
               "--model-tier","basic","--input-tokens","10","--output-tokens","3")
        self.cli(self.a,*usage,lease=receipt,ok=False)
        self.cli(self.a,*usage,state=state,ok=False)
        self.assertFalse(self.cli(self.a,*usage,lease=receipt,state=state)["replayed"])
        self.assertTrue(self.cli(self.a,*usage,lease=receipt,state=state)["replayed"])
        evidence=("oversight","evidence-report",task,"--evidence-id","fixture-tests","test",
                  "--label","Unit tests","--passed","4","--failed","1")
        self.cli(self.a,*evidence,lease=receipt,state=state)
        out=self.cli(self.viewer,"oversight","evidence",task)["evidence"]
        self.assertEqual(4,out[0]["record"]["passed"])
        self.assertEqual("self_reported",out[0]["source"])
        budget=self.cli(self.viewer,"oversight","budget")
        self.assertEqual("unknown",budget["provider_quota"])
        self.assertEqual(13,budget["subjects"][0]["tokens"])
        self.assertEqual(1,budget["subjects"][0]["unknown_cost_reports"])
        self.cli(self.other,"oversight","health",ok=False)
        self.assertIn("policy",self.cli(self.viewer,"oversight","health"))
        self.ok("POST",P+f"/tasks/{task}/release",self.a,{"lease_id":receipt,"runner_id":rid})
        self.assertTrue(self.cli(self.a,*usage,lease=receipt,state=state)["replayed"])

    def test_git_knowledge_and_model_advisory_read_only(self):
        self.configure()
        task=self.new(model_hint="D3",requirements={"max_tier":"standard","reserve_tokens":10,"reserve_usd_micros":20})
        state=self.root/"synthetic-runner.json"
        self.cli(self.a,"runner","register","--state",str(state),"--kind","cli","--label","Fixture runner","--participate")
        rid=json.loads(state.read_text(encoding="utf-8"))["runner_id"]
        self.enable(rid); self.policy("any")
        self.cli(self.a,"oversight","capabilities-report","--gpu-class","cpu","--model-tiers","advanced,standard,basic",state=state)
        advice=self.cli(self.viewer,"oversight","recommend",task)["model_advice"]
        self.assertEqual("basic",advice["cheapest_reported_tier"]["model_tier"])
        self.assertIsNone(advice["escalation"])
        self.ok("PATCH",O+"/policy",self.admin,{"daily_reported_tokens":100,"daily_reported_usd_micros":100})
        advice=self.cli(self.a,"oversight","recommend",task)["model_advice"]
        self.assertFalse(advice["automatic_switch"])
        self.assertTrue(advice["local_authorization_required"])
        self.assertEqual("standard",advice["escalation"]["model_tier"])
        self.assertEqual("documented_D3_difficulty",advice["escalation"]["reason"])
        self.ok("PATCH",O+"/policy",self.admin,{"daily_reported_tokens":0,"daily_reported_usd_micros":100})
        advice=self.cli(self.a,"oversight","recommend",task)["model_advice"]
        self.assertIsNone(advice["cheapest_reported_tier"])
        self.assertIsNone(advice["escalation"])
        link=("oversight","git-link",task,"--repository-alias","test-repo","--commit-sha",git_fixture.SHA)
        self.cli(self.a,*link,ok=False)
        self.cli(self.admin,*link)
        self.assertEqual(200,self.send(self.workflow())[0])
        events=self.cli(self.viewer,"oversight","git-evidence",task)
        self.assertEqual(1,len(events["events"]))
        self.assertIn("github_compatible_signed_delivery",json.dumps(events))
        self.assertEqual(1,len(self.cli(self.viewer,"oversight","git-events")["events"]))
        self.ok("POST",O+"/knowledge/standards",self.admin,{"kind":"standards","content":"Synthetic standards","expected_version":0})
        index=self.cli(self.viewer,"oversight","knowledge-list")
        self.assertNotIn("Synthetic standards",json.dumps(index))
        pack=self.cli(self.viewer,"oversight","knowledge","standards","--version","1")
        self.assertEqual("Synthetic standards",pack["pack"]["content"])
        self.assertEqual("project_authored_untrusted_text",pack["trust"])
        self.cli(self.other,"oversight","knowledge","standards",ok=False)

if __name__=="__main__":
    unittest.main()