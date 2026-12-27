"""Real Chrome synthetic Settings/routing smoke; no actual worker/models."""
from __future__ import annotations

import json
from contextlib import closing
import sqlite3
import time
import unittest

from browser_invitation_smoke import Browser, CHROME, PrefixProxy
from test_invitation import InvitationContract


class BrowserRouting(InvitationContract):
    def register(self, project, name, kind):
        token = self.server.provision(name+" credential", "agent", project)["token"]
        status, data, _ = self.req("POST", f"/projects/{project}/runners/register",
             {"label": name, "kind": kind, "ready": False, "reason": "local_disabled"}, token)
        self.assertIn(status, (200, 201))
        return token, data["runner"]["id"]

    def settings(self, browser):
        browser.js("document.querySelector('[data-view=settings]').click()")
        browser.wait_js("!!document.querySelector('#settings-routing') && !!document.querySelector('#settings-connections') && state.routing?.policy!==undefined", "loaded settings")

    @staticmethod
    def row(browser, runner_id):
        return "document.querySelector('[data-runner-row="+runner_id+"]')"

    def approve(self, browser, runner_id, enabled=True):
        action = "runner-enable" if enabled else "runner-disable"
        browser.js(self.row(browser,runner_id)+".querySelector('[data-action="+action+"]').click()")
        browser.wait_js("!!document.querySelector('[data-form=runner-approval]')","approval dialog")
        browser.js("document.querySelector('[data-form=runner-approval]').requestSubmit()")
        browser.wait_js("!document.querySelector('#modal').open && state.routing.runners.some(r=>r.id==="+json.dumps(runner_id)+"&&r.enabled==="+str(enabled).lower()+")","approval persisted")

    def change_route(self, browser, mode, runner=None, task=False):
        action = "change-task-routing" if task else "change-project-routing"
        form = "task-routing" if task else "project-routing"
        browser.js("document.querySelector('[data-action="+action+"]').click()")
        browser.wait_js("!!document.querySelector('[data-form="+form+"]')","routing dialog")
        browser.js("document.querySelector('[data-form="+form+"] input[name=mode][value="+mode+"]').click()")
        if runner is not None:
            browser.js("document.querySelector('#field-runner_id').value="+json.dumps(runner))
        browser.js("document.querySelector('[data-form="+form+"]').requestSubmit()")
        browser.wait_js("!document.querySelector('#modal').open","routing saved")

    def test_routing_settings(self):
        plain=self.server.base.removesuffix("/api/v1")
        for kind in ("root","prefixed","bridged"):
            with self.subTest(kind=kind):
                status,p,_=self.req("POST","/projects",{"name":"Route synthetic "+kind},self.admin)
                self.assertEqual(status,201)
                project=p["project"]["id"]
                cli,cli_id=self.register(project,"CLI Worker "+kind,"cli")
                t3,t3_id=self.register(project,"T3 Worker "+kind,"t3")
                viewer=self.server.provision("Viewer "+kind,"viewer",project)["token"]
                proxy=None
                if kind!="root":
                    proxy=PrefixProxy(plain,kind=="bridged");self.addCleanup(proxy.close)
                url=plain+"/" if proxy is None else proxy.origin+proxy.page
                browser=Browser();self.addCleanup(browser.close)
                browser.navigate(url,390 if kind!="root" else 1440,900)
                browser.login(self.admin)
                browser.js("document.querySelector('#project-select').value="+json.dumps(project)+";document.querySelector('#project-select').dispatchEvent(new Event('change',{bubbles:true}))")
                browser.wait_js("state.project==="+json.dumps(project)+" && !state.loading && !state.busy","select fixture project")
                self.settings(browser)
                browser.wait_js(self.row(browser,cli_id)+"!==null && "+self.row(browser,t3_id)+"!==null","runner rows")
                self.assertTrue(browser.js("document.querySelector('#settings-routing').innerText.includes('Manual / direct')"))
                self.assertIn("Pending approval",browser.js(self.row(browser,t3_id)+".innerText"))
                self.approve(browser,cli_id);self.approve(browser,t3_id)
                self.assertEqual(self.req("POST",f"/projects/{project}/runners/{t3_id}/heartbeat",{"ready":False,"reason":"t3_unreachable"},t3)[0],200)
                # Synthetic fixture only: age the server receipt, proving stale
                # heartbeat != a ready/available machine even when owner approved.
                with closing(sqlite3.connect(self.server.db)) as c:
                    c.execute("UPDATE workboard_runners SET last_seen=? WHERE project_id=? AND id=?",(time.time()-180,project,cli_id))
                    c.commit()
                browser.js("refreshSupplement()")
                browser.wait_js(self.row(browser,t3_id)+".innerText.includes('T3 server unreachable') && "+self.row(browser,cli_id)+".innerText.includes('Offline')","not ready vs offline")
                for token,rid in ((cli,cli_id),(t3,t3_id)):
                    self.assertEqual(self.req("POST",f"/projects/{project}/runners/{rid}/heartbeat",{"ready":True,"reason":"ready"},token)[0],200)
                browser.js("refreshSupplement()")
                browser.wait_js("state.routing.runners.every(r=>r.status==='ready')","self-reported readiness")
                self.assertIn("Recent heartbeat",browser.js(self.row(browser,t3_id)+".innerText"))
                self.change_route(browser,"pinned",t3_id)
                browser.wait_js("state.routing.policy.mode==='pinned' && state.routing.policy.runner_id==="+json.dumps(t3_id),"pinned persisted")
                # Create a task atomically overridden to the CLI runner.
                browser.js("document.querySelector('#create-task').click()")
                browser.wait_js("!!document.querySelector('[data-form=new-task]')","new task")
                browser.js("document.querySelector('#field-title').value='Synthetic routed task';document.querySelector('[data-form=new-task] details').open=true;document.querySelector('[data-form=new-task] input[name=mode][value=pinned]').click();document.querySelector('#field-runner_id').value="+json.dumps(cli_id)+";document.querySelector('[data-form=new-task]').requestSubmit()")
                browser.wait_js("document.querySelector('#task-drawer').open && !!document.querySelector('.route-details')","atomic task routing")
                task_id=browser.js("state.selected")
                status,result,_=self.req("GET",f"/projects/{project}/tasks/{task_id}",token=self.admin)
                self.assertEqual(status,200)
                self.assertEqual(result["task"]["routing"]["runner_id"],cli_id)
                self.assertFalse(result["task"]["routing"]["inherited"])
                self.assertTrue(browser.js("lane(taskById("+json.dumps(task_id)+"))==='ready'"),"manual denial must not mark eligible task globally blocked")
                self.assertTrue(browser.js("document.querySelector('.route-details').innerText.includes('Task override')"))
                self.change_route(browser,"inherit",task=True)
                browser.wait_js("document.querySelector('.route-details').innerText.includes('Project default')","inherit restored")
                self.assertEqual(self.req("GET",f"/projects/{project}/tasks/{task_id}",token=self.admin)[1]["task"]["routing"]["runner_id"],t3_id)
                browser.js("document.querySelector('#task-drawer').close()")
                self.settings(browser)
                status,second,_=self.req("POST",f"/projects/{project}/tasks",{"title":"Another routed task"},self.admin)
                self.assertEqual(status,201)
                second_id=second["task"]["id"]
                status,claimed,_=self.server.request("POST",f"/projects/{project}/agent/claim",{"runner_id":t3_id,"lease_seconds":600},t3,key="browser-route-claim-"+kind)
                self.assertEqual(status,200)
                self.assertEqual(claimed["task"]["id"],task_id)
                browser.js("refresh({force:true})")
                browser.wait_js(self.row(browser,t3_id)+".innerText.includes('Busy: active claim')","busy active board lease")
                self.approve(browser,t3_id,False)
                browser.wait_js("state.routing.runners.some(r=>r.id==="+json.dumps(t3_id)+"&&r.status==='disabled')","disabled")
                self.assertIn("there is no fallback",browser.js("document.querySelector('#settings-routing').innerText"))
                self.assertTrue(browser.js("lane(taskById("+json.dumps(second_id)+"))==='blocked'"))
                self.assertTrue(browser.js("lane(taskById("+json.dumps(task_id)+"))==='active'"),"pause retains active lease")
                self.assertIn("Busy: active claim",browser.js(self.row(browser,t3_id)+".innerText"))
                self.assertEqual(self.req("GET",f"/projects/{project}/routing",token=self.admin)[1]["policy"]["runner_id"],t3_id)
                # Revoking the synthetic member credential is distinct from
                # pausing admission; the visible registration is now revoked.
                token_rows=self.req("GET","/tokens",token=self.admin)[1]["tokens"]
                t3_token_id=next(r["id"] for r in token_rows if r["name"]=="T3 Worker "+kind+" credential")
                self.assertEqual(self.req("DELETE","/tokens/"+t3_token_id,token=self.admin)[0],200)
                browser.js("refreshSupplement()")
                browser.wait_js(self.row(browser,t3_id)+".innerText.includes('Credential revoked')","revoked distinct")
                self.assertTrue(browser.js("!"+self.row(browser,t3_id)+".querySelector('[data-action=runner-enable]')"))

                # Connection setup commands and account controls remain accessible.
                for d in ("runner-cli","runner-t3","runner-stop"):
                    browser.js("document.querySelector('[data-setup-detail="+d+"] summary').click()")
                    browser.wait_js("document.querySelector('[data-setup-detail="+d+"]').open",d)
                for key in ("runner-cli-register","runner-cli-enable","runner-cli-watch","runner-cli-claim","runner-t3-register","runner-t3-enable","runner-t3-watch","runner-t3-run","runner-status","runner-disable"):
                    browser.js("window.__testClipboard='';document.querySelector('[data-copy="+key+"]').click()")
                    browser.wait_js("window.__testClipboard.length>0",key)
                    copied=browser.js("window.__testClipboard")
                    self.assertNotIn("awb_",copied)
                    self.assertNotIn(cli,copied)
                    self.assertNotIn(t3,copied)
                browser.js("render()")
                self.assertTrue(browser.js("Array.from(document.querySelectorAll('[data-setup-detail]')).every(d=>d.open)"),"preserve setup details")
                self.assertTrue(browser.js("!!document.querySelector('[data-action=change-token]')"),"account controls present")
                self.assertTrue(browser.js("""Array.from(document.querySelectorAll('.settings-section,.runner-row,.route-current,.runner-setup-panel .code-wrap,.runner-setup-panel .copy,.settings-jump .button')).every(el=>{const r=el.getBoundingClientRect();return r.width>0&&r.left>=-1&&r.right<=innerWidth+1})"""),"settings clipped")
                # Viewer/agent can inspect scoped status, but never approve/edit.
                for token,role in ((viewer,"viewer"),(cli,"agent")):
                    browser.js("signout()")
                    browser.wait_js("!!document.querySelector('[data-form=login]')&&!authBusy","sign out")
                    browser.login(token)
                    self.settings(browser)
                    browser.wait_js("state.me.role==="+json.dumps(role)+"&&state.routing?.project==="+json.dumps(project),"scoped settings")
                    self.assertTrue(browser.js("!document.querySelector('[data-action=change-project-routing]')&&!document.querySelector('[data-action=runner-enable]')&&!document.querySelector('[data-action=runner-disable]')"))
                    self.assertIn("T3 Worker "+kind,browser.js("document.querySelector('#settings-connections').innerText"))
                    if role=="agent":self.assertIn("Your credential",browser.js(self.row(browser,cli_id)+".innerText"))
                browser.close()
                if proxy:proxy.close()
                print(kind+": real Chrome routing/approval/task override/role/copy/width PASS",flush=True)


if __name__=="__main__":
    if not CHROME.is_file():raise SystemExit("Set CHROME_PATH to local Chrome/Chromium")
    result=unittest.TextTestRunner(verbosity=2).run(unittest.TestSuite([BrowserRouting("test_routing_settings")]))
    raise SystemExit(0 if result.wasSuccessful() else 1)
