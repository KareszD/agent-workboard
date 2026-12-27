"""Opt-in real Chrome smoke for the daily-loop redesign.

Uses a disposable server, synthetic project and temporary browser profile only.
Run: python -B tests/browser_unslop_smoke.py
"""
from __future__ import annotations

import json
import tempfile
import unittest

from browser_invitation_smoke import Browser, CHROME
from test_invitation import InvitationContract


class BrowserUnslop(InvitationContract):
    def switch_project(self, browser, project):
        browser.js("(()=>{const s=document.querySelector('#project-select');s.value="
                   + json.dumps(project) + ";s.dispatchEvent(new Event('change',{bubbles:true}))})()")
        browser.wait_js("state.project===" + json.dumps(project) + "&&!state.busy&&!state.loading",
                        "project selected")

    def test_daily_loop_review_palette_timeline_and_mobile_nav(self):
        a, b = self.projects
        worker = self.server.provision("synthetic-worker", "agent", a)["token"]

        # One submitted task and one approved task so the queue, review inbox,
        # timeline and totals all have real recorded evidence.
        created = self.req("POST", f"/projects/{a}/tasks",
                           {"title": "Ship the onboarding guide", "kind": "docs",
                            "priority": "P1", "feature": "Documentation"}, token=self.admin)[1]["task"]["id"]
        lease = self.req("POST", f"/projects/{a}/tasks/{created}/claim", {}, token=worker)[1]["lease_id"]
        self.req("POST", f"/projects/{a}/tasks/{created}/submit",
                 {"lease_id": lease, "summary": "Guide and walkthrough are verified.",
                  "evidence": ["readme walkthrough passed", "screenshot updated"]}, token=worker)

        plain = self.server.base.removesuffix("/api/v1")
        profile = tempfile.TemporaryDirectory(prefix="workboard-unslop-profile-")
        self.addCleanup(profile.cleanup)
        browser = Browser(profile=profile.name)
        self.addCleanup(browser.close)
        browser.call("Page.addScriptToEvaluateOnNewDocument", {"source": (
            "window.__unslopErrors=[];"
            "window.addEventListener('error',e=>window.__unslopErrors.push(String(e.message)));"
            "window.addEventListener('unhandledrejection',e=>window.__unslopErrors.push(String(e.reason)));"
        )})
        browser.navigate(plain + "/", 1440, 1000)
        browser.login(self.admin, remember=False)
        self.switch_project(browser, a)

        # Overview opens with what needs a person and consistent totals.
        browser.js("setView('overview')")
        browser.wait_js("state.view==='overview'&&!state.busy&&!!overviewCurrent()"
                        "&&document.querySelectorAll('.overview-kpi').length===8", "overview loaded")
        browser.wait_js("!!document.querySelector('.overview-attention')"
                        "&&document.querySelector('.overview-attention').innerText.includes('Ship the onboarding guide')",
                        "attention lists the waiting submission")
        # Command palette works from Overview too: it loads the queue lazily and
        # opens the matched task through the Work queue.
        browser.js("document.dispatchEvent(new KeyboardEvent('keydown',{key:'k',ctrlKey:true,bubbles:true}))")
        browser.wait_js("document.querySelector('#palette').open", "palette opened from overview")
        browser.js("(()=>{const i=document.querySelector('#palette-input');i.value='onboarding';"
                   "i.dispatchEvent(new Event('input',{bubbles:true}))})()")
        browser.wait_js("Array.from(document.querySelectorAll('.palette-option')).some(e=>e.innerText.includes('Ship the onboarding guide'))",
                        "palette loaded tasks from overview")
        browser.js("document.querySelector('#palette-input').dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true}))")
        browser.wait_js("!document.querySelector('#palette').open&&state.view==='board'&&document.querySelector('#task-drawer').open"
                        "&&drawerTask?.id===" + json.dumps(created), "palette opens task from overview")
        browser.js("document.querySelector('#task-drawer').close()")
        browser.js("setView('board')")
        browser.wait_js("state.view==='board'&&!state.busy&&document.querySelectorAll('.stat').length===5", "queue loaded")
        self.assertEqual(browser.js("document.querySelector('#review-count').textContent"), "1")
        self.assertEqual(browser.js("document.querySelector('#nav-count').textContent"), "")

        # Review inbox renders evidence, submitter and inline decision buttons.
        browser.js("setView('review')")
        browser.wait_js("state.view==='review'&&!!document.querySelector('.review-card')&&!state.busy", "review loaded")
        browser.wait_js("document.querySelector('.review-card').innerText.includes('Guide and walkthrough are verified.')",
                        "review evidence loaded")
        card = browser.js("document.querySelector('.review-card').innerText")
        self.assertIn("Submitted by synthetic-worker", card)
        self.assertNotIn("Unassigned", card)
        self.assertIn("readme walkthrough passed", card)
        self.assertTrue(browser.js("!!document.querySelector('.review-card [data-action=approve]')"
                                   "&&!!document.querySelector('.review-card [data-action=rework]')"))

        # The task drawer puts the decision above the brief and loads its timeline.
        browser.js("document.querySelector('.review-card [data-task]').click()")
        browser.wait_js("document.querySelector('#task-drawer').open&&drawerTask?.id===" + json.dumps(created)
                        + "&&!!document.querySelector('#task-activity .timeline li')", "drawer timeline")
        self.assertTrue(browser.js("(()=>{const d=document.querySelector('#drawer-body');"
                                   "const ev=Array.from(d.querySelectorAll('h3')).find(h=>/Review evidence/i.test(h.textContent));"
                                   "const br=Array.from(d.querySelectorAll('h3')).find(h=>/Brief/.test(h.textContent));"
                                   "return !!(ev&&br&&(ev.compareDocumentPosition(br)&Node.DOCUMENT_POSITION_FOLLOWING))})()"))
        self.assertGreaterEqual(browser.js("document.querySelectorAll('#task-activity .timeline li').length"), 3)
        # Posting a note clears the form; reopening the task must not restore the
        # sent text as a draft and invite a duplicate.
        browser.js("document.querySelector('#drawer-body details.add-note summary').click()")
        browser.wait_js("!!document.querySelector('#drawer-body details.add-note[open] textarea[name=body]')", "note form open")
        browser.js("(()=>{const t=document.querySelector('#drawer-body textarea[name=body]');t.value='Smoke note: checked evidence.';"
                   "document.querySelector('#drawer-body form[data-form=comment]').requestSubmit()})()")
        browser.wait_js("Array.from(document.querySelectorAll('#drawer-body .note')).some(n=>n.innerText.includes('Smoke note: checked evidence.'))",
                        "note saved and displayed")
        self.assertEqual(browser.js("document.querySelector('#drawer-body textarea[name=body]')?.value||''"), "")
        notes = [n["body"] for n in self.req("GET", f"/projects/{a}/tasks/{created}", token=self.admin)[1]["task"]["notes"]]
        self.assertEqual(notes.count("Smoke note: checked evidence."), 1)
        browser.js("document.querySelector('#task-drawer').close()")

        # Command palette: keyboard activation, page jump and task opening.
        browser.js("document.dispatchEvent(new KeyboardEvent('keydown',{key:'k',ctrlKey:true,bubbles:true}))")
        browser.wait_js("document.querySelector('#palette').open&&document.activeElement.id==='palette-input'", "palette open")
        browser.js("(()=>{const i=document.querySelector('#palette-input');i.value='work queue';"
                   "i.dispatchEvent(new Event('input',{bubbles:true}));"
                   "i.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true}))})()")
        browser.wait_js("!document.querySelector('#palette').open&&state.view==='board'", "palette page jump")
        browser.js("document.querySelector('#open-palette').click()")
        browser.wait_js("document.querySelector('#palette').open", "palette reopened")
        browser.js("(()=>{const i=document.querySelector('#palette-input');i.value='onboarding';"
                   "i.dispatchEvent(new Event('input',{bubbles:true}))})()")
        browser.wait_js("Array.from(document.querySelectorAll('.palette-option')).some(e=>e.innerText.includes('Ship the onboarding guide'))",
                        "palette task result")
        browser.js("document.querySelector('#palette-input').dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',bubbles:true}))")
        browser.wait_js("!document.querySelector('#palette').open&&document.querySelector('#task-drawer').open"
                        "&&drawerTask?.id===" + json.dumps(created), "palette opens task")
        browser.js("document.querySelector('#task-drawer').close()")

        # Back/Forward move between views; slash focuses the queue search.
        browser.js("setView('review');setView('board')")
        browser.wait_js("state.view==='board'", "route to board")
        browser.js("history.back()")
        browser.wait_js("state.view==='review'", "history back")
        browser.js("history.forward()")
        browser.wait_js("state.view==='board'&&!state.busy", "history forward")
        browser.js("document.body.focus();document.dispatchEvent(new KeyboardEvent('keydown',{key:'/',bubbles:true}))")
        browser.wait_js("document.activeElement?.id==='task-search'", "slash focuses queue search")

        # Inline approval from the review inbox persists and empties the inbox.
        browser.js("setView('review')")
        browser.wait_js("state.view==='review'&&!!document.querySelector('.review-card [data-action=approve]')", "review action")
        browser.js("document.querySelector('.review-card [data-action=approve]').click()")
        browser.wait_js("document.querySelector('#modal').open&&!!document.querySelector('[data-form=approve]')", "approve modal")
        browser.js("document.querySelector('[data-form=approve] textarea[name=note]').value='Verified in the review smoke.';"
                   "document.querySelector('[data-form=approve]').requestSubmit()")
        browser.wait_js("!document.querySelector('#modal').open", "approve saved")
        browser.wait_js("state.tasks.every(t=>t.id!==" + json.dumps(created) + "||t.status==='done')", "task done in state")
        self.assertEqual(self.req("GET", f"/projects/{a}/tasks/{created}", token=self.admin)[1]["task"]["status"], "done")
        browser.js("setView('review')")
        browser.wait_js("state.view==='review'&&!document.querySelector('.review-card')&&!state.busy", "inbox emptied")

        # Theme choice persists across a reload.
        before_theme = browser.js("document.documentElement.dataset.theme")
        browser.js("document.querySelector('#theme').click()")
        after_theme = browser.js("document.documentElement.dataset.theme")
        self.assertNotEqual(before_theme, after_theme)
        self.assertEqual(browser.js("localStorage.getItem('workboard.theme')"), after_theme)
        browser.close()

        # The untouched empty project shows the first-run checklist.
        browser = Browser(profile=profile.name)
        self.addCleanup(browser.close)
        browser.call("Page.addScriptToEvaluateOnNewDocument", {"source": (
            "window.__unslopErrors=[];"
            "window.addEventListener('error',e=>window.__unslopErrors.push(String(e.message)));"
            "window.addEventListener('unhandledrejection',e=>window.__unslopErrors.push(String(e.reason)));"
        )})
        browser.navigate(plain + "/", 1440, 1000)
        browser.login(self.admin, remember=False)
        self.switch_project(browser, b)
        browser.js("setView('overview')")
        browser.wait_js("state.project===" + json.dumps(b) + "&&state.view==='overview'&&!state.busy"
                        "&&!!overviewCurrent()&&!!document.querySelector('.onboarding')", "empty onboarding")
        text = browser.js("document.querySelector('.onboarding').innerText")
        self.assertIn("Get to your first approved result", text)
        self.assertIn("0 of 3 steps done", text)
        self.assertEqual(browser.js("document.documentElement.dataset.theme"), after_theme)

        # Mobile: bottom tab bar, More sheet navigation, no page overflow.
        browser.call("Emulation.setDeviceMetricsOverride", {"width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": True})
        browser.js("setView('overview')")
        browser.wait_js("state.view==='overview'&&!state.busy", "mobile overview")
        browser.wait_js("getComputedStyle(document.querySelector('#tabbar')).display!=='none'", "mobile tab bar")
        self.assertTrue(browser.js("document.documentElement.scrollWidth<=innerWidth+1"))
        browser.js("document.querySelector('#tab-more').click()")
        browser.wait_js("document.querySelector('#nav-sheet').open", "more sheet")
        self.assertGreaterEqual(browser.js("document.querySelectorAll('#nav-sheet [data-nav]').length"), 10)
        browser.js("document.querySelector('#nav-sheet [data-nav=settings]').click()")
        browser.wait_js("state.view==='settings'&&!document.querySelector('#nav-sheet').open", "sheet navigation")
        self.assertTrue(browser.js("document.documentElement.scrollWidth<=innerWidth+1"))
        self.assertEqual(browser.js("window.__unslopErrors.length"), 0)


if __name__ == "__main__":
    if not CHROME.is_file():
        raise SystemExit("Set CHROME_PATH to a local Chrome/Chromium executable")
    suite = unittest.TestSuite([BrowserUnslop("test_daily_loop_review_palette_timeline_and_mobile_nav")])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(0 if result.wasSuccessful() else 1)
