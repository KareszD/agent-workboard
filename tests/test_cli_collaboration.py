import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
import test_agent_autonomy as fixture

P="/projects/demo"
CLI=Path(__file__).resolve().parents[1]/"boardctl.py"

class CollaborationCliTests(unittest.TestCase):
    setUp=fixture.AgentAutonomyTest.setUp
    put=fixture.AgentAutonomyTest.put
    stop=fixture.AgentAutonomyTest.stop
    call=fixture.AgentAutonomyTest.call
    ok=fixture.AgentAutonomyTest.ok
    new=fixture.AgentAutonomyTest.new

    def cli(self,token,*args,lease=None,status=None,code=None,stdin=None,project="demo"):
        env={k:v for k,v in os.environ.items() if not k.upper().startswith("BOARD_")}
        env.update(BOARD_URL=self.base,BOARD_PROJECT=project,BOARD_TOKEN=token or "",PYTHONIOENCODING="utf-8")
        if lease:
            env["BOARD_LEASE"]=lease
        result=subprocess.run([sys.executable,"-B",str(CLI),*args],env=env,input=stdin,
                              capture_output=True,text=True,encoding="utf-8",timeout=25)
        for secret in (token,lease,stdin.strip() if stdin else None):
            if secret:
                self.assertNotIn(secret,result.stdout+result.stderr)
        if code is not None:
            self.assertEqual(code,result.returncode,result.stderr)
            return
        if status is not None:
            self.assertNotEqual(0,result.returncode)
            self.assertEqual(status,json.loads(result.stderr)["status"],result.stderr)
            return
        self.assertEqual(0,result.returncode,result.stderr)
        return json.loads(result.stdout)

    def test_workflow_explicit_preview_run_and_review_proof(self):
        templates=self.cli(self.a,"workflow","templates")
        self.assertIn("quality-pipeline",json.dumps(templates))
        self.cli(self.a,"workflow","preview","quality-pipeline","--version","1",status=403)
        definition={"id":"small","version":1,"title":"Small","steps":[{"key":"build","role":"implement","title":"Build"},
                    {"key":"gate","role":"gate","title":"Approval","depends_on":["build"]}]}
        file=self.root/"template.json"; file.write_text(json.dumps(definition),encoding="utf-8")
        self.cli(self.admin,"workflow","publish","--definition",str(file),"--confirm")
        self.cli(self.admin,"workflow","template","small","--version","1")
        self.cli(self.a,"workflow","versions","small")
        preview=self.cli(self.admin,"workflow","preview","small","--version","1")
        args=["workflow","start","small","--version","1","--run-key","small-run-0001","--template-digest",preview["template_digest"]]
        self.cli(self.admin,*args,code=2)
        run=self.cli(self.admin,*args,"--confirm")["run"]
        rid=run["id"]; self.assertTrue(self.cli(self.admin,*args,"--confirm")["replayed"])
        self.assertEqual(rid,self.cli(self.viewer,"workflow","list")["runs"][0]["id"])
        self.cli(self.other,"workflow","show",rid,status=403)
        self.cli(self.admin,"workflow","hold",rid,"--reason","Review hold","--confirm")
        self.cli(self.admin,"workflow","resume",rid,"--reason","Ready","--confirm")
        tid=run["steps"][0]["task_id"]
        receipt=self.ok("POST",P+"/tasks/"+tid+"/claim",self.a,{})
        self.ok("POST",P+"/tasks/"+tid+"/submit",self.a,{"lease_id":receipt["lease_id"],"summary":"Verified","evidence":["Synthetic proof"]})
        step=self.cli(self.admin,"workflow","show",rid)["run"]["steps"][0]
        self.cli(self.admin,"approve",tid,"--note","Verified",status=400)
        self.cli(self.admin,"approve",tid,"--note","Verified","--expected-attempt",str(step["attempt"]),
                 "--expected-submission-id",str(step["submission_id"]))
        self.cli(self.admin,"workflow","decision",rid,"gate","--attempt","1","--note","Verified","--confirm")
        self.assertEqual("completed",self.cli(self.a,"workflow","show",rid)["run"]["state"])

    def test_member_paired_handoff_event_scope_and_replay(self):
        self.ok("POST","/account/profile",self.admin,{"name":"Synthetic admin"})
        member=self.ok("POST",P+"/members",self.admin,{"name":"Synthetic member","role":"agent"})
        parent=member["credential"]["token"]; mid=member["member"]["id"]
        task=self.ok("POST",P+"/tasks",parent,{"title":"Member work"})["task"]["id"]
        pair=self.ok("POST",P+"/pairings",parent,{"label":"Fixture Machine","kind":"cli","ttl_seconds":300})
        tokenfile=self.root/"paired.token"; state=self.root/"runner.json"
        self.cli(None,"pairing","redeem","--save-token",str(tokenfile),"--code-stdin",stdin=pair["code"]+"\n")
        prefix=["--token-file",str(tokenfile)]
        reg=self.cli(None,*prefix,"runner","register","--state",str(state),"--participate")
        rid=reg["runner"]["id"]
        self.ok("PATCH",P+"/runners/"+rid,self.admin,{"enabled":True})
        self.ok("PATCH",P+"/routing",self.admin,{"mode":"mixed","runner_id":None})
        actors=self.cli(parent,"chat","actors")
        self.assertIn(mid,json.dumps(actors)); self.assertIn(rid,json.dumps(actors))
        prefix+=["--runner-state",str(state)]
        # Obtain receipt privately via actual HTTP; claim output is intentionally not logged.
        from board.pairingclient import load_token_file
        child_token=load_token_file(str(tokenfile),self.base,"demo")[0]
        receipt=self.ok("POST",P+"/tasks/"+task+"/claim",child_token,{"runner_id":rid})
        lease=receipt["lease_id"]
        args=["chat","handoff",task,"--message-key","paired-handoff-1","--progress","Finished","--file","src/main.py",
              "--next-action","Review","--target",mid]
        self.cli(None,*prefix,*args,code=2)
        self.cli(None,*prefix,*args,lease="invalid",status=400)
        msg=self.cli(None,*prefix,*args,lease=lease)["message"]
        self.assertEqual(rid,msg["author"]["id"])
        self.assertTrue(self.cli(None,*prefix,*args,lease=lease)["replayed"])
        self.cli(parent,"chat","ack",task,"--message-key","ack-handoff-1","--reference-id",msg["id"])
        self.cli(parent,"chat","escalation",task,"--message-key","escalation-01","--body","Need decision",
                 "--category","review","--priority","P1","--requested-decision","Review evidence")
        self.cli(self.viewer,"chat","post",task,"--message-key","denied-viewer","--body","Denied",status=403)
        self.cli(self.other,"chat","list",task,status=403)
        self.assertEqual(3,len(self.cli(parent,"chat","list",task)["messages"]))
        self.cli(parent,"chat","show",task,msg["id"])
        feed=self.cli(parent,"event","feed","--since","0","--limit","1")
        self.assertTrue(feed["has_more"])
        latest=feed["latest_cursor"]
        self.cli(parent,"event","feed","--since",str(latest+1),status=400)
        self.cli(parent,"event","wait","--since",str(latest),"--timeout","11",code=2)
        self.assertEqual("timeout",self.cli(parent,"event","wait","--since",str(latest),"--timeout","1")["outcome"])
        self.ok("POST",P+"/tasks/"+task+"/release",child_token,{"lease_id":lease,"runner_id":rid})
        self.cli(None,*prefix,*args,lease=lease)
        self.cli(None,*prefix,"chat","handoff",task,"--message-key","stale-handoff","--progress","Stale","--next-action","Review",lease=lease,status=409)

if __name__=="__main__":
    unittest.main()
