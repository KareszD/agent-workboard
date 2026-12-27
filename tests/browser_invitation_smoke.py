"""Opt-in real Chrome synthetic onboarding smoke test.

Requires Chrome/Chromium and the optional websocket-client package for Chrome
DevTools. No browser profile, production records, or real credentials are used.
Run: python -B tests/browser_invitation_smoke.py
"""
from __future__ import annotations

import contextlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from urllib.parse import urlsplit
import unittest

import websocket
from test_invitation import InvitationContract

ROOT=Path(__file__).resolve().parents[1]
CHROME=Path(os.environ.get("CHROME_PATH",r"C:\Program Files\Google\Chrome\Application\chrome.exe"))


class Browser:
    def __init__(self,profile=None):
        self.temp=tempfile.TemporaryDirectory(prefix="workboard-chrome-invite-") if profile is None else None
        self.profile=Path(self.temp.name) if self.temp else Path(profile)
        # Reopening a dedicated synthetic profile must wait for the fresh
        # browser's debug endpoint, not reuse its previous process receipt.
        (self.profile/"DevToolsActivePort").unlink(missing_ok=True)
        self.process=subprocess.Popen([
            str(CHROME), "--headless=new", "--remote-debugging-port=0",
            "--remote-allow-origins=*", "--no-first-run",
            "--disable-default-apps", "--disable-background-networking",
            "--disable-sync", "--disable-extensions",
            "--user-data-dir="+str(self.profile), "about:blank",
        ],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        self.closed=False
        self.ws=None
        self.serial=0
        try:
            self.wait(lambda:(self.profile/"DevToolsActivePort").exists(), "Chrome debug port")
            port=(self.profile/"DevToolsActivePort").read_text().splitlines()[0]
            endpoint="http://127.0.0.1:"+port+"/json"
            pages=json.loads(urllib.request.urlopen(endpoint,timeout=5).read())
            target=next(p["webSocketDebuggerUrl"] for p in pages if p["type"]=="page")
            self.ws=websocket.create_connection(target,timeout=10,suppress_origin=True)
            self.call("Page.enable")
            self.call("Runtime.enable")
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.closed:return
        self.closed=True
        if self.ws:
            with contextlib.suppress(Exception):
                self.call("Browser.close")
            self.ws.close()
        if self.process.poll() is None:
            try:self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:self.process.terminate();self.process.wait(timeout=10)
        if self.temp:self.temp.cleanup()

    def call(self,method,params=None):
        self.serial+=1
        seq=self.serial
        self.ws.send(json.dumps({"id":seq,"method":method,"params":params or {}}))
        while True:
            msg=json.loads(self.ws.recv())
            if msg.get("id")!=seq:continue
            if "error" in msg:raise AssertionError("CDP command failed: "+method)
            return msg.get("result",{})

    def js(self,expression):
        result=self.call("Runtime.evaluate",{"expression":expression,"returnByValue":True,"awaitPromise":True})
        if "exceptionDetails" in result:raise AssertionError("Browser expression failed")
        return result.get("result",{}).get("value")

    def wait(self,condition,label,timeout=15):
        end=time.monotonic()+timeout
        while time.monotonic()<end:
            try:
                if condition():return
            except (OSError,ValueError,KeyError,websocket.WebSocketTimeoutException):
                pass
            time.sleep(.08)
        raise AssertionError("Timed out: "+label)

    def wait_js(self,expr,label):
        self.wait(lambda:self.js(expr),label)

    def navigate(self,url,width=1280,height=800,expect_login=True):
        self.call("Emulation.setDeviceMetricsOverride",{"width":width,"height":height,"deviceScaleFactor":1,"mobile":width<600})
        self.call("Page.navigate",{"url":url})
        if expect_login:self.wait_js("!!document.querySelector('[data-form=login]')","login form")
        else:self.wait_js("typeof state!=='undefined' && state.me!==null && !state.loading && !document.querySelector('#modal').open","remembered browser session")
        # Capture explicit copy calls without touching the actual system clipboard.
        self.js("Object.defineProperty(navigator.clipboard,'writeText',{configurable:true,value:async text=>{window.__testClipboard=text}})")
        self.js("localStorage.setItem('workboard.autoUpdate','no')")

    def login(self,token,remember=True):
        self.js("document.querySelector('#field-token').value="+json.dumps(token)+";document.querySelector('[data-form=login] input[name=remember]').checked="+str(remember).lower()+";document.querySelector('[data-form=login]').requestSubmit()")
        self.wait_js("state.me!==null && state.projects.length>0 && !state.loading && !document.querySelector('#modal').open","signed in board")

    def invite(self,name,role,project):
        self.js("document.querySelector('#invite-member').click()")
        self.wait_js("!!document.querySelector('[data-form=invite-member]')","invite form")
        if self.js("document.querySelector('input[name=role]:checked').value")!="viewer":
            raise AssertionError("viewer must be default")
        self.js("document.querySelector('#field-name').value="+json.dumps(name)+";document.querySelector('#field-project').value="+json.dumps(project)+";document.querySelector('input[name=role][value="+role+"]').checked=true;document.querySelector('[data-form=invite-member]').requestSubmit()")
        self.wait_js("!!document.querySelector('.invite-secret pre')","one-time reveal")
        secret=self.js("document.querySelector('.invite-secret pre').textContent")
        self.js("document.querySelector('[data-copy=reveal-token]').click()")
        self.wait_js("window.__testClipboard===document.querySelector('.invite-secret pre').textContent","explicit token copy")
        self.js("window.__testClipboard='';document.querySelector('[data-copy=invite-instructions]').click()")
        self.wait_js("window.__testClipboard.length>0","instruction copy")
        instructions=self.js("window.__testClipboard")
        if secret in instructions or "awb_" in instructions:raise AssertionError("credential embedded in instructions")
        self.js("document.querySelector('#modal button[data-action=close-modal]').click();window.__testClipboard=''")
        self.wait_js("!document.querySelector('#modal').open && !copyValues.has('reveal-token') && !copyValues.has('invite-instructions') && !copyValues.has('invite-signin')","one-time reveal cleared")
        if self.js("document.body.innerText.includes("+json.dumps(secret)+") || JSON.stringify(localStorage).includes("+json.dumps(secret)+") || JSON.stringify(sessionStorage).includes("+json.dumps(secret)+") || location.href.includes("+json.dumps(secret)+")"):
            raise AssertionError("revealed credential retained in page or storage")
        return secret,instructions


class PrefixProxy:
    """Only forwards synthetic loopback server and exact static/API paths."""
    def __init__(self,source,bridged=False):
        self.upstream=urlsplit(source)
        self.bridged=bridged
        self.mount="/test-board"
        self.page="/fake/projects/demo/" if bridged else self.mount+"/"
        self.closed=False
        self.delayed=threading.Event()
        self.resume=threading.Event()
        self.delay_next=False
        self.drop_next=False
        self.fail_login_next=False
        outer=self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*a):pass
            def do_GET(self):self.forward()
            def do_POST(self):self.forward()
            def do_DELETE(self):self.forward()
            def do_PATCH(self):self.forward()
            def forward(self):
                u=urlsplit(self.path)
                path=u.path
                if outer.bridged and path==outer.mount+"/private/bridge.js":
                    data=("const originalFetch=window.fetch.bind(window);window.fetch=(input,init)=>originalFetch(typeof input==='string'&&input.startsWith('/api/v1/')?"+json.dumps(outer.mount)+"+input:input,init);").encode()
                    self.send_response(200);self.send_header("Content-Type","text/javascript");self.send_header("Content-Length",str(len(data)));self.end_headers();self.wfile.write(data);return
                asset=outer.mount+("/runtime/" if outer.bridged else "/")
                if path==outer.page:target="/"
                elif path in (asset+"app.js",asset+"styles.css"):target="/"+path.rsplit("/",1)[1]
                elif path.startswith(outer.mount+"/api/v1/"):target=path[len(outer.mount):]
                else:self.send_error(404);return
                if u.query:target+="?"+u.query
                if target=="/api/v1/session/login" and self.command=="POST" and outer.fail_login_next:
                    outer.fail_login_next=False
                    self.send_error(503);return
                n=int(self.headers.get("Content-Length","0"))
                body=self.rfile.read(n) if n else None
                headers={k:v for k,v in self.headers.items() if k.lower() not in ("connection","host","accept-encoding")}
                headers["Host"]=self.headers.get("Host")
                conn=http.client.HTTPConnection(outer.upstream.hostname,outer.upstream.port,timeout=10)
                try:
                    conn.request(self.command,target,body=body,headers=headers)
                    resp=conn.getresponse();data=resp.read()
                    if target=="/":
                        html=data.decode().replace('href="/styles.css"','href="'+asset+'styles.css"').replace('src="/app.js"','src="'+asset+'app.js"')
                        if outer.bridged:html=html.replace("<script defer src=",'<script src="'+outer.mount+'/private/bridge.js"></script><script defer src=',1)
                        data=html.encode()
                    if (target=="/api/v1/tokens" or target.startswith("/api/v1/projects/") and target.endswith("/members")) and self.command=="POST" and outer.drop_next:
                        outer.drop_next=False
                        self.close_connection=True
                        return
                    if (target=="/api/v1/tokens" or target.startswith("/api/v1/projects/") and target.endswith("/members")) and self.command=="POST" and outer.delay_next:
                        outer.delay_next=False
                        outer.delayed.set()
                        outer.resume.wait(10)
                    self.send_response(resp.status)
                    for k,v in resp.getheaders():
                        if k.lower()=="set-cookie" and v.startswith("awb_session="):
                            v=v.replace("Path=/api/v1/", "Path="+outer.mount+("/" if outer.bridged else "/api/v1/"))
                        if k.lower() not in ("content-length","date","server","connection","transfer-encoding"):self.send_header(k,v)
                    self.send_header("Content-Length",str(len(data)));self.end_headers()
                    with contextlib.suppress(BrokenPipeError,ConnectionResetError,ConnectionAbortedError):
                        self.wfile.write(data)
                finally:conn.close()

        self.httpd=ThreadingHTTPServer(("127.0.0.1",0),Handler)
        self.thread=threading.Thread(target=self.httpd.serve_forever,daemon=True);self.thread.start()
        self.origin="http://127.0.0.1:"+str(self.httpd.server_port)
    def close(self):
        if self.closed:return
        self.closed=True
        self.resume.set();self.httpd.shutdown();self.httpd.server_close();self.thread.join(5)


class BrowserInvite(InvitationContract):
    # Reuse setup/CLI helpers but only this opt-in browser test is loaded.
    def test_browser_invites(self):
        a,b=self.projects
        plain=self.server.base.removesuffix("/api/v1")
        for kind in ("root","prefixed","bridged"):
            with self.subTest(kind=kind):
                proxy=None
                if kind!="root":
                    proxy=PrefixProxy(plain,kind=="bridged");self.addCleanup(proxy.close)
                url=plain+"/" if proxy is None else proxy.origin+proxy.page
                base=plain if proxy is None else proxy.origin+proxy.mount
                browser=Browser();self.addCleanup(browser.close)
                browser.navigate(url,390 if kind!="root" else 1280,844)
                browser.login(self.admin)
                # The browser must remain locked for a v0.2.0-style terminal
                # receipt while request controls are still draining.
                self.assertTrue(browser.js("""(()=>{
                    const previous=state.update,health=state.health;
                    const ok={status:'ok',version:'0.2.0',maintenance:false,quiesced:false};
                    const receipt={managed:true,state:'rolled_back',installed_version:'0.2.0'};
                    acceptUpdateStatus({...receipt,draining:true},ok);
                    const draining=updateLocked()&&!state.rollbackVerified;
                    acceptUpdateStatus({...receipt,draining:false,quiesced:true},ok);
                    const frozen=updateLocked()&&!state.rollbackVerified;
                    acceptUpdateStatus({...receipt,draining:false,quiesced:false},ok);
                    const recovered=!updateLocked()&&state.rollbackVerified;
                    acceptUpdateStatus(previous,health);
                    return draining&&frozen&&recovered;
                })()"""),"terminal receipt must not unlock draining/frozen browser")
                browser.wait_js("!document.querySelector('#invite-member').hidden && !document.querySelector('#invite-member').disabled","accessible invite button")
                self.assertTrue(browser.js("(()=>{const b=document.querySelector('#invite-member').getBoundingClientRect();return b.left>=0 && b.right<=innerWidth && b.width>40})()"),"invite not clipped at mobile viewport")
                browser.js("document.querySelector('#invite-member').click();document.querySelector('#field-name').value='Synthetic <Viewer>';document.querySelector('[data-form=invite-member]').requestSubmit()")
                browser.wait_js("!!document.querySelector('.dialog-error:not([hidden])')","invalid unsafe member name")
                self.assertTrue(browser.js("!document.querySelector('.invite-secret')"))
                browser.js("document.querySelector('#modal [data-action=close-modal]').click()")
                viewer,instructions=browser.invite("Synthetic (Viewer) "+kind,"viewer",b)
                self.assertIn(url,instructions)
                self.assertIn("read-only",instructions)
                self.assertNotIn(viewer,instructions)
                self.cli(viewer,b,"doctor",base=base)
                self.cli(viewer,a,"stats",ok=False,base=base)
                agent,setup=browser.invite("Synthetic Agent "+kind,"agent",a)
                self.assertIn("BOARD_URL="+base,setup)
                self.assertIn("BOARD_PROJECT="+a,setup)
                self.assertIn("boardctl.py doctor",setup)
                self.assertNotIn(agent,setup)
                self.cli(agent,a,"doctor",base=base)
                self.cli(agent,b,"stats",ok=False,base=base)
                browser.js("document.querySelector('#project-select').value="+json.dumps(b)+";document.querySelector('#project-select').dispatchEvent(new Event('change',{bubbles:true}))")
                browser.wait_js("state.project==="+json.dumps(b)+"&&!state.loading&&!state.busy","viewer project")
                browser.js("document.querySelector('[data-view=member]').click()")
                browser.wait_js("Array.from(document.querySelectorAll('[data-credential-row]')).some(r=>r.innerText.includes('Synthetic (Viewer) "+kind+"'))","member credential list")
                # Revoke the viewer's personal human credential in its
                # scoped project, not the global legacy token table.
                browser.js("Array.from(document.querySelectorAll('[data-credential-row]')).find(r=>r.innerText.includes('Synthetic (Viewer) "+kind+"')).querySelector('[data-action=revoke-member-credential]').click()")
                browser.js("document.querySelector('[data-form=member-credential-revoke]').requestSubmit()")
                browser.wait_js("Array.from(document.querySelectorAll('[data-credential-row]')).some(r=>r.innerText.includes('Synthetic (Viewer) "+kind+"')&&r.innerText.includes('Revoked'))","revoked row")
                self.cli(viewer,b,"stats",ok=False,base=base)
                if kind=="root":
                    # Simulate the lifecycle event that precedes a cached
                    # page restore; the one-time DOM/map must be gone.
                    browser.js("document.querySelector('#invite-member').click();document.querySelector('#field-name').value='Synthetic lifecycle invite';document.querySelector('[data-form=invite-member]').requestSubmit()")
                    browser.wait_js("!!document.querySelector('.invite-secret pre')","lifecycle reveal")
                    browser.js("dispatchEvent(new PageTransitionEvent('pagehide',{persisted:true}))")
                    self.assertTrue(browser.js("!document.querySelector('.invite-secret') && !copyValues.has('reveal-token')"))
                # Same real browser, signed in through the newly issued worker.
                browser.js("signout()")
                browser.wait_js("!!document.querySelector('[data-form=login]')","sign-out")
                browser.login(agent)
                self.assertTrue(browser.js("document.querySelector('#invite-member').hidden && !document.querySelector('[data-action=change-member-role]')"))
                if kind=="bridged":
                    # Commit a mint upstream, hold the response, invalidate the
                    # browser session, then ensure the late secret never appears.
                    browser.js("signout()");browser.wait_js("!!document.querySelector('[data-form=login]')","admin sign-in form")
                    browser.login(self.admin)
                    proxy.delay_next=True
                    browser.js("document.querySelector('#invite-member').click();document.querySelector('#field-name').value='Synthetic delayed';document.querySelector('[data-form=invite-member]').requestSubmit()")
                    self.assertTrue(proxy.delayed.wait(10),"synthetic request reached server")
                    browser.js("signout()")
                    browser.wait_js("!!document.querySelector('[data-form=login]')","session invalidated")
                    proxy.resume.set()
                    time.sleep(.6)
                    self.assertTrue(browser.js("!document.querySelector('.invite-secret') && !copyValues.has('reveal-token') && state.me===null"))
                    # Simulate a lost response after server commit. Review
                    # members replaces submit, and implicit Enter/requestSubmit
                    # may not cause another mint.
                    browser.login(self.admin)
                    proxy.drop_next=True
                    browser.js("document.querySelector('#invite-member').click();document.querySelector('#field-name').value='Synthetic unknown outcome';document.querySelector('[data-form=invite-member]').requestSubmit()")
                    browser.wait_js("!!document.querySelector('[data-form=invite-member][data-mint-uncertain=true]')","unknown issuance review guard")
                    browser.js("document.querySelector('[data-form=invite-member]').requestSubmit()")
                    time.sleep(.8)
                    current=browser.js("state.project")
                    status,listed,_=self.req("GET",f"/projects/{current}/credentials",token=self.admin)
                    self.assertEqual(status,200)
                    self.assertEqual(sum(r["name"]=="Synthetic unknown outcome" for r in listed["credentials"]),1)
                    self.assertTrue(browser.js("!document.querySelector('.invite-secret') && !copyValues.has('reveal-token')"))
                    browser.js("document.querySelector('[data-action=review-member-workspace]').click()")
                    browser.wait_js("document.querySelector('#member-team')?.innerText.includes('Synthetic unknown outcome')","review existing uncertain member")

                browser.close()
                # A browser's explicit closure precedes its outer proxy cleanup.
                if proxy:proxy.close()
                # cleanup callbacks are idempotent where possible; use wrappers below.
                print(kind+": real Chrome invite/revoke/CLI PASS",flush=True)


if __name__=="__main__":
    if not CHROME.is_file():raise SystemExit("Set CHROME_PATH to a local Chrome/Chromium executable")
    suite=unittest.TestSuite([BrowserInvite("test_browser_invites")])
    result=unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(0 if result.wasSuccessful() else 1)
