"""Opt-in real Chrome worker automation onboarding smoke test.

Uses synthetic projects, a disposable browser profile, and the same
loopback root/prefix/bridge fixtures as the existing invitation suite.
Run: python -B tests/browser_autonomy_smoke.py
"""
from __future__ import annotations

import json
import unittest

from browser_invitation_smoke import Browser, CHROME, PrefixProxy
from test_invitation import InvitationContract


class BrowserAutonomy(InvitationContract):
    def assert_copy(self, browser, key, expected, *secrets):
        browser.js("window.__testClipboard='';document.querySelector('[data-copy=" + key + "]').click()")
        browser.wait_js("window.__testClipboard.length>0", key)
        copied = browser.js("window.__testClipboard")
        self.assertIn(expected, copied)
        for secret in secrets:
            self.assertNotIn(secret, copied)
        self.assertNotIn("awb_", copied)
        return copied

    def test_onboarding(self):
        a, b = self.projects
        plain = self.server.base.removesuffix("/api/v1")
        worker = self.server.provision("synthetic-worker", "agent", a)["token"]
        for kind in ("root", "prefixed", "bridged"):
            with self.subTest(kind=kind):
                proxy = None
                if kind != "root":
                    proxy = PrefixProxy(plain, kind == "bridged")
                    self.addCleanup(proxy.close)
                url = plain + "/" if proxy is None else proxy.origin + proxy.page
                base = plain if proxy is None else proxy.origin + proxy.mount
                browser = Browser()
                self.addCleanup(browser.close)
                browser.navigate(url, 390 if kind != "root" else 1440, 900)
                browser.login(self.admin)
                browser.js("document.querySelector('[data-view=setup]').click()")
                browser.wait_js("!!document.querySelector('.autonomy-panel') && !!document.querySelector('.hook-panel') && !!document.querySelector('.t3-panel') && !!document.querySelector('.member-panel')", "setup automation and T3 adapter")
                self.assertEqual(len(browser.js("Array.from(document.querySelectorAll('.autonomy-flow li')).map(li => li.querySelector('strong').textContent)")), 4)
                self.assert_copy(browser, "setup-wait", "boardctl.py wait-claim --wait-seconds 120", self.admin, worker)
                self.assert_copy(browser, "setup-skill", "boardctl.py skill", self.admin, worker)
                self.assert_copy(browser, "setup-prompt", "never approve your own work", self.admin, worker)
                shell = self.assert_copy(browser, "setup-posix", "BOARD_URL='"+base+"'", self.admin, worker)
                self.assertIn("BOARD_PROJECT='"+browser.js("state.project")+"'", shell)
                self.assertIn("boardctl.py doctor", shell)
                # All examples are actual UI controls; open the disclosed examples.
                for d in ("windows", "context", "hooks", "manual", "t3"):
                    browser.js("document.querySelector('[data-setup-detail="+d+"] summary').click()")
                    browser.wait_js("document.querySelector('[data-setup-detail="+d+"]').open", d)
                self.assert_copy(browser, "setup-ps", "$env:BOARD_URL = '"+base+"'", self.admin, worker)
                self.assert_copy(browser, "setup-context", "boardctl.py wait --since <cursor>", self.admin, worker)
                for key, command in (("setup-hook-before", "hook before-edit T-1"),
                                     ("setup-hook-watch", "lease-watch T-1"),
                                     ("setup-hook-checkpoint", "hook checkpoint T-1"),
                                     ("setup-hook-pause", "hook pause T-1"),
                                     ("setup-hook-review", "hook review T-1")):
                    self.assert_copy(browser, key, command, self.admin, worker)
                self.assert_copy(browser, "setup-leases", "heartbeat T-1", self.admin, worker)
                # T3 setup is explicitly local and inert in the browser.
                self.assert_copy(browser, "setup-t3-template", "boardctl.py t3 template", self.admin, worker)
                for sub in ("doctor", "plan", "run", "status", "resume", "stop"):
                    copied = self.assert_copy(browser, "setup-t3-"+sub,
                                              " t3 "+sub, self.admin, worker)
                    self.assertIn('--workflow "agent-workboard"', copied)
                    self.assertIn('--t3 "/absolute/path/to/t3"', copied)
                    self.assertIn('--base-dir "/absolute/path/to/t3-data"', copied)
                    self.assertEqual("--authorize-start" in copied, sub in ("run", "resume"))
                    self.assertEqual("--state" in copied, sub in ("run", "status", "resume", "stop"))
                    self.assertEqual("--runner-state" in copied, sub!="doctor")
                self.assertTrue(browser.js("Array.from(document.querySelectorAll('.t3-panel button')).every(b=>b.hasAttribute('data-copy')||['settings','member'].includes(b.dataset.viewLink))"))
                self.assertTrue(browser.js("document.querySelector('.t3-panel').innerText.includes('Local setup required')"))
                self.assertIn(base, browser.js("document.querySelector('.t3-mapping').innerText"))
                self.assertIn(browser.js("state.project"), browser.js("document.querySelector('.t3-mapping').innerText"))


                # Periodic render must preserve the open examples.
                browser.js("render()")
                self.assertTrue(browser.js("Array.from(document.querySelectorAll('[data-setup-detail]')).every(d=>d.open)"))
                # No automation card, code block, or explicit copy control may
                # extend beyond the actual viewport, including on mobile.
                self.assertTrue(browser.js("""Array.from(document.querySelectorAll('.autonomy-panel,.hook-panel,.t3-panel,.t3-panel .code-wrap,.t3-panel .copy,.setup-grid .code-wrap,.setup-grid .copy,.autonomy-panel .copy')).every(el=>{const r=el.getBoundingClientRect();return r.width>0&&r.left>=-1&&r.right<=innerWidth+1})"""), "setup clipped")
                # Opening or copying setup instructions must not mutate tasks
                # or invoke new model/claim operations.
                status, result, _ = self.req("GET", f"/projects/{a}/stats", token=self.admin)
                self.assertEqual(status, 200)
                self.assertEqual(self.req("GET", f"/projects/{a}/tasks", token=self.admin)[1]["total"], 0)
                self.assertFalse(browser.js("document.body.innerText.includes("+json.dumps(self.admin)+") || JSON.stringify(localStorage).includes("+json.dumps(self.admin)+")"))
                browser.js("signout()")
                browser.wait_js("!!document.querySelector('[data-form=login]')", "sign-out")
                browser.login(worker)
                browser.js("document.querySelector('[data-view=setup]').click()")
                browser.wait_js("!!document.querySelector('.autonomy-panel') && !!document.querySelector('.hook-panel') && !!document.querySelector('.t3-panel')", "worker setup")
                self.assertTrue(browser.js("!document.querySelector('.member-panel') && state.me.role==='agent'"))
                self.assert_copy(browser, "setup-wait", "boardctl.py wait-claim", self.admin, worker)
                browser.close()
                if proxy:
                    proxy.close()
                print(kind+": real Chrome model-free/T3 setup COPY/REFRESH/ROLE/WIDTH PASS", flush=True)


if __name__ == "__main__":
    if not CHROME.is_file():
        raise SystemExit("Set CHROME_PATH to a local Chrome/Chromium executable")
    suite = unittest.TestSuite([BrowserAutonomy("test_onboarding")])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(0 if result.wasSuccessful() else 1)
