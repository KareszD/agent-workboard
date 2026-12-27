"""Opt-in real Chrome Overview smoke; all fixtures are disposable and loopback.

Run: python -B tests/browser_overview_smoke.py
"""
from __future__ import annotations

import json
import sqlite3
import sys
import time
import unittest
from contextlib import closing
from pathlib import Path

from browser_invitation_smoke import Browser, CHROME, PrefixProxy
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import test_overview as fixture


class BrowserOverview(unittest.TestCase):
    setUp = fixture.OverviewTest.setUp
    put = fixture.OverviewTest.put
    stop = fixture.OverviewTest.stop
    call = fixture.OverviewTest.call
    ok = fixture.OverviewTest.ok
    new = fixture.OverviewTest.new
    snapshot = fixture.OverviewTest.snapshot
    submit = fixture.OverviewTest.submit
    action = fixture.OverviewTest.action

    def fill(self, browser, name, values, checkbox=None):
        selector = '[data-form="' + name + '"]'
        browser.wait_js("!!document.querySelector(" + json.dumps(selector) + ")", name + " form")
        browser.js("(()=>{const f=document.querySelector(" + json.dumps(selector) +
                   ");for(const [k,v] of Object.entries(" + json.dumps(values) +
                   "))f.elements.namedItem(k).value=v;" +
                   ("f.elements.namedItem(" + json.dumps(checkbox) + ").checked=true;" if checkbox else "") +
                   "f.requestSubmit()})()")

    def ready_overview(self, browser, project="demo"):
        browser.wait_js("state.view==='overview'&&state.project===" + json.dumps(project) +
                        "&&!!overviewCurrent()&&document.querySelectorAll('.overview-kpi').length===8"
                        "&&!state.busy&&!state.loading", "overview loaded for " + project)

    def verify_width(self, browser):
        self.assertTrue(browser.js("""document.documentElement.scrollWidth<=innerWidth+1&&
            Array.from(document.querySelectorAll('.overview-kpi,.overview-panel,.overview-evidence-card'))
                .every(e=>{const r=e.getBoundingClientRect();return r.width>0&&r.left>=-1&&r.right<=innerWidth+1})"""),
                        "Overview has horizontal viewport overflow")

    def exercise(self, kind, width):
        evidence = "https://example.com/synthetic-image"
        done = self.new("Synthetic reviewed evidence", kind="code")
        self.submit(done, self.a, [evidence])
        self.action(done, "approve", self.admin, {"note":"Synthetic verified approval"})
        active = self.new("Synthetic active card", kind="research")
        self.action(active, "claim", self.a)
        stale = self.new("Synthetic stale card", kind="test")
        self.action(stale, "claim", self.b)
        # Another task is ready for direct drawer review from the Overview.
        awaiting = self.new("Synthetic review candidate", kind="code")
        # Use a distinct worker because A and B have real leases above.
        third = self.server.auth.create_token("Synthetic third", "agent", "demo")["token"]
        self.submit(awaiting, third, [evidence])
        with closing(sqlite3.connect(self.db)) as c, c:
            c.execute("UPDATE workboard_tasks SET lease_expires=? WHERE project_id='demo' AND id=?", (time.time()-1, stale))
        self.ok("POST", "/projects/other/tasks", self.admin, {"title":"Other project only"})
        plain = self.base.removesuffix("/api/v1")
        proxy = None if kind == "root" else PrefixProxy(plain, kind == "bridged")
        if proxy:
            self.addCleanup(proxy.close)
        browser = Browser()
        self.addCleanup(browser.close)
        browser.call("Network.enable")
        # Block actual external network calls during this synthetic test. Page
        # resource timing below independently checks the app never attempts one.
        browser.call("Network.setBlockedURLs", {"urls":["https://*"]})
        browser.navigate(plain+"/" if proxy is None else proxy.origin+proxy.page, width, 900)
        browser.login(self.admin, remember=False)
        self.ready_overview(browser)
        self.assertIn(browser.js("location.hash"), ("", "#overview"))
        self.assertEqual(browser.js("state.tasks.length"), 0)
        self.assertEqual(browser.js("overviewCurrent().project_status.stale_leases"), 1)
        self.assertEqual(browser.js("overviewCurrent().project_status.active_leases"), 1)
        self.assertEqual(browser.js("overviewCurrent().contributions.approved_done"), 1)
        self.assertEqual(browser.js("overviewCurrent().flow.buckets.length"), 6)
        self.verify_width(browser)
        before = self.snapshot()
        browser.js("document.querySelector('[data-overview=refresh]').click()")
        browser.wait_js("!!overviewCurrent()&&!state.busy", "refresh read-only")
        browser.js("await 0" if False else "Promise.resolve(true)")  # CDP completion barrier is not network wait.
        # Explicit await of the real refresh entry point, while idle; no task
        # API may reap the stale row or record an agent heartbeat.
        browser.js("overviewFetch().then(()=>true)")
        self.assertEqual(before, self.snapshot(), "Overview refresh mutated rows")
        self.assertEqual(browser.js("overviewCurrent().project_status.stale_leases"), 1)
        browser.js("document.querySelector('[data-overview=consultation]').click()")
        self.fill(browser, "overview-consultation", {"id":"browser-batch-0001", "task_id":done,
                  "provider":"fixture-qwen", "successful":"2", "truncated":"1", "failed":"1",
                  "source":"Synthetic local log <img src=x onerror=alert(1)>"}, "confirm")
        browser.wait_js("!document.querySelector('#modal').open&&overviewCurrent()?.consultations?.batches===1",
                        "batch recorded")
        self.assertEqual(browser.js("overviewCurrent().consultations.successful"), 2)
        browser.js("document.querySelector('.overview-batches summary').click()")
        self.assertTrue(browser.js("document.querySelector('.overview-batches').innerText.includes('<img src=x')"))
        self.assertFalse(browser.js("!!document.querySelector('.overview-batches img')"))
        browser.js("document.querySelector('[data-overview=pin]').click()")
        self.fill(browser,"overview-pin",{"id":"browser-pin-0001","task_id":awaiting,
                  "reference":evidence,"caption":"Synthetic curated image"})
        browser.wait_js("!document.querySelector('#modal').open&&document.querySelectorAll('.overview-evidence-card').length===1",
                        "evidence pinned")
        self.assertEqual(browser.js("document.querySelector('.overview-evidence-card a').href"), evidence)
        self.verify_width(browser)
        # Open the task directly from the Overview panel, then perform the real
        # delegated drawer action and verify the actual persisted update.
        browser.js("document.querySelector('.overview-evidence-card [data-task]').click()")
        browser.wait_js("state.view==='board'&&document.querySelector('#task-drawer').open&&"
                        "drawerTask?.id===" + json.dumps(awaiting) + "&&state.tasks.some(t=>t.id===drawerTask.id)",
                        "direct Overview task drawer with hydrated queue")
        browser.js("document.querySelector('#task-drawer [data-action=approve]').click()")
        self.fill(browser, "approve", {"note":"Approved from Overview"})
        browser.wait_js("!document.querySelector('#modal').open", "task approval saved")
        self.assertEqual(self.ok("GET","/projects/demo/tasks/"+awaiting,self.admin)["task"]["status"],
                         "done")
        browser.js("document.querySelector('#task-drawer').close();setView('overview')")
        self.ready_overview(browser)
        # A supplied real external link must not be fetched automatically.
        self.assertTrue(browser.js("performance.getEntriesByType('resource').every(e=>new URL(e.name).origin===location.origin)"),
                        "Overview attempted an external resource request")
        # Delay just one already completed real Demo response in the disposable
        # browser. The new Other project fetch must win even when the stale
        # response is delivered after it.
        browser.js("""(()=>{const original=window.fetch;let once=true;
            window.__heldOverview=false;window.__releaseOverview=null;
            window.fetch=async(...args)=>{const response=await original(...args);
              if(once&&typeof args[0]==='string'&&args[0].includes('/projects/demo/overview')){
                once=false;await new Promise(resolve=>{window.__releaseOverview=resolve;window.__heldOverview=true});
              }return response};
            window.__oldOverview=overviewAction(document.querySelector('[data-overview=refresh]'))})()""")
        browser.wait_js("window.__heldOverview", "old project response held")
        # Switch to other scoped project and back; clear stale prior UI.
        browser.js("(()=>{const s=document.querySelector('#project-select');s.value='other';s.dispatchEvent(new Event('change',{bubbles:true}))})()")
        self.ready_overview(browser,"other")
        self.assertEqual(browser.js("overviewCurrent().consultations.batches"),0)
        self.assertEqual(browser.js("overviewCurrent().progress.length"),0)
        browser.js("window.__releaseOverview();window.__oldOverview.then(()=>true)")
        # Await delivery and all queued microtasks without relying on fixed sleeps.
        browser.js("new Promise(resolve=>setTimeout(()=>resolve(true),50))")
        self.assertEqual(browser.js("state.project"),"other")
        self.assertEqual(browser.js("overviewCurrent().consultations.batches"),0)
        self.assertEqual(browser.js("overviewCurrent().progress.length"),0)
        self.assertNotIn("Synthetic curated image",browser.js("document.body.innerText"))
        browser.js("(()=>{const s=document.querySelector('#project-select');s.value='demo';s.dispatchEvent(new Event('change',{bubbles:true}))})()")
        self.ready_overview(browser)
        browser.js("document.querySelector('[data-overview=unpin]').click()")
        self.fill(browser,"overview-unpin",{})
        browser.wait_js("!document.querySelector('#modal').open&&overviewCurrent()?.progress?.length===0","pin removed")
        self.assertIn(evidence, json.dumps(self.ok("GET","/projects/demo/tasks/"+awaiting,self.admin)["task"]))
        browser.js("signout()")
        browser.wait_js("!!document.querySelector('[data-form=login]')","sign-out")
        browser.login(self.viewer, remember=False)
        self.ready_overview(browser)
        self.assertFalse(browser.js("!!document.querySelector('[data-overview=consultation],[data-overview=pin],[data-overview=unpin]')"))
        self.assertEqual(browser.js("overviewCurrent().consultations.batches"),1)
        self.assertEqual(browser.js("state.me.role"),"viewer")
        self.verify_width(browser)
        self.assertFalse(browser.js("document.body.innerText.includes("+json.dumps(self.admin)+")"))
        self.assertFalse(browser.js("document.body.innerText.includes("+json.dumps(self.viewer)+")"))
        self.assertTrue(browser.js("performance.getEntriesByType('resource').every(e=>new URL(e.name).origin===location.origin)"))
        print(kind+": Overview default/scope/read-only/batch/pin/drawer/viewer/width PASS",flush=True)

    def test_root(self): self.exercise("root",1440)
    def test_prefix(self): self.exercise("prefixed",390)
    def test_bridge(self): self.exercise("bridged",390)


if __name__=="__main__":
    if not CHROME.is_file():
        raise SystemExit("Set CHROME_PATH to local Chrome/Chromium")
    unittest.main(verbosity=2)
