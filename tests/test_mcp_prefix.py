"""Prefix-aware hosted OAuth routes: trusted configuration, exact discovery."""
import json
import os
import unittest
from unittest.mock import patch

import test_mcp_hosted as fixture
from test_mcp_hosted import ORIGIN,RESOURCE,READ,WRITE,req,call,payload,META

PREFIX="/board-new"
PRESOURCE=ORIGIN+PREFIX+"/api/v1/mcp"


class PrefixTests(fixture.HostedTests):
    # Reuse actual network fixture, but enable the configured public prefix.
    def setUp(self):
        env=patch.dict(os.environ,{"BOARD_MCP_PUBLIC_PREFIX":PREFIX,
            "BOARD_MCP_BOARD_HOME_PATH":"/private-board/demo/","BOARD_MCP_PROJECT":"demo"})
        env.start()
        self.addCleanup(env.stop)
        super().setUp()
        self.params["resource"]=PRESOURCE

    def test_prefixed_metadata_consent_and_mcp(self):
        # Trusted reverse proxy strips /board-new only on canonical API paths;
        # standards well-known URLs remain path qualified and root anchored.
        s,b,h=self.request("/.well-known/oauth-protected-resource"+PREFIX+"/api/v1/mcp")
        self.assertEqual((s,b["resource"],b["authorization_servers"]),(200,PRESOURCE,[ORIGIN+PREFIX]))
        s,b,h=self.request("/.well-known/oauth-authorization-server"+PREFIX)
        self.assertEqual((s,b["issuer"],b["token_endpoint"]),(200,ORIGIN+PREFIX,ORIGIN+PREFIX+"/api/v1/oauth/token"))
        self.assertEqual(self.request("/.well-known/oauth-authorization-server")[0],404)
        s,b,h=self.request("/.well-known/oauth-authorization-server"+PREFIX,headers={"X-Forwarded-Prefix":"/wrong","X-Forwarded-Host":"evil.invalid"})
        self.assertEqual((s,b["issuer"]),(200,ORIGIN+PREFIX))
        self.assertEqual(self.request("/.well-known/oauth-protected-resource/api/v1/mcp")[0],404)
        from urllib.parse import urlencode,urlsplit,parse_qs
        s,html,h=self.request("/api/v1/oauth/authorize?"+urlencode(self.params))
        self.assertEqual(s,200)
        self.assertIn(b'data-api-base="/board-new/api/v1/"',html)
        self.assertIn(b'src="/board-new/api/v1/oauth/assets/oauth.js"',html)
        self.assertIn(b'href="/private-board/demo/"',html)
        self.assertEqual(self.request("/api/v1/oauth/assets/oauth.js")[0],200)
        self.assertEqual(self.request("/oauth.js")[0],404)
        s,b,h=self.rpc(req(1,"server/discover",{"_meta":META}))
        self.assertEqual(s,401)
        self.assertIn(ORIGIN+"/.well-known/oauth-protected-resource"+PREFIX+"/api/v1/mcp",h["WWW-Authenticate"])
        key=self.begin()
        s,b,h=self.browser("consent",{"consent_id":key,"approve":True})
        self.assertEqual(s,200)
        q=parse_qs(urlsplit(b["redirect"]).query)
        self.assertEqual(q["iss"],[ORIGIN+PREFIX])
        code=q["code"][0]
        self.assertEqual(self.exchange(code,resource=RESOURCE)[0],400)
        s,b,_=self.exchange(code,resource=PRESOURCE)
        self.assertEqual(s,200)
        token=b["access_token"]
        s,b,_=self.rpc(call(2,"workboard_status",modern=True),token)
        self.assertEqual((s,payload(b)["project"]),(200,"demo"))
        self.assertEqual(self.request("/api/v1/mcp?token=",{},{"Authorization":"Bearer "+token})[0],400)
        self.assertIn(self.request("/board-new/api/v1/mcp",{},{"Authorization":"Bearer "+token})[0],(404,405))
        # Another legitimate project member cannot grant this project-locked
        # connector access even though their browser login works.
        self.cookie,self.identity=self.login(self.other["credential"]["token"])
        self.assertEqual(self.browser("begin",self.params)[0],403)

    def test_bad_prefix_and_actual_disabled_routes(self):
        import threading
        from board.http import WorkboardServer
        with patch.dict(os.environ,{"BOARD_MCP_PUBLIC_PREFIX":"/board-new/../evil"}):
            with self.assertRaises(ValueError):
                WorkboardServer(("127.0.0.1",0),self.path,fixture.ROOT/"web")
        with patch.dict(os.environ,{"BOARD_MCP_HOSTED":"off"}):
            disabled=WorkboardServer(("127.0.0.1",0),self.path,fixture.ROOT/"web")
            threading.Thread(target=disabled.serve_forever,daemon=True).start()
            old=self.server
            self.server=disabled
            try:
                for path in ("/.well-known/oauth-authorization-server"+PREFIX,
                             "/api/v1/oauth/authorize","/api/v1/oauth/assets/oauth.js","/oauth.html","/oauth.js"):
                    self.assertEqual(self.request(path)[0],404,path)
                self.assertIn(self.request("/api/v1/mcp",{})[0],(401,404,405))
            finally:
                self.server=old
                disabled.shutdown()
                disabled.server_close()

    # Root-path regressions are already exercised in test_mcp_hosted.py.
    test_csrf_pkce_redirect_audience_and_race=None
    test_default_disabled_and_strict_boundary=None
    test_metadata_browser_consent_and_full_write=None
    test_read_scope_stepup_project_and_member_revocation=None
    test_slow_body_does_not_lock_board=None
    test_hosted_replay_survives_revoked_human_credential_and_is_client_scoped=None
    test_hosted_conversation_read_only_feed_and_rotated_discussion=None
    test_oauth_credentials_rejected_in_ordinary_tasks_chat_labels_and_evidence=None
    test_hosted_reads_project_expiry_without_worker_or_lease_mutation=None
    test_grant_list_reports_authorization_not_invented_live_connection=None
    test_viewer_cannot_grant_write_and_legacy_handshake=None


if __name__=="__main__":unittest.main()
