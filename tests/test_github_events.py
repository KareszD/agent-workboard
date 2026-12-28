"""Synthetic signed Git delivery and task linking: no external webhook."""
from __future__ import annotations
import concurrent.futures
import hashlib
import hmac
import http.client
import json
import os
import queue
import sqlite3
import threading
import time
from unittest.mock import patch
import urllib.request
import urllib.error
import unittest
import uuid
from contextlib import closing

import test_agent_autonomy as fixture

P="/projects/demo"
G=P+"/oversight/git"
W="/github/webhook/demo/test-repo"
SHA="a"*40
# Deliberately fake local fixture only; no real provider or user credential.
SECRET="12"*32

class GitDeliveryTest(unittest.TestCase):
    setUp=fixture.AgentAutonomyTest.setUp
    put=fixture.AgentAutonomyTest.put
    stop=fixture.AgentAutonomyTest.stop
    call=fixture.AgentAutonomyTest.call
    ok=fixture.AgentAutonomyTest.ok
    new=fixture.AgentAutonomyTest.new

    def configure(self, mappings=None):
        config=self.root/"github-webhooks.json"
        config.write_text(json.dumps({"schema":1,"projects":mappings or {
            "demo":[{"alias":"test-repo","repository_id":111,"full_name":"Fixture/Test","secret":SECRET}],
            "other":[{"alias":"other-repo","repository_id":222,"full_name":"Fixture/Other","secret":"34"*32}]
        }}),encoding="utf-8")
        if os.name!="nt":
            config.chmod(0o600)
        return config

    def workflow(self,conclusion="success",run=123,sha=SHA,updated="2026-01-02T03:04:05Z"):
        return {"action":"completed","repository":{"id":111,"full_name":"Fixture/Test"},
                "workflow_run":{"id":run,"run_attempt":1,"head_sha":sha,"head_branch":"feature/demo",
                                "status":"completed","conclusion":conclusion,"updated_at":updated,
                                "private_data":"do-not-persist-fixture-string"},
                "sender":{"login":"do-not-persist-fixture-sender"}}

    def send(self,payload,kind="workflow_run",path=W,secret=SECRET,delivery=None,headers=None):
        data=payload if isinstance(payload,bytes) else json.dumps(payload,separators=(",",":")).encode()
        digest=hmac.new(secret.encode("ascii"),data,hashlib.sha256).hexdigest()
        opts={"Content-Type":"application/json","X-GitHub-Event":kind,
              "X-Hub-Signature-256":"sha256="+digest,"X-GitHub-Delivery":delivery or str(uuid.uuid4()),
              **(headers or {})}
        req=urllib.request.Request(self.base+path,data=data,method="POST",headers=opts)
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req,timeout=10) as resp:
                return resp.status,json.loads(resp.read())
        except urllib.error.HTTPError as error:
            with error:
                return error.code,json.loads(error.read())

    def reject_before_body(self, payload, expected, reason, *, path=W, headers=()):
        # These routes reject on the path/header/mapping, deliberately before
        # reading the body. Sending a full rejected payload races TCP close
        # with unread bytes on Windows (WinError 10053 before status). Send
        # authentic signed headers and the full declared nonzero length, but
        # withhold the body. Require the exact status and actual JSON response;
        # if rejection moves behind body consumption, this times out instead.
        raw=payload if isinstance(payload,bytes) else json.dumps(payload,separators=(",",":")).encode()
        conn=self.partial(raw,headers=headers,path=path)
        try:
            response=conn.getresponse()
            self.assertEqual(expected,response.status)
            self.assertEqual({"error":reason},json.loads(response.read()))
        finally:
            conn.close()

    def test_default_disabled_and_hmac_before_json_parsing(self):
        self.reject_before_body(self.workflow(),401,"Webhook authentication failed")
        self.assertEqual([],self.ok("GET",G,self.viewer)["configured_repositories"])
        self.configure()
        self.assertEqual(401,self.send(b'{bad',secret="99"*32)[0])
        self.assertEqual(400,self.send(b'{"a":1,"a":2}')[0])
        self.assertEqual(401,self.send(self.workflow(),secret="99"*32)[0])
        self.assertEqual(400,self.send(self.workflow(),kind="check_run")[0])
        self.reject_before_body(self.workflow(),400,"Webhook target must be canonical",path=W+"/")
        self.reject_before_body(self.workflow(),400,"Webhook target must be canonical",path=W+"?x=1")
        self.reject_before_body(self.workflow(),400,"Webhook requires a direct unencoded signed delivery",headers=(("Authorization","Bearer dummy"),))
        self.reject_before_body(self.workflow(),400,"Webhook requires a direct unencoded signed delivery",headers=(("Cookie","ambient=dummy"),))
        self.assertEqual(0,len(self.ok("GET",G,self.admin)["events"]))
        self.assertEqual("ok",self.ok("GET","/health",None)["status"])

    def test_ping_duplicate_headers_and_body_limit(self):
        self.configure()
        ping={"repository":{"id":111,"full_name":"Fixture/Test"},"hook_id":42,"zen":"private text ignored"}
        self.assertEqual(200,self.send(ping,"ping")[0])
        entry=self.ok("GET",G,self.viewer)["events"][0]["record"]
        self.assertEqual("authenticated_ping",entry["status"])
        self.assertIsNone(entry["commit_sha"])
        raw=json.dumps(self.workflow()).encode()
        digest=hmac.new(SECRET.encode("ascii"),raw,hashlib.sha256).hexdigest()
        conn=http.client.HTTPConnection("127.0.0.1",self.server.server_port,timeout=10)
        try:
            conn.putrequest("POST","/api/v1"+W)
            conn.putheader("Content-Type","application/json")
            conn.putheader("Content-Length",str(len(raw)))
            conn.putheader("X-Hub-Signature-256","sha256="+digest)
            conn.putheader("X-Hub-Signature-256","sha256="+digest)
            conn.putheader("X-GitHub-Delivery",str(uuid.uuid4()))
            conn.putheader("X-GitHub-Event","workflow_run")
            # Duplicate signature is rejected before receiving the declared body.
            conn.endheaders()
            response=conn.getresponse()
            self.assertEqual(400,response.status)
            self.assertEqual({"error":"Missing or ambiguous webhook header"},json.loads(response.read()))
        finally:
            conn.close()
        # Prove rejection from oversized Content-Length before any body is
        # sent. Sending an entire rejected payload races the server's
        # intentional close of the unread socket (notably on Windows).
        conn=http.client.HTTPConnection("127.0.0.1",self.server.server_port,timeout=10)
        try:
            conn.putrequest("POST","/api/v1"+W)
            conn.putheader("Content-Type","application/json")
            conn.putheader("Content-Length",str(1024*1024+1))
            conn.putheader("X-Hub-Signature-256","sha256="+digest)
            conn.putheader("X-GitHub-Delivery",str(uuid.uuid4()))
            conn.putheader("X-GitHub-Event","workflow_run")
            start=time.monotonic()
            conn.endheaders()
            self.assertEqual(413,conn.getresponse().status)
            self.assertLess(time.monotonic()-start,5)
        finally:
            conn.close()
        self.assertEqual("ok",self.ok("GET","/health",None)["status"])
        self.assertEqual(1,len(self.ok("GET",G,self.viewer)["events"]))

    def partial(self,raw,secret=SECRET,headers=(),initial=b"",*,path=W):
        conn=http.client.HTTPConnection("127.0.0.1",self.server.server_port,timeout=5)
        conn.putrequest("POST","/api/v1"+path)
        conn.putheader("Content-Type","application/json")
        conn.putheader("Content-Length",str(len(raw)))
        conn.putheader("X-Hub-Signature-256","sha256="+hmac.new(secret.encode("ascii"),raw,hashlib.sha256).hexdigest())
        conn.putheader("X-GitHub-Delivery",str(uuid.uuid4()))
        conn.putheader("X-GitHub-Event","workflow_run")
        for name,value in headers:
            conn.putheader(name,value)
        conn.endheaders(initial)
        return conn

    def test_partial_body_old_secret_invalid_after_rotation_or_removal(self):
        from board import github_events
        original=github_events.mapping
        raw=json.dumps(self.workflow()).encode()
        for remove in (False,True):
            config=self.configure()
            first=threading.Event()
            def observed(*args):
                result=original(*args)
                first.set()
                return result
            before=self.server.agent_generation
            with patch.object(github_events,"mapping",side_effect=observed):
                conn=self.partial(raw)
                try:
                    conn.send(raw[:1])
                    self.assertTrue(first.wait(3))
                    if remove:
                        config.unlink()
                    else:
                        self.configure({"demo":[{"alias":"test-repo","repository_id":111,"full_name":"Fixture/Test","secret":"56"*32}]})
                    conn.send(raw[1:])
                    self.assertEqual(401,conn.getresponse().status)
                finally:
                    conn.close()
            self.assertEqual(before,self.server.agent_generation)
            self.assertEqual([],self.ok("GET",G,self.viewer)["events"])
        self.configure({"demo":[{"alias":"test-repo","repository_id":111,"full_name":"Fixture/Test","secret":"56"*32}]})
        self.assertEqual(200,self.send(self.workflow(),secret="56"*32)[0])

    def test_webhook_body_deadline_and_slots_preserve_ordinary_headroom(self):
        self.configure()
        raw=json.dumps(self.workflow()).encode()
        before=self.server.agent_generation
        # First prove an incomplete body times out without a late socket write.
        # Windows can abort an unread socket if the client trickles after the
        # server has intentionally closed it.
        with patch("board.http.WEBHOOK_BODY_DEADLINE",0.50):
            conn=self.partial(raw,initial=raw[:1])
            try:
                self.assertEqual(408,conn.getresponse().status)
            finally:conn.close()
        # Real trickle reads, synchronized with the actual handler. Observe the
        # timeout used for each real read1 without replacing the read/clock.
        # The remaining timeout must shrink, not restart on every byte.
        from board.http import Handler
        reads=queue.Queue()
        original=Handler.receive_github_webhook
        class ReadObserver:
            def __init__(self,stream,connection):
                self.stream=stream
                self.connection=connection
            def __getattr__(self,name):
                return getattr(self.stream,name)
            def read1(self,*args,**kwargs):
                reads.put((time.monotonic(),self.connection.gettimeout()))
                return self.stream.read1(*args,**kwargs)
        def observed(handler,*args):
            stream=handler.rfile
            handler.rfile=ReadObserver(stream,handler.connection)
            try:return original(handler,*args)
            finally:handler.rfile=stream
        deadline=2.0
        with patch("board.http.WEBHOOK_BODY_DEADLINE",deadline),patch.object(Handler,"receive_github_webhook",observed):
            conn=self.partial(raw)
            try:
                first_at,remaining=reads.get(timeout=3)
                for i in range(2):
                    time.sleep(.20)
                    # Ensure every write is comfortably inside the real
                    # deadline; never race the deliberately closed socket.
                    self.assertLess(time.monotonic()-first_at,deadline-.50)
                    conn.send(raw[i:i+1])
                    _,next_remaining=reads.get(timeout=3)
                    self.assertLess(next_remaining,remaining-.10)
                    remaining=next_remaining
                self.assertEqual(408,conn.getresponse().status)
                self.assertLess(time.monotonic()-first_at,deadline+1.0)
            finally:conn.close()
        self.assertEqual(before,self.server.agent_generation)
        held=[]
        try:
            for _ in range(8):
                conn=self.partial(raw)
                conn.send(raw[:1]);held.append(conn)
            until=time.monotonic()+3
            while self.server.webhook_slots._value and time.monotonic()<until:
                time.sleep(.02)
            self.assertEqual(0,self.server.webhook_slots._value)
            now=time.monotonic()
            self.assertEqual("ok",self.ok("GET","/health",None)["status"])
            self.assertLess(time.monotonic()-now,2)
            self.reject_before_body(self.workflow(),429,"Webhook intake capacity reached; retry later")
            self.assertEqual([],self.ok("GET",G,self.viewer)["events"])
        finally:
            for conn in held:conn.close()
        until=time.monotonic()+3
        while self.server.webhook_slots._value<8 and time.monotonic()<until:
            time.sleep(.02)
        self.assertEqual(8,self.server.webhook_slots._value)
        self.assertEqual(before,self.server.agent_generation)
        self.assertEqual(200,self.send(self.workflow())[0])

    def test_security_headers_rejected_before_body_read(self):
        self.configure()
        raw=json.dumps(self.workflow()).encode()
        for headers in ([("Expect","100-continue")],[("Transfer-Encoding","chunked")],
                        [("X-GitHub-Event","workflow_run")],[("X-GitHub-Delivery",str(uuid.uuid4()))],
                        [("X-Hub-Signature-256","sha256="+"0"*64)], [("Trailer","X-GitHub-Event")]):
            conn=self.partial(raw,headers=headers)
            try:
                t=time.monotonic()
                self.assertEqual(400,conn.getresponse().status)
                self.assertLess(time.monotonic()-t,2)
            finally:conn.close()
        self.assertEqual([],self.ok("GET",G,self.viewer)["events"])

    def test_signed_metadata_omits_selected_secret_and_active_receipt(self):
        self.configure()
        task=self.new()
        lease=self.ok("POST",P+f"/tasks/{task}/claim",self.a,{})["lease_id"]
        for i,value in enumerate((SECRET,lease),1):
            payload=self.workflow(run=i)
            payload["workflow_run"]["head_branch"]="prefix/"+value
            self.assertEqual(200,self.send(payload)[0])
        self.assertEqual(400,self.send(self.workflow(sha=SECRET,run=33))[0])
        records=self.ok("GET",G,self.viewer)["events"]
        self.assertEqual(2,len(records))
        self.assertTrue(all(x["record"]["head_branch"] is None for x in records))
        self.assertNotIn(SECRET,json.dumps(records));self.assertNotIn(lease,json.dumps(records))
        with closing(sqlite3.connect(self.db)) as c:
            raw="\n".join(r[0] for r in c.execute("SELECT record FROM workboard_git_deliveries"))
            self.assertNotIn(SECRET,raw);self.assertNotIn(lease,raw)
            # Simulated historical import retains original audit bytes but
            # never projects the selected secret as visible signed metadata.
            r=c.execute("SELECT delivery_id,record FROM workboard_git_deliveries LIMIT 1").fetchone()
            record=json.loads(r[1]);record.update(commit_sha=SECRET,head_branch="prefix/"+SECRET)
            c.execute("UPDATE workboard_git_deliveries SET record=?,commit_sha=? WHERE delivery_id=?",(json.dumps(record),SECRET,r[0]))
            c.commit()
        self.assertNotIn(SECRET,json.dumps(self.ok("GET",G,self.viewer)))
        self.assertEqual(400,self.call("PATCH",G+f"/{task}",self.admin,{"repository_alias":"test-repo","commit_sha":SECRET})[0])

    def test_exact_repository_and_task_commit_link_no_approval(self):
        self.configure()
        task=self.new()
        self.assertEqual(403,self.call("PATCH",G+f"/{task}",self.a,{"repository_alias":"test-repo","commit_sha":SHA})[0])
        self.ok("PATCH",G+f"/{task}",self.admin,{"repository_alias":"test-repo","commit_sha":SHA})
        d1=str(uuid.uuid4())
        self.assertEqual((200,{"accepted":True,"replayed":False,"source":"authenticated_delivery"}),
                         self.send(self.workflow(),delivery=d1))
        self.assertTrue(self.send(self.workflow(),delivery=d1)[1]["replayed"])
        self.assertTrue(self.send(self.workflow())[1]["replayed"])
        self.assertEqual(409,self.send(self.workflow(conclusion="failure"),delivery=d1)[0])
        other_sha="b"*40
        self.assertEqual(200,self.send(self.workflow(sha=other_sha,run=124))[0])
        self.assertEqual(200,self.send(self.workflow(conclusion="failure",run=125,updated="2025-01-01T00:00:00Z"))[0])
        self.assertEqual(403,self.call("GET",G+f"/{task}",self.other)[0])
        response=self.ok("GET",G+f"/{task}",self.viewer)
        self.assertFalse(response["automatic_review"])
        self.assertEqual("unknown",response["provider_live_status"])
        self.assertEqual(["success","failure"],[e["record"]["conclusion"] for e in response["events"]])
        self.assertTrue(all(e["source"]=="github_compatible_signed_delivery" for e in response["events"]))
        self.assertEqual("ready",self.ok("GET",P+f"/tasks/{task}",self.viewer)["task"]["status"])
        with closing(sqlite3.connect(self.db)) as c:
            raw=json.dumps(list(c.execute("SELECT * FROM workboard_git_deliveries")))
            self.assertNotIn(SECRET,raw)
            self.assertNotIn("do-not-persist-fixture",raw)
            self.assertEqual(3,c.execute("SELECT count(*) FROM workboard_git_deliveries").fetchone()[0])
            self.assertEqual(3,c.execute("SELECT count(*) FROM workboard_events WHERE type='git_delivery_recorded'").fetchone()[0])

    def test_cross_project_wrong_repository_and_pr_base_denied(self):
        self.configure()
        wrong=self.workflow()
        wrong["repository"]["id"]=222
        self.assertEqual(403,self.send(wrong)[0])
        self.assertEqual(401,self.send(self.workflow(),path="/github/webhook/other/other-repo")[0])
        pr={"action":"closed","repository":{"full_name":"Fixture/Test","id":111},"number":7,
            "pull_request":{"id":55,"number":7,"state":"closed","merged":True,
                            "base":{"repo":{"id":222}},"head":{"sha":SHA,"ref":"valid-branch"},
                            "updated_at":"2026-01-02T03:04:05Z"}}
        self.assertEqual(403,self.send(pr,"pull_request")[0])
        pr["pull_request"]["base"]["repo"]["id"]=111
        self.assertEqual(200,self.send(pr,"pull_request")[0])
        event=self.ok("GET",G,self.viewer)["events"][0]["record"]
        self.assertEqual("merged",event["status"])
        self.assertEqual(7,event["number"])

    def test_concurrent_redeliveries_and_check_metadata(self):
        self.configure()
        check={"action":"completed","repository":{"id":111,"full_name":"Fixture/Test"},
               "check_run":{"id":123,"head_sha":SHA,"status":"completed","conclusion":"success",
                            "completed_at":"2026-01-02T00:00:00Z","details_url":"https://unsafe.example/private"}}
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            outcomes=list(pool.map(lambda _:self.send(check,"check_run"),range(6)))
        self.assertTrue(all(code==200 for code,_ in outcomes))
        self.assertEqual(1,sum(not data["replayed"] for _,data in outcomes))
        item=self.ok("GET",G,self.viewer)["events"]
        self.assertEqual(1,len(item))
        self.assertNotIn("unsafe.example",json.dumps(item))
        self.assertEqual("success",item[0]["record"]["conclusion"])
        ignored=self.workflow()
        ignored["action"]="requested"
        self.assertEqual(202,self.send(ignored)[0])
        self.assertEqual(1,len(self.ok("GET",G,self.viewer)["events"]))

    def test_freeze_and_configuration_errors_fail_closed(self):
        path=self.configure()
        self.put("request.json",{"id":"synthetic-update","target_version":"0.5.0"})
        self.put("quiesce.json",{"id":"synthetic-update"})
        self.assertEqual(503,self.send(self.workflow())[0])
        # The request and the maintenance monitor share this gate. Wait for
        # any in-flight marker read before simulating the controller's cleanup.
        # Windows can also retain a transient file handle; bound the retry to
        # the exact Windows sharing/deny-file codes rather than ignoring cleanup failures.
        with self.server.update.lock:
            for name in ("request.json","quiesce.json","quiesced.json"):
                deadline=time.monotonic()+3
                while True:
                    try:
                        (self.controls/name).unlink(missing_ok=True)
                        break
                    except PermissionError as exc:
                        if getattr(exc,"winerror",None) not in (5,32) or time.monotonic()>=deadline:
                            raise
                        time.sleep(0.02)
        invalid={"demo":[{"alias":"a-repo","repository_id":1,"full_name":"Fixture/A","secret":SECRET}],
                 "other":[{"alias":"b-repo","repository_id":2,"full_name":"Fixture/B","secret":SECRET}]}
        self.configure(invalid)
        self.reject_before_body(self.workflow(),503,"Webhook configuration unavailable")
        self.configure()
        if os.name!="nt":
            path.chmod(0o644)
            self.reject_before_body(self.workflow(),503,"Webhook configuration unavailable")
            path.chmod(0o600)
        self.assertEqual(200,self.send(self.workflow())[0])

    def test_additive_schema_leaves_existing_oversight_and_board_rows(self):
        from board.domain import Board
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            db=Path(d)/"old-board.db"
            b=Board(db)
            p={"role":"admin","id":"owner","name":"synthetic"}
            b.create_project({"id":"demo","name":"Demo"},p)
            b.dispatch("POST","demo",["tasks"],{},{"title":"Existing work"},p)
            b.dispatch("POST","demo",["oversight","knowledge","overview"],{},
                       {"kind":"architecture","content":"Existing note","expected_version":0},p)
            with closing(sqlite3.connect(db)) as c:
                for t in ("workboard_git_task_links","workboard_git_deliveries"):
                    c.execute("DROP TABLE "+t)
                c.commit()
                old_schema=list(c.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name"))
                old_rows={r[0]:list(c.execute("SELECT * FROM "+r[0]))
                          for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            Board(db)
            with closing(sqlite3.connect(db)) as c:
                new_schema=list(c.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name"))
                for item in old_schema:
                    self.assertIn(item,new_schema)
                for t,rows in old_rows.items():
                    self.assertEqual(rows,list(c.execute("SELECT * FROM "+t)))
                for t in ("workboard_git_task_links","workboard_git_deliveries"):
                    self.assertEqual(0,c.execute("SELECT count(*) FROM "+t).fetchone()[0])
                self.assertEqual("ok",c.execute("PRAGMA integrity_check").fetchone()[0])

    def test_rebound_alias_does_not_relabel_old_ci(self):
        self.configure()
        task=self.new()
        self.ok("PATCH",G+f"/{task}",self.admin,{"repository_alias":"test-repo","commit_sha":SHA})
        self.assertEqual(200,self.send(self.workflow())[0])
        self.configure({"demo":[{"alias":"test-repo","repository_id":333,"full_name":"Fixture/New","secret":"56"*32}]})
        old=self.ok("GET",G+f"/{task}",self.viewer)
        self.assertFalse(old["link"]["current_config_matches"])
        self.assertEqual(111,old["events"][0]["repository_id"])
        self.ok("PATCH",G+f"/{task}",self.admin,{"repository_alias":"test-repo","commit_sha":SHA})
        new=self.ok("GET",G+f"/{task}",self.viewer)
        self.assertTrue(new["link"]["current_config_matches"])
        self.assertEqual([],new["events"])

if __name__=="__main__":
    unittest.main()
