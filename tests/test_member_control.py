"""Synthetic member, machine-pairing, and personal sharing security tests."""
from __future__ import annotations

import concurrent.futures
import json
import sqlite3
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path

import test_agent_autonomy as fixture
from board.auth import Auth
from board.domain import Board

P = "/projects/demo"


class MemberControlTest(unittest.TestCase):
    setUp = fixture.AgentAutonomyTest.setUp
    put = fixture.AgentAutonomyTest.put
    stop = fixture.AgentAutonomyTest.stop
    call = fixture.AgentAutonomyTest.call
    ok = fixture.AgentAutonomyTest.ok
    new = fixture.AgentAutonomyTest.new
    context = fixture.AgentAutonomyTest.context
    registered = fixture.AgentAutonomyTest.registered

    def adopt(self, token=None, name="Synthetic Administrator"):
        return self.ok("POST","/account/profile",token or self.admin,{"name":name})

    def add_member(self, name, role="agent", project=P, token=None):
        data = self.ok("POST",project+"/members",token or self.admin,{"name":name,"role":role},"invite-ignored")
        return data["member"],data["credential"]

    def pair(self, token, label="Synthetic Workstation", kind="t3", project=P):
        return self.ok("POST",project+"/pairings",token,{"label":label,"kind":kind,"ttl_seconds":300},"pair-ignored")

    def redeem(self, pair):
        return self.ok("POST","/pairings/redeem",None,{"code":pair["code"]},"redeem-ignored")["credential"]

    def runner(self, child):
        return self.ok("POST",P+"/runners/register",child["token"],{"label":child["machine_label"],
            "kind":child["machine_kind"],"ready":True,"reason":"ready"})["runner"]

    def enable(self,rid):
        return self.ok("PATCH",P+"/runners/"+rid,self.admin,{"enabled":True})["runner"]

    def browser(self,method,path,body=None,token=None,cookie=None,identity=None,csrf=True):
        origin=self.base.removesuffix("/api/v1")
        headers={"Accept":"application/json"}
        if token is not None: headers["Authorization"]="Bearer "+token
        if cookie is not None: headers["Cookie"]=cookie
        if csrf: headers.update({"Origin":origin,"X-Workboard-Browser":"1"})
        if identity is not None: headers["X-Workboard-Identity"]=identity
        data=None
        if body is not None:
            data=json.dumps(body).encode()
            headers["Content-Type"]="application/json"
        request=urllib.request.Request(self.base+path,data=data,method=method,headers=headers)
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request,timeout=10) as response:
                return response.status,json.loads(response.read()),response.headers
        except urllib.error.HTTPError as error:
            with error:
                return error.code,json.loads(error.read()),error.headers

    def login(self,token):
        status,body,headers=self.browser("POST","/session/login",{"remember":True},token=token)
        self.assertEqual(200,status)
        return headers["Set-Cookie"].split(";",1)[0],body["me"]["id"]

    def task(self,token,title,**fields):
        return self.ok("POST",P+"/tasks",token,{"title":title,**fields})["task"]

    def claim(self,child,rid,key):
        return self.call("POST",P+"/agent/claim",child["token"],{"runner_id":rid},key)

    def complete(self,child,rid,receipt):
        tid=receipt["task"]["id"]
        self.ok("POST",P+f"/tasks/{tid}/submit",child["token"],
                {"lease_id":receipt["lease_id"],"runner_id":rid,"summary":"Synthetic candidate"})
        self.ok("POST",P+f"/tasks/{tid}/approve",self.admin,{"note":"Synthetic owner review"})

    def test_explicit_legacy_profile_adoption_preserves_cookie_and_exact_scope(self):
        old=self.ok("GET","/me",self.a)
        self.assertNotIn("member_id",old)
        cookie,identity=self.login(self.a)
        self.assertEqual(403,self.browser("POST","/account/profile",{"name":"Agent Alice"},cookie=cookie,
                                         identity=identity,csrf=False)[0])
        status,data,_=self.browser("POST","/account/profile",{"name":"Agent Alice"},cookie=cookie,identity=identity)
        self.assertEqual(200,status)
        self.assertEqual(old["id"],data["credential"]["id"])
        self.assertEqual("agent",data["credential"]["role"])
        self.assertEqual("demo",data["credential"]["project"])
        self.assertEqual("human",data["credential"]["kind"])
        mid=data["member"]["id"]
        self.assertEqual(mid,self.browser("GET","/me",cookie=cookie,identity=identity)[1]["member_id"])
        self.assertEqual(mid,self.ok("GET","/me",self.a)["member_id"])
        self.assertEqual(403,self.browser("GET","/projects/other/tasks",cookie=cookie,identity=identity)[0])
        self.assertEqual(403,self.call("POST",P+"/runners/register",self.a,
                                      {"label":"Human","kind":"t3","ready":True,"reason":"ready"})[0])
        self.assertEqual(mid,self.adopt(self.a,"Agent Alice")["member"]["id"])
        self.assertEqual(409,self.adopt_conflict(self.a))
        self.assertEqual("Renamed Alice",self.ok("PATCH","/account/profile",self.a,{"name":"Renamed Alice"})["member"]["name"])
        # A registered old runner is not silently relabelled as a human.
        self.ok("POST",P+"/runners/register",self.b,{"label":"Legacy worker","kind":"cli","ready":True,"reason":"ready"})
        self.assertEqual(409,self.call("POST","/account/profile",self.b,{"name":"Not a human mapping"})[0])
        self.assertEqual("admin",self.adopt()["credential"]["role"])

    def adopt_conflict(self,token):
        return self.call("POST","/account/profile",token,{"name":"Different name"})[0]

    def test_member_roles_and_additional_project_grants_do_not_expand_bearer(self):
        alice,token=self.add_member("Alice","agent")
        other=self.ok("POST","/projects/other/members",self.admin,{"member_id":alice["id"],"role":"viewer"})
        self.assertEqual(alice["id"],other["member"]["id"])
        self.assertEqual("viewer",other["credential"]["role"])
        self.assertEqual("other",other["credential"]["project"])
        self.assertEqual(403,self.call("GET","/projects/other/tasks",token["token"])[0])
        self.assertEqual(403,self.call("GET",P+"/tasks",other["credential"]["token"])[0])
        profile=self.ok("GET","/account/profile",token["token"])
        self.assertEqual({"demo","other"},{m["project_id"] for m in profile["memberships"]})
        self.assertEqual(403,self.call("POST","/projects/other/pairings",token["token"],
                                      {"label":"Foreign","kind":"cli"})[0])
        self.assertEqual(403,self.call("POST","/projects/other/pairings",other["credential"]["token"],
                                      {"label":"Viewer","kind":"cli"})[0])
        legacy_owner=self.server.auth.create_token("Legacy owner","owner","demo")
        self.assertEqual(403,self.call("POST",P+"/members",legacy_owner["token"],{"name":"Unadopted","role":"agent"})[0])
        self.assertFalse(self.ok("GET",P+"/members",legacy_owner["token"])["can_manage"])
        self.adopt(legacy_owner["token"],"Adopted project owner")
        self.assertTrue(self.ok("GET",P+"/members",legacy_owner["token"])["can_manage"])
        owner,own=self.add_member("Project owner","owner")
        self.assertEqual(403,self.call("POST",P+"/members",own["token"],{"name":"Escalated","role":"owner"})[0])
        self.assertEqual(403,self.call("POST",P+"/members",token["token"],{"name":"Unauthorized","role":"agent"})[0])
        self.assertEqual(403,self.call("PATCH",P+"/members/"+owner["id"],own["token"],{"role":"viewer"})[0])
        subordinate,viewer=self.add_member("Read only member","viewer",token=own["token"])
        self.assertTrue(subordinate["active"])
        self.assertEqual(403,self.call("POST",P+"/tasks",viewer["token"],{"title":"Unauthorized"})[0])
        listing=self.ok("GET",P+"/members",viewer["token"])
        self.assertFalse(listing["can_manage"])
        self.assertNotIn("credential_count",listing["members"][0])
        self.assertEqual([],self.ok("GET",P+"/credentials",self.a)["credentials"])
        creds=self.ok("GET",P+"/credentials",token["token"])["credentials"]
        self.assertEqual([token["id"]],[r["id"] for r in creds])
        self.assertNotIn(token["token"],json.dumps(creds))

    def test_one_time_pairing_concurrent_redemption_hash_only_and_local_consent(self):
        member,parent=self.add_member("Alice","agent")
        p=self.pair(parent["token"])
        self.assertRegex(p["code"],r"^awp_[A-Za-z0-9_-]{43}$")
        self.assertEqual("pending",p["pairing"]["status"])
        cookie,identity=self.login(parent["token"])
        self.assertEqual(403,self.browser("POST","/pairings/redeem",{"code":p["code"]},cookie=cookie,
                                         identity=identity)[0])
        self.assertEqual(403,self.call("POST","/pairings/redeem",parent["token"],{"code":p["code"]})[0])
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            calls=[pool.submit(self.call,"POST","/pairings/redeem",None,{"code":p["code"]},"one-time-key") for _ in range(2)]
            outcomes=[f.result() for f in calls]
        self.assertEqual([201,401],sorted(x[0] for x in outcomes))
        child=next(result["credential"] for status,result in outcomes if status==201)
        self.assertEqual(("agent","demo","runner",member["id"],parent["id"]),
                         (child["role"],child["project"],child["kind"],child["member_id"],child["parent_id"]))
        me=self.ok("GET","/me",child["token"])
        self.assertEqual("runner",me["credential_kind"])
        self.assertNotIn("token",me)
        self.assertEqual(403,self.browser("POST","/session/login",{"remember":True},token=child["token"])[0])
        self.assertEqual(403,self.call("POST","/account/profile",child["token"],{"name":"Fake human"})[0])
        self.assertEqual(403,self.call("POST",P+"/pairings",child["token"],{"label":"Delegated","kind":"cli"})[0])
        self.assertEqual(403,self.call("GET",P+"/credentials",child["token"])[0])
        self.new()
        self.assertEqual(409,self.call("POST",P+"/tasks/claim-next",child["token"],{})[0])
        self.assertEqual(409,self.call("POST",P+"/agent/claim",child["token"],{},"unregistered")[0])
        self.assertEqual(403,self.call("POST",P+"/runners/register",child["token"],{"label":"Wrong label",
            "kind":"t3","ready":True,"reason":"ready"})[0])
        rid=self.runner(child)
        self.assertEqual("pending",rid["status"])
        self.assertEqual(member["id"],rid["member_id"])
        self.assertEqual("private",rid["sharing"]["mode"])
        with closing(sqlite3.connect(self.db.resolve().as_uri()+"?mode=ro",uri=True)) as conn:
            digest,spent,childid=conn.execute("SELECT digest,consumed_at,child_id FROM auth_pairings WHERE id=?",
                                               (p["pairing"]["id"],)).fetchone()
            self.assertEqual(64,len(digest)); self.assertIsNotNone(spent);self.assertEqual(child["id"],childid)
            dump="\n".join(conn.iterdump())
            self.assertTrue(all(secret not in dump for secret in (p["code"],child["token"],parent["token"])))
            self.assertEqual(0,conn.execute("SELECT count(*) FROM request_fences WHERE key IN ('invite-ignored','pair-ignored','one-time-key')").fetchone()[0])

    def test_expired_cancelled_rate_limited_pairings_and_parent_revoke(self):
        member,parent=self.add_member("Member","agent")
        p=self.pair(parent["token"])
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("UPDATE auth_pairings SET expires_at=? WHERE id=?",(int(time.time())-1,p["pairing"]["id"]))
            conn.commit()
        self.assertEqual(401,self.call("POST","/pairings/redeem",None,{"code":p["code"]})[0])
        cancelled=self.pair(parent["token"])
        self.ok("DELETE",P+"/pairings/"+cancelled["pairing"]["id"],parent["token"],{})
        self.assertEqual(401,self.call("POST","/pairings/redeem",None,{"code":cancelled["code"]})[0])
        live=self.pair(parent["token"])
        self.server.pairing_attempts=[time.monotonic()]*120
        self.assertEqual(429,self.call("POST","/pairings/redeem",None,{"code":live["code"]})[0])
        self.server.pairing_attempts.clear()
        child=self.redeem(live)
        rid=self.runner(child)["id"]
        self.enable(rid)
        pending=self.pair(parent["token"],"Future PC")
        cookie,identity=self.login(parent["token"])
        # Parent revocation cascades to issued child and outstanding codes.
        self.ok("DELETE","/tokens/"+parent["id"],self.admin)
        self.assertEqual(401,self.call("GET","/me",child["token"])[0])
        self.assertEqual(401,self.browser("GET","/me",cookie=cookie,identity=identity)[0])
        self.assertEqual(401,self.call("POST","/pairings/redeem",None,{"code":pending["code"]})[0])
        self.assertEqual("revoked",self.ok("GET",P+"/runners/"+rid,self.admin)["runner"]["status"])
        self.assertEqual(401,self.call("POST",P+"/runners/"+rid+"/heartbeat",child["token"],
                                      {"ready":True,"reason":"ready"})[0])

    def test_managed_drain_pauses_new_grants_without_consuming_pairing(self):
        member,parent=self.add_member("Member")
        pair=self.pair(parent["token"])
        self.put("request.json",{"id":"synthetic-pending","target_version":"0.3.0"})
        self.assertEqual(503,self.call("POST","/pairings/redeem",None,{"code":pair["code"]})[0])
        self.assertEqual(503,self.call("POST",P+"/pairings",parent["token"],{"label":"Another","kind":"cli"})[0])
        self.assertEqual(503,self.call("POST",P+"/members",self.admin,{"name":"Paused invite","role":"agent"})[0])
        self.assertEqual(503,self.call("POST",P+"/members/"+member["id"]+"/credentials",self.admin,{})[0])
        pending=self.ok("GET",P+"/pairings",parent["token"])["pairings"]
        self.assertEqual("pending",pending[0]["status"])
        cancelled=self.ok("DELETE",P+"/pairings/"+pair["pairing"]["id"],parent["token"],{})["pairing"]
        self.assertEqual("cancelled",cancelled["status"])

    def test_parent_revocation_rechecked_while_child_waits(self):
        member,parent=self.add_member("Member")
        child=self.redeem(self.pair(parent["token"]))
        rid=self.runner(child)["id"]
        self.enable(rid)
        self.ok("PATCH",P+"/routing",self.admin,{"mode":"any","runner_id":None})
        ctx=self.ok("GET",P+"/agent/context?runner_id="+rid,child["token"])
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future=pool.submit(self.call,"GET",P+"/agent/wait?runner_id="+rid+"&since="+str(ctx["cursor"])+"&timeout=6",child["token"])
            self.registered(child["id"])
            self.ok("DELETE","/tokens/"+parent["id"],self.admin)
            status,result=future.result(timeout=3)
        self.assertEqual(401,status)
        self.assertNotIn("cursor",result)

    def test_global_admin_pairing_is_scoped_agent_not_admin(self):
        profile=self.adopt()
        child=self.redeem(self.pair(self.admin,"Global admin machine"))
        self.assertEqual(profile["member"]["id"],child["member_id"])
        self.assertEqual("agent",child["role"])
        self.assertEqual("demo",child["project"])
        self.assertEqual(403,self.call("GET","/projects/other/tasks",child["token"])[0])
        self.assertEqual(403,self.call("POST","/tokens",child["token"],{"name":"Escalate","role":"admin"})[0])

    def test_role_change_revokes_old_grants_children_no_scope_expansion(self):
        member,parent=self.add_member("Alice","agent")
        child=self.redeem(self.pair(parent["token"]))
        pending=self.pair(parent["token"],"Next machine")
        old_cookie,identity=self.login(parent["token"])
        changed=self.ok("PATCH",P+"/members/"+member["id"],self.admin,{"role":"viewer"})
        self.assertGreaterEqual(changed["revoked_credentials"],2)
        self.assertEqual("viewer",changed["member"]["role"])
        self.assertEqual(401,self.call("GET","/me",child["token"])[0])
        self.assertEqual(401,self.call("GET","/me",parent["token"])[0])
        self.assertEqual(401,self.browser("GET","/me",cookie=old_cookie,identity=identity)[0])
        self.assertEqual(401,self.call("POST","/pairings/redeem",None,{"code":pending["code"]})[0])
        fresh=self.ok("POST",P+"/members/"+member["id"]+"/credentials",self.admin,{})["credential"]
        self.assertEqual("viewer",self.ok("GET","/me",fresh["token"])["role"])
        self.assertEqual(403,self.call("POST",P+"/pairings",fresh["token"],{"label":"No","kind":"cli"})[0])
        removed=self.ok("DELETE",P+"/members/"+member["id"],self.admin,{})
        self.assertFalse(removed["member"]["active"])
        self.assertEqual(401,self.call("GET","/me",fresh["token"])[0])

    def test_private_sharing_requires_human_policy_and_exact_local_generation(self):
        # A historical task is intentionally unattributed.
        legacy=self.new("Historical unowned task")
        self.adopt()
        alice,ap=self.add_member("Alice")
        bob,bp=self.add_member("Bob")
        child=self.redeem(self.pair(bp["token"],"Bob workstation"))
        rid=self.runner(child)["id"]
        self.enable(rid)
        self.ok("PATCH",P+"/routing",self.admin,{"mode":"any","runner_id":None})
        a=self.task(ap["token"],"Alice task")
        b=self.task(bp["token"],"Bob task")
        self.assertEqual(alice["id"],a["requester"]["member_id"])
        self.assertIsNone(self.ok("GET",P+"/tasks/"+legacy,self.admin)["task"]["requester"])
        context=self.ok("GET",P+"/agent/context?runner_id="+rid,child["token"])
        self.assertEqual(b["id"],context["next_task"]["id"])
        self.assertEqual(409,self.call("POST",P+"/tasks/"+a["id"]+"/claim",child["token"],{"runner_id":rid})[0])
        self.assertEqual(409,self.call("PATCH",P+"/tasks/"+a["id"]+"/routing",self.admin,{"mode":"pinned","runner_id":rid})[0])
        owned=self.claim(child,rid,"own-work")[1]
        self.assertEqual(b["id"],owned["task"]["id"])
        self.complete(child,rid,owned)
        self.assertEqual("blocked",self.ok("GET",P+"/agent/context?runner_id="+rid,child["token"])["state"])
        share={"mode":"members","member_ids":[alice["id"]],"include_unattributed":False}
        self.assertEqual(403,self.call("PATCH",P+"/runners/"+rid+"/sharing",self.admin,share)[0])
        self.assertEqual(403,self.call("PATCH",P+"/runners/"+rid+"/sharing",ap["token"],share)[0])
        saved=self.ok("PATCH",P+"/runners/"+rid+"/sharing",bp["token"],share)["runner"]["sharing"]
        self.assertFalse(saved["consented"])
        generation=saved["generation"]
        consent={"generation":generation,"allow":True}
        self.assertEqual(403,self.call("POST",P+"/runners/"+rid+"/sharing-consent",bp["token"],consent)[0])
        self.assertEqual(409,self.call("POST",P+"/runners/"+rid+"/sharing-consent",child["token"],{"generation":generation-1,"allow":True})[0])
        self.assertEqual(409,self.call("POST",P+"/tasks/"+a["id"]+"/claim",child["token"],{"runner_id":rid})[0])
        acknowledged=self.ok("POST",P+"/runners/"+rid+"/sharing-consent",child["token"],consent)["runner"]["sharing"]
        self.assertTrue(acknowledged["consented"])
        self.assertTrue(acknowledged["member_ids_visible"])
        self.assertEqual([alice["id"]],acknowledged["member_ids"])
        outsider=self.ok("GET",P+"/runners/"+rid,ap["token"])["runner"]["sharing"]
        self.assertFalse(outsider["member_ids_visible"])
        self.assertEqual([],outsider["member_ids"])
        self.assertTrue(outsider["can_request"])
        receipt=self.claim(child,rid,"shared-work")[1]
        self.assertEqual(a["id"],receipt["task"]["id"])
        # Narrowing sharing during an active lease does not forcibly revoke it.
        private=self.ok("PATCH",P+"/runners/"+rid+"/sharing",bp["token"],{"mode":"private",
            "member_ids":[],"include_unattributed":False})["runner"]["sharing"]
        self.assertGreater(private["generation"],generation)
        self.assertEqual(409,self.call("POST",P+"/runners/"+rid+"/sharing-consent",child["token"],consent)[0])
        self.ok("POST",P+"/tasks/"+a["id"]+"/checkpoint",child["token"],{"lease_id":receipt["lease_id"],"runner_id":rid,"note":"Hold safely"})
        self.ok("POST",P+"/tasks/"+a["id"]+"/release",child["token"],{"lease_id":receipt["lease_id"],"runner_id":rid})
        self.assertEqual(409,self.call("POST",P+"/tasks/"+a["id"]+"/claim",child["token"],{"runner_id":rid})[0])
        # Only the owning member can choose explicit project/unattributed sharing.
        broader=self.ok("PATCH",P+"/runners/"+rid+"/sharing",bp["token"],{"mode":"project","member_ids":[],
            "include_unattributed":True})["runner"]["sharing"]
        self.ok("POST",P+"/runners/"+rid+"/sharing-consent",child["token"],{"generation":broader["generation"],"allow":True})
        oldest=self.claim(child,rid,"legacy-optin")[1]
        self.assertEqual(legacy,oldest["task"]["id"])
        self.complete(child,rid,oldest)
        self.ok("PATCH",P+"/members/"+alice["id"],self.admin,{"role":"viewer"})
        self.assertEqual(409,self.call("POST",P+"/tasks/"+a["id"]+"/claim",child["token"],{"runner_id":rid})[0])

    def test_requester_adoption_is_self_only_and_cross_project_recipient_denied(self):
        legacy=self.new("Legacy task")
        admin=self.adopt()
        a,ap=self.add_member("Alice")
        b,bp=self.add_member("Bob")
        foreign=self.ok("POST","/projects/other/members",self.admin,{"name":"Other member","role":"agent"})["member"]
        child=self.redeem(self.pair(bp["token"],"Bob workstation"))
        rid=self.runner(child)["id"]
        self.enable(rid)
        self.assertEqual(400,self.call("PATCH",P+"/runners/"+rid+"/sharing",bp["token"],
            {"mode":"members","member_ids":[foreign["id"]],"include_unattributed":False})[0])
        self.assertEqual(403,self.call("POST",P+"/tasks/"+legacy+"/requester",ap["token"],{})[0])
        self.assertEqual(400,self.call("POST",P+"/tasks/"+legacy+"/requester",self.admin,{"member_id":a["id"]})[0])
        adopted=self.ok("POST",P+"/tasks/"+legacy+"/requester",self.admin,{})["task"]
        self.assertEqual(admin["member"]["id"],adopted["requester"]["member_id"])
        own_task=self.task(ap["token"],"Already attributed")
        self.assertEqual(409,self.call("POST",P+"/tasks/"+own_task["id"]+"/requester",self.admin,{})[0])


class MemberMigrationTest(unittest.TestCase):
    def test_additive_schema_leaves_legacy_credentials_and_cookie_intact(self):
        with tempfile.TemporaryDirectory(prefix="member-migration-") as directory:
            path=Path(directory)/"old.sqlite3"
            board=Board(path); auth=Auth(path)
            admin=auth.init("Old administrator")
            actor=auth.authenticate("Bearer "+admin["token"])
            board.create_project({"id":"demo","name":"Old synthetic board"},actor)
            board.dispatch("POST","demo",["tasks"],{},{"title":"Existing task"},actor)
            legacy=auth.create_token("Existing scoped owner","owner","demo")
            session,me,_=auth.issue_session("Bearer "+legacy["token"],None,True)
            new=("auth_pairings","auth_credential_grants","auth_member_projects","auth_members",
                 "workboard_runner_sharing","workboard_task_requesters")
            with closing(sqlite3.connect(path)) as c:
                for table in new:
                    c.execute("DROP TABLE "+table)
                c.commit()
                before={name:tuple(c.execute("SELECT * FROM "+name)) for name, in c.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")}
            migrated=Board(path); migrated_auth=Auth(path)
            with closing(sqlite3.connect(path)) as c:
                for name,rows in before.items():
                    self.assertEqual(rows,tuple(c.execute("SELECT * FROM "+name)),name)
                for table in new:
                    self.assertEqual(0,c.execute("SELECT count(*) FROM "+table).fetchone()[0])
            self.assertEqual(me,migrated_auth.authenticate_session(session)[0])
            self.assertEqual(me,migrated_auth.authenticate("Bearer "+legacy["token"]))
            self.assertIsNone(migrated.dispatch("GET","demo",["tasks","T-1"],{}, {},me)["task"]["requester"])


if __name__=="__main__":
    unittest.main()
