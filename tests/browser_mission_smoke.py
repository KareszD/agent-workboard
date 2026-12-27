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
        self.assertIn("Not reported",b.js("document.querySelector('#mc-metrics').textContent"))
        self.ok("POST",path,self.a,body)
        b.wait_js("document.querySelector('#mc-rows').textContent.includes('test passed')","hook arrived with no refresh")
        b.js("const g=document.querySelector('#mc-group');g.value='execution';g.dispatchEvent(new Event('change',{bubbles:true}))")
        self.assertNotIn("Claimed task",b.js("document.querySelector('#mc-rows').textContent"))
        b.js("document.querySelector('#mc-pause').click()")
        b.wait_js("document.querySelector('#mc-state').textContent==='Paused'","pause")
        self.action(tid,"submit",self.a,{"lease_id":body["lease_id"],"summary":"Example","evidence":[]})
        self.assertNotIn("Submitted for review",b.js("document.querySelector('#mc-rows').textContent"))
        b.js("document.querySelector('#mc-pause').click();const g2=document.querySelector('#mc-group');g2.value='all';g2.dispatchEvent(new Event('change',{bubbles:true}))")
        b.wait_js("document.querySelector('#mc-rows').textContent.includes('Submitted for review')","resume catches up")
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
