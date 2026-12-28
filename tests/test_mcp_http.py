"""Real HTTP transport, isolated Workboard REST database, synthetic scoped credentials."""
import http.client
import os
import subprocess
import sys
import json
import socket
import tempfile
import threading
import unittest
from pathlib import Path

import boardctl
from board.http import WorkboardServer
from board.mcp_http import HttpServer, mcp
from test_mcp import META, INIT, INITIALIZED, req, call, payload


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        server = WorkboardServer(("127.0.0.1", 0), Path(self.temp.name) / "db.sqlite", Path(__file__).resolve().parents[1] / "web")
        self.start(server)
        url = f"http://127.0.0.1:{server.server_port}"
        self.admin = server.auth.init("fixture")["token"]
        self.url = url
        self.a = boardctl.Client(url, self.admin, "demo")
        for p in ("demo", "other"):
            self.a.request("POST", "/projects", {"id": p, "name": p})
        self.viewer = self.issue("viewer", "viewer", "demo")
        self.agent = self.issue("agent", "agent", "demo")
        self.other = self.issue("other", "agent", "other")
        self.http = HttpServer(0, url, "demo", allow_write=True)
        self.start(self.http)

    def start(self, server):
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def issue(self, name, role, project):
        return self.a.request("POST", "/tokens", {"name": name, "role": role, "project": project})[0]

    def rpc(self, message=None, *, credential=None, headers=None, raw=None, path="/mcp", method="POST"):
        h = {"Accept":"application/json, text/event-stream", "Content-Type":"application/json"}
        if credential:
            h["Authorization"] = "Bearer " + credential
        if isinstance(message, dict):
            params = message.get("params", {})
            meta = params.get("_meta", {})
            if "io.modelcontextprotocol/protocolVersion" in meta:
                h["MCP-Protocol-Version"] = meta["io.modelcontextprotocol/protocolVersion"]
                h["Mcp-Method"] = message["method"]
                if "name" in params:
                    h["Mcp-Name"] = params["name"]
        for k, v in (headers or {}).items():
            if v is None:
                h.pop(k, None)
            else:
                h[k] = v
        c = http.client.HTTPConnection("127.0.0.1", self.http.server_port, timeout=15)
        try:
            c.request(method, path, body=raw if raw is not None else json.dumps(message), headers=h)
            r = c.getresponse()
            raw_result = r.read()
            self.assertNotIn((credential or "unlikely-token-marker").encode(), raw_result)
            return r.status, dict(r.getheaders()), json.loads(raw_result) if raw_result else None
        finally:
            c.close()

    def test_http_conversation_scope_and_disabled_writes(self):
        task=self.a.request("POST","/projects/demo/tasks",{"title":"HTTP dialogue fixture"})[0]["task"]["id"]
        args={"task_id":task,"body":"HTTP discussion","confirm":True,"request_id":"http-discussion"}
        msg=call(1,"workboard_post_discussion",args,modern=True)
        token=self.agent["token"]
        self.http.allow_write=False
        self.assertTrue(self.rpc(msg,credential=token)[2]["result"]["isError"])
        self.http.allow_write=True
        first=payload(self.rpc(msg,credential=token)[2])
        self.assertFalse(first["replayed"])
        self.assertTrue(payload(self.rpc(msg,credential=token)[2])["replayed"])
        viewer=self.viewer["token"]
        out=payload(self.rpc(call(2,"workboard_list_messages",{"task_id":task},modern=True),credential=viewer)[2])
        self.assertEqual(out["messages"][0]["id"],first["message"]["id"])
        self.assertEqual(self.rpc(call(2,"workboard_list_messages",{"task_id":task},modern=True),credential=self.other["token"])[0],403)
        self.a.request("DELETE","/tokens/"+self.agent["id"])
        self.assertEqual(self.rpc(msg,credential=token)[0],401)

    def test_local_completion_does_not_extend_http_write_optin(self):
        token=self.agent["token"]
        self.a.request("PATCH","/projects/demo/completion-policy",{"mode":"project_agents"})
        task=self.a.request("POST","/projects/demo/tasks",{"title":"Local only completion"})[0]["task"]["id"]
        _,_,r=self.rpc(req(1,"tools/list",{"_meta":META}),credential=token)
        names={x["name"] for x in r["result"]["tools"]}
        self.assertNotIn("workboard_complete_claim",names)
        self.assertNotIn("workboard_complete_tasks",names)
        msg=call(2,"workboard_complete_tasks",{"task_ids":[task],"confirm":True,"request_id":"http-forbidden"},modern=True)
        self.assertTrue(self.rpc(msg,credential=token)[2]["result"]["isError"])
        self.assertEqual(self.a.request("GET","/projects/demo/tasks/"+task)[0]["task"]["status"],"ready")

    def test_modern_project_scope_and_per_request_auth(self):
        token = self.viewer["token"]
        msg = req(1,"server/discover",{"_meta":META})
        self.assertEqual(self.rpc(msg)[0],401)
        self.assertEqual(self.rpc(msg,credential=self.other["token"])[0],403)
        self.assertEqual(self.rpc(msg,credential=self.admin)[0],403)
        status,h,result = self.rpc(msg,credential=token)
        self.assertEqual(status,200)
        self.assertEqual(h["Cache-Control"],"no-store")
        self.assertNotIn("Mcp-Session-Id",h)
        self.assertEqual(result["result"]["resultType"],"complete")
        _,_,r = self.rpc(req(2,"tools/list",{"_meta":META}),credential=token)
        self.assertTrue(all(t["annotations"]["readOnlyHint"] for t in r["result"]["tools"]))
        _,_,r = self.rpc(call(3,"workboard_status",modern=True),credential=token)
        self.assertEqual(payload(r)["project"],"demo")
        self.assertEqual(payload(r)["role"],"viewer")

    def test_legacy_session_is_token_bound_and_closed(self):
        token = self.agent["token"]
        status,h,r = self.rpc(INIT,credential=token)
        self.assertEqual(status,200)
        sid = h["Mcp-Session-Id"]
        hdr = {"Mcp-Session-Id":sid,"MCP-Protocol-Version":"2025-11-25"}
        self.assertEqual(self.rpc(req(2,"tools/list"),credential=self.viewer["token"],headers=hdr)[0],404)
        self.assertEqual(self.rpc(INITIALIZED,credential=token,headers=hdr)[0],202)
        self.assertEqual(self.rpc(req(2,"tools/list"),credential=token,headers=hdr)[0],200)
        self.assertEqual(self.rpc(None,credential=token,headers=hdr,method="GET")[0],405)
        self.assertEqual(self.rpc(None,credential=token,headers=hdr,method="DELETE")[0],204)
        self.assertEqual(self.rpc(req(2,"tools/list"),credential=token,headers=hdr)[0],404)

    def test_explicit_write_idempotence_and_revocation(self):
        token = self.agent["token"]
        args = {"title":"Fixture","description":"No provider launch","confirm":True,"request_id":"same"}
        msg = call(1,"workboard_create_task",args,modern=True)
        _,_,r = self.rpc(msg,credential=self.viewer["token"])
        self.assertTrue(r["result"]["isError"])
        _,_,r = self.rpc(call(2,"workboard_create_task",{**args,"confirm":False},modern=True),credential=token)
        self.assertTrue(r["result"]["isError"])
        _,_,r1 = self.rpc(msg,credential=token)
        _,_,r2 = self.rpc(msg,credential=token)
        self.assertEqual(payload(r1)["task"]["id"], payload(r2)["task"]["id"])
        self.assertEqual(self.a.request("GET","/projects/demo/tasks")[0]["total"],1)
        self.a.request("DELETE", "/tokens/" + self.agent["id"])
        self.assertEqual(self.rpc(msg,credential=token)[0],401)

    def test_header_security(self):
        token = self.agent["token"]
        msg = call(1,"workboard_status",modern=True)
        for headers,status in [
            ({"Origin":"https://evil.invalid"},403), ({"Host":"evil.invalid"},403),
            ({"Cookie":"x=y"},400), ({"X-Forwarded-Host":"evil.invalid"},400),
            ({"Mcp-Method":"tools/list"},400), ({"Mcp-Name":"workboard_context"},400),
            ({"Mcp-Name":None},400), ({"MCP-Protocol-Version":None},400),
            ({"MCP-Protocol-Version":"2025-11-25"},400),
            ({"Content-Type":"text/plain"},415), ({"Accept":"application/json"},406),
            ({"Accept":"application/json,text/event-stream;q=0"},406),
            ({"Content-Length":"999999999"},413), ({"Content-Encoding":"gzip"},400),
        ]:
            with self.subTest(headers=headers):
                self.assertEqual(self.rpc(msg,credential=token,headers=headers)[0],status)
        self.assertEqual(self.rpc(msg,credential=token,path="/mcp?token=bogus")[0],404)
        self.assertEqual(self.rpc(msg,credential=token,headers={"Origin":self.http.origin})[0],200)
        self.assertEqual(self.rpc(msg,credential=token,headers={"Mcp-Name":"=?base64?d29ya2JvYXJkX3N0YXR1cw==?="})[0],200)

    def test_json_and_protocol_errors(self):
        token = self.viewer["token"]
        for raw in ('[{}]','{"jsonrpc":"2.0","method":"x","method":"y"}','{"id":NaN}'):
            self.assertEqual(self.rpc(credential=token,raw=raw)[0],400)
        status,_,r = self.rpc(req(1,"unknown/method",{"_meta":META}),credential=token)
        self.assertEqual((status,r["error"]["code"]),(404,-32601))
        meta = {**META,"io.modelcontextprotocol/protocolVersion":"2099-01-01"}
        status,_,r = self.rpc(req(1,"server/discover",{"_meta":meta}),credential=token)
        self.assertEqual((status,r["error"]["code"]),(400,-32022))
        self.assertEqual(self.rpc({"jsonrpc":"2.0","method":"tools/call","params":{"name":"workboard_create_task","_meta":META}},credential=token)[0],202)

    def test_actual_entrypoint_no_ambient_bearer(self):
        script = Path(__file__).resolve().parents[1] / "board" / "mcp_http.py"
        env = dict(os.environ, BOARD_TOKEN=self.admin, BOARD_TOKEN_FILE="unused")
        p = subprocess.Popen([sys.executable,"-I","-B",str(script),"--url",self.url,"--project","demo","--port","0"],
                             cwd=self.temp.name,env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        try:
            line = p.stderr.readline()
            self.assertTrue(line.startswith("Loopback MCP: http://127.0.0.1:"),line)
            port = int(line.split(":")[-1].split("/")[0])
            c = http.client.HTTPConnection("127.0.0.1",port,timeout=10)
            msg = call(1,"workboard_status",modern=True)
            headers={"Accept":"application/json, text/event-stream","Content-Type":"application/json",
                     "MCP-Protocol-Version":mcp.MODERN,"Mcp-Method":"tools/call","Mcp-Name":"workboard_status"}
            try:
                c.request("POST","/mcp",json.dumps(msg),headers)
                r=c.getresponse()
                self.assertEqual(r.status,401)
                r.read()
                headers["Authorization"]="bearer "+self.viewer["token"]
                c.request("POST","/mcp",json.dumps(msg),headers)
                r=c.getresponse()
                self.assertEqual(r.status,200)
                self.assertEqual(payload(json.loads(r.read()))["role"],"viewer")
            finally:
                c.close()
        finally:
            p.terminate()
            out,err=p.communicate(timeout=10)
            self.assertNotIn(self.admin,out+err)

    def test_bounded_connections(self):
        clients = []
        try:
            for _ in range(8):
                clients.append(socket.create_connection(("127.0.0.1",self.http.server_port),timeout=2))
            with socket.create_connection(("127.0.0.1",self.http.server_port),timeout=4) as c:
                self.assertIn(b"503 Service Unavailable",c.recv(1024))
        finally:
            for c in clients:
                c.close()


if __name__ == "__main__":
    unittest.main()
