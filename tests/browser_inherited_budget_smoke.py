"""Synthetic browser proof of non-weakenable inherited member budget caps."""
from __future__ import annotations
import json,unittest
from browser_invitation_smoke import Browser, CHROME, PrefixProxy
from test_invitation import InvitationContract

class BrowserInheritedBudget(InvitationContract):
    def test_inheritance(self):
        plain=self.server.base.removesuffix('/api/v1')
        for kind in ('root','prefixed','bridged'):
            with self.subTest(kind=kind):
                project=self.req('POST','/projects',{'name':'Inherited budget '+kind},self.admin)[1]['project']['id']; path=f'/projects/{project}'; o=path+'/oversight'
                old=self.server.provision('Synthetic predecessor','agent',project); viewer=self.server.provision('Synthetic viewer','viewer',project)['token']; oldid=old['id']; oldtoken=old['token']
                def ok(method,route,body=None,token=None):
                    status,res,_=self.req(method,route,body,token or self.admin);self.assertLess(status,300,res);return res
                legacy=ok('POST',path+'/tasks',{'title':'Legacy usage fixture'})['task']['id']; lease=ok('POST',path+'/tasks/'+legacy+'/claim',{},oldtoken)['lease_id'];ok('POST',o+'/usage/'+legacy,{'lease_id':lease,'report_id':'legacy-usage','provider':'local','model_tier':'basic','input_tokens':10,'output_tokens':4,'reported_usd_micros':7},oldtoken);ok('POST',path+'/tasks/'+legacy+'/release',{'lease_id':lease},oldtoken)
                ok('PATCH',o+'/policy/'+oldid,{'daily_reported_tokens':14}); member=ok('POST','/account/profile',{'name':'Budget member '+kind},oldtoken)['member'];mid=member['id']; parent=ok('POST',path+'/members/'+mid+'/credentials',{})['credential']; newtoken=parent['token'];pair=ok('POST',path+'/pairings',{'label':'Synthetic paired PC','kind':'cli','ttl_seconds':300},newtoken);status,data,_=self.server.request('POST','/pairings/redeem',{'code':pair['code']},None);self.assertLess(status,300);child=data['credential']['token'];rid=ok('POST',path+'/runners/register',{'label':'Synthetic paired PC','kind':'cli','ready':True,'reason':'ready'},child)['runner']['id'];ok('PATCH',path+'/runners/'+rid,{'enabled':True});ok('PATCH',o+'/capabilities/'+rid,{'languages':['python'],'model_tiers':['basic']},child);ok('PATCH',path+'/routing',{'mode':'mixed','runner_id':None});t=ok('POST',path+'/tasks',{'title':'Member-owned candidate'},newtoken)['task']['id'];ok('DELETE',path+'/credentials/'+oldid,{})
                for token,payload in ((newtoken,{}),(child,{'runner_id':rid})):self.assertEqual(self.req('POST',path+'/tasks/'+t+'/claim',payload,token)[0],409)
                proxy=PrefixProxy(plain,kind=='bridged') if kind!='root' else None
                if proxy:self.addCleanup(proxy.close)
                b=Browser();self.addCleanup(b.close);b.navigate(plain+'/' if not proxy else proxy.origin+proxy.page,1440 if kind=='root' else 390,900);b.login(self.admin)
                def click(sel): b.js('document.querySelector('+json.dumps(sel)+').click()')
                def wait(sel,label): b.wait_js('!!document.querySelector('+json.dumps(sel)+')',label)
                def select_project():
                    b.js('document.querySelector("#project-select").value='+json.dumps(project)+';document.querySelector("#project-select").dispatchEvent(new Event("change",{bubbles:true}))');b.wait_js('state.project==='+json.dumps(project)+'&&!state.loading&&!state.busy','active project')
                def budgets():
                    click('[data-view=oversight]');b.wait_js('!!oversight.summary&&!oversight.busy','oversight snapshot');click('[data-ov=section][data-section=budgets]');b.wait_js('oversight.section==="budgets"&&!oversight.busy&&!!document.querySelector(".ov-budget-row")','budgets')
                def signout():b.js('signout()');b.wait_js('!!document.querySelector("[data-form=login]")&&!authBusy','sign out')
                select_project();budgets();memberrow='[data-subject='+mid+']';inherited='[data-subject='+oldid+']';wait(memberrow,'effective member row');wait(inherited,'inherited policy row')
                self.assertIn('Effective member-wide limits',b.js('document.querySelector('+json.dumps(memberrow)+').innerText'));self.assertIn('14 / 14',b.js('document.querySelector('+json.dumps(memberrow)+').innerText'));self.assertIn('Configured direct member limits',b.js('document.querySelector('+json.dumps(memberrow)+').innerText'));self.assertIn('inherited member-wide cap',b.js('document.querySelector('+json.dumps(inherited)+').innerText'));self.assertFalse(b.js('!!document.querySelector('+json.dumps(inherited+' [data-ov=policy]')+')'));self.assertNotIn('14 / 14',b.js('document.querySelector('+json.dumps(inherited)+').innerText'))
                # Editing direct member budget cannot silently weaken the inherited cap.
                click(memberrow+' [data-ov=policy]');wait('[data-form=ov-policy]','member policy editor');self.assertIn('Direct member policy only',b.js('document.querySelector("#modal").innerText'));b.js('document.querySelector("[name=daily_reported_tokens]").value="100";document.querySelector("[name=confirm]").checked=true;document.querySelector("[data-form=ov-policy]").requestSubmit()');b.wait_js('!document.querySelector("#modal").open&&!oversight.busy&&ovSubject('+json.dumps(mid)+').policy.daily_reported_tokens===100','direct policy saved');self.assertEqual(b.js('ovSubject('+json.dumps(mid)+').effective_policy.daily_reported_tokens'),14);self.assertEqual(self.req('POST',path+'/tasks/'+t+'/claim',{'runner_id':rid},child)[0],409)
                # Close without approval; cap remains unchanged. Scope-wide clearance must be explicit.
                click(inherited+' [data-ov=clear-inherited]');wait('[data-form=ov-clear-inherited]','clear-only modal');self.assertFalse(b.js('document.querySelector("[data-form=ov-clear-inherited]").checkValidity()'));self.assertIn('can expand future claim admission',b.js('document.querySelector("#modal").innerText'));self.assertFalse(b.js('!!document.querySelector("[data-form=ov-clear-inherited] [name=daily_reported_tokens]")'));click('#modal [data-action=close-modal]');self.assertEqual(self.req('POST',path+'/tasks/'+t+'/claim',{},newtoken)[0],409)
                signout();b.login(newtoken);select_project();budgets();self.assertIn('Effective member-wide limits',b.js('document.querySelector('+json.dumps(memberrow)+').innerText'));self.assertIn('14 / 14',b.js('document.querySelector('+json.dumps(memberrow)+').innerText'));self.assertFalse(b.js('!!document.querySelector("[data-ov=clear-inherited]")||!!document.querySelector("[data-ov=policy]")||JSON.stringify(oversight.summary).includes('+json.dumps(oldid)+')'));b.js('openTask('+json.dumps(t)+')');b.wait_js('!!ovTask.data.requirements&&!ovTask.busy','advisory task');self.assertEqual(b.js('ovTask.data.requirements.candidates.length'),0);self.assertIn('claim-budget gates',b.js('document.querySelector("#task-oversight").innerText'));b.js('document.querySelector("#task-drawer").close()')
                signout();b.login(viewer);select_project();budgets();self.assertEqual(b.js('oversight.summary.policy.subjects.length'),1);self.assertFalse(b.js('!!document.querySelector("[data-ov=clear-inherited]")||!!document.querySelector("[data-ov=policy]")'))
                signout();b.login(self.admin);select_project();budgets();click(inherited+' [data-ov=clear-inherited]');wait('[data-form=ov-clear-inherited]','clear confirmed modal');b.js('document.querySelector("[name=confirm]").checked=true;document.querySelector("[data-form=ov-clear-inherited]").requestSubmit()');b.wait_js('!document.querySelector("#modal").open&&!oversight.busy&&!oversight.summary.policy.subjects.some(x=>x.subject_id==='+json.dumps(oldid)+')','explicit inherited cap cleared');self.assertEqual(b.js('ovSubject('+json.dumps(mid)+').policy.daily_reported_tokens'),100);self.assertEqual(self.req('POST',path+'/tasks/'+t+'/claim',{'runner_id':rid},child)[0],200);self.assertTrue(b.js('document.documentElement.scrollWidth<=innerWidth+1'))
                b.close();print(kind+': Chrome inherited member cap, rotation/paired denial, owner clear-only, viewer scope PASS',flush=True)
                if proxy:proxy.close()

if __name__=='__main__':
    if not CHROME.is_file():raise SystemExit('Set CHROME_PATH')
    result=unittest.TextTestRunner(verbosity=2).run(unittest.TestSuite([BrowserInheritedBudget('test_inheritance')]));raise SystemExit(0 if result.wasSuccessful() else 1)
