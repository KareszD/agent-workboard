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

    def test_compact_evidence_and_contribution_mix(self):
        # Actual scoped API writes against the synthetic loopback fixture only.
        links=[f"https://example.com/evidence/{i}" for i in range(6)]
        done=self.new("Synthetic implementation",kind="code")
        self.submit(done,self.a,links)
        self.action(done,"approve",self.admin)
        research=self.new("Synthetic research",kind="research")
        self.submit(research,self.a)
        self.action(research,"approve",self.admin)
        review=self.new("Synthetic verified test",kind="test")
        self.submit(review,self.b)
        self.action(review,"approve",self.admin)
        for i,url in enumerate(links):
            self.ok("POST","/projects/demo/overview/progress",self.admin,
                    {"id":f"overview-pin-{i:04d}","task_id":done,"kind":"link",
                     "reference":url,"caption":f"Synthetic evidence {i}"})
        with closing(sqlite3.connect(self.db)) as c,c:
            c.execute("CREATE TABLE legacy_attachments(project_id TEXT,id INTEGER,task_id TEXT,mime TEXT)")
            c.executemany("INSERT INTO legacy_attachments VALUES(?,?,?,?)",[
                ("demo",123,done,"image/png"),("demo",124,done,"image/png")])
        self.ok("POST","/projects/demo/overview/progress",self.admin,
                {"id":"overview-pin-attachment","task_id":done,"kind":"attachment",
                 "reference":"legacy-123","caption":"Synthetic private attachment"})
        self.ok("POST","/projects/other/tasks",self.admin,{"title":"Other project only"})
        browser=Browser()
        self.addCleanup(browser.close)
        browser.call("Network.enable")
        browser.call("Network.setBlockedURLs",{"urls":["https://*"]})
        browser.navigate(self.base.removesuffix("/api/v1")+"/",1440,900)
        browser.login(self.admin,remember=False)
        self.ready_overview(browser)
        self.assertEqual(browser.js("overviewCurrent().progress.length"),7)
        self.assertEqual(browser.js("overviewCurrent().suggested_images.length"),1)

        # The compact stacked bars use recorded categories and the same scale
        # across displayed actors, not a row-normalized productivity score.
        mixes=browser.js("""(()=>{const actors=overviewCurrent().contributions.actors;
            return {actors, charts:[...document.querySelectorAll('.overview-actor-mix')].map(e=>({
              aria:e.getAttribute('aria-label'),max:e.viewBox.baseVal.width,
              segments:[...e.querySelectorAll('rect:not(.overview-mix-track)')].map(r=>({
                category:r.getAttribute('class').replace('overview-mix-',''),
                x:Number(r.getAttribute('x')),width:Number(r.getAttribute('width'))}))
            }))}})()""")
        self.assertEqual(len(mixes["actors"]),len(mixes["charts"]))
        high=max(1,*(a["submitted_cards"] for a in mixes["actors"]))
        for actor,chart in zip(mixes["actors"],mixes["charts"]):
            self.assertEqual(chart["max"],high)
            offset=0
            for key,label in (("implementation","Implementation"),("review","Review / test"),
                              ("research","Research"),("other","Other"),("unknown","Unknown")):
                n=actor["categories"].get(key,0)
                self.assertIn(f"{label} {n}",chart["aria"])
                segment=next((x for x in chart["segments"] if x["category"]==key),None)
                if n:
                    self.assertEqual(segment,{"category":key,"x":offset,"width":n})
                    offset+=n
                else:self.assertIsNone(segment)
            self.assertEqual(offset,actor["submitted_cards"])

        def grid():
            return browser.js("""(()=>{const e=document.querySelector('#overview-pinned-evidence');
                return {columns:getComputedStyle(e).gridTemplateColumns.split(' ').length,
                  widths:[...e.children].map(c=>c.getBoundingClientRect().width),
                  captions:[...e.querySelectorAll('.overview-evidence-body strong')].map(c=>c.textContent),
                  expanded:document.querySelector('[data-overview=toggle-pins]').getAttribute('aria-expanded')}
            })()""")
        def key_toggle(command, key="Enter", code="Enter", vk=13):
            browser.js(f"document.querySelector('[data-overview={command}]').focus()")
            for typ in ("keyDown","keyUp"):
                event={"type":typ,"key":key,"code":code,
                       "windowsVirtualKeyCode":vk,"nativeVirtualKeyCode":vk}
                if typ=="keyDown":
                    event["text"]="\r" if key=="Enter" else " "
                    event["unmodifiedText"]=event["text"]
                browser.call("Input.dispatchKeyEvent",event)
            browser.wait_js(f"document.activeElement?.dataset.overview==='{command}'","disclosure focus retained")

        before=self.snapshot()
        for width,columns in ((1440,4),(1024,2),(390,1)):
            browser.call("Emulation.setDeviceMetricsOverride",{"width":width,"height":900,
                                                               "deviceScaleFactor":1,"mobile":width<600})
            browser.wait_js(f"innerWidth==={width}","responsive viewport")
            collapsed=grid()
            self.assertEqual(collapsed["columns"],columns)
            self.assertEqual(collapsed["expanded"],"false")
            self.assertEqual(len(collapsed["widths"]),4)
            self.assertEqual(collapsed["captions"],browser.js("overviewCurrent().progress.slice(0,4).map(x=>x.caption)"))
            key_toggle("toggle-pins")
            browser.wait_js("document.querySelectorAll('#overview-pinned-evidence .overview-evidence-card').length===7","all pins")
            expanded=grid()
            self.assertEqual(expanded["columns"],columns)
            self.assertEqual(expanded["expanded"],"true")
            self.assertEqual(len(expanded["widths"]),7)
            self.assertEqual(expanded["captions"],browser.js("overviewCurrent().progress.map(x=>x.caption)"))
            for index,w in enumerate(expanded["widths"]):
                self.assertAlmostEqual(w,collapsed["widths"][index%columns],delta=1)
            self.assertEqual(browser.js("document.querySelector('[data-overview=toggle-pins]').getAttribute('aria-controls')"),
                             "overview-pinned-evidence")
            self.assertTrue(browser.js("""(()=>{const card=document.querySelector('[data-overview-media="legacy-123"]');
                return card.querySelector('.overview-media-preview:empty')!==null&&
                       getComputedStyle(card.querySelector('.overview-media-preview')).display==='none'&&
                       card.querySelector('.overview-media-note').innerText==='Preview not available'&&
                       getComputedStyle(card.querySelector('.overview-media-note')).display!=='none'&&
                       !card.querySelector('img')})()"""))
            self.verify_width(browser)
            key_toggle("toggle-pins"," ","Space",32)
            browser.wait_js("document.querySelectorAll('#overview-pinned-evidence .overview-evidence-card').length===4","latest four pins")
        self.assertTrue(browser.js("document.querySelector('#overview-historical-evidence').hidden"))
        key_toggle("toggle-suggestions")
        browser.wait_js("document.querySelectorAll('#overview-historical-evidence .overview-evidence-card').length===1","historical suggestion")
        self.assertTrue(browser.js("!!document.querySelector('#overview-historical-evidence [data-overview=pin-suggestion]')"))
        self.assertEqual(before,self.snapshot(),"disclosure must not write database state")

        # Disclosure state survives refresh within the same scope, but not a
        # project/account switch. No attachment byte or external fetch added.
        key_toggle("toggle-pins")
        browser.js("document.querySelector('[data-overview=refresh]').click()")
        browser.wait_js("!state.busy&&document.querySelectorAll('#overview-pinned-evidence .overview-evidence-card').length===7","same-scope expansion")
        browser.js("""(()=>{const s=document.querySelector('#project-select');s.value='other';
            s.dispatchEvent(new Event('change',{bubbles:true}))})()""")
        self.ready_overview(browser,"other")
        self.assertFalse(browser.js("!!document.querySelector('.overview-evidence-card,[data-overview=toggle-pins]')"))
        browser.js("""(()=>{const s=document.querySelector('#project-select');s.value='demo';
            s.dispatchEvent(new Event('change',{bubbles:true}))})()""")
        self.ready_overview(browser)
        self.assertEqual(grid()["expanded"],"false")
        self.assertEqual(len(grid()["widths"]),4)
        self.assertTrue(browser.js("document.querySelector('#overview-historical-evidence').hidden"))
        browser.js("signout()")
        browser.wait_js("!!document.querySelector('[data-form=login]')","sign-out")
        self.assertFalse(browser.js("!!document.querySelector('.overview-evidence-card,.overview-actor-mix')"))
        browser.login(self.viewer,remember=False)
        self.ready_overview(browser)
        self.assertEqual(len(grid()["widths"]),4)
        key_toggle("toggle-pins")
        browser.wait_js("document.querySelectorAll('#overview-pinned-evidence .overview-evidence-card').length===7","viewer may expand")
        self.assertFalse(browser.js("!!document.querySelector('[data-overview=unpin],[data-overview=pin-suggestion]')"))
        self.assertTrue(browser.js("performance.getEntriesByType('resource').every(e=>new URL(e.name).origin===location.origin)"))
        self.verify_width(browser)
    def test_root(self): self.exercise("root",1440)
    def test_prefix(self): self.exercise("prefixed",390)
    def test_bridge(self): self.exercise("bridged",390)


if __name__=="__main__":
    if not CHROME.is_file():
        raise SystemExit("Set CHROME_PATH to local Chrome/Chromium")
    unittest.main(verbosity=2)
