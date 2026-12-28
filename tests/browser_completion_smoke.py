"""Opt-in headless browser smoke with disposable profile/server and software rendering."""
import json
import unittest
from unittest.mock import patch
import subprocess
import test_agent_autonomy as fixture
from browser_invitation_smoke import Browser, CHROME

P="/projects/demo"

class BrowserCompletion(unittest.TestCase):
    setUp=fixture.AgentAutonomyTest.setUp
    put=fixture.AgentAutonomyTest.put
    stop=fixture.AgentAutonomyTest.stop
    call=fixture.AgentAutonomyTest.call
    ok=fixture.AgentAutonomyTest.ok
    new=fixture.AgentAutonomyTest.new

    def click(self,b,selector):
        q=json.dumps(selector); b.wait_js(f"!!document.querySelector({q})",selector); b.js(f"document.querySelector({q}).click()")

    def width(self,b):
        self.assertTrue(b.js("document.documentElement.scrollWidth <= window.innerWidth+2"))

    @unittest.skipUnless(CHROME.is_file(),"Chrome not available")
    def test_completion_settings_approval_bulk_mobile_and_scope(self):
        first=self.new("Seed prerequisite"); second=self.new("Seed dependent",depends_on=[first]); review=self.new("Await review")
        def action(t,a,token,body):return self.ok("POST",P+"/tasks/"+t+"/"+a,token,body)
        lease=action(review,"claim",self.a,{})["lease_id"]
        action(review,"submit",self.a,{"lease_id":lease,"summary":"Actual review evidence"})
        # Do not use the person's running browser or hardware GPU.
        real=subprocess.Popen
        def software(args,*a,**kw):return real([*args[:-1],"--disable-gpu",args[-1]],*a,**kw)
        with patch("browser_invitation_smoke.subprocess.Popen",side_effect=software):b=Browser()
        self.addCleanup(b.close)
        b.navigate(self.base.removesuffix("/api/v1")+"/",1440,900); b.login(self.admin,remember=False)
        b.js("setView('settings')"); b.wait_js("state.view==='settings'&&!state.busy&&!!document.querySelector('#settings-completion')","settings")
        self.click(b,"[data-action=completion-policy]")
        b.js("document.querySelector('[data-form=completion-policy] select').value='project_agents'")
        b.js("document.querySelector('[data-form=completion-policy]').requestSubmit()")
        b.wait_js("!document.querySelector('#modal').open&&!state.busy&&completionMode()==='project_agents'","policy saved")
        b.js("setView('review')"); b.wait_js("state.view==='review'&&!state.busy&&!!document.querySelector('.review-card')","review")
        self.click(b,".review-card [data-action=approve]")
        self.assertFalse(b.js("document.querySelector('[data-form=approve] textarea').required"))
        b.js("document.querySelector('[data-form=approve]').requestSubmit()")
        b.wait_js("!document.querySelector('#modal').open&&!state.busy&&taskById("+json.dumps(review)+").status==='done'","approved without note")
        b.js("setView('board')");b.wait_js("state.view==='board'&&!state.busy","queue")
        self.click(b,"[data-action=complete-select]")
        self.width(b)
        self.click(b,"[data-action=completion-select-all]")
        self.assertIn("2 of 2 selected",b.js("document.querySelector('#completion-count').textContent"))
        b.call("Emulation.setDeviceMetricsOverride",{"width":390,"height":844,"deviceScaleFactor":1,"mobile":True})
        self.width(b)
        b.js("document.querySelector('[data-form=complete-tasks]').requestSubmit()")
        b.wait_js("!document.querySelector('#modal').open&&!state.busy&&taskById("+json.dumps(second)+").status==='done'","bulk Done")
        self.assertEqual(self.ok("GET",P+"/tasks/"+second,self.viewer)["task"]["direct_completion"]["method"],"owner_marked")
        b.js("setView('overview')");b.wait_js("state.view==='overview'&&!state.busy&&!!overviewCurrent()&&document.querySelector('.overview-totals').innerText.includes('Marked Done')","separate overview metric")
        self.width(b)
        # Project switch resets policy display; no cross-project direct completion access.
        b.js("(()=>{const s=document.querySelector('#project-select');s.value='other';s.dispatchEvent(new Event('change',{bubbles:true}))})()")
        b.wait_js("state.project==='other'&&!state.busy&&completionMode()==='review_required'","other project still strict")
        b.js("signout()");b.wait_js("!!document.querySelector('[data-form=login]')","sign out")
        b.login(self.viewer,remember=False);b.js("setView('board')");b.wait_js("state.view==='board'&&!state.busy","viewer queue")
        self.assertFalse(b.js("!!document.querySelector('[data-action=complete-select]')"))
        b.js("setView('settings')");b.wait_js("state.view==='settings'&&!state.busy","viewer settings")
        self.assertFalse(b.js("!!document.querySelector('[data-action=completion-policy]')"))
        self.width(b)

if __name__=='__main__':unittest.main()
