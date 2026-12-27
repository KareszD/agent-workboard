"""Actual loopback API regression, no real external checks or credentials."""
import concurrent.futures
from http.client import IncompleteRead
import os
import sqlite3
import threading
import unittest
from contextlib import closing
from unittest.mock import patch
from urllib.error import URLError

import test_agent_autonomy as fixture
from board import version
from test_version import stable

class ManualVersionHTTP(unittest.TestCase):
    setUp=fixture.AgentAutonomyTest.setUp
    stop=fixture.AgentAutonomyTest.stop
    put=fixture.AgentAutonomyTest.put
    call=fixture.AgentAutonomyTest.call
    ok=fixture.AgentAutonomyTest.ok

    def capture(self):
        with closing(sqlite3.connect(self.db.resolve().as_uri()+"?mode=ro",uri=True)) as c:
            return {n:tuple(c.execute("SELECT * FROM "+n+" ORDER BY rowid")) for n, in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def test_manual_route_permissions_shared_cache_and_install_failure_gate(self):
        owner=self.server.auth.create_token("Owner","owner","demo")["token"]
        other_owner=self.server.auth.create_token("Other owner","owner","other")["token"]
        first="v"+version.installed_version()
        past=version._default(version.installed_version())
        past.update(latest_version=first[1:],check_status="ok",checked_at="2026-01-01T00:00:00Z")
        before=self.capture()
        with patch.dict(os.environ,{"BOARD_UPDATE_CHECKS":"on"}), patch.multiple(version,_cached=past,_cached_at=-10_000_000), patch.object(version,"_fetch_release",side_effect=[stable(first),stable("v9.9.9"),URLError("offline")]) as fetch:
            self.assertEqual(self.ok("GET","/version",self.viewer)["latest_version"],first[1:])
            fetch.assert_not_called()
            for token in (None,self.viewer,self.a):
                self.assertIn(self.call("POST","/version/check",token,{})[0],(401,403))
            self.assertEqual(self.call("POST","/version/check",owner,{"mode":"invalid"})[0],400)
            self.assertEqual(self.call("POST","/version/check?url=https://invalid.example",owner,{})[0],400)
            self.assertEqual(self.call("POST","/version/check",owner,{"url":"https://invalid.example"})[0],400)
            fetch.assert_not_called()
            self.assertEqual(self.ok("POST","/version/check",owner,{"mode":"automatic"})["latest_version"],first[1:])
            version._cached_at-=version.MANUAL_COOLDOWN_SECONDS+1
            self.assertFalse(self.ok("POST","/version/check",owner,{"mode":"automatic"})["update_available"])
            # Eight different HTTP connections, two scoped owners and admin.
            barrier=threading.Barrier(8)
            def tap(i):
                barrier.wait(timeout=5)
                return self.ok("POST","/version/check",(self.admin,owner,other_owner)[i%3],{})
            with concurrent.futures.ThreadPoolExecutor(8) as pool:
                results=list(pool.map(tap,range(8)))
            self.assertEqual(sum(r["check_action"]=="attempted" for r in results),1)
            self.assertEqual(sum(r["check_action"]=="cooldown" for r in results),7)
            self.assertTrue(all(r["latest_version"]=="9.9.9" and r["update_available"] for r in results))
            self.assertEqual(fetch.call_count,2)
            version._cached_at-=version.MANUAL_COOLDOWN_SECONDS+1
            failed=self.ok("POST","/version/check",self.admin,{"mode":"manual"})
            self.assertEqual((failed["latest_version"],failed["check_status"],failed["update_available"]),("9.9.9","offline",False))
            self.assertFalse(self.ok("GET","/update/status",self.admin)["can_install"])
            self.assertEqual(self.call("POST","/update/install",self.admin,{"version":"9.9.9"})[0],409)
            self.assertFalse((self.controls/"request.json").exists())
            self.assertEqual(fetch.call_count,3)
        self.assertEqual(self.capture(),before)

    def test_truncated_and_nested_json_failures_keep_real_install_gate_closed(self):
        before=self.capture()
        with patch.dict(os.environ,{"BOARD_UPDATE_CHECKS":"on"}), patch.multiple(version,_cached=None,_cached_at=0.0), patch.object(version,"_fetch_release",side_effect=[stable("v9.9.9"),IncompleteRead(b"partial",50),RecursionError("deep fixture JSON")]) as fetch:
            good=self.ok("POST","/version/check",self.admin,{})
            self.assertTrue(good["update_available"])
            self.assertTrue(self.ok("GET","/update/status",self.admin)["can_install"])
            for count,expected in enumerate(("offline","error"),2):
                version._cached_at-=version.MANUAL_COOLDOWN_SECONDS+1
                failed=self.ok("POST","/version/check",self.admin,{})
                self.assertEqual((failed["latest_version"],failed["check_status"],failed["update_available"]),("9.9.9",expected,False))
                self.assertEqual(failed["last_success_at"],good["last_success_at"])
                cooldown=self.ok("POST","/version/check",self.admin,{})
                self.assertEqual(cooldown["check_action"],"cooldown")
                self.assertEqual(cooldown["check_status"],expected)
                self.assertFalse(self.ok("GET","/update/status",self.admin)["can_install"])
                self.assertEqual(self.call("POST","/update/install",self.admin,{"version":"9.9.9"})[0],409)
                self.assertFalse((self.controls/"request.json").exists())
                self.assertEqual(fetch.call_count,count)
        self.assertEqual(before,self.capture())

if __name__=="__main__":unittest.main()
