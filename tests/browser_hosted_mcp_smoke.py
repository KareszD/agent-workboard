"""Opt-in real Chrome over synthetic loopback HTTPS prefix. No external connector."""
import base64
import hashlib
import http.client
import json
import os
import shutil
import ssl
import subprocess
import tempfile
import threading
import unittest
from contextlib import suppress
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode,urlsplit,parse_qs

import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import boardctl
from board.http import WorkboardServer
from board.secret_guard import random_credential_payload
from browser_invitation_smoke import Browser,CHROME

ROOT=Path(__file__).resolve().parents[1]
PREFIX="/test-board"
META={"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientCapabilities":{}}
OPENSSL=shutil.which("openssl") or r"C:\Program Files\Git\usr\bin\openssl.exe"


class ProxyHandler(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def forward(self):
        u=urlsplit(self.path)
        if u.path=="/fixture-callback":
            data=b"<!doctype html><title>Synthetic callback</title><p>Fixture only</p>"
            self.send_response(200);self.send_header("Content-Type","text/html");self.send_header("Content-Length",str(len(data)));self.end_headers();self.wfile.write(data);return
        if u.path==PREFIX+"/":
            target="/"
        elif u.path in (PREFIX+"/app.js",PREFIX+"/styles.css") or u.path.startswith(PREFIX+"/api/v1/"):
            target=u.path[len(PREFIX):]
        elif u.path.startswith("/.well-known/"):
            target=u.path
        else:self.send_error(404);return
        if u.query:target+="?"+u.query
        n=int(self.headers.get("Content-Length","0"))
        body=self.rfile.read(n) if n else None
        headers={k:v for k,v in self.headers.items() if k.lower() not in ("connection","accept-encoding")}
        conn=http.client.HTTPConnection("127.0.0.1",self.server.stock_port,timeout=10)
        try:
            conn.request(self.command,target,body=body,headers=headers)
            r=conn.getresponse();data=r.read()
            if target=="/":
                data=data.decode().replace('href="/styles.css"','href="'+PREFIX+'/styles.css"').replace('src="/app.js"','src="'+PREFIX+'/app.js"').encode()
            self.send_response(r.status)
            for k,v in r.getheaders():
                if k.lower()=="set-cookie":v=v.replace("Path=/api/v1/","Path="+PREFIX+"/api/v1/")
                if k.lower() not in ("content-length","date","server","connection","transfer-encoding"):self.send_header(k,v)
            self.send_header("Content-Length",str(len(data)));self.end_headers()
            with suppress(OSError):self.wfile.write(data)
        finally:conn.close()
    do_GET=do_POST=do_DELETE=do_PATCH=forward


class BrowserHosted(unittest.TestCase):
    def start(self,s):
        threading.Thread(target=s.serve_forever,daemon=True).start()
        self.addCleanup(s.server_close);self.addCleanup(s.shutdown)

    def test_https_prefix_consent_and_revocation(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root=Path(tmp.name)
        cert,key=root/"cert.pem",root/"key.pem"
        subprocess.run([OPENSSL,"req","-x509","-newkey","rsa:2048","-nodes","-days","1",
            "-subj","/CN=127.0.0.1","-addext","subjectAltName=IP:127.0.0.1","-keyout",str(key),"-out",str(cert)],
            check=True,capture_output=True,timeout=20)
        proxy=ThreadingHTTPServer(("127.0.0.1",0),ProxyHandler)
        ctx=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER);ctx.load_cert_chain(cert,key)
        proxy.socket=ctx.wrap_socket(proxy.socket,server_side=True)
        origin=f"https://127.0.0.1:{proxy.server_port}"
        resource=origin+PREFIX+"/api/v1/mcp"
        redirect=origin+"/fixture-callback"
        env=patch.dict(os.environ,{"BOARD_MCP_HOSTED":"on","BOARD_BROWSER_ORIGIN":origin,
             "BOARD_MCP_PUBLIC_ORIGIN":origin,"BOARD_MCP_PUBLIC_PREFIX":PREFIX,"BOARD_MCP_PROJECT":"fixture",
             "BOARD_MCP_CLIENTS_JSON":json.dumps([{"client_id":"fixture","redirect_uri":redirect,
             "label":"Synthetic Browser Client","scopes":["workboard:read","workboard:conversation.read"]}]),"BOARD_UPDATE_CHECKS":"off"})
        env.start();self.addCleanup(env.stop)
        board=WorkboardServer(("127.0.0.1",0),root/"board.sqlite",ROOT/"web")
        self.start(board);proxy.stock_port=board.server_port;self.start(proxy)
        admin=board.auth.init("Fixture Admin")["token"]
        a=boardctl.Client(f"http://127.0.0.1:{board.server_port}",admin,"fixture")
        a.request("POST","/account/profile",{"name":"Fixture Admin"})
        a.request("POST","/projects",{"id":"fixture","name":"Fixture"})
        member=a.request("POST","/projects/fixture/members",{"name":"Fixture Human","role":"agent"})[0]["credential"]
        browser=Browser();self.addCleanup(browser.close)
        browser.call("Security.setIgnoreCertificateErrors",{"ignore":True})
        browser.navigate(origin+PREFIX+"/",390,900)
        browser.login(member["token"])
        browser.js("document.querySelector('[data-view=member]').click()")
        browser.wait_js("!!document.querySelector('[data-integration=dot] a')","configured member grant link")
        self.assertTrue(browser.js("document.querySelector('[data-integration=dot]').innerText.includes('Server setup reported')"))
        self.assertEqual(browser.js("document.querySelector('[data-integration=dot] a').href"),origin+PREFIX+"/api/v1/oauth/connections")
        browser.js("document.querySelector('[data-integration=dot] [data-action=integration-details]').click()")
        self.assertTrue(browser.js("document.querySelector('#modal-body').innerText.includes('not a verified ChatGPT connection')"))
        self.assertTrue(browser.js("document.querySelector('#modal-body').innerText.includes("+json.dumps(resource)+")"))
        self.assertFalse(browser.js("document.querySelector('#modal-body').innerText.includes("+json.dumps(member["token"])+")"))
        verifier=random_credential_payload()
        state=random_credential_payload()
        params={"response_type":"code","client_id":"fixture","redirect_uri":redirect,"resource":resource,
                "scope":"workboard:read workboard:conversation.read","state":state,
                "code_challenge":base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode(),
                "code_challenge_method":"S256"}
        browser.call("Page.navigate",{"url":origin+PREFIX+"/api/v1/oauth/authorize?"+urlencode(params)})
        browser.wait_js("document.querySelector('#consent') && !document.querySelector('#consent').hidden","member consent page")
        self.assertTrue(browser.js("document.querySelector('#client').textContent==='Synthetic Browser Client'"))
        self.assertEqual(browser.js("document.querySelector('#resource').textContent"),resource)
        self.assertEqual(browser.js("document.querySelector('#project').textContent"),"fixture")
        self.assertTrue(browser.js("document.querySelector('#scopes').textContent.includes('Read task conversations and compact project event pointers')"))
        self.assertFalse(browser.js("location.search.length>0 || document.body.innerText.includes("+json.dumps(member["token"])+")"))
        browser.js("document.querySelector('#approve').click()")
        browser.wait_js("location.pathname==='/fixture-callback'","synthetic callback")
        q=parse_qs(urlsplit(browser.js("location.href")).query)
        self.assertEqual(q["iss"],[origin+PREFIX]);self.assertEqual(q["state"],[state])
        def request(path,body,headers):
            c=http.client.HTTPSConnection("127.0.0.1",proxy.server_port,context=ssl._create_unverified_context(),timeout=10)
            try:
                c.request("POST",PREFIX+path,body,headers);r=c.getresponse();return r.status,json.loads(r.read())
            finally:c.close()
        status,result=request("/api/v1/oauth/token",urlencode({"grant_type":"authorization_code","client_id":"fixture",
                 "code":q["code"][0],"redirect_uri":redirect,"resource":resource,"code_verifier":verifier}),
                 {"Content-Type":"application/x-www-form-urlencoded"})
        self.assertEqual(status,200)
        token=result["access_token"]
        msg=json.dumps({"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"workboard_event_feed","arguments":{"since":0},"_meta":META}})
        headers={"Authorization":"Bearer "+token,"Content-Type":"application/json","Accept":"application/json,text/event-stream",
                 "MCP-Protocol-Version":"2026-07-28","Mcp-Method":"tools/call","Mcp-Name":"workboard_event_feed"}
        self.assertEqual(request("/api/v1/mcp",msg,headers)[0],200)
        browser.call("Page.navigate",{"url":origin+PREFIX+"/api/v1/oauth/connections"})
        browser.wait_js("document.querySelector('#grants').innerText.includes(' - Access token issued - Grant until ')&&document.querySelector('#grants button')!==null","issued access token grant")
        browser.js("document.querySelector('#grants button').click()")
        browser.wait_js("document.querySelector('#grants').innerText.includes(' - Revoked - Grant until ')&&!document.querySelector('#grants button')","revoked grant")
        self.assertEqual(request("/api/v1/mcp",msg,headers)[0],401)


if __name__=="__main__":
    if not CHROME.is_file() or not Path(OPENSSL).is_file():
        raise SystemExit("Set CHROME_PATH and install local OpenSSL")
    unittest.main(verbosity=2)
