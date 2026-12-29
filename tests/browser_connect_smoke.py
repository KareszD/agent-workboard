"""Opt-in real Chrome smoke for one-click Connect an agent and site review.

Run: python -B tests/browser_connect_smoke.py
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

from browser_invitation_smoke import Browser, CHROME
from test_invitation import InvitationContract


class BrowserConnect(InvitationContract):
    def run_setup(self, home, ps, sh, *, expected_ok):
        """Execute the actual displayed setup in an isolated synthetic home."""
        env={k:v for k,v in os.environ.items() if not k.startswith("BOARD_")}
        if os.name == "nt":
            exe=shutil.which("powershell.exe") or shutil.which("pwsh.exe")
            self.assertTrue(exe,"PowerShell setup requires a local PowerShell")
            fixture=home/"synthetic.ps1"
            fixture.write_text("Set-Variable -Name HOME -Value '"+str(home).replace("'","''")+"' -Force\n"+ps+"\n",encoding="utf-8")
            result=subprocess.run([exe,"-NoProfile","-NonInteractive","-File",str(fixture)],env=env,capture_output=True,timeout=25,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        else:
            env["HOME"]=str(home)
            result=subprocess.run(["/bin/sh"],input=sh.encode(),env=env,capture_output=True,timeout=15)
        self.assertEqual(result.returncode==0,expected_ok,"Private connection setup outcome differs (output is not echoed)")

    def assert_private_file(self,path):
        if os.name=="nt":
            exe=shutil.which("powershell.exe") or shutil.which("pwsh.exe")
            code="$f=[IO.FileInfo]::new('"+str(path).replace("'","''")+"');if($PSVersionTable.PSEdition -eq 'Core'){$a=[IO.FileSystemAclExtensions]::GetAccessControl($f)}else{$a=$f.GetAccessControl()};$sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value;$r=@($a.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier]));if($r.Count -ne 1 -or $r[0].IdentityReference.Value -ne $sid -or $r[0].AccessControlType -ne [Security.AccessControl.AccessControlType]::Allow -or $r[0].FileSystemRights -ne [Security.AccessControl.FileSystemRights]::FullControl){throw 'bad file acl'}"
            result=subprocess.run([exe,"-NoProfile","-NonInteractive","-Command",code],capture_output=True,timeout=25,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0));self.assertEqual(result.returncode,0,"Connection file ACL not private")
        else:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode),0o600)
            self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode),0o700)

    def test_connect_agent_and_review_on_site(self):
        a, _ = self.projects
        plain = self.server.base.removesuffix("/api/v1")
        browser = Browser()
        self.addCleanup(browser.close)
        browser.call("Page.addScriptToEvaluateOnNewDocument", {"source": (
            "window.__connectErrors=[];"
            "window.addEventListener('error',e=>window.__connectErrors.push(String(e.message)));"
            "window.addEventListener('unhandledrejection',e=>window.__connectErrors.push(String(e.reason)));"
        )})
        browser.navigate(plain + "/", 1440, 1000)
        browser.login(self.admin, remember=False)
        browser.js("Object.defineProperty(navigator.clipboard,'writeText',{configurable:true,value:async text=>{window.__testClipboard=text}})")
        browser.js("(()=>{const s=document.querySelector('#project-select');s.value=" + json.dumps(a) +
                   ";s.dispatchEvent(new Event('change',{bubbles:true}))})()")
        browser.js("setView('overview')")
        browser.wait_js("state.project===" + json.dumps(a) + "&&state.view==='overview'&&!state.loading&&!state.busy&&!!overviewCurrent()&&!!document.querySelector('.onboarding [data-action=connect-agent]')",
                        "empty onboarding with connect action")
        # Simple primary navigation: four daily destinations, other tools collapsed.
        self.assertEqual(browser.js("document.querySelectorAll('.sidebar > .navigation > button').length"), 4)
        self.assertFalse(browser.js("document.querySelector('#nav-more').open"))
        self.assertGreaterEqual(browser.js("document.querySelectorAll('#nav-more [data-view]').length"), 7)
        # Connect wizard reuses the secure token mint and reveals the two-step setup.
        browser.js("document.querySelector('.onboarding [data-action=connect-agent]').click()")
        browser.wait_js("!!document.querySelector('[data-form=new-token][data-connect=agent]')", "connect form")
        self.assertEqual(browser.js("document.querySelector('[data-form=new-token] [name=role]').value"), "agent")
        self.assertEqual(browser.js("document.querySelector('[data-form=new-token] [name=project]').value"), a)
        browser.js("document.querySelector('#field-name').value='Synthetic Agent';"
                   "document.querySelector('[data-form=new-token]').requestSubmit()")
        browser.wait_js("!!document.querySelector('.connect-reveal')&&!!document.querySelector('[data-copy=connect-env-ps]')", "connect reveal")
        ps = browser.js("copyValues.get('connect-env-ps')")
        sh = browser.js("copyValues.get('connect-env-sh')")
        prompt = browser.js("copyValues.get('connect-prompt')")
        token = next(line.split("=", 1)[1] for line in ps.splitlines() if line.startswith("BOARD_TOKEN="))
        self.assertTrue(token.startswith("awb_"))
        self.assertIn("BOARD_PROJECT=" + a, ps)
        self.assertIn("BOARD_URL=" + plain, ps)
        self.assertTrue(ps.startswith("& {\n") and ps.endswith("\n}"),"One interactive fail-closed script block")
        self.assertIn("SetAccessControl", ps)
        self.assertIn("[IO.FileMode]::CreateNew", ps)
        self.assertIn("chmod 600", sh)
        self.assertIn("BOARD_TOKEN=" + token, sh)
        self.assertNotIn(token, prompt)
        self.assertNotIn("awb_", prompt)
        self.assertIn("boardctl.py skill", prompt)
        self.assertIn("boardctl.py wait-claim --wait-seconds 120", prompt)
        self.assertIn("raw.githubusercontent.com/KareszD/agent-workboard/", prompt)
        path_match=re.search(r"~/.workboard/(tok_[a-f0-9]{24})/agent.env",prompt)
        self.assertIsNotNone(path_match);first_id=path_match.group(1)
        self.assertIn(first_id,ps);self.assertIn(first_id,sh)
        self.assertNotIn("~/.workboard/agent.env",prompt)
        browser.js("document.querySelector('[data-copy=connect-prompt]').click()")
        browser.wait_js("window.__testClipboard===copyValues.get('connect-prompt')", "copy prompt")
        browser.js("document.querySelector('.connect-reveal [data-action=close-modal]').click()")
        browser.wait_js("!document.querySelector('#modal').open", "connect modal closed")
        self.assertTrue(browser.js("(()=>{const s=" + json.dumps(token) +
            ";return !document.body.innerText.includes(s)&&!JSON.stringify(localStorage).includes(s)"
            "&&!JSON.stringify(sessionStorage).includes(s)&&!location.href.includes(s)"
            "&&!copyValues.has('connect-env-ps')&&!copyValues.has('connect-env-sh')&&!copyValues.has('connect-prompt')})()"),
            "one-time connection blocks must clear on close")
        # The new connection is visible immediately.
        browser.js("setView('agents')")
        browser.wait_js("state.view==='agents'&&!state.busy&&!!document.querySelector('.agent-connections .connection-row')", "agent connection listed")
        row = browser.js("document.querySelector('.agent-connections .connection-row').innerText")
        self.assertIn("Synthetic Agent", row)
        self.assertIn("Not observed yet", row)
        self.assertIn(first_id[-8:],row)
        self.assertTrue(browser.js("!!document.querySelector('.agent-connections [data-action=revoke-token]')"))
        # Mint a second distinct credential with the exact same display name, once.
        browser.js("document.querySelector('#view [data-action=connect-agent]').click()")
        browser.wait_js("!!document.querySelector('[data-form=new-token][data-connect=agent]')","second connection form")
        browser.js("document.querySelector('#field-name').value='Synthetic Agent';document.querySelector('[data-form=new-token]').requestSubmit()")
        browser.wait_js("!!document.querySelector('.connect-reveal')","second connection reveal")
        ps2=browser.js("copyValues.get('connect-env-ps')");sh2=browser.js("copyValues.get('connect-env-sh')");prompt2=browser.js("copyValues.get('connect-prompt')")
        token2=next(line.split("=",1)[1] for line in ps2.splitlines() if line.startswith("BOARD_TOKEN="))
        second_id=re.search(r"~/.workboard/(tok_[a-f0-9]{24})/agent.env",prompt2).group(1)
        self.assertNotEqual(first_id,second_id);self.assertTrue(token!=token2)
        for secret in (token,token2):self.assertNotIn(secret,prompt2)
        self.assertIn(second_id,ps2);self.assertIn(second_id,sh2);self.assertNotIn(first_id,prompt2)
        browser.js("document.querySelector('.connect-reveal [data-action=close-modal]').click()")
        browser.wait_js("!document.querySelector('#modal').open&&document.querySelectorAll('.agent-connections .connection-row').length===2","two independent credentials")
        self.assertTrue(browser.js("(()=>{const s="+json.dumps(token2)+";return !document.body.innerText.includes(s)&&!JSON.stringify(localStorage).includes(s)&&!JSON.stringify(sessionStorage).includes(s)&&!location.href.includes(s)&&!copyValues.has('connect-env-ps')&&!copyValues.has('connect-env-sh')&&!copyValues.has('connect-prompt')})()"))
        first_row="document.querySelector('[data-credential-id="+first_id+"]')"
        second_row="document.querySelector('[data-credential-id="+second_id+"]')"
        self.assertTrue(browser.js(first_row+".innerText.includes('Not observed yet')&&"+second_row+".innerText.includes('Not observed yet')"))
        with tempfile.TemporaryDirectory(prefix="workboard-connect-home-") as temp:
            home=Path(temp);legacy=home/".workboard"/"agent.env";legacy.parent.mkdir();legacy.write_bytes(b"old private connection retained\n")
            path1=legacy.parent/first_id/"agent.env";path2=legacy.parent/second_id/"agent.env"
            self.run_setup(home,ps,sh,expected_ok=True);original=path1.read_bytes()
            self.assertTrue(token.encode() in original and token2.encode() not in original);self.assert_private_file(path1)
            self.run_setup(home,ps,sh,expected_ok=False);self.assertTrue(path1.read_bytes()==original)
            self.run_setup(home,ps2,sh2,expected_ok=True);self.assertTrue(path1.read_bytes()==original and token2.encode() in path2.read_bytes());self.assert_private_file(path2)
            self.assertEqual(legacy.read_bytes(),b"old private connection retained\n")
        with tempfile.TemporaryDirectory(prefix="workboard-connect-unsafe-root-") as temp:
            home=Path(temp);root_file=home/".workboard";root_file.write_bytes(b"not a directory\n")
            self.run_setup(home,ps,sh,expected_ok=False)
            self.assertTrue(root_file.is_file() and root_file.read_bytes()==b"not a directory\n")
        # Simulate the first agent following its own pasted prompt.
        task = self.req("POST", f"/projects/{a}/tasks", {"title": "First task from an agent", "kind": "code"},
                        token=self.admin)[1]["task"]["id"]
        lease = self.req("POST", f"/projects/{a}/tasks/{task}/claim", {}, token=token)[1]["lease_id"]
        browser.js("void refresh({force:true})")
        browser.wait_js(first_row+"?.innerText.includes('Active lease')&&"+second_row+"?.innerText.includes('Not observed yet')","same-name unused credential must not inherit active status")
        self.req("POST", f"/projects/{a}/tasks/{task}/submit",
                 {"lease_id": lease, "summary": "Connect flow works end to end.", "evidence": ["Checks passed"]}, token=token)
        browser.js("void refresh({force:true})")
        browser.js("setView('review')")
        browser.wait_js("state.view==='review'&&!!document.querySelector('.review-card')&&!state.busy", "review card")
        browser.wait_js("document.querySelector('.review-card').innerText.includes('Submitted by Synthetic Agent')", "submitter shown")
        card = browser.js("document.querySelector('.review-card').innerText")
        self.assertIn("Connect flow works end to end.", card)
        self.assertIn("Checks passed", card)
        browser.js("document.querySelector('.review-card [data-action=approve]').click()")
        browser.wait_js("document.querySelector('#modal').open&&!!document.querySelector('[data-form=approve]')", "approve modal")
        browser.js("document.querySelector('[data-form=approve] textarea[name=note]').value='Reviewed on site.';"
                   "document.querySelector('[data-form=approve]').requestSubmit()")
        browser.wait_js("!document.querySelector('#modal').open&&!document.querySelector('.review-card')", "approved from site")
        browser.wait_js("!!document.querySelector('.review-history .history-row')", "recent decision listed")
        history = browser.js("document.querySelector('.review-history').innerText")
        self.assertIn("First task from an agent", history)
        self.assertIn("Approved", history)
        # Connected agent is now active, and secondary tools expand on demand.
        browser.js("setView('agents')")
        browser.wait_js("state.view==='agents'&&!state.busy&&!!document.querySelector('.agent-connections .connection-row')", "agents active")
        browser.wait_js(first_row+"?.innerText.includes('Recently seen')&&"+second_row+"?.innerText.includes('Not observed yet')", "recently observed only first identity")
        self.assertTrue(browser.js("!!document.querySelector('.agent-card')"))
        task2=self.req("POST",f"/projects/{a}/tasks",{"title":"Independent same-name agent task"},token=self.admin)[1]["task"]["id"]
        lease2=self.req("POST",f"/projects/{a}/tasks/{task2}/claim",{},token=token2)[1]["lease_id"]
        self.assertEqual(self.req("POST",f"/projects/{a}/tasks/{task2}/submit",{"lease_id":lease2,"summary":"Second identity"},token=token2)[0],200)
        workers=self.req("GET",f"/projects/{a}/workers",token=self.admin)[1]["workers"]
        byid={w["id"]:w for w in workers};key1=byid[first_id]["actor_key"];key2=byid[second_id]["actor_key"]
        self.assertNotEqual(key1,key2);self.assertRegex(key1,r"^[a-f0-9]{16}$");self.assertRegex(key2,r"^[a-f0-9]{16}$")
        # Synthetic last-seen timestamp, only in disposable board, proves stale contact wording.
        with closing(sqlite3.connect(self.server.db)) as c:
            c.execute("UPDATE workboard_workers SET last_seen=? WHERE project_id=? AND id=?",(time.time()-901,a,first_id));c.commit()
        browser.js("void refresh({force:true})")
        browser.wait_js(first_row+"?.innerText.includes('Not seen recently')&&"+second_row+"?.innerText.includes('Recently seen')","separate offline and recent observations")
        self.assertIn("Mission "+key1[:6],browser.js(first_row+".innerText"));self.assertIn("Mission "+key2[:6],browser.js(second_row+".innerText"))
        browser.js("document.querySelector('.agent-connections [data-view-link=mission]').click()")
        browser.wait_js("document.querySelectorAll('#mc-actor-rows [data-actor-key]').length===2","separate same-name measured actors")
        self.assertTrue(browser.js("!!document.querySelector('[data-actor-key=\""+key1+"\"]')&&!!document.querySelector('[data-actor-key=\""+key2+"\"]')"))
        browser.js("setView('settings')")
        browser.wait_js("state.view==='settings'&&!state.busy", "settings view")
        self.assertTrue(browser.js("document.querySelector('#nav-more').open"))
        # Actual rendered version panel consumes compatibility diagnostics from
        # the already-loaded status. No extra request or HTML injection.
        self.assertTrue(browser.js("(()=>{const u=state.update,v=state.version;try{state.update={managed:true,can_install:false,state:'idle',private_compatibility_pending:true,private_compatibility_reason:'Missing SESSION_UI_VERSIONS <img src=x>'};state.version={check_status:'ok',update_available:true,latest_version:'0.5.9'};const n=document.createElement('div');n.innerHTML=versionPanel();return n.textContent.includes('Missing SESSION_UI_VERSIONS <img src=x>')&&!n.querySelector('img')&&!n.querySelector('[data-action=install-update]')}finally{state.update=u;state.version=v}})()"))
        browser.js("setView('overview')")
        browser.wait_js("state.view==='overview'&&!state.busy", "overview again")
        self.assertFalse(browser.js("document.querySelector('#nav-more').open"))
        self.assertEqual(browser.js("window.__connectErrors.length"), 0)


if __name__ == "__main__":
    if not CHROME.is_file():
        raise SystemExit("Set CHROME_PATH to a local Chrome/Chromium executable")
    suite = unittest.TestSuite([BrowserConnect("test_connect_agent_and_review_on_site")])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(0 if result.wasSuccessful() else 1)
