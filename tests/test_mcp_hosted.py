"""Real HTTP OAuth member-session consent and scoped MCP against a disposable board."""
import base64
import hashlib
import http.client
import json
import os
from board.secret_guard import random_credential_payload
import socket
import time
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode,urlsplit,parse_qs

import boardctl
from board.http import WorkboardServer
from board.oauth_grants import READ,WRITE,CONVERSATION_READ,CONVERSATION_WRITE
from test_mcp import META,INIT,INITIALIZED,req,call,payload

ORIGIN="https://board.example.invalid"
RESOURCE=ORIGIN+"/api/v1/mcp"
CLIENT="fixture"
REDIRECT="https://host.example.invalid/callback"
ROOT=Path(__file__).resolve().parents[1]


class HostedTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path=Path(temp.name)/"board.sqlite"
        env={"BOARD_MCP_HOSTED":"on","BOARD_MCP_PUBLIC_ORIGIN":ORIGIN,"BOARD_BROWSER_ORIGIN":ORIGIN,
             "BOARD_MCP_CLIENTS_JSON":json.dumps([{"client_id":CLIENT,"redirect_uri":REDIRECT,"label":"Fixture","scopes":[READ,WRITE,CONVERSATION_READ,CONVERSATION_WRITE]},
                 {"client_id":"fixture-other","redirect_uri":"https://host.example.invalid/other","label":"Other connector","scopes":[READ,WRITE,CONVERSATION_READ,CONVERSATION_WRITE]}])}
        self.env=patch.dict(os.environ,env)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.server=WorkboardServer(("127.0.0.1",0),self.path,ROOT/"web")
        threading.Thread(target=self.server.serve_forever,daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        url=f"http://127.0.0.1:{self.server.server_port}"
        self.admin=self.server.auth.init("fixture-admin")["token"]
        self.a=boardctl.Client(url,self.admin,"demo")
        self.a.request("POST","/account/profile",{"name":"Fixture Admin"})
        for project in ("demo","other"):
            self.a.request("POST","/projects",{"id":project,"name":project})
        self.member=self.invite("demo","Fixture Maker","agent")
        self.viewer=self.invite("demo","Fixture Reader","viewer")
        self.other=self.invite("other","Other Maker","agent")
        self.cookie,self.identity=self.login(self.member["credential"]["token"])
        self.verifier=random_credential_payload()
        self.params={"response_type":"code","client_id":CLIENT,"redirect_uri":REDIRECT,"resource":RESOURCE,"scope":READ,
             "state":random_credential_payload(),"code_challenge":base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).rstrip(b"=").decode(),
             "code_challenge_method":"S256"}

    def invite(self,project,name,role):
        return self.a.request("POST",f"/projects/{project}/members",{"name":name,"role":role})[0]

    def request(self,path,body=None,headers=None,method=None,form=False):
        h={"Host":urlsplit(ORIGIN).netloc}
        h.update(headers or {})
        data=None
        if body is not None:
            data=urlencode(body) if form else json.dumps(body)
            h["Content-Type"]="application/x-www-form-urlencoded" if form else "application/json"
        c=http.client.HTTPConnection("127.0.0.1",self.server.server_port,timeout=10)
        try:
            c.request(method or ("POST" if body is not None else "GET"),path,data,h)
            r=c.getresponse()
            raw=r.read()
            value=json.loads(raw) if raw and r.getheader("Content-Type","").startswith("application/json") else raw
            return r.status,value,dict(r.getheaders())
        finally:c.close()

    def login(self,token):
        status,body,h=self.request("/api/v1/session/login",{"remember":False},{"Origin":ORIGIN,"X-Workboard-Browser":"1","Authorization":"Bearer "+token})
        self.assertEqual(status,200)
        self.assertIn("Secure",h["Set-Cookie"])
        return h["Set-Cookie"].split(";")[0],body["me"]["id"]

    def browser(self,path,body=None,**overrides):
        h={"Cookie":self.cookie,"X-Workboard-Identity":self.identity,"X-Workboard-Browser":"1","Origin":ORIGIN}
        h.update(overrides)
        return self.request("/api/v1/oauth/"+path,body,h)

    def begin(self,**params):
        status,b,_=self.browser("begin",{**self.params,**params})
        self.assertEqual(status,200,b)
        return b["consent_id"]

    def code(self,**params):
        consent=self.begin(**params)
        status,b,_=self.browser("consent",{"consent_id":consent,"approve":True})
        self.assertEqual(status,200,b)
        q=parse_qs(urlsplit(b["redirect"]).query)
        self.assertEqual(q["iss"],[ORIGIN])
        self.assertEqual(q["state"],[self.params["state"]])
        return q["code"][0]

    def exchange(self,code,**kw):
        return self.request("/api/v1/oauth/token",{"grant_type":"authorization_code","client_id":CLIENT,"code":code,
              "redirect_uri":REDIRECT,"code_verifier":self.verifier,"resource":RESOURCE,**kw},form=True)

    def token(self,scope=READ):
        s,b,_=self.exchange(self.code(scope=scope))
        self.assertEqual(s,200,b)
        return b["access_token"]

    def rpc(self,msg,token=None,headers=None):
        h={"Accept":"application/json, text/event-stream"}
        if token:h["Authorization"]="Bearer "+token
        params=msg.get("params",{})
        if "_meta" in params:
            h.update({"MCP-Protocol-Version":params["_meta"]["io.modelcontextprotocol/protocolVersion"],"Mcp-Method":msg["method"]})
            if "name" in params:h["Mcp-Name"]=params["name"]
        h.update(headers or {})
        return self.request("/api/v1/mcp",msg,h)

    def test_metadata_browser_consent_and_full_write(self):
        s,b,h=self.request("/.well-known/oauth-protected-resource/api/v1/mcp")
        self.assertEqual((s,b["resource"]),(200,RESOURCE))
        s,b,h=self.request("/.well-known/oauth-authorization-server")
        self.assertEqual(b["authorization_endpoint"],ORIGIN+"/api/v1/oauth/authorize")
        s,b,h=self.request("/api/v1/oauth/authorize?"+urlencode(self.params))
        self.assertEqual(s,200); self.assertIn(b"Allow connection",b)
        s,b,h=self.rpc(req(1,"server/discover",{"_meta":META}))
        self.assertEqual(s,401); self.assertIn("resource_metadata",h["WWW-Authenticate"])
        token=self.token(READ+" "+WRITE)
        s,b,h=self.rpc(req(1,"tools/list",{"_meta":META}),token)
        self.assertEqual(s,200)
        names={x["name"] for x in b["result"]["tools"]}
        self.assertIn("workboard_create_task",names)
        self.assertNotIn("workboard_checkpoint",names)
        args={"title":"OAuth card","description":"No provider call","confirm":True,"request_id":"same"}
        s,b,_=self.rpc(call(2,"workboard_create_task",args,modern=True),token)
        self.assertFalse(b["result"]["isError"],b)
        tid=payload(b)["task"]["id"]
        s,b,_=self.rpc(call(2,"workboard_create_task",args,modern=True),token)
        self.assertEqual(payload(b)["task"]["id"],tid)
        s,b,_=self.rpc(call(3,"workboard_create_task",{**args,"title":"different"},modern=True),token)
        self.assertTrue(b["result"]["isError"])
        s,b,_=self.rpc(call(4,"workboard_create_task",args,modern=True),token)
        self.assertEqual(payload(b)["task"]["id"],tid)
        # Access tokens expire and a member reconnects. Exact retries across
        # grants of the same credential/client/project must not duplicate.
        fresh_token=self.token(READ+" "+WRITE)
        s,b,_=self.rpc(call(4,"workboard_create_task",args,modern=True),fresh_token)
        self.assertEqual(payload(b)["task"]["id"],tid)
        s,b,_=self.rpc(call(4,"workboard_create_task",{**args,"title":"conflict"},modern=True),fresh_token)
        self.assertTrue(b["result"]["isError"])
        task=self.a.request("GET","/projects/demo/tasks/"+tid)[0]["task"]
        self.assertEqual(task["requester"]["member_id"],self.member["member"]["id"])
        self.assertEqual(self.a.request("GET","/projects/demo/tasks")[0]["total"],1)
        self.assertNotIn(token,self.path.read_bytes().decode("latin1"))
        with self.assertRaises(boardctl.BoardError):
            boardctl.Client(self.a.base,token,"demo").request("GET","/me")

    def test_local_completion_never_widens_hosted_grants(self):
        self.a.request("PATCH","/projects/demo/completion-policy",{"mode":"project_agents"})
        task=self.a.request("POST","/projects/demo/tasks",{"title":"Local completion only"})[0]["task"]["id"]
        # This test is intentionally reused by the real configured-prefix
        # fixture too. Keep exact issuer/resource/state checks in both cases.
        resource=self.params["resource"]
        consent=self.begin(scope=" ".join((READ,WRITE,CONVERSATION_READ,CONVERSATION_WRITE)))
        status,body,_=self.browser("consent",{"consent_id":consent,"approve":True})
        self.assertEqual(status,200)
        q=parse_qs(urlsplit(body["redirect"]).query)
        self.assertEqual(q["iss"],[resource.removesuffix("/api/v1/mcp")])
        self.assertEqual(q["state"],[self.params["state"]])
        status,body,_=self.exchange(q["code"][0],resource=resource)
        self.assertEqual(status,200)
        token=body["access_token"]
        status,body,_=self.rpc(req(1,"tools/list",{"_meta":META}),token)
        self.assertEqual(status,200)
        names={x["name"] for x in body["result"]["tools"]}
        self.assertNotIn("workboard_complete_claim",names)
        self.assertNotIn("workboard_complete_tasks",names)
        for name,args in (("workboard_complete_claim",{"task_id":task}),("workboard_complete_tasks",{"task_ids":[task]})):
            status,body,headers=self.rpc(call(2,name,{**args,"confirm":True,"request_id":"hosted-forbidden"},modern=True),token)
            self.assertEqual(status,200)
            self.assertTrue(body["result"]["isError"])
            self.assertNotIn("WWW-Authenticate",headers)
        self.assertEqual(self.a.request("GET","/projects/demo/tasks/"+task)[0]["task"]["status"],"ready")

    def test_hosted_conversation_read_only_feed_and_rotated_discussion(self):
        import sqlite3
        from contextlib import closing
        old=self.token(READ+" "+WRITE)
        names={x["name"] for x in self.rpc(req(99,"tools/list",{"_meta":META}),old)[1]["result"]["tools"]}
        self.assertNotIn("workboard_list_messages",names)
        self.assertNotIn("workboard_post_discussion",names)
        self.assertEqual(self.rpc(call(99,"workboard_event_feed",{"since":0},modern=True),old)[0],403)
        self.assertEqual(self.browser("begin",{**self.params,"scope":READ+" "+CONVERSATION_WRITE})[0],400)
        # Existing administrator registration does not automatically add the
        # new scope even if a remote client asks the owner to approve it.
        from board.oauth_grants import Client
        clients=self.server.hosted_mcp.store.clients
        existing=clients[CLIENT]
        clients[CLIENT]=Client(CLIENT,REDIRECT,"Existing legacy scope",frozenset((READ,WRITE)))
        try:self.assertEqual(self.browser("begin",{**self.params,"scope":READ+" "+CONVERSATION_READ})[0],400)
        finally:clients[CLIENT]=existing
        discussion_scope=" ".join((READ,WRITE,CONVERSATION_READ,CONVERSATION_WRITE))
        token=self.token(discussion_scope)
        task=self.a.request("POST","/projects/demo/tasks",{"title":"Hosted discussion fixture"})[0]["task"]["id"]
        other=self.a.request("POST","/projects/other/tasks",{"title":"Other"})[0]["task"]["id"]
        other_message=self.a.request("POST",f"/projects/other/tasks/{other}/messages",
              {"type":"discussion","body":"PRIVATE OTHER CONVERSATION","message_key":"other-private-msg"})[0]["message"]
        # Real expired receipt must stay unreaped throughout collaboration.
        self.a.request("POST",f"/projects/demo/tasks/{task}/claim",{})
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("UPDATE workboard_tasks SET lease_expires=1 WHERE project_id='demo' AND id=?",(task,))
            db.commit()
        args={"task_id":task,"body":"Hosted request context","confirmed":True,"confirm":True,"request_id":"hosted-discuss"}
        args.pop("confirmed")
        msg=call(1,"workboard_post_discussion",args,modern=True)
        s,b,_=self.rpc(msg,token);self.assertEqual(s,200)
        first=payload(b);self.assertFalse(first["replayed"]);mid=first["message"]["id"]
        self.assertTrue(payload(self.rpc(msg,token)[1])["replayed"])
        self.assertTrue(self.rpc(call(2,"workboard_post_discussion",{**args,"body":"conflict"},modern=True),token)[1]["result"]["isError"])
        self.assertTrue(self.rpc(call(2,"workboard_post_discussion",{**args,"type":"decision"},modern=True),token)[1]["result"]["isError"])
        read=self.token(READ+" "+CONVERSATION_READ)
        self.assertEqual(self.rpc(msg,read)[0],403)
        # No invalid or unconfirmed write can solicit extra OAuth scopes.
        old_read=self.token(READ)
        invalid=[{**args,"confirm":False},{k:v for k,v in args.items() if k!="confirm"},
                 {**args,"confirm":1},{**args,"task_id":"not-a-task"},
                 {**args,"body":" "},{**args,"type":"decision"},
                 {**args,"body":old_read}]
        for prior in (old_read,old):
            for bad in invalid:
                s,b,h=self.rpc(call(3,"workboard_post_discussion",bad,modern=True),prior)
                self.assertEqual(s,400)
                self.assertNotIn("WWW-Authenticate",h)
                self.assertNotIn(old_read,json.dumps(b))
            s,b,h=self.rpc(msg,prior)
            self.assertEqual(s,403)
            self.assertIn("insufficient_scope",h["WWW-Authenticate"])
        self.assertEqual(self.rpc(msg,old)[0],403)
        with closing(sqlite3.connect(self.path)) as db:
            before="\n".join(db.iterdump())
        s,b,_=self.rpc(call(3,"workboard_list_messages",{"task_id":task},modern=True),read)
        self.assertEqual(payload(b)["messages"][0]["id"],mid)
        s,b,_=self.rpc(call(4,"workboard_get_message",{"task_id":task,"message_id":mid},modern=True),read)
        self.assertEqual(payload(b)["message"]["body"],args["body"])
        s,b,_=self.rpc(call(5,"workboard_event_feed",{"since":0},modern=True),read)
        self.assertIn(mid,[x.get("message_id") for x in payload(b)["events"]])
        self.assertNotIn("PRIVATE OTHER",json.dumps(b))
        self.assertTrue(self.rpc(call(6,"workboard_get_message",{"task_id":task,"message_id":other_message["id"]},modern=True),read)[1]["result"]["isError"])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(before,"\n".join(db.iterdump()))
            self.assertEqual(("in_progress",1.0),db.execute("SELECT status,lease_expires FROM workboard_tasks WHERE project_id='demo' AND id=?",(task,)).fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM workboard_workers WHERE project_id='demo' AND id=?",(self.member["credential"]["id"],)).fetchone())
        member=self.member["member"]["id"]
        replacement=self.a.request("POST",f"/projects/demo/members/{member}/credentials",{})[0]["credential"]
        self.a.request("DELETE","/projects/demo/credentials/"+self.member["credential"]["id"])
        self.assertEqual(self.rpc(msg,token)[0],401)
        self.cookie,self.identity=self.login(replacement["token"])
        fresh=self.token(discussion_scope)
        p=payload(self.rpc(msg,fresh)[1]);self.assertEqual(p["message"]["id"],mid);self.assertTrue(p["replayed"])
        code=self.code(scope=discussion_scope,client_id="fixture-other",redirect_uri="https://host.example.invalid/other")
        s,b,_=self.exchange(code,client_id="fixture-other",redirect_uri="https://host.example.invalid/other")
        self.assertEqual(s,200,b)
        p=payload(self.rpc(msg,b["access_token"])[1]);self.assertNotEqual(p["message"]["id"],mid)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(2,db.execute("SELECT count(*) FROM workboard_task_messages WHERE project_id='demo'").fetchone()[0])
            self.assertEqual(0,db.execute("SELECT count(*) FROM workboard_events WHERE type='lease_expired'").fetchone()[0])
        self.cookie,self.identity=self.login(self.viewer["credential"]["token"])
        self.assertEqual(self.browser("begin",{**self.params,"scope":discussion_scope})[0],400)
        viewer=self.token(READ+" "+CONVERSATION_READ)
        self.assertEqual(self.rpc(call(99,"workboard_list_messages",{"task_id":task},modern=True),viewer)[0],200)
        self.assertEqual(self.rpc(msg,viewer)[0],403)

    def test_hosted_replay_survives_revoked_human_credential_and_is_client_scoped(self):
        token=self.token(READ+" "+WRITE)
        args={"title":"Original request","description":"Stable member","confirm":True,"request_id":"rotated-receipt"}
        s,b,_=self.rpc(call(1,"workboard_create_task",args,modern=True),token)
        self.assertFalse(b["result"]["isError"],b)
        task=payload(b)["task"]["id"]
        mid=self.member["member"]["id"]
        replacement=self.a.request("POST","/projects/demo/members/"+mid+"/credentials",{})[0]["credential"]
        self.a.request("DELETE","/projects/demo/credentials/"+self.member["credential"]["id"])
        self.assertEqual(self.rpc(call(1,"workboard_status",modern=True),token)[0],401)
        self.cookie,self.identity=self.login(replacement["token"])
        new=self.token(READ+" "+WRITE)
        s,b,_=self.rpc(call(2,"workboard_create_task",args,modern=True),new)
        self.assertEqual(task,payload(b)["task"]["id"])
        s,b,_=self.rpc(call(3,"workboard_create_task",{**args,"title":"Conflict"},modern=True),new)
        self.assertTrue(b["result"]["isError"])
        self.assertEqual(self.a.request("GET","/projects/demo/tasks")[0]["total"],1)
        code=self.code(scope=READ+" "+WRITE,client_id="fixture-other",redirect_uri="https://host.example.invalid/other")
        s,b,_=self.exchange(code,client_id="fixture-other",redirect_uri="https://host.example.invalid/other")
        self.assertEqual(s,200,b)
        distinct=b["access_token"]
        s,b,_=self.rpc(call(4,"workboard_create_task",args,modern=True),distinct)
        self.assertNotEqual(task,payload(b)["task"]["id"])
        self.assertEqual(self.a.request("GET","/projects/demo/tasks")[0]["total"],2)

    def test_grant_list_reports_authorization_not_invented_live_connection(self):
        import sqlite3
        from contextlib import closing
        code=self.code()
        status,body,_=self.browser("grants")
        self.assertEqual(status,200,body)
        grant=body["grants"][0]
        gid=grant["id"]
        self.assertEqual("awaiting_exchange",grant["state"])
        self.assertIsNone(grant["access_expires"])
        status,b,_=self.exchange(code)
        self.assertEqual(status,200,b)
        token=b["access_token"]
        def view():
            s,b,_=self.browser("grants")
            self.assertEqual(s,200,b)
            g=next(x for x in b["grants"] if x["id"]==gid)
            for private in (token,code,self.member["credential"]["id"],self.member["credential"]["token"]):
                self.assertNotIn(private,json.dumps(g))
            return g
        self.assertEqual("access_issued",view()["state"])
        self.assertGreater(view()["access_expires"],time.time())
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("UPDATE oauth_access SET expires=1 WHERE grant_id=?",(gid,))
            db.commit()
        self.assertEqual("access_expired",view()["state"])
        mid=self.member["member"]["id"]
        replacement=self.a.request("POST","/projects/demo/members/"+mid+"/credentials",{})[0]["credential"]
        self.a.request("DELETE","/projects/demo/credentials/"+self.member["credential"]["id"])
        self.cookie,self.identity=self.login(replacement["token"])
        self.assertEqual("credential_invalid",view()["state"])
        self.assertEqual(200,self.browser("revoke-grant",{"grant_id":gid})[0])
        self.assertEqual("revoked",view()["state"])

    def test_hosted_reads_project_expiry_without_worker_or_lease_mutation(self):
        import sqlite3
        from contextlib import closing
        token=self.token(READ+" "+WRITE)
        tid=self.a.request("POST","/projects/demo/tasks",{"title":"Expired lease fixture"})[0]["task"]["id"]
        self.a.request("POST","/projects/demo/tasks/"+tid+"/claim",{})
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("UPDATE workboard_tasks SET lease_expires=1 WHERE project_id='demo' AND id=?",(tid,))
            db.commit()
            before="\n".join(db.iterdump())
        s,b,_=self.rpc(call(1,"workboard_get_task",{"task_id":tid},modern=True),token)
        self.assertEqual("ready",payload(b)["task"]["status"])
        s,b,_=self.rpc(call(2,"workboard_list_tasks",{"status":"ready"},modern=True),token)
        self.assertEqual(1,payload(b)["total"])
        s,b,_=self.rpc(call(3,"workboard_status",modern=True),token)
        self.assertEqual(0,payload(b)["stats"]["active_leases"])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(before,"\n".join(db.iterdump()))
        s,b,_=self.rpc(call(4,"workboard_create_task",{"title":"New request","description":"No worker presence","confirm":True,"request_id":"new-request"},modern=True),token)
        self.assertFalse(b["result"]["isError"],b)
        created=payload(b)["task"]["id"]
        s,b,_=self.rpc(call(5,"workboard_comment",{"task_id":created,"body":"Request context","confirm":True,"request_id":"new-comment"},modern=True),token)
        self.assertFalse(b["result"]["isError"],b)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(("in_progress",1.0),db.execute("SELECT status,lease_expires FROM workboard_tasks WHERE id=? AND project_id='demo'",(tid,)).fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM workboard_workers WHERE project_id='demo' AND id=?",(self.member["credential"]["id"],)).fetchone())
            self.assertEqual(0,db.execute("SELECT count(*) FROM workboard_events WHERE type='lease_expired'").fetchone()[0])
            self.assertEqual((self.member["member"]["id"],),db.execute("SELECT member_id FROM workboard_task_requesters WHERE project_id='demo' AND task_id=?",(created,)).fetchone())

    def test_oauth_credentials_rejected_in_ordinary_tasks_chat_labels_and_evidence(self):
        import sqlite3
        from contextlib import closing
        token=self.token(READ+" "+WRITE)
        code=self.code()
        consent=self.begin()
        self.assertTrue(token.startswith("awo_"))
        self.assertTrue(code.startswith("awc_"))
        self.assertTrue(consent.startswith("awq_"))
        created=self.a.request("POST","/projects/demo/tasks",{"title":"Synthetic privacy fixture"})[0]["task"]["id"]
        claim=self.a.request("POST","/projects/demo/tasks/"+created+"/claim",{})[0]["lease_id"]
        path="/api/v1/projects/demo/tasks/"+created
        admin={"Authorization":"Bearer "+self.admin}
        for secret in (token,code,consent):
            args={"title":"Secret in request","description":"prefix"+secret+"suffix","confirm":True,"request_id":"secret-test"}
            status,result,_=self.rpc(call(1,"workboard_create_task",args,modern=True),token)
            self.assertTrue(result["result"]["isError"])
            for endpoint,body in ((path+"/messages",{"message_key":"secret-message","body":"prefix"+secret}),
                                 (path+"/comments",{"body":secret}),
                                 (path+"/submit",{"lease_id":claim,"evidence":{"credential":secret}}),
                                 ("/api/v1/projects/demo/tasks",{"title":secret}),
                                 ("/api/v1/projects/demo/pairings",{"label":secret,"kind":"cli"})):
                status,result,_=self.request(endpoint,body,admin)
                self.assertEqual(status,400,result)
                self.assertNotIn(secret,json.dumps(result))
            self.assertEqual(self.request("/api/v1/projects/demo/tasks",{"title":"No secret"},{**admin,"Idempotency-Key":secret})[0],400)
        with closing(sqlite3.connect(self.path)) as db:
            serialized="\n".join(db.iterdump())
            for secret in (token,code,consent):self.assertNotIn(secret,serialized)
            # Simulate previously imported untrusted content, not a real leak.
            db.execute("UPDATE workboard_tasks SET description=? WHERE project_id=? AND id=?",("old "+token+" "+code+" "+consent,"demo",created))
            db.commit()
        ordinary=self.a.request("GET","/projects/demo/tasks/"+created)[0]
        _,result,_=self.rpc(call(3,"workboard_get_task",{"task_id":created},modern=True),token)
        for secret in (token,code,consent):
            self.assertNotIn(secret,json.dumps(ordinary))
            self.assertNotIn(secret,json.dumps(result))
        self.assertIn("[REDACTED]",json.dumps(ordinary))
        from board import t3bridge,runnerclient
        for secret in (token,code,consent):
            with self.assertRaises(t3bridge.BridgeError):runnerclient.safe_label("x"+secret)
            with self.assertRaises(t3bridge.BridgeError):t3bridge.brief_payload({"id":"T-1","description":secret},"","")

    def test_read_scope_stepup_project_and_member_revocation(self):
        self.a.request("POST","/projects/other/tasks",{"title":"PRIVATE OTHER MARKER"})
        token=self.token()
        s,b,_=self.rpc(call(1,"workboard_list_tasks",modern=True),token)
        self.assertEqual(s,200);self.assertNotIn("PRIVATE OTHER MARKER",json.dumps(b))
        for name,args in [("workboard_create_task",{"title":"x","description":"x","request_id":"x"}),
                          ("workboard_comment",{"task_id":"T-1","body":"x","request_id":"x"})]:
            for bad in (args,{**args,"confirm":False},{**args,"confirm":1}):
                status,_,headers=self.rpc(call(2,name,bad,modern=True),token)
                self.assertEqual(status,400)
                self.assertNotIn("WWW-Authenticate",headers)
        s,b,h=self.rpc(call(2,"workboard_create_task",{"title":"x","description":"x","confirm":True,"request_id":"x"},modern=True),token)
        self.assertEqual(s,403);self.assertIn("insufficient_scope",h["WWW-Authenticate"])
        s,b,_=self.browser("grants")
        self.assertEqual(s,200)
        gid=b["grants"][0]["id"]
        self.assertEqual(self.browser("revoke-grant",{"grant_id":gid})[0],200)
        self.assertEqual(self.rpc(call(1,"workboard_status",modern=True),token)[0],401)
        token=self.token()
        self.a.request("DELETE","/projects/demo/credentials/"+self.member["credential"]["id"])
        self.assertEqual(self.rpc(call(1,"workboard_status",modern=True),token)[0],401)

    def test_csrf_pkce_redirect_audience_and_race(self):
        self.assertEqual(self.browser("begin",self.params,Origin="https://evil.invalid")[0],403)
        self.assertEqual(self.browser("begin",self.params,**{"X-Workboard-Browser":"0"})[0],403)
        self.assertEqual(self.browser("begin",{**self.params,"redirect_uri":REDIRECT+"/"})[0],400)
        self.assertEqual(self.browser("begin",{**self.params,"resource":RESOURCE+"/"})[0],400)
        self.assertEqual(self.browser("begin",{**self.params,"state":"x"})[0],400)
        key=self.begin()
        other_cookie,other_id=self.login(self.other["credential"]["token"])
        self.assertEqual(self.browser("consent",{"consent_id":key,"approve":True},Cookie=other_cookie,**{"X-Workboard-Identity":other_id})[0],400)
        self.assertEqual(self.browser("consent",{"consent_id":key,"approve":False})[0],200)
        self.assertEqual(self.browser("consent",{"consent_id":key,"approve":True})[0],400)
        code=self.code()
        self.assertEqual(self.exchange(code,code_verifier=random_credential_payload())[0],400)
        self.assertEqual(self.exchange(code,resource=RESOURCE+"/")[0],400)
        outcomes=[]
        def attempt():outcomes.append(self.exchange(code)[0])
        ts=[threading.Thread(target=attempt) for _ in range(2)]
        for t in ts:t.start()
        for t in ts:t.join()
        self.assertEqual(sorted(outcomes),[200,400])

    def test_viewer_cannot_grant_write_and_legacy_handshake(self):
        self.cookie,self.identity=self.login(self.viewer["credential"]["token"])
        self.assertEqual(self.browser("begin",{**self.params,"scope":READ+" "+WRITE})[0],400)
        token=self.token()
        s,b,h=self.rpc(INIT,token)
        self.assertEqual(s,200)
        session={"Mcp-Session-Id":h["Mcp-Session-Id"],"MCP-Protocol-Version":"2025-11-25"}
        self.assertEqual(self.rpc(INITIALIZED,token,session)[0],202)
        s,b,_=self.rpc(req(2,"tools/list"),token,session)
        self.assertEqual(s,200)
        self.assertTrue(all(x["annotations"]["readOnlyHint"] for x in b["result"]["tools"]))
        self.assertEqual(self.request("/api/v1/oauth/revoke",{"client_id":CLIENT,"token":token},form=True)[0],200)
        self.assertEqual(self.rpc(req(2,"tools/list"),token,session)[0],401)

    def test_slow_body_does_not_lock_board(self):
        with socket.create_connection(("127.0.0.1",self.server.server_port),timeout=2) as c:
            c.sendall(b"POST /api/v1/mcp HTTP/1.1\r\nHost: board.example.invalid\r\nContent-Type: application/json\r\nContent-Length: 1000\r\n\r\n{")
            time.sleep(.1)
            now=time.monotonic()
            self.assertEqual(self.a.request("GET","/health")[0]["status"],"ok")
            self.assertLess(time.monotonic()-now,2)

    def test_default_disabled_and_strict_boundary(self):
        self.assertEqual(self.rpc(call(1,"workboard_status",modern=True),headers={"Host":"evil.invalid"})[0],403)
        token=self.token()
        self.assertEqual(self.rpc(call(1,"workboard_status",modern=True),token,{"Cookie":self.cookie})[0],403)
        self.assertEqual(self.rpc(call(1,"workboard_status",modern=True),token,{"Mcp-Name":"workboard_context"})[0],400)
        self.assertEqual(self.request("/api/v1/mcp?token=bogus",{},{"Authorization":"Bearer "+token})[0],400)
        with patch.dict(os.environ,{"BOARD_MCP_HOSTED":"off"}):
            s=WorkboardServer(("127.0.0.1",0),self.path,ROOT/"web")
            try:self.assertIsNone(s.hosted_mcp)
            finally:s.server_close()


if __name__=="__main__":unittest.main()
