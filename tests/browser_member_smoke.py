"""Real Chrome synthetic member profile, pairing and ownership smoke."""
from __future__ import annotations

import json
import unittest

from browser_invitation_smoke import Browser, CHROME, PrefixProxy
from test_invitation import InvitationContract


class BrowserMember(InvitationContract):
    def workspace(self,browser):
        browser.js("document.querySelector('[data-view=member]').click()")
        browser.wait_js("!!document.querySelector('.member-profile') && state.profile?.credential!==undefined && state.memberData?.project===state.project","member workspace")

    def profile_adopt(self,browser):
        if browser.js("state.profile.member!==null"):
            return
        browser.js("document.querySelector('[data-action=adopt-member-profile]').click()")
        browser.wait_js("!!document.querySelector('[data-form=profile-adopt]')","adopt dialog")
        browser.js("document.querySelector('#field-name').value='Synthetic Admin';document.querySelector('[data-form=profile-adopt]').requestSubmit()")
        browser.wait_js("!document.querySelector('#modal').open&&state.profile?.member!==null&&state.profile?.credential.kind==='human'","profile adopted")

    def pair(self,browser,name):
        browser.js("document.querySelector('[data-action=pair-machine][data-kind=cli]').click()")
        browser.wait_js("!!document.querySelector('[data-form=pair-create]')","pair dialogue")
        browser.js("document.querySelector('#field-label').value="+json.dumps(name)+";document.querySelector('[data-form=pair-create]').requestSubmit()")
        browser.wait_js("!!document.querySelector('.pairing-code pre')","pairing reveal")
        code=browser.js("document.querySelector('.pairing-code pre').textContent")
        self.assertRegex(code,r"^awp_[A-Za-z0-9_-]{43}$")
        browser.js("window.__testClipboard='';document.querySelector('[data-copy=reveal-pair-code]').click()")
        browser.wait_js("window.__testClipboard==="+json.dumps(code),"code explicit copy")
        for key in ("pair-redeem-command","pair-instructions"):
            browser.js("window.__testClipboard='';document.querySelector('[data-copy="+key+"]').click()")
            browser.wait_js("window.__testClipboard.length>0",key)
            copied=browser.js("window.__testClipboard")
            self.assertNotIn(code,copied)
            self.assertNotIn("awp_",copied)
            self.assertNotIn("awb_",copied)
        browser.js("document.querySelector('#modal [data-action=close-modal]').click();window.__testClipboard=''")
        browser.wait_js("!document.querySelector('#modal').open&&!copyValues.has('reveal-pair-code')&&!copyValues.has('pair-redeem-command')","one-time code cleared")
        self.assertFalse(browser.js("document.body.innerText.includes("+json.dumps(code)+")||JSON.stringify(localStorage).includes("+json.dumps(code)+")||JSON.stringify(sessionStorage).includes("+json.dumps(code)+")||location.href.includes("+json.dumps(code)+")"))
        return code

    def test_member_workspace(self):
        plain=self.server.base.removesuffix("/api/v1")
        for kind in ("root","prefixed","bridged"):
            with self.subTest(kind=kind):
                status,p,_=self.req("POST","/projects",{"name":"Member synthetic "+kind},self.admin)
                self.assertEqual(status,201)
                project=p["project"]["id"]
                proxy=None
                if kind!="root":
                    proxy=PrefixProxy(plain,kind=="bridged");self.addCleanup(proxy.close)
                url=plain+"/" if proxy is None else proxy.origin+proxy.page
                base=plain if proxy is None else proxy.origin+proxy.mount
                browser=Browser();self.addCleanup(browser.close)
                browser.navigate(url,390 if kind!="root" else 1440,900)
                browser.login(self.admin)
                browser.js("document.querySelector('#project-select').value="+json.dumps(project)+";document.querySelector('#project-select').dispatchEvent(new Event('change',{bubbles:true}))")
                browser.wait_js("state.project==="+json.dumps(project)+"&&!state.loading&&!state.busy","choose project")
                self.workspace(browser);self.profile_adopt(browser)
                viewer,vi=browser.invite("Synthetic Viewer "+kind,"viewer",project)
                human,hi=browser.invite("Synthetic Human "+kind,"agent",project)
                self.assertIn("My workspace",hi);self.assertIn(base,hi)
                self.assertNotIn(human,hi)
                browser.js("signout()")
                browser.wait_js("!!document.querySelector('[data-form=login]')&&!authBusy","sign out")
                browser.login(human);browser.js("setView('agents')")
                browser.wait_js("state.view==='agents'&&!state.busy&&!!document.querySelector('#view [data-view-link=member]')","contributor Agents workspace link")
                browser.js("document.querySelector('#view [data-view-link=member]').click()")
                browser.wait_js("!!document.querySelector('.member-profile')&&state.memberData?.project===state.project","contributor Agent setup via workspace")
                self.assertTrue(browser.js("state.profile.credential.kind==='human'&&state.profile.member.name==="+json.dumps("Synthetic Human "+kind)))
                self.assertTrue(browser.js("!!document.querySelector('[data-action=pair-machine]')&&!document.querySelector('[data-action=change-member-role]')"))
                self.assertEqual(browser.js("Array.from(document.querySelectorAll('.integration-card')).length"),8)
                self.assertTrue(browser.js("""document.querySelector('[data-integration=dot]').innerText.includes('Disabled by default') && !document.querySelector('[data-integration=dot] a[href*="/oauth/connections"]')"""))
                self.assertTrue(browser.js("!!document.querySelector('[data-integration=mcp-stdio]')&&!!document.querySelector('[data-integration=mcp-http]')"))
                code=self.pair(browser,"Member CLI "+kind)
                status,redeemed,_=self.server.request("POST","/pairings/redeem",{"code":code},None)
                self.assertIn(status,(200,201))
                child=redeemed["credential"]["token"];childid=redeemed["credential"]["id"]
                self.assertEqual(redeemed["credential"]["kind"],"runner")
                self.assertNotEqual(child,human)
                self.assertNotIn(self.server.request("POST","/pairings/redeem",{"code":code},None)[0],(200,201))
                browser.js("refreshSupplement()")
                browser.wait_js("document.querySelector('[data-credential-row="+childid+"]')!==null","paired machine credential visible")
                self.assertIn("Machine credential",browser.js("document.querySelector('[data-credential-row="+childid+"]').innerText"))
                self.assertFalse(browser.js("document.body.innerText.includes("+json.dumps(child)+")"))
                # Register only a synthetic child-scoped runner, without launching a worker.
                status,reg,_=self.req("POST",f"/projects/{project}/runners/register",{"label":"Member CLI "+kind,"kind":"cli","ready":False,"reason":"local_disabled"},child)
                self.assertIn(status,(200,201))
                rid=reg["runner"]["id"]
                browser.js("refresh({force:true})")
                browser.wait_js("document.querySelector('[data-runner-row="+rid+"]')!==null","personal runner")
                self.assertIn("Your machine",browser.js("document.querySelector('[data-runner-row="+rid+"]').innerText"))
                self.assertFalse(browser.js("!!document.querySelector('[data-runner-row="+rid+"] [data-action=runner-enable]')"))
                # Member owns sharing but not project approval. Save a
                # project-wide policy with explicit legacy inclusion; local
                # consent remains pending until the exact child acknowledges.
                browser.js("document.querySelector('[data-runner-row="+rid+"] [data-action=runner-sharing]').click()")
                browser.wait_js("!!document.querySelector('[data-form=runner-sharing]')","sharing modal")
                browser.js("document.querySelector('[data-form=runner-sharing] input[name=mode][value=project]').click();document.querySelector('[data-form=runner-sharing] input[name=include_unattributed]').checked=true;document.querySelector('[data-form=runner-sharing]').requestSubmit()")
                browser.wait_js("!document.querySelector('#modal').open&&state.routing.runners.some(r=>r.id==="+json.dumps(rid)+"&&r.sharing?.mode==='project')","sharing saved")
                row="document.querySelector('[data-runner-row="+rid+"]')"
                self.assertIn("Local consent pending",browser.js(row+".innerText"))
                generation=browser.js("state.routing.runners.find(r=>r.id==="+json.dumps(rid)+").sharing.generation")
                browser.js(row+".querySelector('details').open=true;window.__testClipboard='';"+row+".querySelector('[data-copy=share-allow-"+rid+"]').click()")
                browser.wait_js("window.__testClipboard.includes('--generation "+str(generation)+" --allow')","local consent command")
                self.assertNotIn(child,browser.js("window.__testClipboard"))
                self.assertEqual(self.req("POST",f"/projects/{project}/runners/{rid}/sharing-consent",{"generation":generation,"allow":True},child)[0],200)
                browser.js("refresh({force:true})")
                browser.wait_js(row+".innerText.includes('Local consent confirmed')","consent reflected")
                # Manager without ownership cannot edit this personal policy.
                self.assertIn(self.req("PATCH",f"/projects/{project}/runners/{rid}/sharing",{"mode":"private","member_ids":[],"include_unattributed":False},self.admin)[0],(403,404))
                browser.js(row+".querySelector('[data-action=runner-sharing]').click()")
                browser.wait_js("!!document.querySelector('[data-form=runner-sharing]')","sharing private edit")
                browser.js("document.querySelector('[data-form=runner-sharing] input[name=mode][value=private]').click();document.querySelector('[data-form=runner-sharing]').requestSubmit()")
                browser.wait_js("!document.querySelector('#modal').open&&state.routing.runners.some(r=>r.id==="+json.dumps(rid)+"&&r.sharing?.mode==='private'&&!r.sharing?.consented)","private resets shared consent")

                # Pairing history cancellation and independent child-token revocation.
                another=self.pair(browser,"Unused CLI "+kind)
                browser.js("refreshSupplement()")
                browser.wait_js("Array.from(document.querySelectorAll('[data-pairing-row]')).some(r=>r.innerText.includes("+json.dumps("Unused CLI "+kind)+"))","pending code visible")
                browser.js("Array.from(document.querySelectorAll('[data-pairing-row]')).find(r=>r.innerText.includes("+json.dumps("Unused CLI "+kind)+")).querySelector('[data-action=cancel-pairing]').click()")
                browser.js("document.querySelector('[data-form=pair-cancel]').requestSubmit()")
                browser.wait_js("!document.querySelector('#modal').open","cancel pairing")
                self.assertNotIn(self.server.request("POST","/pairings/redeem",{"code":another},None)[0],(200,201))
                browser.js("document.querySelector('[data-credential-row="+childid+"] [data-action=revoke-member-credential]').click()")
                browser.wait_js("!!document.querySelector('[data-form=member-credential-revoke]')","revoke child")
                browser.js("document.querySelector('[data-form=member-credential-revoke]').requestSubmit()")
                browser.wait_js("!document.querySelector('#modal').open&&document.querySelector('[data-credential-row="+childid+"]').innerText.includes('Revoked')","child revoked")
                self.assertEqual(self.req("GET","/me",token=child)[0],401)
                self.assertEqual(self.req("GET","/me",token=human)[0],200)
                if kind=="root":
                    # One-time pairing reveal cannot survive a cached page
                    # transition, just like member-token reveal.
                    browser.js("document.querySelector('[data-action=pair-machine][data-kind=cli]').click();document.querySelector('#field-label').value='Lifecycle pair';document.querySelector('[data-form=pair-create]').requestSubmit()")
                    browser.wait_js("!!document.querySelector('.pairing-code pre')","pair lifecycle reveal")
                    browser.js("dispatchEvent(new PageTransitionEvent('pagehide',{persisted:true}))")
                    self.assertTrue(browser.js("!document.querySelector('.pairing-code')&&!copyValues.has('reveal-pair-code')"))

                self.assertTrue(browser.js("""Array.from(document.querySelectorAll('.member-overview,.member-section,.integration-card,.runner-row,.credential-row,.settings-jump .button')).every(el=>{const r=el.getBoundingClientRect();return r.width>0&&r.left>=-1&&r.right<=innerWidth+1})"""),"workspace viewport overflow")
                browser.js("signout()")
                browser.wait_js("!!document.querySelector('[data-form=login]')&&!authBusy","second sign out")
                browser.login(viewer);browser.js("setView('agents')")
                browser.wait_js("state.view==='agents'&&!state.busy","viewer Agents")
                self.assertFalse(browser.js("!!document.querySelector('#view [data-view-link=member]')||!!document.querySelector('#view [data-action=connect-agent]')"))
                self.workspace(browser)
                self.assertTrue(browser.js("!document.querySelector('[data-action=pair-machine]')&&!document.querySelector('[data-action=change-member-role]')&&!document.querySelector('[data-credential-row="+childid+"]')"))
                if kind=="root":
                    # Managed member role changes and replacement credentials
                    # are explicit and preserve the person's identity.
                    mid=self.req("GET","/account/profile",token=human)[1]["member"]["id"]
                    browser.js("signout()")
                    browser.wait_js("!!document.querySelector('[data-form=login]')&&!authBusy","return admin")
                    browser.login(self.admin)
                    browser.js("document.querySelector('#project-select').value="+json.dumps(project)+";document.querySelector('#project-select').dispatchEvent(new Event('change',{bubbles:true}))")
                    browser.wait_js("state.project==="+json.dumps(project)+"&&!state.loading&&!state.busy","choose project")
                    self.workspace(browser)
                    mrow="document.querySelector('[data-member-row="+mid+"]')"
                    browser.js(mrow+".querySelector('[data-action=change-member-role]').click()")
                    browser.wait_js("!!document.querySelector('[data-form=member-role]')","role dialog")
                    browser.js("document.querySelector('#field-role').value='viewer';document.querySelector('[data-form=member-role]').requestSubmit()")
                    browser.wait_js("!document.querySelector('#modal').open&&"+mrow+".innerText.includes('Viewer')","role changed")
                    self.assertEqual(self.req("GET","/me",token=human)[0],401)
                    browser.js(mrow+".querySelector('[data-action=issue-member-credential]').click()")
                    browser.wait_js("!!document.querySelector('[data-form=member-credential]')","replacement dialog")
                    browser.js("document.querySelector('[data-form=member-credential]').requestSubmit()")
                    browser.wait_js("!!document.querySelector('.invite-secret pre')","replacement reveal")
                    replacement=browser.js("document.querySelector('.invite-secret pre').textContent")
                    self.assertEqual(self.req("GET","/account/profile",token=replacement)[1]["member"]["id"],mid)
                    self.assertEqual(self.req("GET","/me",token=replacement)[1]["role"],"viewer")
                    browser.js("document.querySelector('#modal [data-action=close-modal]').click()")
                    browser.wait_js("!document.querySelector('#modal').open","replacement cleared")
                    # Adopt an old unattributed task as a requester, not as
                    # execution ownership; no worker claim is created.
                    legacy=self.server.provision("Synthetic legacy author","agent",project)["token"]
                    _,created,_=self.req("POST",f"/projects/{project}/tasks",{"title":"Legacy unattributed example"},legacy)
                    tid=created["task"]["id"]
                    self.assertIsNone(created["task"]["requester"])
                    browser.js("refresh({force:true})")
                    browser.wait_js("!!taskById("+json.dumps(tid)+")","legacy task visible")
                    browser.js("openTask("+json.dumps(tid)+")")
                    browser.wait_js("!!document.querySelector('[data-action=adopt-task-requester]')","requester action")
                    browser.js("document.querySelector('[data-action=adopt-task-requester]').click();document.querySelector('[data-form=task-requester]').requestSubmit()")
                    browser.wait_js("!document.querySelector('#modal').open&&document.querySelector('.requester-details').innerText.includes('Synthetic Admin')","requester adopted")
                    task=self.req("GET",f"/projects/{project}/tasks/{tid}",token=self.admin)[1]["task"]
                    self.assertEqual(task["requester"]["member_name"],"Synthetic Admin")
                    self.assertEqual(task["status"],"ready")
                    browser.js("document.querySelector('#task-drawer').close()")

                browser.close()
                if proxy:proxy.close()
                print(kind+": real Chrome member/profile/pairing/sharing/child-credential/role/width PASS",flush=True)


if __name__=="__main__":
    if not CHROME.is_file():raise SystemExit("Set CHROME_PATH")
    result=unittest.TextTestRunner(verbosity=2).run(unittest.TestSuite([BrowserMember("test_member_workspace")]))
    raise SystemExit(0 if result.wasSuccessful() else 1)
