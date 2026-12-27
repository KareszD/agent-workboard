"""Synthetic real Chrome workflow builder and review lifecycle. No model or worker process."""
from __future__ import annotations
import json
import base64
import tempfile
from pathlib import Path
import unittest
from browser_invitation_smoke import Browser, CHROME, PrefixProxy
from test_invitation import InvitationContract

class BrowserWorkflow(InvitationContract):
    def test_workflow(self):
        plain=self.server.base.removesuffix('/api/v1')
        for kind in ('root','prefixed','bridged'):
            with self.subTest(kind=kind):
                project=self.req('POST','/projects',{'name':'Workflow '+kind},self.admin)[1]['project']['id']
                path=f'/projects/{project}'; worker=self.server.provision('Synthetic builder','agent',project)['token']; viewer=self.server.provision('Synthetic observer','viewer',project)['token']
                proxy=PrefixProxy(plain,kind=='bridged') if kind!='root' else None
                if proxy:self.addCleanup(proxy.close)
                b=Browser();self.addCleanup(b.close); b.navigate(plain+'/' if not proxy else proxy.origin+proxy.page,1440 if kind=='root' else 390,900); b.login(self.admin)
                def click(selector):b.js('document.querySelector('+json.dumps(selector)+').click()')
                def wait(selector,label):b.wait_js('!!document.querySelector('+json.dumps(selector)+')',label)
                def submit(form,values=None):
                    for key,val in (values or {}).items():b.js('document.querySelector('+json.dumps(f'form[data-form={form}] [name={key}]')+').value='+json.dumps(val))
                    b.js('document.querySelector('+json.dumps(f'form[data-form={form}]')+').requestSubmit()')
                b.js('document.querySelector("#project-select").value='+json.dumps(project)+';document.querySelector("#project-select").dispatchEvent(new Event("change",{bubbles:true}))');b.wait_js('state.project==='+json.dumps(project)+'&&!state.loading&&!state.busy','active project')
                click('[data-view=workflows]');wait('[data-wf=template]','template catalog');click('[data-wf=template][data-id=quality-pipeline]');wait('.wf-graph','built-in graph')
                self.assertIn('Parallel 2',b.js('document.querySelector(".wf-graph").textContent'))
                self.assertTrue(b.js('document.querySelector(".wf-graph-scroll").getBoundingClientRect().height>250 && document.querySelectorAll(".wf-svg-node").length===5'))
                if kind in ('root','prefixed'):
                    Path(tempfile.gettempdir(), 'workboard-v040-workflow-'+kind+'.png').write_bytes(base64.b64decode(b.call('Page.captureScreenshot',{'format':'png'})['data']))
                click('[data-wf=new-template]');wait('[data-form=wf-meta]','draft details');submit('wf-meta',{'id':'synthetic-flow','title':'Synthetic workflow'});wait('[data-wf=publish]','draft publish')
                b.js('document.querySelector("[data-wf-graph=step-edit][data-key=build]").dispatchEvent(new MouseEvent("click",{bubbles:true}))');wait('[data-form=wf-step]','graph step editing');b.js('document.querySelector("[name=depends_on][value=approve]").checked=true');submit('wf-step');b.wait_js('document.querySelector("[data-wf=publish]").disabled&&document.body.innerText.includes("Dependency cycle")','cycle blocked locally')
                click('[data-wf=step-edit][data-key=build]');wait('[data-form=wf-step]','step correction');b.js('document.querySelector("[name=depends_on][value=approve]").checked=false');submit('wf-step');b.wait_js('!document.querySelector("[data-wf=publish]").disabled','valid graph')
                click('[data-wf=step-add]');wait('[data-form=wf-step]','add branch');submit('wf-step',{'key':'test','title':'Test','role':'test'});b.wait_js('workflow.draft.steps.length===3','add branch');click('[data-wf=step-edit][data-key=test]');wait('[data-form=wf-step]','delete branch');click('[data-wf=delete-step]');submit('wf-delete');b.wait_js('workflow.draft.steps.length===2&&!document.querySelector("#modal").open','deleted branch');click('[data-wf=publish]');wait('[data-form=wf-publish]','publish confirmation');submit('wf-publish');b.wait_js('workflow.template?.id==="synthetic-flow"&&!document.querySelector("#modal").open','version published')
                click('[data-wf=start-preview]');wait('[data-form=wf-preview]','preview form');submit('wf-preview',{'title':'Synthetic run','brief':'Check quality.'});wait('[data-form=wf-start]','read-only preview');self.assertEqual(self.req('GET',path+'/tasks',token=self.admin)[1]['total'],0)
                b.js('document.querySelector("[name=confirm]").checked=true');submit('wf-start');b.wait_js('workflow.detail?.steps?.length===2&&!document.querySelector("#modal").open&&!state.busy','run created');r=b.js('workflow.detail');rid=r['id'];tid=r['steps'][0]['task_id'];gate=r['steps'][1]['task_id'];
                self.assertEqual(self.req('GET',path+'/tasks',token=self.admin)[1]['total'],2)
                self.assertTrue(b.js('document.querySelector(".wf-graph-scroll").getBoundingClientRect().right<=innerWidth+1&&document.documentElement.scrollWidth<=innerWidth+1'))
                click('[data-wf=hold]');wait('[data-form=wf-hold]','hold modal');submit('wf-hold',{'reason':'Synthetic hold'});b.wait_js('workflow.detail?.held===true&&!document.querySelector("#modal").open&&!state.busy','hold confirmed');click('[data-wf=hold]');submit('wf-hold',{'reason':'Resume synthetic'});b.wait_js('workflow.detail?.held===false&&!document.querySelector("#modal").open&&!state.busy','resume confirmed')
                receipt=self.req('POST',path+'/tasks/'+tid+'/claim',{},worker);self.assertEqual(receipt[0],200,receipt[1]);lease=receipt[1]['lease_id'];self.assertIn(self.req('POST',path+'/tasks/'+tid+'/submit',{'lease_id':lease,'summary':'Synthetic evidence','evidence':{'checks':['synthetic']}},worker)[0],(200,201))
                b.js('refresh({force:true})');b.wait_js('workflow.detail.steps[0].state==="review"&&!state.busy','review state');click('[data-view=review]');wait('[data-task='+tid+']','review inbox');click('[data-task='+tid+']');wait('[data-action=approve]','approve action');click('[data-action=approve]');wait('[data-form=approve]','approval proof');self.assertEqual(b.js('Number(document.querySelector("[data-form=approve]").dataset.attempt)'),1);submit('approve',{'note':'Synthetic evidence verified'});b.wait_js('!document.querySelector("#modal").open&&!state.busy&&taskById('+json.dumps(tid)+').status==="done"','review approved');b.js('document.querySelector("#task-drawer").close()');wait('[data-wf=run]','gate inbox');click('[data-wf=run]');wait('[data-wf=gate-rework]','gate rework');click('[data-wf=gate-rework]');wait('[data-form=wf-gate]','gate decision');self.assertIn('Implement',b.js('document.querySelector("#wf-affected").innerText'));submit('wf-gate',{'note':'Synthetic rework'});b.wait_js('workflow.detail.steps[0].attempt===2&&!state.busy&&!document.querySelector("#modal").open','reopened exact attempt')
                # Finish attempt 2 through exact task proof, then owner gate.
                receipt=self.req('POST',path+'/tasks/'+tid+'/claim',{},worker);self.assertEqual(receipt[0],200,receipt[1]);lease=receipt[1]['lease_id'];self.assertIn(self.req('POST',path+'/tasks/'+tid+'/submit',{'lease_id':lease,'summary':'Second synthetic evidence','evidence':{'checks':['synthetic-second']}},worker)[0],(200,201))
                b.js('refresh({force:true})');b.wait_js('workflow.detail.steps[0].state==="review"&&!state.busy','second review')
                click('[data-view=review]');click('[data-task='+tid+']');wait('[data-action=approve]','second approve');click('[data-action=approve]');wait('[data-form=approve]','second proof');self.assertEqual(b.js('Number(document.querySelector("[data-form=approve]").dataset.attempt)'),2);submit('approve',{'note':'Second verified evidence'});b.wait_js('!document.querySelector("#modal").open&&!state.busy&&taskById('+json.dumps(tid)+').status==="done"','second review approved');b.js('document.querySelector("#task-drawer").close()');wait('[data-wf=run]','second gate inbox');click('[data-wf=run]');wait('[data-wf=gate-approve]','gate approve');click('[data-wf=gate-approve]');submit('wf-gate',{'note':'All synthetic quality gates passed'});b.wait_js('workflow.detail.state==="completed"&&!state.busy&&!document.querySelector("#modal").open','completed after independent owner approval')
                # Viewer can inspect graph, cannot publish or gate decide.
                b.js('signout()');b.wait_js('!!document.querySelector("[data-form=login]")&&!authBusy','sign out');b.login(viewer);click('[data-view=workflows]');wait('[data-wf=run]','viewer run');click('[data-wf=run]');wait('.wf-graph','viewer run graph');self.assertTrue(b.js('!document.querySelector("[data-wf=new-template]")&&!document.querySelector("[data-wf=hold]")&&!document.querySelector("[data-wf=gate-approve]")'))
                b.close();print(kind+': Chrome DAG builder/preview/start/hold/review/rework/viewer PASS',flush=True)
                if proxy:proxy.close()

if __name__=='__main__':
    if not CHROME.is_file():raise SystemExit('Set CHROME_PATH')
    result=unittest.TextTestRunner(verbosity=2).run(unittest.TestSuite([BrowserWorkflow('test_workflow')]))
    raise SystemExit(0 if result.wasSuccessful() else 1)
