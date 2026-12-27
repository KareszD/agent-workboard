"""Synthetic OAuth core tests; no actual public endpoint or provider connection."""
import base64
import hashlib
from board.secret_guard import random_credential_payload
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

from board.oauth_grants import GrantStore, Client, Principal, OAuthError, READ, WRITE


class OAuthTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.db = Path(t.name)/"oauth.sqlite"
        self.now = 1000000
        self.active = True
        self.write = True
        self.member = Principal("member-1","cred-1","project-1")
        self.other = Principal("member-2","cred-2","project-2")
        self.resource = "https://mcp.example.invalid/mcp"
        self.issuer = "https://auth.example.invalid"
        self.redirect = "https://client.example.invalid/callback"
        self.session = random_credential_payload()
        self.verifier = random_credential_payload()
        self.store = GrantStore(self.db,issuer=self.issuer,resource=self.resource,clients=[
            Client("fixture",self.redirect,"Fixture",frozenset((READ,WRITE))),
            Client("other","https://other.example.invalid/callback","Other")
        ],authorize=lambda p,s:self.active and p==self.member and (WRITE not in s or self.write),now=lambda:self.now)
        self.params={"response_type":"code","client_id":"fixture","redirect_uri":self.redirect,
            "resource":self.resource,"scope":READ,"state":random_credential_payload(),
            "code_challenge":base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).rstrip(b"=").decode(),
            "code_challenge_method":"S256"}

    def begin(self, **overrides):
        return self.store.begin({**self.params,**overrides},principal=self.member,browser_session_binding=self.session)["consent_id"]

    def consent(self, key, approve=True, **kw):
        args={"principal":self.member,"browser_session_binding":self.session,"approve":approve}
        args.update(kw)
        return parse_qs(urlsplit(self.store.consent(key,**args)).query)

    def code(self, **kw):
        return self.consent(self.begin(**kw))["code"][0]

    def exchange(self, code, **kw):
        params={"grant_type":"authorization_code","client_id":"fixture","code":code,
                "redirect_uri":self.redirect,"code_verifier":self.verifier,"resource":self.resource}
        return self.store.exchange({**params,**kw})

    def assert_error(self, expected, fn, *args, **kw):
        with self.assertRaises(OAuthError) as ctx:
            fn(*args,**kw)
        self.assertEqual(ctx.exception.code,expected)

    def test_metadata_minimum_read(self):
        self.assertEqual(self.store.protected_resource()["scopes_supported"],[READ])
        m=self.store.metadata()
        self.assertEqual(m["code_challenge_methods_supported"],["S256"])
        self.assertTrue(m["authorization_response_iss_parameter_supported"])
        self.assertNotIn("registration_endpoint",m)

    def test_consent_exact_member_session_and_single_use(self):
        key=self.begin()
        self.assert_error("access_denied",self.consent,key,principal=self.other)
        self.assert_error("access_denied",self.consent,key,browser_session_binding=random_credential_payload())
        result=self.consent(key,approve=False)
        self.assertEqual(result["error"],["access_denied"])
        self.assertEqual(result["iss"],[self.issuer])
        self.assertEqual(result["state"],[self.params["state"]])
        self.assert_error("access_denied",self.consent,key)

    def test_exact_client_redirect_resource_pkce(self):
        for kw,err in [({"redirect_uri":None},"invalid_request"),({"redirect_uri":self.redirect+"/"},"invalid_client"),
            ({"client_id":"not-known"},"invalid_client"),({"resource":self.resource+"/"},"invalid_request"),
            ({"code_challenge_method":"plain"},"invalid_request"),({"scope":"*"},"invalid_scope")]:
            self.assert_error(err,self.begin,**kw)
        code=self.code()
        for kw,err in [({"redirect_uri":None},"invalid_request"),({"redirect_uri":self.redirect+"/"},"invalid_client"),
            ({"resource":"https://other.invalid/mcp"},"invalid_grant"),({"code_verifier":random_credential_payload()},"invalid_grant"),
            ({"client_id":"other","redirect_uri":"https://other.example.invalid/callback"},"invalid_grant")]:
            self.assert_error(err,self.exchange,code,**kw)
        token=self.exchange(code)["access_token"]
        self.assert_error("invalid_grant",self.exchange,code)
        self.assertTrue(token.startswith("awo_"))
        dbbytes=self.db.read_bytes()
        self.assertNotIn(code.encode(),dbbytes)
        self.assertNotIn(token.encode(),dbbytes)

    def test_scope_and_current_member_permission(self):
        read=self.exchange(self.code())["access_token"]
        self.assertEqual(self.store.introspect(read,resource=self.resource)["principal"],self.member)
        self.assert_error("insufficient_scope",self.store.introspect,read,resource=self.resource,required_scope=WRITE)
        self.assert_error("invalid_token",self.store.introspect,read,resource=self.resource+"/")
        self.write=False
        self.assert_error("access_denied",self.begin,scope=READ+" "+WRITE)
        self.write=True
        write=self.exchange(self.code(scope=READ+" "+WRITE))["access_token"]
        self.store.introspect(write,resource=self.resource,required_scope=WRITE)
        self.write=False
        self.assert_error("invalid_token",self.store.introspect,write,resource=self.resource)
        self.active=False
        self.assert_error("invalid_token",self.store.introspect,read,resource=self.resource)

    def test_expiry_and_revocation(self):
        key=self.begin()
        self.now+=301
        self.assert_error("access_denied",self.consent,key)
        code=self.code()
        self.now+=121
        self.assert_error("invalid_grant",self.exchange,code)
        token=self.exchange(self.code())["access_token"]
        g=self.store.introspect(token,resource=self.resource)["grant_id"]
        self.store.revoke_member(g,principal=self.other)
        self.store.revoke_token(token,client_id="other")
        self.store.introspect(token,resource=self.resource)
        self.store.revoke_member(g,principal=self.member)
        self.assert_error("invalid_token",self.store.introspect,token,resource=self.resource)
        token=self.exchange(self.code())["access_token"]
        self.store.revoke_token(token,client_id="fixture")
        self.assert_error("invalid_token",self.store.introspect,token,resource=self.resource)
        token=self.exchange(self.code())["access_token"]
        self.now+=901
        self.assert_error("invalid_token",self.store.introspect,token,resource=self.resource)

    def test_prefix_change_invalidates_pending_consent_and_access(self):
        key=self.begin()
        token=self.exchange(self.code())["access_token"]
        alternate=GrantStore(self.db,issuer=self.issuer+"/board-new",resource=self.resource+"/new",
                             clients=[Client("fixture",self.redirect,"Fixture",frozenset((READ,WRITE)))],
                             authorize=lambda p,s:True,now=lambda:self.now)
        self.assert_error("access_denied",alternate.consent,key,principal=self.member,browser_session_binding=self.session,approve=True)
        self.assert_error("invalid_token",alternate.introspect,token,resource=self.resource+"/new")

    def test_atomic_code_exchange(self):
        code=self.code()
        outcomes=[]
        def attempt():
            try:
                self.exchange(code)
                outcomes.append("ok")
            except OAuthError as e:
                outcomes.append(e.code)
        ts=[threading.Thread(target=attempt) for _ in range(2)]
        for t in ts:t.start()
        for t in ts:t.join()
        self.assertEqual(sorted(outcomes),["invalid_grant","ok"])


if __name__=="__main__":
    unittest.main()
