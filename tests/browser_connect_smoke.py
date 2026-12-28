"""Opt-in real Chrome smoke for one-click Connect an agent and site review.

Run: python -B tests/browser_connect_smoke.py
"""
from __future__ import annotations

import json
import time
import unittest

from browser_invitation_smoke import Browser, CHROME
from test_invitation import InvitationContract


class BrowserConnect(InvitationContract):
    def test_connect_agent_and_review_on_site(self):
        a, _ = self.projects
        plain = self.server.base.removesuffix("/api/v1")
        browser = Browser()
        self.addCleanup(browser.close)
        browser.call("Page.addScriptToEvaluateOnNewDocument", {"source": (
            "window.__connectErrors=[];"
            "window.addEventListener('error',e=>window.__connectErrors.push(String(e.message)));"
            "window.addEventListener('unhandledrejection',e=>window.__connectErrors.push(String(e.reason)));"
        )})
        browser.navigate(plain + "/", 1440, 1000)
        browser.login(self.admin, remember=False)
        browser.js("Object.defineProperty(navigator.clipboard,'writeText',{configurable:true,value:async text=>{window.__testClipboard=text}})")
        browser.js("(()=>{const s=document.querySelector('#project-select');s.value=" + json.dumps(a) +
                   ";s.dispatchEvent(new Event('change',{bubbles:true}))})()")
        browser.js("setView('overview')")
        browser.wait_js("state.project===" + json.dumps(a) + "&&state.view==='overview'&&!state.loading&&!state.busy&&!!overviewCurrent()&&!!document.querySelector('.onboarding [data-action=connect-agent]')",
                        "empty onboarding with connect action")
        # Simple primary navigation: four daily destinations, other tools collapsed.
        self.assertEqual(browser.js("document.querySelectorAll('.sidebar > .navigation > button').length"), 4)
        self.assertFalse(browser.js("document.querySelector('#nav-more').open"))
        self.assertGreaterEqual(browser.js("document.querySelectorAll('#nav-more [data-view]').length"), 7)
        # Connect wizard reuses the secure token mint and reveals the two-step setup.
        browser.js("document.querySelector('.onboarding [data-action=connect-agent]').click()")
        browser.wait_js("!!document.querySelector('[data-form=new-token][data-connect=agent]')", "connect form")
        self.assertEqual(browser.js("document.querySelector('[data-form=new-token] [name=role]').value"), "agent")
        self.assertEqual(browser.js("document.querySelector('[data-form=new-token] [name=project]').value"), a)
        browser.js("document.querySelector('#field-name').value='Synthetic Agent';"
                   "document.querySelector('[data-form=new-token]').requestSubmit()")
        browser.wait_js("!!document.querySelector('.connect-reveal')&&!!document.querySelector('[data-copy=connect-env-ps]')", "connect reveal")
        ps = browser.js("copyValues.get('connect-env-ps')")
        sh = browser.js("copyValues.get('connect-env-sh')")
        prompt = browser.js("copyValues.get('connect-prompt')")
        token = next(line.split("=", 1)[1] for line in ps.splitlines() if line.startswith("BOARD_TOKEN="))
        self.assertTrue(token.startswith("awb_"))
        self.assertIn("BOARD_PROJECT=" + a, ps)
        self.assertIn("BOARD_URL=" + plain, ps)
        self.assertIn("icacls", ps)
        self.assertIn("chmod 600", sh)
        self.assertIn("BOARD_TOKEN=" + token, sh)
        self.assertNotIn(token, prompt)
        self.assertNotIn("awb_", prompt)
        self.assertIn("boardctl.py skill", prompt)
        self.assertIn("boardctl.py wait-claim --wait-seconds 120", prompt)
        self.assertIn("raw.githubusercontent.com/KareszD/agent-workboard/", prompt)
        browser.js("document.querySelector('[data-copy=connect-prompt]').click()")
        browser.wait_js("window.__testClipboard===copyValues.get('connect-prompt')", "copy prompt")
        browser.js("document.querySelector('.connect-reveal [data-action=close-modal]').click()")
        browser.wait_js("!document.querySelector('#modal').open", "connect modal closed")
        self.assertTrue(browser.js("(()=>{const s=" + json.dumps(token) +
            ";return !document.body.innerText.includes(s)&&!JSON.stringify(localStorage).includes(s)"
            "&&!JSON.stringify(sessionStorage).includes(s)&&!location.href.includes(s)"
            "&&!copyValues.has('connect-env-ps')&&!copyValues.has('connect-env-sh')&&!copyValues.has('connect-prompt')})()"),
            "one-time connection blocks must clear on close")
        # The new connection is visible immediately.
        browser.js("setView('agents')")
        browser.wait_js("state.view==='agents'&&!state.busy&&!!document.querySelector('.agent-connections .connection-row')", "agent connection listed")
        row = browser.js("document.querySelector('.agent-connections .connection-row').innerText")
        self.assertIn("Synthetic Agent", row)
        self.assertIn("Waiting for first task", row)
        self.assertTrue(browser.js("!!document.querySelector('.agent-connections [data-action=revoke-token]')"))
        # Simulate the agent following the pasted prompt.
        task = self.req("POST", f"/projects/{a}/tasks", {"title": "First task from an agent", "kind": "code"},
                        token=self.admin)[1]["task"]["id"]
        lease = self.req("POST", f"/projects/{a}/tasks/{task}/claim", {}, token=token)[1]["lease_id"]
        self.req("POST", f"/projects/{a}/tasks/{task}/submit",
                 {"lease_id": lease, "summary": "Connect flow works end to end.", "evidence": ["Checks passed"]}, token=token)
        browser.js("void refresh({force:true})")
        browser.js("setView('review')")
        browser.wait_js("state.view==='review'&&!!document.querySelector('.review-card')&&!state.busy", "review card")
        browser.wait_js("document.querySelector('.review-card').innerText.includes('Submitted by Synthetic Agent')", "submitter shown")
        card = browser.js("document.querySelector('.review-card').innerText")
        self.assertIn("Connect flow works end to end.", card)
        self.assertIn("Checks passed", card)
        browser.js("document.querySelector('.review-card [data-action=approve]').click()")
        browser.wait_js("document.querySelector('#modal').open&&!!document.querySelector('[data-form=approve]')", "approve modal")
        browser.js("document.querySelector('[data-form=approve] textarea[name=note]').value='Reviewed on site.';"
                   "document.querySelector('[data-form=approve]').requestSubmit()")
        browser.wait_js("!document.querySelector('#modal').open&&!document.querySelector('.review-card')", "approved from site")
        browser.wait_js("!!document.querySelector('.review-history .history-row')", "recent decision listed")
        history = browser.js("document.querySelector('.review-history').innerText")
        self.assertIn("First task from an agent", history)
        self.assertIn("Approved", history)
        # Connected agent is now active, and secondary tools expand on demand.
        browser.js("setView('agents')")
        browser.wait_js("state.view==='agents'&&!state.busy&&!!document.querySelector('.agent-connections .connection-row')", "agents active")
        browser.wait_js("document.querySelector('.agent-connections .connection-row').innerText.includes('Active')", "connection active")
        self.assertTrue(browser.js("!!document.querySelector('.agent-card')"))
        browser.js("setView('settings')")
        browser.wait_js("state.view==='settings'&&!state.busy", "settings view")
        self.assertTrue(browser.js("document.querySelector('#nav-more').open"))
        browser.js("setView('overview')")
        browser.wait_js("state.view==='overview'&&!state.busy", "overview again")
        self.assertFalse(browser.js("document.querySelector('#nav-more').open"))
        self.assertEqual(browser.js("window.__connectErrors.length"), 0)


if __name__ == "__main__":
    if not CHROME.is_file():
        raise SystemExit("Set CHROME_PATH to a local Chrome/Chromium executable")
    suite = unittest.TestSuite([BrowserConnect("test_connect_agent_and_review_on_site")])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(0 if result.wasSuccessful() else 1)
