"""Deterministic synthetic issuance-overlap regressions; no actual credentials."""
from contextlib import closing
import json
import sqlite3
import time
import unittest
from unittest.mock import patch

from board.auth import hash_token
from board.secret_guard import random_credential_payload, contains_oauth_secret, scrub_oauth
import test_member_control
from test_member_control import P
import test_mcp_http
from test_mcp_http import INIT, INITIALIZED
import test_oauth_grants


def overlap(marker="awo_", tail=True):
    # A generated 43-character opaque payload may contain a reserved fragment
    # either in the middle or at the end (the private header guard sees both).
    return "Q"*5+marker+"A"*34 if tail else "Q"*39+marker


def draws(marker, accepted):
    return patch("board.secret_guard.secrets.token_urlsafe",
                 side_effect=[overlap(marker),accepted])


class PayloadUnitTest(unittest.TestCase):
    def test_reserved_markers_bounded_and_unmodified_metadata_guard(self):
        bad=[overlap(marker) for marker in ("awb_","Aws_","awp_","AWO_","awc_","awq_")]
        bad.append(overlap("aWo_",tail=False))
        good="Z"*43
        with patch("board.secret_guard.secrets.token_urlsafe",side_effect=[*bad,good]) as source:
            self.assertTrue(random_credential_payload()==good)
            self.assertEqual(source.call_count,len(bad)+1)
            self.assertTrue(all(call.args==(32,) for call in source.call_args_list))
        with patch("board.secret_guard.secrets.token_urlsafe",return_value=bad[0]) as source:
            with self.assertRaisesRegex(RuntimeError,"Could not generate an opaque credential"):
                random_credential_payload()
            self.assertEqual(source.call_count,32)
        # Genuine concatenated OAuth fragments are still redacted/denied.
        marker="prefix"+"awo_"+"A"*43+"suffix"
        self.assertTrue(contains_oauth_secret({"nested":[marker]}))
        self.assertNotIn(marker,scrub_oauth({"text":marker})["text"])
        for _ in range(32):
            result=random_credential_payload()
            self.assertRegex(result,r"^[A-Za-z0-9_-]{43}$")
            self.assertFalse(any(fragment in result.lower() for fragment in
                                 ("awb_","aws_","awp_","awo_","awc_","awq_")))


class ActualBoardIssuanceTest(unittest.TestCase):
    setUp=test_member_control.MemberControlTest.setUp
    put=test_member_control.MemberControlTest.put
    stop=test_member_control.MemberControlTest.stop
    call=test_member_control.MemberControlTest.call
    ok=test_member_control.MemberControlTest.ok
    new=test_member_control.MemberControlTest.new
    add_member=test_member_control.MemberControlTest.add_member
    pair=test_member_control.MemberControlTest.pair
    redeem=test_member_control.MemberControlTest.redeem
    browser=test_member_control.MemberControlTest.browser
    login=test_member_control.MemberControlTest.login

    def test_bearer_session_pair_and_lease_real_http(self):
        # The old implementation corrupted this returned bearer, then /me
        # rejected it with 401. Each issuer now draws again.
        with draws("awo_","B"*43) as source:
            member,parent=self.add_member("Synthetic member")
        self.assertEqual(source.call_count,2)
        self.assertTrue(parent["token"]=="awb_"+"B"*43)
        self.assertEqual(self.ok("GET","/me",parent["token"])["id"],parent["id"])
        self.assertEqual(self.call("GET","/projects/other/tasks",parent["token"])[0],403)
        with draws("AWC_","C"*43) as source:
            cookie,identity=self.login(parent["token"])
        self.assertEqual(source.call_count,2)
        self.assertTrue(cookie=="awb_session=aws_"+"C"*43)
        self.assertEqual(self.browser("GET","/me",cookie=cookie,identity=identity)[1]["member_id"],member["id"])
        with draws("awq_","D"*43) as source:
            pair=self.pair(parent["token"],kind="cli")
        self.assertEqual(source.call_count,2)
        self.assertTrue(pair["code"]=="awp_"+"D"*43)
        with draws("awb_","E"*43) as source:
            child=self.redeem(pair)
        self.assertEqual(source.call_count,2)
        self.assertTrue(child["token"]=="awb_"+"E"*43)
        self.assertEqual(self.ok("GET","/me",child["token"])["member_id"],member["id"])
        self.assertEqual(self.call("POST","/pairings/redeem",None,{"code":pair["code"]})[0],401)
        # Use the existing unbound, unregistered legacy Agent; raw receipts
        # must survive both response redaction and strict request-body guard.
        tid=self.new()
        with draws("awo_","F"*43) as source:
            claim=self.ok("POST",P+"/agent/claim",self.b,{},"claim-opaque-fixture")
        self.assertEqual(source.call_count,2)
        self.assertEqual(claim["task"]["id"],tid)
        self.assertTrue(claim["lease_id"]=="F"*43)
        replay=self.ok("POST",P+"/agent/claim",self.b,{},"claim-opaque-fixture")
        self.assertTrue(replay["lease_id"]==claim["lease_id"])
        renewed=self.ok("POST",P+"/agent/renew",self.b,{"id":tid,"lease_id":claim["lease_id"],"lease_seconds":90},"renew-opaque-fixture")
        self.assertEqual(renewed["state"],"active")
        self.ok("POST",P+"/tasks/"+tid+"/release",self.b,{"lease_id":claim["lease_id"],"status":"ready","note":"Synthetic release"})
        self.assertEqual(self.call("POST",P+"/agent/renew",self.b,{"id":tid,"lease_id":claim["lease_id"]},"expired-opaque-fixture")[0],409)
        self.assertEqual(self.ok("GET",P+"/tasks/"+tid,self.admin)["task"]["status"],"ready")
        self.assertEqual(self.call("POST",P+"/tasks",self.admin,{"title":"prefix"+overlap()})[0],400)

    def test_existing_historical_bearer_auth_and_exhaustion_no_insert(self):
        # Simulate an existing locally-issued opaque bearer with a reserved
        # fragment. Its digest and validation remain unchanged; no rotation.
        old="awb_"+overlap()
        identifier="tok_"+"f"*24
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("INSERT INTO auth_tokens (id,digest,name,role,project,created_at) VALUES (?,?,?,?,?,?)",
                       (identifier,hash_token(old),"Synthetic historical","agent","demo","2026-01-01T00:00:00Z"))
            db.commit()
            count=db.execute("SELECT COUNT(*) FROM auth_tokens").fetchone()[0]
        self.assertEqual(self.ok("GET","/me",old)["id"],identifier)
        with patch("board.secret_guard.secrets.token_urlsafe",return_value=overlap()):
            status,result=self.call("POST","/tokens",self.admin,{"name":"Synthetic exhaustion","role":"agent","project":"demo"})
        self.assertEqual(status,500)
        self.assertFalse(overlap() in json.dumps(result))
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM auth_tokens").fetchone()[0],count)
        self.assertEqual(self.ok("GET","/me",old)["id"],identifier)


class McpSessionIssuanceTest(unittest.TestCase):
    setUp=test_mcp_http.HttpTests.setUp
    start=test_mcp_http.HttpTests.start
    issue=test_mcp_http.HttpTests.issue
    rpc=test_mcp_http.HttpTests.rpc

    def test_real_http_mcp_session_uses_collision_safe_payload(self):
        token=self.agent["token"]
        with draws("AWQ_","M"*43) as source:
            status,headers,_=self.rpc(INIT,credential=token)
        self.assertEqual(status,200)
        self.assertEqual(source.call_count,2)
        sid=headers["Mcp-Session-Id"]
        self.assertTrue(sid=="M"*43)
        self.assertEqual(self.rpc(INITIALIZED,credential=token,headers={
            "Mcp-Session-Id":sid,"MCP-Protocol-Version":"2025-11-25"})[0],202)


class OAuthIssuanceTest(unittest.TestCase):
    setUp=test_oauth_grants.OAuthTests.setUp
    begin=test_oauth_grants.OAuthTests.begin
    consent=test_oauth_grants.OAuthTests.consent
    exchange=test_oauth_grants.OAuthTests.exchange

    def test_consent_code_grant_and_access_payloads(self):
        with draws("awo_","N"*43) as source:
            key=self.begin()
        self.assertEqual(source.call_count,2)
        self.assertTrue(key=="awq_"+"N"*43)
        with patch("board.secret_guard.secrets.token_urlsafe",side_effect=[
                overlap("AWC_"),"O"*43,overlap("awp_"),"P"*43]) as source:
            code=self.consent(key)["code"][0]
        self.assertEqual(source.call_count,4)
        self.assertTrue(code=="awc_"+"O"*43)
        with draws("awq_","R"*43) as source:
            token=self.exchange(code)["access_token"]
        self.assertEqual(source.call_count,2)
        self.assertTrue(token=="awo_"+"R"*43)
        info=self.store.introspect(token,resource=self.resource)
        self.assertEqual(info["principal"],self.member)
        self.assertTrue(info["grant_id"]=="P"*43)
        self.assertTrue(contains_oauth_secret(token))


if __name__=="__main__":
    unittest.main()