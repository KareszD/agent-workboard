"""Opt-in actual Chrome manual release refresh, all fixtures loopback."""
import os
import sys
import time
import unittest
from pathlib import Path
from urllib.error import URLError
from unittest.mock import patch
from browser_invitation_smoke import Browser, CHROME
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import test_agent_autonomy as fixture
from test_version import stable
from board import version

class ManualRefreshBrowser(unittest.TestCase):
    setUp=fixture.AgentAutonomyTest.setUp
    stop=fixture.AgentAutonomyTest.stop
    put=fixture.AgentAutonomyTest.put
    call=fixture.AgentAutonomyTest.call
    ok=fixture.AgentAutonomyTest.ok

    def test_explicit_refresh_cooldown_and_honest_failure(self):
        current=version.installed_version()
        past={**version._default(current),"latest_version":current,"checked_at":"2026-01-01T00:00:00Z","check_status":"ok"}
        with patch.dict(os.environ,{"BOARD_UPDATE_CHECKS":"on"}), patch.multiple(version,_cached=past,_cached_at=time.monotonic()), patch.object(version,"_fetch_release",side_effect=[stable("v9.9.9"),URLError("offline")]) as fetch:
            b=Browser();self.addCleanup(b.close);b.navigate(self.base.removesuffix("/api/v1")+"/",390,844);b.login(self.admin,remember=False)
            b.js("document.querySelector('[data-view=setup]').click()")
            b.wait_js("!!document.querySelector('#version-panel [data-action=check-update]')&&!state.busy","setup release check")
            version._cached_at-=version.MANUAL_COOLDOWN_SECONDS+1
            b.js("checkUpdate(false).then(()=>true)")
            fetch.assert_not_called()  # daily automatic check keeps the long TTL
            b.js("document.querySelector('#version-panel [data-action=check-update]').click()")
            b.wait_js("state.version.latest_version==='9.9.9'&&state.version.check_action==='attempted'&&document.querySelector('#toast').innerText.includes('newer release')","actual manual refreshed release")
            self.assertTrue(b.js("document.querySelector('#version-panel').textContent.includes('Last successful check')"))
            b.js("document.querySelector('#version-panel [data-action=check-update]').click()")
            b.wait_js("state.version.check_action==='cooldown'&&document.querySelector('#toast').innerText.includes('Showing the last check')","truthful shared cooldown message")
            fetch.assert_called_once()
            version._cached_at-=version.MANUAL_COOLDOWN_SECONDS+1
            b.js("document.querySelector('#version-panel [data-action=check-update]').click()")
            b.wait_js("state.version.check_status==='offline'&&document.querySelector('#version-panel').textContent.includes('Last known public release')&&document.querySelector('#toast').innerText.includes('last known release')","offline stale metadata visible")
            self.assertFalse(b.js("versionAvailable()"))
            self.assertEqual(fetch.call_count,2)
            self.assertFalse((self.controls/"request.json").exists())

if __name__=="__main__":
    if CHROME is None or not CHROME.exists():raise SystemExit("Chrome required")
    unittest.main(verbosity=2)
