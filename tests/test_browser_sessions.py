"""Browser session contract through real disposable HTTP/SQLite services.

No production data, browser profile, or live credentials. Cookies are captured
in memory only; assertions never print bearer/session secrets.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
from email.message import Message
import os
from types import SimpleNamespace
from unittest.mock import patch
import http.client
import json
from pathlib import Path
import sqlite3
import time
import unittest
from urllib.parse import urlsplit

from board.auth import SESSION_ABSOLUTE, SESSION_DAY, SESSION_IDLE
from board.http import Handler
from board.auth import AuthError
from test_security import LocalServer
from test_update_security import Fixture, wait_for


class BrowserSessions(unittest.TestCase):
    def setUp(self):
        self.server = LocalServer()
        self.server.env["BOARD_UPDATE_CHECKS"] = "off"
        self.server.start()
        self.addCleanup(self.server.close)
        self.origin = self.server.base.removesuffix("/api/v1")
        self.admin = self.server.admin
        self.projects = []
        for name in ("Synthetic session A", "Synthetic session B"):
            code, result, _ = self.server.request("POST", "/projects", {"name": name}, self.admin)
            self.assertEqual(code, 201)
            self.projects.append(result["project"]["id"])
        self.viewer = self.server.provision("synthetic-browser-viewer", "viewer", self.projects[0])
        self.agent = self.server.provision("synthetic-browser-agent", "agent", self.projects[1])
        self.admin_id = self.server.request("GET", "/me", token=self.admin)[1]["id"]
        self.secrets = []

    def req(self, method, path, body=None, token=None, cookie=None, identity=None,
            browser=False, origin=None, extra=None):
        headers = {}
        if cookie is not None:
            headers["Cookie"] = cookie
        if browser:
            headers["Origin"] = origin or self.origin
            headers["X-Workboard-Browser"] = "1"
        if identity:
            headers["X-Workboard-Identity"] = identity
        headers.update(extra or {})
        return self.server.request(method, path, body, token, extra_headers=headers)

    def issue(self, token, remember=True, previous=None, identity=None, origin=None, extra=None):
        status, result, headers = self.req("POST", "/session/login", {"remember": remember},
                                           token, previous, identity, True, origin, extra)
        self.assertEqual(status, 200, "synthetic browser login failed")
        value = headers.get("Set-Cookie", "")
        attributes = value.split("; ")
        cookie = attributes[0]
        self.assertTrue(cookie.startswith("awb_session=aws_") and len(cookie.split("=", 1)[1]) == 47)
        self.assertIn("Path=/api/v1/", attributes)
        self.assertIn("HttpOnly", attributes)
        self.assertIn("SameSite=Strict", attributes)
        self.assertEqual("Secure" in attributes, (origin or self.origin).startswith("https://"))
        self.assertFalse(any(attr.lower().startswith("domain=") for attr in attributes))
        max_age = [attr for attr in attributes if attr.startswith("Max-Age=")]
        self.assertEqual(bool(max_age), remember)
        if max_age:
            self.assertTrue(0 < int(max_age[0].split("=")[1]) <= SESSION_IDLE)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertTrue(cookie.split("=", 1)[1] not in json.dumps(result))
        self.assertTrue(token not in json.dumps(result))
        self.assertEqual(result["session"]["persistent"], remember)
        self.secrets.append(cookie.split("=", 1)[1])
        return cookie, result

    def rows(self):
        with closing(sqlite3.connect(self.server.db)) as conn:
            return conn.execute("""SELECT digest,token_id,created_at,expires_at,persistent
                                    FROM browser_sessions ORDER BY digest""").fetchall()

    @staticmethod
    def digest(cookie):
        return hashlib.sha256(cookie.split("=", 1)[1].encode("ascii")).hexdigest()

    def set_lifetime(self, cookie, created, expires):
        with closing(sqlite3.connect(self.server.db)) as conn:
            with conn:
                conn.execute("UPDATE browser_sessions SET created_at=?,expires_at=? WHERE digest=?",
                             (created, expires, self.digest(cookie)))

    def test_persistent_session_and_scope_bearer_priority(self):
        cookie, issued = self.issue(self.admin)
        self.assertEqual(issued["me"]["id"], self.admin_id)
        code, result, _ = self.req("GET", "/me", cookie=cookie)
        self.assertEqual(code, 200)
        self.assertEqual(result["id"], self.admin_id)
        self.assertEqual(result["session"], issued["session"])
        before = self.rows()
        self.assertEqual(len(before), 1)
        self.assertTrue(before[0][0] == self.digest(cookie))
        self.assertEqual(self.req("GET", "/projects", cookie=cookie)[0], 200)
        self.assertEqual(self.rows(), before, "GET must not renew or mutate sessions")
        a,b = self.projects
        path = f"/projects/{a}/tasks"
        self.assertEqual(self.req("POST",path,{"title":"missing CSRF"},cookie=cookie)[0],403)
        self.assertEqual(self.req("POST",path,{"title":"missing identity"},cookie=cookie,browser=True)[0],409)
        self.assertEqual(self.req("POST",path,{"title":"wrong identity"},cookie=cookie,browser=True,
                                  identity=self.viewer["id"])[0],409)
        self.assertEqual(self.req("POST",path,{"title":"real browser write"},cookie=cookie,browser=True,
                                  identity=self.admin_id)[0],201)
        code, me, _ = self.req("GET","/me",token=self.viewer["token"],cookie=cookie)
        self.assertEqual(code,200)
        self.assertEqual(me["id"],self.viewer["id"])
        self.assertNotIn("session",me)
        self.assertEqual(self.req("GET","/me",token="invalid",cookie=cookie)[0],401)
        self.assertEqual(self.req("POST",path,{"title":"Viewer bearer cannot borrow admin"},
                                  token=self.viewer["token"],cookie=cookie)[0],403)
        self.assertEqual(self.req("GET",f"/projects/{b}/tasks",token=self.viewer["token"],cookie=cookie)[0],403)
        self.assertEqual(self.req("GET","/me",extra={"Authorization":""},cookie=cookie)[0],401)
        # Hash-only session/auth state, no plaintext in SQLite/wal, replay or logs.
        with closing(sqlite3.connect(self.server.db)) as conn:
            dump="\n".join(conn.iterdump())
        all_secrets=[*self.secrets,*self.server.secrets]
        self.assertFalse(any(secret in dump for secret in all_secrets))
        for file in self.server.directory.iterdir():
            if file.is_file():
                raw=file.read_bytes()
                self.assertFalse(any(secret.encode("ascii") in raw for secret in all_secrets),
                                 "raw credential persisted in disposable file")

    def test_change_token_atomic_logout_and_revocation(self):
        original,_=self.issue(self.admin)
        snapshot=self.rows()
        code,_,headers=self.req("POST","/session/login",{"remember":True},
                                token="invalid",cookie=original,identity=self.admin_id,browser=True)
        self.assertEqual(code,401)
        self.assertIsNone(headers.get("Set-Cookie"))
        self.assertEqual(self.rows(),snapshot)
        self.assertEqual(self.req("GET","/me",cookie=original)[1]["id"],self.admin_id)
        code,_,headers=self.req("POST","/session/login",{"remember":True},
                                token=self.viewer["token"],cookie=original,
                                identity=self.agent["id"],browser=True)
        self.assertEqual(code,409)
        self.assertIsNone(headers.get("Set-Cookie"))
        self.assertEqual(self.rows(),snapshot)
        other,_=self.issue(self.viewer["token"],previous=original,identity=self.admin_id)
        self.assertTrue(other != original)
        self.assertEqual(self.req("GET","/me",cookie=original)[0],401)
        self.assertEqual(self.req("GET","/me",token=self.admin)[0],200,
                         "changing browser account must not revoke the previous API token")
        self.assertEqual(self.req("GET","/me",cookie=other)[1]["id"],self.viewer["id"])
        self.assertEqual(self.req("GET","/projects",cookie=other)[1]["projects"][0]["id"],self.projects[0])
        self.assertEqual(self.req("GET",f"/projects/{self.projects[1]}/tasks",cookie=other)[0],403)
        self.assertEqual(self.req("GET","/projects",cookie=other,identity=self.admin_id)[0],409)
        # Viewer still cannot write even with valid CSRF/identity.
        self.assertEqual(self.req("POST",f"/projects/{self.projects[0]}/tasks",{"title":"Denied"},
                                  cookie=other,browser=True,identity=self.viewer["id"])[0],403)
        self.assertEqual(self.req("POST","/tokens",{"name":"Denied","role":"admin"},
                                  cookie=other,browser=True,identity=self.admin_id)[0],409)
        self.assertEqual(self.req("POST","/session/logout",{},cookie=other,browser=True,
                                  identity=self.admin_id)[0],409)
        self.assertEqual(self.req("POST","/session/logout",{},cookie=other,browser=True,
                                  identity=self.viewer["id"],token=self.admin)[0],400)
        code,_,headers=self.req("POST","/session/logout",{},cookie=other,browser=True,identity=self.viewer["id"])
        self.assertEqual(code,200)
        self.assertIn("awb_session=;",headers["Set-Cookie"])
        self.assertIn("Max-Age=0",headers["Set-Cookie"])
        self.assertIn("Path=/api/v1/",headers["Set-Cookie"])
        self.assertEqual(self.req("GET","/me",cookie=other)[0],401)
        self.assertEqual(self.req("GET","/me",token=self.viewer["token"])[0],200)
        self.assertEqual(self.req("POST","/session/logout",{},cookie=other,browser=True)[0],200)
        agent_cookie,_=self.issue(self.agent["token"])
        self.assertEqual(self.req("DELETE","/tokens/"+self.agent["id"],token=self.admin)[0],200)
        self.assertEqual(self.req("GET","/me",cookie=agent_cookie)[0],401)
        self.assertEqual(self.req("POST","/session/renew",{},cookie=agent_cookie,browser=True,
                                  identity=self.agent["id"])[0],401)
        self.assertFalse(any(row[1]==self.agent["id"] for row in self.rows()))

    def test_renew_expiry_and_absolute_bound(self):
        cookie,first=self.issue(self.viewer["token"],remember=False)
        self.assertLessEqual(first["session"]["expires_at"]-int(time.time()),SESSION_DAY)
        self.assertIsNone(first["session"]["renew_after"])
        code,result,headers=self.req("POST","/session/renew",{"remember":True},cookie=cookie,
                                     browser=True,identity=self.viewer["id"])
        self.assertEqual(code,200)
        self.assertTrue(result["session"]["persistent"])
        self.assertIn("Max-Age=",headers["Set-Cookie"])
        now=int(time.time())
        self.set_lifetime(cookie,now-80*SESSION_DAY,now+5*SESSION_DAY)
        before=self.rows()
        self.assertEqual(self.req("GET","/me",cookie=cookie)[0],200)
        self.assertEqual(self.rows(),before)
        code,result,_=self.req("POST","/session/renew",{},cookie=cookie,browser=True,identity=self.viewer["id"])
        self.assertEqual(code,200)
        self.assertGreater(result["session"]["expires_at"],now+89*SESSION_DAY)
        created=now-364*SESSION_DAY
        self.set_lifetime(cookie,created,now+3600)
        code,result,_=self.req("POST","/session/renew",{},cookie=cookie,browser=True,identity=self.viewer["id"])
        self.assertEqual(code,200)
        self.assertEqual(result["session"]["expires_at"],created+SESSION_ABSOLUTE)
        self.assertIsNone(result["session"]["renew_after"])
        code,result,headers=self.req("POST","/session/renew",{"remember":False},cookie=cookie,browser=True,
                                     identity=self.viewer["id"])
        self.assertEqual(code,200)
        self.assertFalse(result["session"]["persistent"])
        self.assertNotIn("Max-Age=",headers["Set-Cookie"])
        self.assertLessEqual(result["session"]["expires_at"],int(time.time())+SESSION_DAY)
        self.set_lifetime(cookie,now-2*SESSION_DAY,now-1)
        self.assertEqual(self.req("GET","/me",cookie=cookie)[0],401)
        self.assertEqual(self.req("POST","/session/renew",{"remember":True},cookie=cookie,browser=True,
                                  identity=self.viewer["id"])[0],401)
        self.assertEqual(self.req("POST","/session/logout",{},cookie=cookie,browser=True)[0],200)

    def test_origin_cookie_and_identity_header_security(self):
        for extra in (
            {},
            {"Origin":self.origin},
            {"X-Workboard-Browser":"1"},
            {"Origin":"https://untrusted.invalid","X-Workboard-Browser":"1"},
            {"Origin":"null","X-Workboard-Browser":"1"},
            {"Origin":self.origin+"/","X-Workboard-Browser":"1"},
            {"Host":"work.example","Origin":"http://work.example","X-Forwarded-Proto":"https",
             "X-Workboard-Browser":"1"},
            {"Host":"work.example:443","Origin":"https://work.example:444","X-Workboard-Browser":"1"},
            {"Host":"work.example@untrusted.invalid","Origin":"https://untrusted.invalid","X-Workboard-Browser":"1"},
        ):
            code,_,headers=self.req("POST","/session/login",{"remember":True},token=self.admin,extra=extra)
            self.assertIn(code,(400,403))
            self.assertIsNone(headers.get("Set-Cookie"))
        self.assertEqual(self.rows(),[])
        cookie,_=self.issue(self.admin,origin="https://work.example",
                             extra={"Host":"work.example:443","X-Forwarded-Proto":"http"})
        # Duplicate auth/cookie/identity headers cannot select another identity.
        parsed=urlsplit(self.origin)
        def duplicate(method,path,headers,body=None):
            conn=http.client.HTTPConnection(parsed.hostname,parsed.port,timeout=5)
            try:
                payload=json.dumps(body).encode() if body is not None else b""
                conn.putrequest(method,"/api/v1"+path)
                for k,v in headers:conn.putheader(k,v)
                if body is not None:
                    conn.putheader("Content-Type","application/json")
                    conn.putheader("Content-Length",str(len(payload)))
                conn.endheaders(payload)
                res=conn.getresponse();res.read()
                return res.status
            finally:conn.close()
        self.assertEqual(duplicate("GET","/me",[("Cookie",cookie),("Cookie",cookie)]),400)
        self.assertEqual(self.req("GET","/me",cookie=cookie+"; "+cookie)[0],400)
        self.assertEqual(duplicate("GET","/me",[("Authorization","Bearer invalid"),
                                               ("Authorization","Bearer invalid"),("Cookie",cookie)]),401)
        self.assertEqual(duplicate("POST","/session/logout",[("Cookie",cookie),("Origin",self.origin),
            ("X-Workboard-Browser","1"),("X-Workboard-Identity",self.admin_id),("X-Workboard-Identity",self.admin_id)],{}),400)
        self.assertEqual(duplicate("POST","/session/logout",[("Cookie",cookie),("Origin",self.origin),
            ("X-Workboard-Browser","1"),("X-Workboard-Browser","1"),("X-Workboard-Identity",self.admin_id)],{}),403)
        self.assertEqual(self.req("POST","/session/renew",{},cookie=cookie,browser=True,identity=self.admin_id,
                                  extra={"Origin":"http://work.example","Host":"work.example","X-Forwarded-Proto":"https"})[0],403)
        self.assertEqual(self.req("POST","/session/login?ignored=x",{"remember":True},token=self.admin,browser=True)[0],400)


class BrowserOriginBoundary(unittest.TestCase):
    def test_external_loopback_over_nonloopback_proxy_peer(self):
        # The old immutable Docker controller drops the optional origin env.
        # Its localhost-published port can reach the app from a bridge peer.
        def handler(origin, host, marker="1"):
            headers=Message()
            headers["Origin"]=origin
            headers["Host"]=host
            headers["X-Workboard-Browser"]=marker
            headers["X-Forwarded-Proto"]="https"  # ignored
            return SimpleNamespace(headers=headers,client_address=("172.18.0.2",12345))
        with patch.dict(os.environ, {"BOARD_BROWSER_ORIGIN":""}):
            self.assertEqual(Handler.browser_origin(handler("http://127.0.0.1:8765","127.0.0.1:8765")),"http")
            self.assertEqual(Handler.browser_origin(handler("http://[::1]:8765","[::1]:8765")),"http")
            for origin,host in (
                ("http://work.example","work.example"),
                ("http://127.0.0.1:8765","127.0.0.1:8876"),
                ("http://localhost.evil.invalid","localhost.evil.invalid"),
            ):
                with self.assertRaises(AuthError):
                    Handler.browser_origin(handler(origin,host))
        with patch.dict(os.environ, {"BOARD_BROWSER_ORIGIN":"https://work.example"}):
            self.assertEqual(Handler.browser_origin(handler("https://work.example","work.example:443")),"https")
            with self.assertRaises(AuthError):
                Handler.browser_origin(handler("https://other.example","other.example"))
            with self.assertRaises(AuthError):
                Handler.browser_origin(handler("http://127.0.0.1:8765","127.0.0.1:8765"))


class ManagedBrowserSession(unittest.TestCase):
    def test_frozen_session_read_only_and_mutations_denied(self):
        with Fixture() as f:
            origin=f.base.removesuffix("/api/v1")
            headers={"Origin":origin,"X-Workboard-Browser":"1"}
            code,result,response=f.call("POST","/session/login",f.admin,{"remember":True},headers=headers)
            self.assertEqual(code,200)
            cookie=response["Set-Cookie"].split(";",1)[0]
            current={**headers,"Cookie":cookie,"X-Workboard-Identity":result["me"]["id"]}
            with closing(sqlite3.connect(f.db)) as conn:
                before=conn.execute("SELECT * FROM browser_sessions").fetchall()
            self.assertEqual(f.install()[0],202)
            f.quiesce()
            self.assertTrue(wait_for(f.quiesced))
            self.assertEqual(f.call("GET","/me",headers={"Cookie":cookie})[0],200)
            self.assertEqual(f.call("GET","/update/status",headers={"Cookie":cookie})[0],200)
            self.assertEqual(f.call("POST","/session/renew",body={},headers=current)[0],503)
            self.assertEqual(f.call("POST","/session/logout",body={},headers=current)[0],503)
            self.assertEqual(f.call("POST","/session/login",f.admin,{"remember":True},headers=current)[0],503)
            with closing(sqlite3.connect(f.db)) as conn:
                self.assertEqual(conn.execute("SELECT * FROM browser_sessions").fetchall(),before)
            with f.server.update.lock:
                for name in ("quiesce.json","quiesced.json","request.json"):
                    f.clear_marker(name)
            self.assertEqual(f.call("POST","/session/logout",body={},headers=current)[0],200)
            self.assertEqual(f.call("GET","/me",headers={"Cookie":cookie})[0],401)


if __name__=="__main__":
    unittest.main()
