"""Synthetic real-HTTP structured collaboration, scoped cursor, and wait tests."""
from __future__ import annotations

import concurrent.futures
import http.client
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import test_agent_autonomy as fixture
from board.auth import Auth
from board.domain import Board, _SCHEMA
from board.workflows import WORKFLOW_SCHEMA

P="/projects/demo"
W=P+"/workflows"
F=P+"/events/feed"
WAIT=P+"/events/wait"


class CollaborationTests(unittest.TestCase):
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

    def body(self,key="message-0001",**kw):
        return {"message_key":key,"type":"discussion","body":"Synthetic scoped discussion",**kw}

    def post(self,tid,token=None,key="message-0001",**kw):
        return self.ok("POST",P+f"/tasks/{tid}/messages",token or self.a,self.body(key,**kw))["message"]

    def latest(self):
        return self.ok("GET",F,self.admin)["latest_cursor"]

    def register(self,token,name):
        result=self.ok("POST",P+"/runners/register",token,{"label":name,"kind":"cli","ready":True,"reason":"ready"})
        rid=result["runner"]["id"]
        self.ok("PATCH",P+"/runners/"+rid,self.admin,{"enabled":True})
        return rid

    def test_scoped_actor_directory_and_unknown_revoke_mentions(self):
        tid=self.new()
        self.ok("GET",P+"/stats",self.b) # known scoped worker
        rid=self.register(self.a,"Sensitive machine label")
        unknown=self.server.auth.create_token("Unknown scoped","agent","demo")
        other=self.ok("GET","/me",self.other)["id"]
        global_id=self.ok("GET","/me",self.admin)["id"]
        before=self.snapshot()
        actors=self.ok("GET",P+"/chat/actors",self.viewer)
        ids={a["id"] for a in actors["actors"]}
        self.assertIn(rid,ids); self.assertIn(self.agent_b["id"],ids)
        self.assertNotIn(self.agent_a["id"],ids) # prefer exact registered runner id
        self.assertNotIn(unknown["id"],ids); self.assertNotIn(other,ids); self.assertNotIn(global_id,ids)
        raw=json.dumps(actors)
        self.assertNotIn("Sensitive machine label",raw)
        self.assertNotIn(self.a,raw)
        self.assertNotIn("digest",raw)
        self.assertEqual(before,self.snapshot())
        self.assertEqual(403,self.call("GET",P+"/chat/actors",self.other)[0])
        self.assertEqual(401,self.call("GET",P+"/chat/actors")[0])
        for bad in (unknown["id"],other,global_id,self.agent_a["id"],"runner_"+"1"*32,"member_"+"1"*32):
            self.assertEqual(400,self.call("POST",P+f"/tasks/{tid}/messages",self.b,
                self.body(mentions=[bad]))[0])
        self.assertEqual(before,self.snapshot())
        msg=self.post(tid,self.b,mentions=[rid])
        self.assertEqual([rid],msg["mentions"])
        self.assertEqual(self.agent_b["id"],msg["author"]["id"])
        authored=self.post(tid,self.a,key="message-from-runner")
        self.assertEqual(rid,authored["author"]["id"])
        self.assertEqual("Agent",authored["author"]["label"])
        self.ok("DELETE","/tokens/"+self.agent_a["id"],self.admin)
        self.assertEqual(400,self.call("POST",P+f"/tasks/{tid}/messages",self.b,
                                      self.body("mention-revoked",mentions=[rid]))[0])
        self.assertNotIn(rid,{a["id"] for a in self.ok("GET",P+"/chat/actors",self.b)["actors"]})

    def test_atomic_duplicate_concurrency_no_generic_request_fences(self):
        tid=self.new(); path=P+f"/tasks/{tid}/messages"
        before=self.snapshot()
        data=self.body()
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            result=list(pool.map(lambda i:self.call("POST",path,self.a,data,key=f"generic-key-{i}"),range(8)))
        self.assertTrue(all(status==200 for status,_ in result))
        self.assertEqual(1,len({r["message"]["id"] for _,r in result}))
        self.assertEqual(1,sum(not r["replayed"] for _,r in result))
        after=self.snapshot()
        self.assertEqual(len(before["workboard_events"])+1,len(after["workboard_events"]))
        self.assertEqual(len(before["workboard_task_messages"])+1,len(after["workboard_task_messages"]))
        for table in set(before)-{"workboard_events","workboard_task_messages","sqlite_sequence"}:
            self.assertEqual(before[table],after[table],table)
        self.assertEqual(409,self.call("POST",path,self.a,self.body(body="Different"))[0])
        self.assertEqual(after,self.snapshot())
        other_tid=self.new()
        self.assertEqual(409,self.call("POST",P+f"/tasks/{other_tid}/messages",self.a,data)[0])
        self.assertEqual(403,self.call("POST",path,self.viewer,self.body("view-denied"))[0])
        self.assertEqual(403,self.call("POST",path,self.other,self.body("other-denied"))[0])
        self.assertEqual(401,self.call("POST",path,None,self.body("anon-denied"))[0])
        self.assertFalse(any("message-0001" in str(row) for row in after["workboard_task_messages"]))

    def test_cookie_chat_mutation_preserves_browser_origin_and_identity(self):
        tid=self.new(); path=P+f"/tasks/{tid}/messages"
        origin=self.base.removesuffix("/api/v1")
        port=self.server.server_port
        def raw(method,route,body=None,headers=None):
            h={"Accept":"application/json",**(headers or {})}
            data=json.dumps(body).encode() if body is not None else None
            if data is not None:
                h["Content-Type"]="application/json"
            conn=http.client.HTTPConnection("127.0.0.1",port,timeout=10)
            try:
                conn.request(method,"/api/v1"+route,body=data,headers=h)
                response=conn.getresponse()
                return response.status,json.loads(response.read()),response.getheader("Set-Cookie")
            finally:
                conn.close()
        browser={"Origin":origin,"X-Workboard-Browser":"1"}
        status,_,cookie=raw("POST","/session/login",{"remember":True},
                           {**browser,"Authorization":"Bearer "+self.admin})
        self.assertEqual(200,status)
        auth_cookie={"Cookie":cookie.split(";",1)[0]}
        admin_id=self.ok("GET","/me",self.admin)["id"]
        before=self.snapshot()
        self.assertEqual(403,raw("POST",path,self.body("cookie-no-origin"),auth_cookie)[0])
        self.assertEqual(409,raw("POST",path,self.body("cookie-no-id"),{**auth_cookie,**browser})[0])
        self.assertEqual(403,raw("POST",path,self.body("cookie-bad-origin"),
             {**auth_cookie,**browser,"Origin":"http://wrong.invalid","X-Workboard-Identity":admin_id})[0])
        self.assertEqual(409,raw("POST",path,self.body("cookie-bad-id"),
             {**auth_cookie,**browser,"X-Workboard-Identity":self.agent_a["id"]})[0])
        self.assertEqual(before,self.snapshot())
        status,msg,_=raw("POST",path,self.body("cookie-valid"),{**auth_cookie,**browser,"X-Workboard-Identity":admin_id})
        self.assertEqual(200,status)
        self.assertEqual("admin",msg["message"]["author"]["role"])
        before=self.snapshot()
        self.assertEqual(200,raw("GET",F,headers=auth_cookie)[0])
        self.assertEqual(200,raw("GET",WAIT+f"?since={self.latest()}&timeout=0",headers=auth_cookie)[0])
        self.assertEqual(before,self.snapshot())

    def test_typed_message_bounds_and_read_pagination(self):
        tid=self.new(); other_tid=self.new(); path=P+f"/tasks/{tid}/messages"
        before=self.snapshot()
        invalid=[
            self.body(body=""),self.body(type="execute"),self.body(data={"command":"never"}),
            self.body(body="x"*8001),self.body(body=self.a),self.body(body="Bearer "+"a"*43),
            self.body(body="x\u202e"),self.body(message_key="short"),self.body(mentions=["not-an-id"]),
            self.body(mentions=[self.agent_a["id"]]*2),self.body(mentions=[self.agent_a["id"]]*17),
            self.body(type="escalation",data={"category":"invalid","requested_decision":"Owner needed"}),
            self.body(type="escalation",data={"requested_decision":""}),
            self.body(type="ack",data={"reference_id":"bad"}),
            self.body(lease_id="a"*43),self.body(data=[]),
        ]
        for body in invalid:
            self.assertEqual(400,self.call("POST",path,self.a,body)[0])
        self.assertEqual(before,self.snapshot())
        first=self.post(tid,key="message-first")
        second=self.post(tid,key="message-second")
        third=self.post(tid,key="message-third")
        latest=self.ok("GET",path+"?limit=2",self.viewer)
        self.assertEqual([second["id"],third["id"]],[m["id"] for m in latest["messages"]])
        self.assertTrue(latest["has_more"])
        older=self.ok("GET",path+f"?before={latest['next_before']}&limit=2",self.viewer)
        self.assertEqual([first["id"]],[m["id"] for m in older["messages"]])
        newer=self.ok("GET",path+f"?after={first['cursor']}",self.viewer)
        self.assertEqual([second["id"],third["id"]],[m["id"] for m in newer["messages"]])
        self.assertEqual(first,self.ok("GET",path+"/"+first["id"],self.viewer)["message"])
        self.assertEqual(404,self.call("GET",P+f"/tasks/{other_tid}/messages/{first['id']}",self.admin)[0])
        self.assertEqual(403,self.call("GET",path,self.other)[0])
        self.assertEqual(400,self.call("GET",path+"?before=1&after=0",self.viewer)[0])

    def test_handoff_requires_active_exact_runner_and_never_mutates_lease(self):
        tid=self.new(); path=P+f"/tasks/{tid}/messages"
        ra=self.register(self.a,"Machine A"); rb=self.register(self.b,"Machine B")
        self.ok("PATCH",P+"/routing",self.admin,{"mode":"mixed","runner_id":None})
        receipt=self.ok("POST",P+f"/tasks/{tid}/claim",self.a,{"runner_id":ra})["lease_id"]
        body=self.body("handoff-key",type="handoff",body="",
                       lease_id=receipt,runner_id=ra,mentions=[rb],
                       data={"progress":"Tests finished","next_action":"Review files","blocker":"None",
                             "files":["src/a.py","docs/notes.md"],"commit_sha":"a"*40,"target":rb})
        before=self.snapshot()
        for bad in ({k:v for k,v in body.items() if k!="lease_id"},
                    {**body,"runner_id":rb},
                    {k:v for k,v in body.items() if k!="runner_id"},
                    {**body,"data":{**body["data"],"files":["../outside"]}},
                    {**body,"data":{**body["data"],"files":["C:/Users/private/file"]}},
                    {**body,"body":receipt},
                    {**body,"body":"prefix"+receipt+"suffix"},
                    {**body,"data":{**body["data"],"commit_sha":"a"*43}}):
            self.assertIn(self.call("POST",path,self.a,bad)[0],(400,409))
        self.assertEqual(409,self.call("POST",path,self.b,body)[0])
        self.assertEqual(before,self.snapshot())
        result=self.ok("POST",path,self.a,body)
        self.assertFalse(result["replayed"])
        msg=result["message"]
        self.assertEqual(ra,msg["author"]["id"])
        self.assertEqual(rb,msg["data"]["target"])
        self.assertEqual(["src/a.py","docs/notes.md"],msg["data"]["files"])
        self.assertNotIn(receipt,json.dumps(msg))
        self.assertNotIn("lease_id",json.dumps(msg))
        after=self.snapshot()
        for table in set(before)-{"workboard_events","workboard_task_messages","sqlite_sequence"}:
            self.assertEqual(before[table],after[table],table)
        self.ok("POST",P+f"/tasks/{tid}/release",self.a,{"lease_id":receipt,"runner_id":ra})
        after_release=self.snapshot()
        replay=self.ok("POST",path,self.a,body)
        self.assertTrue(replay["replayed"]); self.assertEqual(msg,replay["message"])
        self.assertEqual(409,self.call("POST",path,self.a,{**body,"message_key":"new-handoff-after-release"})[0])
        self.assertEqual(after_release,self.snapshot())

    def test_expired_lease_is_not_reaped_by_chat_or_wait(self):
        tid=self.new()
        receipt=self.ok("POST",P+f"/tasks/{tid}/claim",self.a,{"lease_seconds":1})["lease_id"]
        time.sleep(1.05)
        before=self.snapshot()
        self.assertEqual(409,self.call("POST",P+f"/tasks/{tid}/messages",self.a,
            self.body("expired-handoff",type="handoff",body="",lease_id=receipt,
                      data={"progress":"Prior work","next_action":"Renew a real claim"}))[0])
        self.assertEqual(200,self.call("GET",P+f"/tasks/{tid}/messages",self.viewer)[0])
        maxid=self.latest()
        self.ok("GET",WAIT+f"?since={maxid}&timeout=0",self.b)
        self.assertEqual(before,self.snapshot())

    def test_escalation_decision_ack_are_advisory_only(self):
        tid=self.new(); other=self.new()
        before=self.snapshot()
        e=self.post(tid,key="escalation-message",type="escalation",
                    data={"category":"blocker","priority":"P1","requested_decision":"Need owner decision"})
        decision=self.body("decision-message",type="decision",body="Defer until reviewed",
                           data={"disposition":"defer","reference_id":e["id"]})
        self.assertEqual(403,self.call("POST",P+f"/tasks/{tid}/messages",self.a,decision)[0])
        d=self.ok("POST",P+f"/tasks/{tid}/messages",self.admin,decision)["message"]
        self.assertEqual("decision",d["type"])
        self.assertIsNone(d["author"]["id"]) # legacy global admin not a scoped mention id
        ack=self.post(tid,self.b,key="ack-message",type="ack",body="",data={"reference_id":d["id"]})
        self.assertEqual(d["id"],ack["data"]["reference_id"])
        self.assertEqual(404,self.call("POST",P+f"/tasks/{other}/messages",self.a,
                        self.body("cross-task-ack",type="ack",body="",data={"reference_id":d["id"]}))[0])
        after=self.snapshot()
        self.assertEqual(before["workboard_tasks"],after["workboard_tasks"])
        self.assertEqual(before["workboard_workers"],after["workboard_workers"])
        self.assertEqual(3,len(after["workboard_task_messages"]))

    def test_workflow_attempt_snapshot_retains_original_context(self):
        r=self.ok("POST",W+"/runs",self.admin,{"template_id":"quality-pipeline","version":1,"run_key":"chat-workflow-run"})["run"]
        tid=next(s["task_id"] for s in r["steps"] if s["key"]=="implement")
        first=self.post(tid,key="workflow-note-before")
        claim=self.ok("POST",P+f"/tasks/{tid}/claim",self.a,{})
        submitted=self.ok("POST",P+f"/tasks/{tid}/submit",self.a,{"lease_id":claim["lease_id"]})
        meta=submitted["task"]["workflow"]
        self.ok("POST",P+f"/tasks/{tid}/rework",self.admin,{"note":"Try again",
                "expected_attempt":meta["attempt"],"expected_submission_id":meta["submission_id"]})
        second=self.post(tid,key="workflow-note-after")
        self.assertEqual(r["id"],first["workflow"]["run_id"])
        self.assertEqual(1,first["workflow"]["attempt"])
        self.assertEqual(2,second["workflow"]["attempt"])
        reread=self.ok("GET",P+f"/tasks/{tid}/messages/{first['id']}",self.viewer)["message"]
        self.assertEqual(first,reread)



    def test_compact_event_cursor_feed_privacy_replay_and_read_only(self):
        tid=self.new()
        self.ok("POST","/projects/other/tasks",self.admin,{"title":"Hidden other scope"})
        message=self.post(tid,key="feed-message",body="Never copied into compact feed")
        self.ok("POST",P+f"/tasks/{tid}/comments",self.a,{"body":"Legacy full event details hidden"})
        before=self.snapshot()
        seen=[]; cursor=0
        while True:
            result=self.ok("GET",F+f"?since={cursor}&limit=1",self.viewer)
            self.assertTrue(all(e["id"]>cursor for e in result["events"]))
            seen.extend(result["events"])
            cursor=result["next_cursor"]
            if not result["has_more"]:
                break
        ids=[e["id"] for e in seen]
        self.assertEqual(len(ids),len(set(ids)))
        self.assertEqual(sorted(ids),ids)
        pointer=next(e for e in seen if e["type"]=="task_message_posted")
        self.assertEqual(message["id"],pointer["message_id"])
        self.assertEqual(message["cursor"],pointer["id"])
        raw=json.dumps(seen)
        for private in ("Never copied into compact feed","Legacy full event details hidden",
                        "Hidden other scope",self.agent_a["id"],"actor_id","details","body","machine"):
            self.assertNotIn(private,raw)
        # Replaying the same cursor returns precisely the same durable page.
        first=self.ok("GET",F+"?since=0&limit=1",self.viewer)
        self.assertEqual(seen[:1],first["events"])
        self.assertEqual([],self.ok("GET",F+f"?since={cursor}",self.a)["events"])
        self.assertEqual("timeout",self.ok("GET",WAIT+f"?since={cursor}&timeout=0",self.viewer)["outcome"])
        self.assertEqual(400,self.call("GET",F+"?since=999999999999",self.a)[0])
        self.assertEqual(400,self.call("GET",WAIT+"?timeout=0",self.a)[0])
        self.assertEqual(400,self.call("GET",WAIT+"?since=0&timeout=11",self.a)[0])
        self.assertEqual(400,self.call("GET",F+"?since=0&since=1",self.a)[0])
        self.assertEqual(404,self.call("GET",WAIT+"/?since=0&timeout=0",self.a)[0])
        self.assertEqual(404,self.call("GET",P+"/events/%77ait?since=0&timeout=0",self.a)[0])
        self.assertEqual(405,self.call("POST",WAIT,self.a,{})[0])
        self.assertEqual(403,self.call("GET",F,self.other)[0])
        self.assertEqual(403,self.call("GET",WAIT+"?since=0&timeout=0",self.other)[0])
        self.assertEqual(before,self.snapshot())

    def test_event_wait_wakes_after_message_without_holding_gate(self):
        tid=self.new(); cursor=self.latest()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            result=pool.submit(self.call,"GET",WAIT+f"?since={cursor}&timeout=5",self.b)
            self.registered(self.agent_b["id"])
            start=time.monotonic()
            msg=self.post(tid,key="wake-message")
            self.assertLess(time.monotonic()-start,3)
            status,out=result.result(timeout=3)
        self.assertEqual(200,status); self.assertEqual("events",out["outcome"])
        self.assertEqual(msg["id"],out["events"][0]["message_id"])
        self.assertEqual(msg["cursor"],out["next_cursor"])
        self.assertFalse(self.server.agent_waiters)

    def test_other_project_wait_timeout_and_revocation(self):
        cursor=self.latest()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            other=pool.submit(self.call,"GET",WAIT+f"?since={cursor}&timeout=2",self.a)
            self.registered(self.agent_a["id"])
            self.ok("POST","/projects/other/tasks",self.admin,{"title":"Unrelated"})
            status,result=other.result(timeout=4)
        self.assertEqual(200,status); self.assertEqual("timeout",result["outcome"])
        self.assertEqual(cursor,result["next_cursor"])
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            revoke=pool.submit(self.call,"GET",WAIT+f"?since={cursor}&timeout=6",self.a)
            self.registered(self.agent_a["id"])
            self.ok("DELETE","/tokens/"+self.agent_a["id"],self.admin)
            status,result=revoke.result(timeout=3)
        self.assertEqual(401,status)
        self.assertFalse(self.server.agent_waiters)

    def test_event_and_agent_wait_share_global_and_identity_cap(self):
        cursor=self.latest()
        tokens=[self.server.auth.create_token("Synthetic watcher "+str(i),"viewer","demo") for i in range(7)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            agent=pool.submit(self.call,"GET",P+f"/agent/wait?since={cursor}&timeout=8",self.a)
            self.registered(self.agent_a["id"])
            self.assertEqual(429,self.call("GET",WAIT+f"?since={cursor}&timeout=0",self.a)[0])
            waits=[pool.submit(self.call,"GET",WAIT+f"?since={cursor}&timeout=8",t["token"]) for t in tokens]
            for t in tokens:
                self.registered(t["id"])
            self.assertEqual(429,self.call("GET",WAIT+f"?since={cursor}&timeout=0",self.b)[0])
            task=self.new("Wake all watchers")
            status,out=agent.result(timeout=4)
            self.assertEqual(200,status); self.assertEqual(task,out["next_task"]["id"])
            for future in waits:
                status,out=future.result(timeout=4)
                self.assertEqual(200,status); self.assertEqual("events",out["outcome"])
        self.assertFalse(self.server.agent_waiters)

    def test_maintenance_drain_and_freeze_no_auto_renew(self):
        tid=self.new()
        claim=self.ok("POST",P+f"/tasks/{tid}/claim",self.a,{})
        cursor=self.latest()
        self.put("request.json",{"id":"synthetic-update","target_version":"0.2.6"})
        before=self.snapshot()
        out=self.ok("GET",WAIT+f"?since={cursor}&timeout=6",self.viewer)
        self.assertEqual("draining",out["outcome"]); self.assertTrue(out["draining"])
        self.assertEqual(before,self.snapshot())
        self.post(tid,key="drain-handoff",type="handoff",body="",lease_id=claim["lease_id"],
                  data={"progress":"Parking","next_action":"Continue after update"})
        self.ok("POST",P+f"/tasks/{tid}/release",self.a,{"lease_id":claim["lease_id"]})
        self.put("quiesce.json",{"id":"synthetic-update"})
        self.assertEqual(503,self.call("GET",F,self.viewer)[0])
        self.assertEqual(503,self.call("GET",WAIT+"?since=0&timeout=0",self.viewer)[0])
        self.assertEqual(503,self.call("POST",P+f"/tasks/{tid}/messages",self.b,self.body("frozen-write"))[0])

    def test_additive_schema_preserves_old_snapshot_and_rollback_copy(self):
        # This is an isolated old DB migration/SQLite backup-restore proof.
        # Release-stage immutable supervisor upgrade/rollback must rerun the
        # exact future full runtime package including v0.3 member tables.
        with tempfile.TemporaryDirectory() as tmp:
            db=Path(tmp)/"prior.sqlite"; backup=Path(tmp)/"backup.sqlite"
            with closing(sqlite3.connect(db)) as c:
                c.executescript(_SCHEMA+WORKFLOW_SCHEMA)
                c.execute("INSERT INTO workboard_projects VALUES(?,?,?,?,?,?)",("old","Old","","x","x",2))
                c.execute("INSERT INTO workboard_tasks(project_id,id,sequence,title,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                          ("old","T-1",1,"Retained","x","x"))
                c.commit()
            Auth(db).init("Synthetic prior admin")
            def capture(path):
                with closing(sqlite3.connect(path)) as c:
                    schema={r[0]:r[1] for r in c.execute("SELECT name,sql FROM sqlite_master")}
                    names=[r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")]
                    return schema,{t:tuple(c.execute(f'SELECT * FROM "{t}"')) for t in names}
            old_schema,old_rows=capture(db)
            with closing(sqlite3.connect(db)) as source, closing(sqlite3.connect(backup)) as dest:
                source.backup(dest)
            b=Board(db)
            schema,rows=capture(db)
            self.assertEqual(old_schema,{k:v for k,v in schema.items() if k in old_schema})
            self.assertEqual(old_rows,{k:v for k,v in rows.items() if k in old_rows})
            self.assertEqual((),rows["workboard_task_messages"])
            principal={"id":"synthetic-admin","name":"Admin","role":"admin","project":None}
            b.dispatch("POST","old",["tasks","T-1","messages"],{},self.body(),principal)
            self.assertEqual(1,len(capture(db)[1]["workboard_task_messages"]))
            # Restore isolated pre-migration snapshot exactly as rollback input.
            with closing(sqlite3.connect(backup)) as source, closing(sqlite3.connect(db)) as dest:
                source.backup(dest)
            self.assertEqual((old_schema,old_rows),capture(db))
            with closing(sqlite3.connect(db)) as c:
                self.assertEqual([],c.execute("PRAGMA foreign_key_check").fetchall())
                self.assertEqual("ok",c.execute("PRAGMA integrity_check").fetchone()[0])


if __name__=="__main__":
    unittest.main()
