"""Opt-in real Chrome proof of explicit reviewer grant/revoke and actual decision."""
import json
import subprocess
import unittest
from unittest.mock import patch

from browser_invitation_smoke import Browser, CHROME
import test_independent_review as fixture

P = fixture.P
GRANTS = fixture.GRANTS


class BrowserIndependentReview(unittest.TestCase):
    setUp = fixture.IndependentReviewTest.setUp
    put = fixture.IndependentReviewTest.put
    stop = fixture.IndependentReviewTest.stop
    call = fixture.IndependentReviewTest.call
    ok = fixture.IndependentReviewTest.ok
    new = fixture.IndependentReviewTest.new
    submit = fixture.IndependentReviewTest.submit
    path = fixture.IndependentReviewTest.path
    ref = fixture.IndependentReviewTest.ref
    decide = fixture.IndependentReviewTest.decide

    def open_permissions(self, b):
        b.js("setView('settings')")
        b.wait_js("state.view==='settings'&&!state.busy&&!!document.querySelector('[data-action=review-delegations]')","permission settings")
        b.js("document.querySelector('[data-action=review-delegations]').click()")
        b.wait_js("!!document.querySelector('form[data-form=review-delegation]')","permission form")

    def change_permission(self, b, mode):
        credential = json.dumps(self.agent_b["id"])
        b.js("document.querySelector('#field-credential_id').value="+credential+
             ";document.querySelector('#field-action').value="+json.dumps(mode)+
             ";document.querySelector('[data-form=review-delegation] input[name=confirm]').checked=true;"+
             "document.querySelector('[data-form=review-delegation]').requestSubmit()")
        b.wait_js("!document.querySelector('#modal').open","permission saved")

    @unittest.skipUnless(CHROME.is_file(), "Chrome not available")
    def test_explicit_reviewer_permission_and_blank_note_audit(self):
        task = self.new("Synthetic independently reviewed delivery"); self.submit(task)
        real = subprocess.Popen
        def software(args,*a,**kw):
            return real([*args[:-1],"--disable-gpu",args[-1]],*a,**kw)
        with patch("browser_invitation_smoke.subprocess.Popen",side_effect=software):
            b = Browser()
        self.addCleanup(b.close)
        b.navigate(self.base.removesuffix("/api/v1")+"/",1440,900)
        b.login(self.admin,remember=False)
        self.open_permissions(b)
        self.assertFalse(self.ok("GET",GRANTS,self.b)["can_review"])
        self.assertFalse(b.js("document.querySelector('#modal-body').textContent.includes("+json.dumps(self.b)+")"))
        self.assertTrue(b.js("document.querySelector('#field-action').value===''&&!document.querySelector('[data-form=review-delegation] input[name=confirm]').checked"))
        b.call("Emulation.setDeviceMetricsOverride",{"width":390,"height":844,"deviceScaleFactor":1,"mobile":True})
        self.assertTrue(b.js("document.documentElement.scrollWidth<=window.innerWidth+2&&document.querySelector('#modal').getBoundingClientRect().right<=innerWidth+2"))
        self.change_permission(b,"enable")
        self.assertTrue(self.ok("GET",GRANTS,self.b)["can_review"])
        self.assertEqual(self.ok("GET",P+"/completion-policy",self.admin)["completion_policy"]["mode"],"review_required")
        self.assertEqual(self.decide(task,self.ref(task))[0],200)
        b.js("refresh({force:true})")
        b.wait_js("!state.busy&&taskById("+json.dumps(task)+").status==='done'","actual independently reviewed task")
        b.js("setView('review')")
        b.wait_js("!!document.querySelector('.review-history')&&document.querySelector('.review-history').textContent.includes('Agent approved')","separate decision attribution")
        b.js("openTask("+json.dumps(task)+")")
        b.wait_js("!!document.querySelector('.decision-card')&&document.querySelector('.decision-card').textContent.includes('Independent agent review by B')","blank-note reviewer attribution")
        b.js("document.querySelector('#task-drawer').close()")
        self.open_permissions(b)
        self.assertIn("1 active delegated reviewer",b.js("document.querySelector('#modal-body').textContent"))
        self.change_permission(b,"disable")
        self.assertFalse(self.ok("GET",GRANTS,self.b)["can_review"])
        # Settings for another project may never list this credential.
        b.js("(()=>{const s=document.querySelector('#project-select');s.value='other';s.dispatchEvent(new Event('change',{bubbles:true}))})()")
        b.wait_js("state.project==='other'&&!state.busy","other project")
        self.assertFalse(any(x["credential_id"]==self.agent_b["id"] for x in self.ok("GET","/projects/other/review-delegations",self.admin)["credentials"]))
        b.js("signout()")
        b.wait_js("!!document.querySelector('[data-form=login]')","sign-out")
        b.login(self.viewer,remember=False)
        b.js("setView('settings')")
        b.wait_js("state.view==='settings'&&!state.busy","viewer settings")
        self.assertFalse(b.js("!!document.querySelector('[data-action=review-delegations]')"))
        self.assertEqual(self.call("GET",GRANTS,self.viewer)[0],403)


if __name__ == "__main__":
    unittest.main()
