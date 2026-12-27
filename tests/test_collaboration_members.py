"""Actual member-owned chat/grant tests for v0.3 + workflow/chat integrated release.

Skipped only on the frozen v0.2.5 standalone development base. This suite uses
real disposable HTTP member/pairing APIs after integration, not fabricated
member ids or user credentials.
"""
from __future__ import annotations

import concurrent.futures
import json
import unittest

import test_agent_autonomy as fixture
from board.auth import Auth

P="/projects/demo"


@unittest.skipUnless(hasattr(Auth,"principal_for_row"),"Requires actual v0.3 member/runner foundation")
class MemberCollaborationTest(unittest.TestCase):
    setUp=fixture.AgentAutonomyTest.setUp
    put=fixture.AgentAutonomyTest.put
    stop=fixture.AgentAutonomyTest.stop
    call=fixture.AgentAutonomyTest.call
    ok=fixture.AgentAutonomyTest.ok
    registered=fixture.AgentAutonomyTest.registered

    def member(self,name,project=P):
        result=self.ok("POST",project+"/members",self.admin,{"name":name,"role":"agent"})
        return result["member"],result["credential"]

    def child(self,parent,label):
        pairing=self.ok("POST",P+"/pairings",parent["token"],{"label":label,"kind":"cli","ttl_seconds":300})
        return self.ok("POST","/pairings/redeem",None,{"code":pairing["code"]})["credential"]

    def body(self,key,**kw):
        return {"message_key":key,"type":"discussion","body":"Synthetic member chat",**kw}

    def test_legacy_adoption_replays_and_projects_public_author_targets(self):
        old=self.agent_a
        task=self.ok("POST",P+"/tasks",self.admin,{"title":"Legacy chat audit"})["task"]["id"]
        path=P+f"/tasks/{task}/messages"
        data=self.body("legacy-chat-key")
        first=self.ok("POST",path,old["token"],data)["message"]
        self.assertEqual(old["id"],first["author"]["id"])
        receipt=self.ok("POST",P+f"/tasks/{task}/claim",self.b,{})["lease_id"]
        handoff=self.ok("POST",path,self.b,self.body("legacy-target-handoff",type="handoff",body="",
                       lease_id=receipt,mentions=[old["id"]],data={"progress":"Done","next_action":"Review","target":old["id"]}))["message"]
        member=self.ok("POST","/account/profile",old["token"],{"name":"Adopted chat human"})["member"]
        new=self.ok("POST",P+"/members/"+member["id"]+"/credentials",self.admin,{})["credential"]
        self.ok("DELETE",P+"/credentials/"+old["id"],self.admin,{})
        replay=self.ok("POST",path,new["token"],data)
        self.assertTrue(replay["replayed"])
        self.assertEqual(first["id"],replay["message"]["id"])
        self.assertEqual(first["cursor"],replay["message"]["cursor"])
        self.assertEqual(member["id"],replay["message"]["author"]["id"])
        self.assertEqual("human",replay["message"]["author"]["credential_kind"])
        self.assertEqual(409,self.call("POST",path,new["token"],{**data,"body":"Changed"})[0])
        for reader in (self.viewer,new["token"]):
            page=self.ok("GET",path,reader)
            self.assertEqual(2,len(page["messages"]))
            self.assertNotIn(old["id"],json.dumps(page))
            target=self.ok("GET",path+"/"+handoff["id"],reader)["message"]
            self.assertEqual([member["id"]],target["mentions"])
            self.assertEqual(member["id"],target["data"]["target"])
            self.assertNotIn(old["id"],json.dumps(target))
        # Adoption cannot reset the bounded per-member message quota; exact
        # retry remains available without consuming another receipt.
        from unittest.mock import patch
        with patch("board.collaboration.MAX_MESSAGES_PER_ACTOR",2):
            self.ok("POST",path,new["token"],self.body("second-member-message"))
            self.assertEqual(429,self.call("POST",path,new["token"],self.body("third-member-message"))[0])
            self.assertTrue(self.ok("POST",path,new["token"],data)["replayed"])
        # Another human using the same local key must get their own message.
        _,other=self.member("Different chat human")
        separate=self.ok("POST",path,other["token"],data)
        self.assertFalse(separate["replayed"])
        self.assertNotEqual(first["id"],separate["message"]["id"])
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(self.db)) as c:
            row=c.execute("SELECT author_id,author_actor_id FROM workboard_task_messages WHERE id=?",(first["id"],)).fetchone()
            self.assertEqual((old["id"],old["id"]),row)
            stored=c.execute("SELECT mentions,data FROM workboard_task_messages WHERE id=?",(handoff["id"],)).fetchone()
            self.assertEqual([old["id"]],json.loads(stored[0]))
            self.assertEqual(old["id"],json.loads(stored[1])["target"])

    def test_exact_member_runner_author_mentions_rotation_and_revocation(self):
        profile=self.ok("POST","/account/profile",self.admin,{"name":"Synthetic Administrator"})
        admin_member=profile["member"]["id"]
        alice,ah=self.member("Synthetic Alice")
        bob,bh=self.member("Synthetic Bob")
        other,_=self.member("Other project person","/projects/other")
        child=self.child(bh,"Private machine hidden")
        task=self.ok("POST",P+"/tasks",bh["token"],{"title":"Bob own work"})["task"]["id"]
        path=P+f"/tasks/{task}/messages"
        directory=self.ok("GET",P+"/chat/actors",ah["token"])
        ids={a["id"] for a in directory["actors"]}
        self.assertTrue({alice["id"],bob["id"],admin_member}<=ids)
        self.assertFalse({other["id"],ah["id"],bh["id"],child["id"]}&ids)
        # An unregistered child may identify its owning member in a scoped
        # message, but not expose a credential as a public mention target.
        unregistered=self.ok("POST",path,child["token"],self.body("unregistered-child"))["message"]
        self.assertIsNone(unregistered["author"]["id"])
        self.assertEqual(bob["id"],unregistered["author"]["member_id"])
        # Pagination cursors are public response fields too. Mapped private
        # credentials must never appear even on a one-result page.
        cursor=""
        while True:
            page=self.ok("GET",P+"/chat/actors?limit=1"+("&after="+cursor if cursor else ""),ah["token"])
            for private in (ah["id"],bh["id"],child["id"]):
                self.assertNotIn(private,json.dumps(page))
            if not page["has_more"]:
                break
            self.assertNotEqual(cursor,page["next_after"])
            cursor=page["next_after"]
        self.assertEqual(400,self.call("POST",path,ah["token"],self.body("mention-child-token",mentions=[child["id"]]))[0])
        self.assertEqual(400,self.call("POST",path,ah["token"],self.body("mention-human-token",mentions=[bh["id"]]))[0])
        self.assertEqual(400,self.call("POST",path,ah["token"],self.body("mention-other-member",mentions=[other["id"]]))[0])
        registered=self.ok("POST",P+"/runners/register",child["token"],
                           {"label":child["machine_label"],"kind":child["machine_kind"],
                            "ready":True,"reason":"ready"})["runner"]
        rid=registered["id"]
        self.ok("PATCH",P+"/runners/"+rid,self.admin,{"enabled":True})
        self.ok("PATCH",P+"/routing",self.admin,{"mode":"mixed","runner_id":None})
        directory=self.ok("GET",P+"/chat/actors",ah["token"])
        ids={a["id"] for a in directory["actors"]}
        self.assertIn(rid,ids); self.assertNotIn(child["id"],ids)
        rendered=json.dumps(directory)
        for private in (child["token"],bh["token"],bh["id"],child["id"],"Private machine hidden","parent_id","digest"):
            self.assertNotIn(private,rendered)
        data=self.body("alice-stable-message",mentions=[bob["id"],rid])
        first=self.ok("POST",path,ah["token"],data)["message"]
        self.assertEqual(alice["id"],first["author"]["id"])
        self.assertEqual("human",first["author"]["credential_kind"])
        replacement=self.ok("POST",P+"/members/"+alice["id"]+"/credentials",self.admin,{})["credential"]
        replay=self.ok("POST",path,replacement["token"],data)
        self.assertTrue(replay["replayed"])
        self.assertEqual(first,replay["message"])
        self.assertEqual(409,self.call("POST",path,replacement["token"],{**data,"body":"Different"})[0])
        receipt=self.ok("POST",P+f"/tasks/{task}/claim",child["token"],{"runner_id":rid})
        handoff=self.ok("POST",path,child["token"],self.body("child-handoff",type="handoff",body="",
             lease_id=receipt["lease_id"],runner_id=rid,data={"progress":"Finished","next_action":"Review",
             "target":alice["id"],"files":["src/file.py"]}))["message"]
        self.assertEqual(rid,handoff["author"]["id"])
        self.assertEqual(bob["id"],handoff["author"]["member_id"])
        self.assertNotIn(receipt["lease_id"],json.dumps(handoff))
        self.assertNotIn("Private machine hidden",json.dumps(handoff))
        self.ok("POST",P+f"/tasks/{task}/release",child["token"],{"lease_id":receipt["lease_id"],"runner_id":rid})
        latest=self.ok("GET",P+"/events/feed",ah["token"])["latest_cursor"]
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            result=pool.submit(self.call,"GET",P+f"/events/wait?since={latest}&timeout=6",child["token"])
            self.registered(child["id"])
            self.ok("DELETE",P+"/members/"+bob["id"],self.admin,{})
            self.assertEqual(401,result.result(timeout=3)[0])
        ids={a["id"] for a in self.ok("GET",P+"/chat/actors",replacement["token"])["actors"]}
        self.assertNotIn(bob["id"],ids); self.assertNotIn(rid,ids)
        self.assertEqual(400,self.call("POST",path,replacement["token"],
             self.body("mention-revoked-member",mentions=[bob["id"]]))[0])
        self.assertEqual(400,self.call("POST",path,replacement["token"],
             self.body("mention-revoked-runner",mentions=[rid]))[0])
        # Historical project-scoped message survives revocation for audit.
        self.assertEqual(handoff,self.ok("GET",path+"/"+handoff["id"],replacement["token"])["message"])
        self.assertEqual(401,self.call("GET",path,child["token"])[0])


if __name__=="__main__":
    unittest.main()
