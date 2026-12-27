"""Actual hosted grant tokens cannot enter new oversight data or Git metadata."""
import hashlib
import hmac
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
import unittest
import uuid
from contextlib import closing

import test_mcp_hosted as fixture
from board.oauth_grants import READ, WRITE
from test_mcp import call
from board.domain import BoardError
from board.github_events import _branch

P="/api/v1/projects/demo"
O=P+"/oversight"


class HostedOversightTest(unittest.TestCase):
    setUp=fixture.HostedTests.setUp
    invite=fixture.HostedTests.invite
    request=fixture.HostedTests.request
    login=fixture.HostedTests.login
    browser=fixture.HostedTests.browser
    begin=fixture.HostedTests.begin
    code=fixture.HostedTests.code
    exchange=fixture.HostedTests.exchange
    token=fixture.HostedTests.token
    rpc=fixture.HostedTests.rpc

    def test_oauth_grants_never_authorize_or_persist_oversight_reports(self):
        consent=self.begin(scope=READ+" "+WRITE)
        code=self.code(scope=READ+" "+WRITE)
        status,result,_=self.exchange(code)
        self.assertEqual(200,status)
        token=result["access_token"]
        secrets=(token,code,consent)
        auth={"Authorization":"Bearer "+self.admin}
        task=self.a.request("POST","/projects/demo/tasks",{"title":"Fixture oversight task"})[0]["task"]["id"]
        # A hosted OAuth token is not a board bearer and cannot be promoted
        # into the local runner report API or owner policy mutation.
        for endpoint,method,body in ((O+"/summary","GET",None),(O+"/policy","PATCH",{"max_active":1}),
                                     (O+"/knowledge/overview","POST",{"kind":"context","content":"Synthetic","expected_version":0})):
            status,result,_=self.request(endpoint,body,{"Authorization":"Bearer "+token},method=method)
            self.assertIn(status,(401,403))
            self.assertNotIn(token,json.dumps(result))
        result=self.rpc(call(1,"workboard_oversight_usage",{},modern=True),token)[1]
        self.assertTrue(result.get("error") or result.get("result",{}).get("isError"))
        # Explicit valid member bearer for reports; OAuth values are rejected
        # before any persistent mutation, including in arbitrary record IDs.
        legacy=self.server.auth.create_token("Fixture local worker","agent","demo")["token"]
        worker={"Authorization":"Bearer "+legacy}
        status,result,_=self.request(P+f"/tasks/{task}/claim",{},worker)
        self.assertEqual(200,status)
        lease=result["lease_id"]
        for secret in secrets:
            cases=(
                (O+"/knowledge/overview",{"kind":"context","content":"prefix"+secret,"expected_version":0},auth),
                (O+f"/usage/{task}",{"report_id":secret,"lease_id":lease,"provider":"local","model_tier":"basic","input_tokens":1,"output_tokens":0},worker),
                (O+f"/evidence/{task}",{"evidence_id":"fixture-proof","lease_id":lease,
                                         "record":{"kind":"summary","label":"prefix"+secret}},worker),
            )
            for endpoint,body,headers in cases:
                status,value,_=self.request(endpoint,body,headers)
                self.assertEqual(400,status)
                self.assertNotIn(secret,json.dumps(value))
            env={k:v for k,v in os.environ.items() if not k.upper().startswith("BOARD_")}
            env.update(BOARD_URL=f"http://127.0.0.1:{self.server.server_port}",
                       BOARD_PROJECT="demo",BOARD_TOKEN=legacy,BOARD_LEASE=lease)
            script=str(Path(__file__).resolve().parents[1]/"boardctl.py")
            for args in (["--request-id",secret,"oversight","budget"],
                         ["oversight","knowledge",secret],
                         ["oversight","evidence-report",task,"--evidence-id","fixture-cli","summary","--label",secret]):
                proc=subprocess.run([sys.executable,script]+args,env=env,capture_output=True,text=True,timeout=10)
                self.assertEqual(2,proc.returncode)
                self.assertNotIn(secret,proc.stdout+proc.stderr)
            self.assertIsNone(_branch("prefix/"+secret))
            # Direct domain guard also protects authenticated client adapters
            # that don't pass through the normal HTTP JSON parser.
            principal=self.server.auth.authenticate("Bearer "+self.admin)
            with self.assertRaises(BoardError) as caught:
                self.server.board.dispatch("POST","demo",["oversight","knowledge","overview"],{},
                     {"kind":"context","content":"prefix"+secret,"expected_version":0},principal)
            self.assertEqual(400,caught.exception.status)
            self.assertNotIn(secret,str(caught.exception))
        # Actual signed synthetic events accept and sanitize branch metadata,
        # without retaining OAuth protocol values anywhere outside OAuth.
        config=self.path.parent/"github-webhooks.json"
        fake_key="12"*32
        config.write_text(json.dumps({"schema":1,"projects":{"demo":[{"alias":"fixture","repository_id":111,"full_name":"Fixture/Test","secret":fake_key}]}}),encoding="utf-8")
        if os.name!="nt":
            config.chmod(0o600)
        for i,secret in enumerate(secrets,1):
            # Use canonical raw JSON bytes, signing exactly the representation
            # sent by the fixture request helper.
            payload={"action":"completed","repository":{"id":111,"full_name":"Fixture/Test"},
                   "workflow_run":{"id":i,"run_attempt":1,"head_sha":"a"*40,"head_branch":"prefix/"+secret,
                   "status":"completed","conclusion":"success","updated_at":"2026-01-02T03:04:05Z"}}
            sig="sha256="+hmac.new(fake_key.encode("ascii"),json.dumps(payload).encode("utf-8"),hashlib.sha256).hexdigest()
            status,result,_=self.request("/api/v1/github/webhook/demo/fixture",payload,
                         {"X-Hub-Signature-256":sig,"X-GitHub-Event":"workflow_run","X-GitHub-Delivery":str(uuid.uuid4())})
            self.assertEqual(200,status)
            self.assertNotIn(secret,json.dumps(result))
        events=self.a.request("GET","/projects/demo/oversight/git")[0]["events"]
        self.assertEqual(3,len(events))
        self.assertTrue(all(x["record"]["head_branch"] is None for x in events))
        with closing(sqlite3.connect(self.path)) as db:
            dump="\n".join(db.iterdump())
            for secret in secrets:
                self.assertNotIn(secret,dump)
            self.assertEqual(0,db.execute("SELECT COUNT(*) FROM workboard_knowledge_versions").fetchone()[0])
            self.assertEqual(0,db.execute("SELECT COUNT(*) FROM workboard_structured_evidence").fetchone()[0])
            self.assertEqual(0,db.execute("SELECT COUNT(*) FROM workboard_usage_reports").fetchone()[0])


if __name__=="__main__":
    unittest.main()
