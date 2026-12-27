"""Synthetic browser integration of durable collaboration and event feed. No providers."""
from __future__ import annotations
import json
import unittest
from browser_invitation_smoke import Browser, CHROME, PrefixProxy
from test_invitation import InvitationContract

class BrowserCollaboration(InvitationContract):
    def test_chat(self):
        plain=self.server.base.removesuffix('/api/v1')
        for kind in ('root','prefixed','bridged'):
            with self.subTest(kind=kind):
                project=self.req('POST','/projects',{'name':'Collaboration '+kind},self.admin)[1]['project']['id']; path=f'/projects/{project}'
                worker=self.server.provision('Synthetic worker','agent',project)['token']; viewer=self.server.provision('Synthetic viewer','viewer',project)['token']
                t=self.req('POST',path+'/tasks',{'title':'Synthetic collaboration task'},self.admin)[1]['task']['id']; claim=self.req('POST',path+'/tasks/'+t+'/claim',{},worker);self.assertEqual(claim[0],200,claim[1]);lease=claim[1]['lease_id']
                endpoint=path+'/tasks/'+t+'/messages'
                h=self.req('POST',endpoint,{'message_key':'synthetic-handoff-1','type':'handoff','body':'Handoff context','data':{'progress':'Patch complete','next_action':'Check evidence','files':['src/parser.py']},'lease_id':lease},worker);self.assertIn(h[0],(200,201),h[1]);handoff=h[1]['message']['id']
                e=self.req('POST',endpoint,{'message_key':'synthetic-escalation-1','type':'escalation','body':'A blocker needs owner input','data':{'category':'blocker','priority':'P1','requested_decision':'Confirm acceptance criteria'}},worker);self.assertIn(e[0],(200,201),e[1]);escalation=e[1]['message']['id']
                proxy=PrefixProxy(plain,kind=='bridged') if kind!='root' else None
                if proxy:self.addCleanup(proxy.close)
                b=Browser();self.addCleanup(b.close);b.navigate(plain+'/' if not proxy else proxy.origin+proxy.page,1440 if kind=='root' else 390,900);b.login(self.admin)
                def click(sel): b.js('document.querySelector('+json.dumps(sel)+').click()')
                def wait(sel,label): b.wait_js('!!document.querySelector('+json.dumps(sel)+')',label)
                def submit(form,values=None):
                    for key,val in (values or {}).items():b.js('document.querySelector('+json.dumps(f'form[data-form={form}] [name={key}]')+').value='+json.dumps(val))
                    b.js('document.querySelector('+json.dumps(f'form[data-form={form}]')+').requestSubmit()')
                b.js('document.querySelector("#project-select").value='+json.dumps(project)+';document.querySelector("#project-select").dispatchEvent(new Event("change",{bubbles:true}))');b.wait_js('state.project==='+json.dumps(project)+'&&!state.loading&&!state.busy','active project')
                b.js('openTask('+json.dumps(t)+')');b.wait_js('chat.rows.length===2&&!!document.querySelector(".chat-message.handoff")','fenced handoff shown');self.assertIn('Patch complete',b.js('document.querySelector(".chat-message.handoff").innerText'));self.assertFalse(b.js('document.body.innerText.includes('+json.dumps(lease)+')'))
                click('[data-chat=compose][data-kind=discussion]');wait('[data-form=chat-post]','compose');b.wait_js('!!document.querySelector("#chat-mention-list [name=mentions]")','scoped actor directory');b.js('document.querySelector("#chat-mention-list [name=mentions]").checked=true');submit('chat-post',{'body':'Synthetic note <script>alert(1)</script>'});b.wait_js('chat.rows.length===3&&!document.querySelector("#modal").open','message posted');self.assertIn('<script>alert(1)</script>',b.js('document.querySelector(".chat-message.discussion").innerText'));self.assertTrue(b.js('!document.querySelector(".chat-message.discussion script")'))
                click('[data-chat=compose][data-kind=decision][data-reference='+escalation+']');wait('[data-form=chat-post]','advisory decision');submit('chat-post',{'body':'Record a suggestion, do not approve task','disposition':'recommend'});b.wait_js('chat.rows.length===4&&!document.querySelector("#modal").open','decision recorded');self.assertEqual(self.req('GET',path+'/tasks/'+t,token=self.admin)[1]['task']['status'],'in_progress')
                click('[data-chat=compose][data-kind=ack][data-reference='+handoff+']');wait('[data-form=chat-post]','ack form');submit('chat-post');b.wait_js('chat.rows.length===5&&!document.querySelector("#modal").open','ack recorded');self.assertEqual(self.req('GET',path+'/tasks/'+t,token=self.admin)[1]['task']['status'],'in_progress')
                self.assertTrue(b.js('document.querySelector(".chat-panel").getBoundingClientRect().right<=innerWidth+1&&document.documentElement.scrollWidth<=innerWidth+1'))
                b.js('document.querySelector("#task-drawer").close()');click('[data-view=activity]');wait('.feed-panel','event feed');click('[data-chat=feed-latest]');b.wait_js('compactFeed.outcome==="Watching new changes"&&!compactFeed.busy','watch cursor');click('[data-chat=feed-wait]');b.wait_js('compactFeed.busy===true','bounded wait');posted=self.req('POST',endpoint,{'message_key':'synthetic-live-message','type':'discussion','body':'Live synthetic event','data':{}},worker);self.assertIn(posted[0],(200,201));mid=posted[1]['message']['id'];b.wait_js('compactFeed.rows.some(x=>x.message_id==='+json.dumps(mid)+')&&!compactFeed.busy','event received');click('[data-chat=open-reference][data-id='+mid+']');wait('.modal-content .chat-message','exact message drilldown');self.assertIn('Live synthetic event',b.js('document.querySelector(".modal-content .chat-message").innerText'));click('#modal [data-action=close-modal]')
                b.js('signout()');b.wait_js('!!document.querySelector("[data-form=login]")&&!authBusy','sign out');b.login(viewer);b.js('openTask('+json.dumps(t)+')');b.wait_js('chat.rows.length===6','viewer read chat');self.assertFalse(b.js('!!document.querySelector("[data-chat=compose]")'));self.assertFalse(b.js('!!document.querySelector(".chat-panel input[name=lease_id]")'))
                b.close();print(kind+': Chrome scoped handoff/discussion/mention/escalation/advisory/ack/event wait/viewer PASS',flush=True)
                if proxy:proxy.close()

if __name__=='__main__':
    if not CHROME.is_file():raise SystemExit('Set CHROME_PATH')
    res=unittest.TextTestRunner(verbosity=2).run(unittest.TestSuite([BrowserCollaboration('test_chat')]))
    raise SystemExit(0 if res.wasSuccessful() else 1)
