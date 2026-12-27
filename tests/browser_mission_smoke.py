"""Real Chrome operator entrypoint. Local synthetic boards, no model/providers."""
from pathlib import Path
import sys
import time
import unittest
import uuid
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
    def test_mobile_bridge(self):self.exercise("bridge",390)
    def test_root(self):self.exercise("root",1400)
    def test_mobile_prefix(self):self.exercise("prefix",390)

if __name__=="__main__":
    if not CHROME.is_file():raise SystemExit("Set CHROME_PATH")
    unittest.main(verbosity=2)
