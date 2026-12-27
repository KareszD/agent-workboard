"""Opt-in real Chrome persistence, replacement and sign-out regression.

Only temporary synthetic board databases and a disposable browser profile
are used. No user browser, real device credentials, or live services.
Run: python -B tests/browser_session_smoke.py
"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import time
import unittest

from browser_invitation_smoke import Browser, CHROME, PrefixProxy
from test_invitation import InvitationContract
from test_security import LocalServer


class BrowserSession(InvitationContract):
    def cookie(self,browser,base):
        rows=browser.call("Network.getCookies",{"urls":[base+"/api/v1/me"]}).get("cookies",[])
        found=[c for c in rows if c["name"]=="awb_session"]
        self.assertEqual(len(found),1,"expected one browser credential")
        cookie=found[0]
        self.assertTrue(cookie.get("httpOnly"),"cookie must be HttpOnly")
        self.assertEqual(cookie.get("sameSite"),"Strict")
        self.assertTrue(cookie["value"].startswith("aws_"),"opaque session, not API bearer")
        return cookie

    def assert_no_secret(self,browser,*secrets):
        for secret in secrets:
            literal=json.dumps(secret)
            self.assertFalse(browser.js("(()=>{const x="+literal+";return document.cookie.includes(x)||document.body.innerText.includes(x)||JSON.stringify(localStorage).includes(x)||JSON.stringify(sessionStorage).includes(x)||location.href.includes(x)})()"),"secret visible to page or persisted in web storage")
        self.assertTrue(browser.js("!Object.hasOwn(state,'token') && !sessionStorage.getItem('workboard.token')"))

    def settings(self,browser):
        browser.js("document.querySelector('[data-view=settings]').click()")
        browser.wait_js("!!document.querySelector('.account-panel')","settings view")

    def change(self,browser,token,valid=True):
        self.settings(browser)
        prior=browser.js("state.me.id")
        browser.js("document.querySelector('[data-action=change-token]').click()")
        browser.wait_js("!!document.querySelector('[data-form=change-token]')","change access token")
        browser.js("document.querySelector('#field-token').value="+json.dumps(token)+";document.querySelector('[data-form=change-token]').requestSubmit()")
        if valid:
            browser.wait_js("state.me!==null && state.me.id!=="+json.dumps(prior)+" && !state.loading && !document.querySelector('#modal').open","verified account switch")
        else:
            browser.wait_js("!!document.querySelector('[data-form=change-token] .dialog-error:not([hidden])')","invalid token rejected")
            self.assertTrue(browser.js("state.me.id==="+json.dumps(prior)+" && document.querySelector('#field-token').value===''"))
            browser.js("document.querySelector('#modal button[data-action=close-modal]').click()")
            browser.wait_js("!document.querySelector('#modal').open","invalid change cancelled")

    def test_browser_session_lifecycle(self):
        a,b=self.projects
        plain=self.server.base.removesuffix("/api/v1")
        viewer=self.server.provision("synthetic-browser-viewer","viewer",b)
        for kind in ("root","prefixed","bridged"):
            with self.subTest(kind=kind):
                temp=tempfile.TemporaryDirectory(prefix="workboard-session-profile-")
                self.addCleanup(temp.cleanup)
                profile=temp.name
                proxy=None
                if kind!="root":
                    proxy=PrefixProxy(plain,kind=="bridged");self.addCleanup(proxy.close)
                url=plain+"/" if proxy is None else proxy.origin+proxy.page
                base=plain if proxy is None else proxy.origin+proxy.mount
                browser=Browser(profile=profile);self.addCleanup(browser.close)
                browser.navigate(url)
                self.assertTrue(browser.js("document.querySelector('[data-form=login] input[name=remember]').checked"),"remember should be default")
                browser.login(self.admin)
                owner_id=browser.js("state.me.id")
                cookie=self.cookie(browser,base)
                self.assertFalse(cookie["session"])
                self.assertGreater(cookie["expires"],time.time()+60*60*24*60)
                expected="/api/v1/" if proxy is None else proxy.mount+("/" if proxy.bridged else "/api/v1/")
                self.assertEqual(cookie["path"],expected)
                self.assert_no_secret(browser,self.admin,cookie["value"])
                browser.close()

                # The actual Chromium process exits and reopens the same
                # dedicated profile. No re-entered bearer or page state.
                browser=Browser(profile=profile);self.addCleanup(browser.close)
                browser.navigate(url,390,844,expect_login=False)
                self.assertTrue(browser.js("state.me.id==="+json.dumps(owner_id)+" && state.session.persistent===true"))
                self.assertTrue(browser.js("(()=>{const b=document.querySelector('[data-view=settings]').getBoundingClientRect();return b.width>40&&b.left>=0&&b.right<=innerWidth})()"),"settings hidden or clipped on mobile")
                self.assert_no_secret(browser,self.admin,cookie["value"])
                self.change(browser,"awb_"+"A"*43,valid=False)
                self.change(browser,viewer["token"])
                self.assertTrue(browser.js("state.me.role==='viewer' && state.projects.length===1 && state.project==="+json.dumps(b)))
                new_cookie=self.cookie(browser,base)
                self.assertTrue(new_cookie["value"]!=cookie["value"],"change must rotate browser credential")
                status,_,_=self.server.request("GET","/me",extra_headers={"Cookie":"awb_session="+cookie["value"]})
                self.assertEqual(status,401,"old browser session must be revoked")
                # A stale tab cannot use the new account accidentally: even
                # a copied old identity receipt fails against the new cookie.
                self.assertTrue(browser.js("""(async()=>{
                    const response=await fetch(API+'/projects',{credentials:'same-origin',headers:{'X-Workboard-Identity':"""+json.dumps(owner_id)+"""}});
                    return [401,403,409].includes(response.status);
                })()"""))
                # Simulate another tab's stale identity without waiting for
                # BroadcastChannel. The API fence forces a current-cookie
                # resync and immediately discards the old view.
                browser.js("state.me={...state.me,id:"+json.dumps(owner_id)+",role:'admin'};void api('/projects').catch(()=>{})")
                browser.wait_js("state.me?.id==="+json.dumps(viewer["id"])+" && !state.loading && state.projects.length===1","stale tab resynchronized")
                self.assert_no_secret(browser,self.admin,viewer["token"],cookie["value"],new_cookie["value"])

                self.settings(browser)
                browser.js("document.querySelector('[data-action=remember-session]').click()")
                browser.wait_js("state.session.persistent===false && !renewBusy","session-only preference")
                self.assertTrue(self.cookie(browser,base)["session"])
                browser.js("document.querySelector('[data-action=change-token]').click()")
                self.assertFalse(browser.js("document.querySelector('[data-form=change-token] input[name=remember]').checked"),
                                 "changing token must respect the current shared-browser preference")
                browser.js("document.querySelector('#modal button[data-action=close-modal]').click()")
                browser.wait_js("!document.querySelector('#modal').open","close change dialog")
                browser.js("document.querySelector('[data-action=remember-session]').click()")
                browser.wait_js("state.session.persistent===true && !renewBusy","remember preference")
                self.assertFalse(self.cookie(browser,base)["session"])

                # Settings is available to viewers and has a mobile-sized
                # sign-out action. End the browser session, not the API token.
                signout_cookie=self.cookie(browser,base)
                browser.js("document.querySelector('.account-panel [data-action=signout]').click()")
                browser.wait_js("state.me===null && !!document.querySelector('[data-form=login]')","viewer sign-out")
                self.assertFalse(any(c["name"]=="awb_session" for c in browser.call("Network.getCookies",{"urls":[base+"/api/v1/me"]}).get("cookies",[])))
                self.assertEqual(self.server.request("GET","/me",extra_headers={"Cookie":"awb_session="+signout_cookie["value"]})[0],401)
                self.cli(viewer["token"],b,"doctor",base=base)
                browser.close()
                browser=Browser(profile=profile);self.addCleanup(browser.close)
                browser.navigate(url,390,844)
                self.assertTrue(browser.js("state.me===null && !!document.querySelector('[data-form=login]')"))
                browser.close()
                if proxy:proxy.close()
                print(kind+": real Chrome persistent close/reopen, invalid/valid switch, remember preference, sign-out PASS",flush=True)

    def test_legacy_tab_exchange(self):
        plain=self.server.base.removesuffix("/api/v1")
        browser=Browser();self.addCleanup(browser.close)
        browser.navigate(plain+"/")
        browser.js("sessionStorage.setItem('workboard.token',"+json.dumps(self.admin)+")")
        browser.call("Page.reload")
        browser.wait_js("typeof state!=='undefined' && state.me!==null && state.projects.length>0 && !state.loading","one-time old tab exchange")
        self.assertTrue(browser.js("state.session.persistent===false"))
        self.assert_no_secret(browser,self.admin,self.cookie(browser,plain)["value"])
        browser.close()
        print("legacy tab: raw token scrubbed, nonpersistent exchange PASS",flush=True)


class BrowserBootstrap(unittest.TestCase):
    def test_setup_token_revealed_when_session_login_fails(self):
        server=LocalServer();self.addCleanup(server.close)
        server.env["BOARD_UPDATE_CHECKS"]="off"
        secret="synthetic-bootstrap-fixture-not-a-real-credential"
        server.start(initialize=False,setup_secret=secret)
        proxy=PrefixProxy(server.base.removesuffix("/api/v1"),True);self.addCleanup(proxy.close)
        browser=Browser();self.addCleanup(browser.close)
        browser.navigate(proxy.origin+proxy.page)
        proxy.fail_login_next=True
        browser.js("document.querySelector('[data-form=bootstrap] input[name=setup_token]').value="+json.dumps(secret)+";document.querySelector('[data-form=bootstrap]').requestSubmit()")
        browser.wait_js("!!document.querySelector('.invite-secret pre')","first administrator token reveal")
        token=browser.js("document.querySelector('.invite-secret pre').textContent")
        self.assertTrue(token.startswith("awb_"),"setup returned administrator credential")
        self.assertTrue(browser.js("!state.me && !!document.querySelector('[data-action=bootstrap-signin]')"),"failed session does not hide the newly issued token")
        self.assertEqual(server.request("GET","/me",token=token)[0],200)
        browser.js("document.querySelector('[data-action=bootstrap-signin]').click()")
        browser.wait_js("!!document.querySelector('[data-form=login]')","login after saving bootstrap token")
        self.assertFalse(browser.js("document.body.innerText.includes("+json.dumps(token)+") || copyValues.has('reveal-token')"))
        browser.js("document.querySelector('#field-token').value="+json.dumps(token)+";document.querySelector('[data-form=login]').requestSubmit()")
        browser.wait_js("state.me?.role==='admin' && !state.loading && !document.querySelector('#modal').open","new administrator signs in")
        self.assertTrue(browser.js("state.session.persistent===true && !sessionStorage.getItem('workboard.token')"))
        print("bootstrap: administrator token retained through refused cookie login, saved once and signed in PASS",flush=True)


if __name__=="__main__":
    if not CHROME.is_file():raise SystemExit("Set CHROME_PATH to a local Chrome/Chromium executable")
    suite=unittest.TestSuite([BrowserSession("test_browser_session_lifecycle"),BrowserSession("test_legacy_tab_exchange"),BrowserBootstrap("test_setup_token_revealed_when_session_login_fails")])
    result=unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(0 if result.wasSuccessful() else 1)
