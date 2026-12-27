"""Synthetic member-onboarding contract; no real service or credentials."""
from contextlib import closing
import json
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path

from test_security import LocalServer

ROOT = Path(__file__).resolve().parents[1]


class InvitationContract(unittest.TestCase):
    def setUp(self):
        self.server = LocalServer()
        self.server.env["BOARD_UPDATE_CHECKS"] = "off"
        self.server.start()
        self.addCleanup(self.server.close)
        self.admin = self.server.admin
        self.projects = []
        for name in ("Invitation synthetic A", "Invitation synthetic B"):
            status, data, _ = self.server.request("POST", "/projects", {"name": name}, self.admin)
            self.assertEqual(status, 201)
            self.projects.append(data["project"]["id"])

    def req(self, method, path, body=None, token=None):
        return self.server.request(method, path, body, token)

    def cli(self, token, project, *args, ok=True, base=None):
        env = dict(self.server.env, BOARD_TOKEN=token,
                   BOARD_URL=base or self.server.base.removesuffix("/api/v1"),
                   BOARD_PROJECT=project)
        result = subprocess.run([sys.executable, "-B", "boardctl.py", *args],
                                cwd=ROOT, env=env, capture_output=True,
                                text=True, timeout=20)
        self.assertEqual(result.returncode == 0, ok, f"CLI {args[0]} unexpected exit")
        return json.loads(result.stdout) if ok else None

    def test_scoped_invite_revoke_hash_only(self):
        a,b = self.projects
        path = f"/projects/{a}/tasks"
        # UI uses the existing admin-only /tokens endpoint and metadata listing.
        viewer = self.server.provision("synthetic-viewer", "viewer", a)
        agent = self.server.provision("synthetic-worker", "agent", a)
        self.assertTrue(viewer["token"] != agent["token"])
        for invite in (viewer, agent):
            token = invite["token"]
            self.assertEqual(len(token),47)
            status, me, headers = self.req("GET", "/me", token=token)
            self.assertEqual(status, 200)
            self.assertEqual(me["project"], a)
            self.assertEqual(me["role"], invite["role"])
            self.assertEqual(headers["Cache-Control"], "no-store")
            status, projects, _ = self.req("GET", "/projects", token=token)
            self.assertEqual(status, 200)
            self.assertEqual([p["id"] for p in projects["projects"]], [a])
            self.assertEqual(self.req("GET", f"/projects/{b}/tasks", token=token)[0],403)
            self.assertEqual(self.req("POST", "/tokens",{"name":"blocked","role":"admin"},token)[0],403)
            self.assertEqual(self.req("GET", "/tokens", token=token)[0],403)
            self.assertEqual(self.req("DELETE","/tokens/"+invite["id"],token=token)[0],403)
            self.cli(token,a,"doctor")
            self.cli(token,a,"stats")
            self.cli(token,b,"stats",ok=False)
        self.assertEqual(self.req("POST",path,{"title":"blocked viewer task"},viewer["token"])[0],403)
        self.assertEqual(self.req("POST",path,{"title":"synthetic worker task"},agent["token"])[0],201)
        self.assertEqual(self.req("POST","/tokens",{"name":"bad project","role":"viewer","project":"no-such-project"},self.admin)[0],400)
        status, listing, headers=self.req("GET","/tokens",token=self.admin)
        self.assertEqual(status,200)
        self.assertEqual(headers["Cache-Control"],"no-store")
        self.assertFalse(any("token" in row or "digest" in row for row in listing["tokens"]))
        raw=json.dumps(listing)
        self.assertFalse(any(x["token"] in raw for x in (viewer,agent)))
        self.assertEqual(self.req("DELETE","/tokens/"+viewer["id"],token=self.admin)[0],200)
        self.assertEqual(self.req("GET","/me",token=viewer["token"])[0],401)
        self.cli(viewer["token"],a,"stats",ok=False)
        status,listing,_=self.req("GET","/tokens",token=self.admin)
        self.assertEqual(status,200)
        self.assertTrue(next(x["revoked_at"] for x in listing["tokens"] if x["id"]==viewer["id"]))
        with closing(sqlite3.connect(self.server.db)) as c:
            rows=c.execute("SELECT digest FROM auth_tokens").fetchall()
            self.assertTrue(all(len(digest)==64 for digest, in rows))
            text="\n".join(c.iterdump())
        self.assertFalse(any(secret in text for secret in self.server.secrets))

    def test_scoped_owner_cannot_invite_or_revoke(self):
        a,_=self.projects
        owner=self.server.provision("synthetic-project-owner","owner",a)
        t=owner["token"]
        for role in ("viewer","agent","owner","admin"):
            status,_,_=self.req("POST","/tokens",{"name":"denied","role":role,"project":a},t)
            self.assertEqual(status,403)
        self.assertEqual(self.req("GET","/tokens",token=t)[0],403)
        self.assertEqual(self.req("DELETE","/tokens/"+owner["id"],token=t)[0],403)


if __name__=="__main__":
    unittest.main()
