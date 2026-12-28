"""Real Chrome operator entrypoint. Local synthetic boards, no model/providers."""
from pathlib import Path
import sys
import time
import unittest
from contextlib import closing
import sqlite3
from browser_invitation_smoke import Browser, PrefixProxy, CHROME
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import test_mission as fixture


class BrowserMission(unittest.TestCase):
    setUp=fixture.MissionTests.setUp
    stop=fixture.MissionTests.stop
    put=fixture.MissionTests.put
    call=fixture.MissionTests.call
    ok=fixture.MissionTests.ok
    new=fixture.MissionTests.new
    action=fixture.MissionTests.action
    setup_claim=fixture.MissionTests.setup_claim

    def exercise(self,mode,width):
        # Two measured actors (same exact backend snapshot as Mission), one
        # priced zero and one entirely unreported. The latter must not show zero.
        measured=self.new("Measured actor A")
        lease=self.action(measured,"claim",self.a)["lease_id"]
        self.ok("POST","/projects/demo/oversight/usage/"+measured,self.a,{
            "report_id":"browser-synthetic-a", "lease_id":lease, "provider":"local",
            "model_tier":"basic", "input_tokens":8, "output_tokens":2, "reported_usd_micros":0})
        self.action(measured,"submit",self.a,{"lease_id":lease,"summary":"Measured synthetic result"})
        self.action(measured,"approve",self.admin,{})
        missing=self.new("Unreported actor B")
        b_lease=self.action(missing,"claim",self.b)["lease_id"]
        self.action(missing,"submit",self.b,{"lease_id":b_lease,"summary":"Unreported synthetic result"})
        snap=self.ok("GET","/projects/demo/overview/live",self.viewer)
        key_a=next(w["key"] for w in snap["workers"] if w["label"]=="A")
        key_b=next(w["key"] for w in snap["workers"] if w["label"]=="B")
        tid,path,body=self.setup_claim()
        plain=self.base.removesuffix("/api/v1")
        proxy=PrefixProxy(plain,mode=="bridge") if mode!="root" else None
        if proxy:self.addCleanup(proxy.close)
        b=Browser();self.addCleanup(b.close)
        b.call("Network.enable");b.call("Network.setBlockedURLs",{"urls":["https://*"]})
        b.navigate(plain+"/" if not proxy else proxy.origin+proxy.page,width,850)
        b.login(self.viewer,remember=False)
        b.wait_js("!!document.querySelector('[data-view-link=mission]')&&!state.busy","overview to mission")
        b.js("document.querySelector('[data-view-link=mission]').click()")
        b.wait_js("document.querySelector('#mc-metrics')?.textContent.includes('Reported input')","metrics loaded")
        # Zero is a reported price, and actor B without a report stays unknown.
        b.wait_js("document.querySelectorAll('#mc-actor-rows [data-actor-key]').length===2","actor breakdown loaded")
        a_card="document.querySelector('[data-actor-key=\""+key_a+"\"]')"
        b_card="document.querySelector('[data-actor-key=\""+key_b+"\"]')"
        a_text=b.js(a_card+".textContent");b_text=b.js(b_card+".textContent")
        self.assertIn("1 / 1 / 0",a_text);self.assertIn("8 / 2",a_text);self.assertIn("$0.0000",a_text)
        self.assertIn("0 / 1",b_text);self.assertIn("Not reported",b_text)
        self.assertNotIn(lease,a_text);self.assertNotIn(b_lease,b_text)
        self.assertTrue(b.js("document.documentElement.scrollWidth<=innerWidth+1"))
        b.js("document.querySelector('[data-mc=metrics]').click()")
        self.assertTrue(b.js("document.activeElement.id==='mc-actor-metrics'"))
        b.js("document.querySelector('#mc-pause').click()")
        b.wait_js("missionSession?.paused&&!missionSession.running","paused metric filter")
        b.js(a_card+".querySelector('[data-mc=actor]').click()")
        self.assertEqual(b.js("document.querySelector('#mc-actor').value"),key_a)
        self.assertEqual(b.js(a_card+".querySelector('[data-mc=actor]').getAttribute('aria-pressed')"),"true")
        self.assertTrue(b.js("[...document.querySelectorAll('#mc-rows li')].every(e=>e.textContent.includes(' A')||e.classList.contains('muted'))"))
        b.js(a_card+".querySelector('[data-mc=actor]').click()")
        self.assertEqual(b.js("document.querySelector('#mc-actor').value"),"")
        b.js("document.querySelector('#mc-pause').click()")
        self.ok("POST",path,self.a,body)
        b.wait_js("document.querySelector('#mc-rows').textContent.includes('test passed')","hook arrived with no refresh")
        b.js("const g=document.querySelector('#mc-group');g.value='execution';g.dispatchEvent(new Event('change',{bubbles:true}))")
        self.assertNotIn("Claimed task",b.js("document.querySelector('#mc-rows').textContent"))
        b.js("document.querySelector('#mc-pause').click()")
        b.wait_js("document.querySelector('#mc-state').textContent==='Paused'","pause")
        self.action(tid,"submit",self.a,{"lease_id":body["lease_id"],"summary":"Example","evidence":[]})
        submitted_row="[...document.querySelectorAll('#mc-rows li')].some(e=>e.querySelector('[data-task=\""+tid+"\"]')&&e.textContent.includes('Submitted for review'))"
        self.assertFalse(b.js(submitted_row))
        # Make the existing metric interval due before resuming; actual HTTP
        # snapshot is fetched and must contain the newly submitted attempt.
        b.js("missionSession.metricsAt=Date.now()-61000;document.querySelector('#mc-pause').click();const g2=document.querySelector('#mc-group');g2.value='all';g2.dispatchEvent(new Event('change',{bubbles:true}))")
        b.wait_js(submitted_row,"resume catches up on the newly submitted task")
        b.wait_js(a_card+"?.textContent.includes('2 / 1 / 0')","new actual per-actor submission observed from same live snapshot")
        self.assertTrue(b.js("document.documentElement.scrollWidth<=innerWidth+1"))
        b.js("document.querySelector('#mc-rows [data-task]').click()")
        b.wait_js("document.querySelector('#task-drawer').open","task drilldown")
        b.js("document.querySelector('#task-drawer').close();document.querySelector('[data-view-link=overview]').click()")
        b.wait_js("!missionSession&&!!overviewCurrent()","leave mission without listener")
        # Client abort does not compel immediate server cancellation. Wake the
        # old condition in this disposable board, then let its worker exit.
        self.new('Synthetic teardown wake');deadline=time.monotonic()+12
        while self.server.agent_waiters and time.monotonic()<deadline:time.sleep(.05)
        self.assertFalse(self.server.agent_waiters)
        self.assertTrue(b.js("performance.getEntriesByType('resource').every(e=>new URL(e.name).origin===location.origin)"))
        print(mode+": actual hook arrival, usage unknown, filter, pause, resume, task drilldown, visibility scope, width: PASS",flush=True)
    def test_scoped_visibility_history_pause_and_lock_resume(self):
        tid,path,body=self.setup_claim()
        with closing(sqlite3.connect(self.db)) as c,c:
            c.executemany("INSERT INTO workboard_events(project_id,task_id,type,actor_id,actor,at,details) VALUES('demo',?,'checkpoint','fixture','Fixture history','2026-03-22T13:00:00Z','{}')",[(tid,)]*90)
        b=Browser();self.addCleanup(b.close)
        b.navigate(self.base.removesuffix("/api/v1")+"/")
        b.login(self.admin,remember=False)
        b.wait_js("!!document.querySelector('[data-view-link=mission]')&&!state.busy","overview scope")
        b.js("document.querySelector('[data-view-link=mission]').click()")
        b.wait_js("missionSession?.loaded&&missionSession.before>0","paged mission")
        b.js("document.querySelector('#mc-older').click()")
        b.wait_js("missionSession?.paused&&missionSession.history.length>0","browse stable history")
        b.js("const filt=document.querySelector('#mc-group');filt.value='work';filt.dispatchEvent(new Event('change',{bubbles:true}));window.savedHistory=missionSession.history.map(e=>e.id).join(',');window.priorScope=missionSession.scope")
        page=b.call("Target.getTargetInfo")["targetInfo"]["targetId"]
        other=b.call("Target.createTarget",{"url":"about:blank","background":False})["targetId"]
        b.call("Target.activateTarget",{"targetId":other})
        b.wait_js("document.hidden&&missionSession?.suspended&&!missionSession.running","real background stops network loop")
        b.call("Target.activateTarget",{"targetId":page})
        b.wait_js("!document.hidden&&!state.busy&&missionSession?.paused&&!missionSession.suspended&&missionSession.group==='work'&&missionSession.history.map(e=>e.id).join(',')===window.savedHistory&&!missionSession.running&&!missionSession.timer","restore manual pause, history and filters")
        b.call("Target.closeTarget",{"targetId":other})
        b.js("document.querySelector('#mc-pause').click()")
        b.wait_js("missionSession.running&&!missionSession.paused","resumed watch")
        # A controlled browser-side maintenance transition, without altering a
        # real install or swapping the actual HTTP service. Real event wakes poll.
        b.js("state.updateSubmitting=true")
        self.new("Synthetic maintenance transition")
        b.wait_js("!missionSession.running&&missionSession.timer==null","temporary update lock suspended the loop")
        b.js("state.updateSubmitting=false;void refreshSupplement()")
        self.ok("POST",path,self.a,body)
        b.wait_js("missionSession?.rows.some(e=>e.type==='execution_reported')&&!missionSession.paused","refresh after maintenance recovered live stream")
        b.js("const proj=document.querySelector('#project-select');proj.value='other';proj.dispatchEvent(new Event('change',{bubbles:true}))")
        b.wait_js("missionSession?.scope.project==='other'&&missionSession.loaded&&!missionSession.history.length&&!missionSession.actor&&missionSession.group==='all'&&!document.querySelector('#mc-rows').textContent.includes('Fixture history')","new project does not inherit private data or filters")
        b.js("signout()")
        b.wait_js("!missionSession&&!!document.querySelector('[data-form=login]')","sign-out clears all mission state")
        self.new("End demo wait")
        self.ok("POST","/projects/other/tasks",self.admin,{"title":"End other wait"})
        deadline=time.monotonic()+12
        while self.server.agent_waiters and time.monotonic()<deadline:time.sleep(.05)
        self.assertFalse(self.server.agent_waiters)

    def test_mobile_bridge(self):self.exercise("bridge",390)
    def test_root(self):self.exercise("root",1400)
    def test_mobile_prefix(self):self.exercise("prefix",390)

if __name__=="__main__":
    if not CHROME.is_file():raise SystemExit("Set CHROME_PATH")
    unittest.main(verbosity=2)
