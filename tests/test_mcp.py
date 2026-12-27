"""Actual newline-delimited MCP requests to a disposable scoped Workboard.

No model calls, no external providers, no user's files/profile/credentials.
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

import boardctl
from board.http import WorkboardServer
from board import runnerclient

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "board" / "mcp.py"
META = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientCapabilities": {},
        "io.modelcontextprotocol/clientInfo": {"name": "fixture", "version": "1"}}


def req(ident, method, params=None):
    value = {"jsonrpc": "2.0", "id": ident, "method": method}
    if params is not None:
        value["params"] = params
    return value


def call(ident, name, args=None, *, modern=False):
    params = {"name": name, "arguments": args or {}}
    if modern:
        params["_meta"] = META
    return req(ident, "tools/call", params)


INIT = req(1, "initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                              "clientInfo": {"name": "fixture", "version": "1"}})
INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}


def payload(response):
    return json.loads(response["result"]["content"][0]["text"])


class McpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="workboard-mcp-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.server = WorkboardServer(("127.0.0.1", 0), self.root / "board.sqlite3", ROOT / "web")
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.admin = self.server.auth.init("fixture-owner")["token"]
        self.a = boardctl.Client(self.url, self.admin, "demo")
        self.a.request("POST", "/projects", {"id": "demo", "name": "Fixture project"})
        self.a.request("POST", "/projects", {"id": "other", "name": "Other project"})
        self.viewer = self.issue("fixture-viewer", "viewer")
        self.agent = self.issue("fixture-agent", "agent")
        self.other = self.issue("other-agent", "agent", "other")

    def issue(self, name, role, project="demo"):
        return self.a.request("POST", "/tokens", {"name": name, "role": role, "project": project})[0]

    def add(self, description="A synthetic acceptance brief", project="demo"):
        return self.a.request("POST", f"/projects/{project}/tasks", {"title": "Synthetic card",
                              "description": description, "touches": ["src/a.py"]})[0]["task"]["id"]

    def show(self, task, project="demo"):
        return self.a.request("GET", f"/projects/{project}/tasks/" + task)[0]["task"]

    def env(self, token, project="demo", extra=None):
        env = dict(os.environ, BOARD_URL=self.url, BOARD_PROJECT=project, BOARD_TOKEN=token,
                   PYTHONIOENCODING="utf-8", BOARD_UPDATE_CHECKS="off")
        for key in ("BOARD_TASK_ID", "BOARD_LEASE", "BOARD_RUNNER_STATE"):
            env.pop(key, None)
        env.update(extra or {})
        return env

    def rpc(self, token, messages, *, write=False, project="demo", extra=None):
        argv = [sys.executable, "-I", "-B", str(SCRIPT)]
        if write:
            argv.append("--allow-write")
        serialized = "\n".join(m if isinstance(m, str) else json.dumps(m) for m in messages) + "\n"
        p = subprocess.run(argv, env=self.env(token, project, extra), cwd=self.root, input=serialized,
                           capture_output=True, text=True, encoding="utf-8", timeout=35)
        self.assertEqual(p.returncode, 0)
        self.assertNotIn(token, p.stdout)
        if extra and extra.get("BOARD_LEASE"):
            self.assertNotIn(extra["BOARD_LEASE"], p.stdout)
        self.assertEqual(p.stderr, "")
        return [json.loads(line) for line in p.stdout.splitlines()]

    def test_local_conversation_cursor_and_discussion_receipts(self):
        import sqlite3
        from contextlib import closing
        task=self.add()
        other=self.add("Other confidential fixture","other")
        other_msg=self.a.request("POST",f"/projects/other/tasks/{other}/messages",
            {"type":"discussion","body":"PRIVATE OTHER MESSAGE","message_key":"other-fixture-key"})[0]["message"]
        args={"task_id":task,"body":"Clarify acceptance criteria","confirm":True,"request_id":"discussion-1"}
        msgs=[call(1,"workboard_post_discussion",args,modern=True),
              call(2,"workboard_post_discussion",args,modern=True),
              call(3,"workboard_post_discussion",{**args,"body":"conflict"},modern=True),
              call(4,"workboard_post_discussion",{**args,"confirm":False},modern=True),
              call(5,"workboard_post_discussion",{**args,"type":"handoff"},modern=True),
              call(6,"workboard_post_discussion",{**args,"body":self.agent["token"],"request_id":"secret"},modern=True)]
        result=self.rpc(self.agent["token"],msgs,write=True)
        record=payload(result[0])["message"]
        self.assertFalse(payload(result[0])["replayed"])
        self.assertTrue(payload(result[1])["replayed"])
        self.assertEqual(payload(result[1])["message"]["id"],record["id"])
        self.assertTrue(all(r["result"]["isError"] for r in result[2:]))
        self.assertFalse(payload(result[0])["agent_woken"])
        newer=self.a.request("POST",f"/projects/demo/tasks/{task}/messages",
            {"type":"discussion","body":"Newest page marker","message_key":"page-fixture-key"})[0]["message"]
        pages=self.rpc(self.viewer["token"],[
            call(90,"workboard_list_messages",{"task_id":task,"limit":1},modern=True),
            call(91,"workboard_list_messages",{"task_id":task,"before":newer["cursor"],"limit":1},modern=True),
            call(92,"workboard_list_messages",{"task_id":task,"after":record["cursor"],"limit":1},modern=True)])
        self.assertEqual(payload(pages[0])["messages"][0]["id"],newer["id"])
        self.assertTrue(payload(pages[0])["has_more"])
        self.assertEqual(payload(pages[1])["messages"][0]["id"],record["id"])
        self.assertEqual(payload(pages[2])["messages"][0]["id"],newer["id"])
        # Insert a historical synthetic secret into an existing row only in
        # this disposable DB, simulating old imported unsafe metadata.
        historical="awo_"+"A"*43
        with closing(sqlite3.connect(self.root/"board.sqlite3")) as db:
            db.execute("UPDATE workboard_task_messages SET body=? WHERE id=?",(historical+" old fixture",record["id"]))
            db.commit()
            before="\n".join(db.iterdump())
        read=[req(7,"tools/list",{"_meta":META}),
              call(8,"workboard_list_messages",{"task_id":task},modern=True),
              call(9,"workboard_get_message",{"task_id":task,"message_id":record["id"]},modern=True),
              call(10,"workboard_event_feed",{"since":0},modern=True),
              call(11,"workboard_get_message",{"task_id":task,"message_id":other_msg["id"]},modern=True),
              call(12,"workboard_post_discussion",args,modern=True),
              call(13,"workboard_event_feed",{"since":0,"timeout":9},modern=True)]
        result=self.rpc(self.viewer["token"],read,write=True)
        names={x["name"] for x in result[0]["result"]["tools"]}
        self.assertIn("workboard_event_feed",names);self.assertNotIn("workboard_post_discussion",names)
        self.assertEqual(payload(result[1])["messages"][0]["id"],record["id"])
        self.assertIn("[REDACTED]",payload(result[2])["message"]["body"])
        self.assertNotIn(historical,json.dumps(result))
        self.assertNotIn("PRIVATE OTHER MESSAGE",json.dumps(result))
        feed=payload(result[3])
        self.assertIn(record["id"],[x.get("message_id") for x in feed["events"]])
        self.assertEqual(payload(self.rpc(self.viewer["token"],[call(14,"workboard_event_feed",
            {"since":feed["next_cursor"]},modern=True)])[0])["events"],[])
        self.assertTrue(all(r["result"]["isError"] for r in result[4:]))
        with closing(sqlite3.connect(self.root/"board.sqlite3")) as db:
            self.assertEqual(before,"\n".join(db.iterdump()))

    def test_legacy_viewer_scoped_read_only(self):
        task = self.add("Do not disclose fixture token " + self.agent["token"])
        self.add("OTHER PRIVATE MARKER", "other")
        results = self.rpc(self.viewer["token"], [INIT, INITIALIZED, req(2, "tools/list"),
            call(3, "workboard_status"), call(4, "workboard_context"),
            call(5, "workboard_list_tasks"), call(6, "workboard_get_task", {"task_id": task}),
            call(7, "workboard_create_task", {"title": "Forbidden", "description": "Fixture",
                                               "confirm": True, "request_id": "forbidden"}),
            call(8, "workboard_get_task", {"task_id": task, "project": "other"}),
            req(9, "unknown/method")], write=True)
        self.assertEqual(len(results), 9)  # initialized is a notification, no reply
        self.assertEqual(results[0]["result"]["protocolVersion"], "2025-11-25")
        tools = results[1]["result"]["tools"]
        self.assertTrue(all(t["annotations"]["readOnlyHint"] for t in tools))
        self.assertEqual(payload(results[2])["role"], "viewer")
        self.assertFalse(payload(results[3])["context_available"])
        self.assertEqual([x["id"] for x in payload(results[4])["tasks"]], [task])
        self.assertIn("[REDACTED]", payload(results[5])["task"]["description"])
        self.assertNotIn(self.agent["token"], json.dumps(results))
        self.assertNotIn("OTHER PRIVATE MARKER", json.dumps(results))
        self.assertTrue(results[6]["result"]["isError"])
        self.assertTrue(results[7]["result"]["isError"])
        self.assertEqual(results[8]["error"]["code"], -32601)

    def test_current_discovery_metadata_and_tools(self):
        results = self.rpc(self.agent["token"], [
            req(1, "server/discover", {"_meta": META}),
            req(2, "tools/list", {"_meta": META}),
            call(3, "workboard_context", modern=True),
            req(4, "ping", {"_meta": META}),
            req(5, "tools/list", {"_meta": {**META, "io.modelcontextprotocol/protocolVersion": "1900-01-01"}}),
            req(6, "server/discover", {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}}),
            req(7, "tools/list"),
        ])
        self.assertIn("2026-07-28", results[0]["result"]["supportedVersions"])
        self.assertEqual(results[0]["result"]["cacheScope"], "private")
        self.assertEqual(results[1]["result"]["resultType"], "complete")
        self.assertEqual(results[1]["result"]["ttlMs"], 0)
        self.assertEqual(payload(results[2])["state"], "idle")
        self.assertEqual(results[3]["result"]["resultType"], "complete")
        self.assertEqual(results[4]["error"]["code"], -32022)
        self.assertEqual(results[5]["error"]["code"], -32602)
        self.assertEqual(results[6]["error"]["code"], -32600)

    def test_explicit_create_comment_idempotency_and_no_notification_mutation(self):
        args = {"title": "Requested task", "description": "Synthetic acceptance", "confirm": True,
                "request_id": "create-fixture"}
        notify = {"jsonrpc": "2.0", "method": "tools/call",
                  "params": {"name": "workboard_create_task", "arguments": {**args, "request_id": "notify"}}}
        results = self.rpc(self.agent["token"], [INIT, INITIALIZED, req(2, "tools/list"),
            notify, call(3, "workboard_create_task", args), call(4, "workboard_create_task", args),
            call(5, "workboard_create_task", {**args, "description": "Changed exact request"}),
            call(6, "workboard_create_task", {**args, "confirm": False, "request_id": "no-confirm"}),
            call(7, "workboard_create_task", {**args, "description": self.agent["token"], "request_id": "secret"}),
            call(8, "workboard_comment", {"task_id": "T-1", "body": "Request clarification in the board",
                                          "confirm": True, "request_id": "note"}),
        ], write=True)
        self.assertEqual(payload(results[2])["task"]["id"], payload(results[3])["task"]["id"])
        self.assertFalse(payload(results[2])["agent_launched"])
        self.assertTrue(results[4]["result"]["isError"])
        self.assertTrue(results[5]["result"]["isError"])
        self.assertTrue(results[6]["result"]["isError"])
        self.assertFalse(payload(results[7])["external_message_sent"])
        stats = self.a.request("GET", "/projects/demo/stats")[0]
        self.assertEqual(stats["total"], 1)
        self.assertEqual(self.show("T-1")["status"], "ready")
        self.assertEqual(len(self.show("T-1")["notes"]), 1)

    def test_write_opt_in_and_admin_refusal(self):
        result = self.rpc(self.agent["token"], [INIT, INITIALIZED, req(2, "tools/list"),
            call(3, "workboard_create_task", {"title": "No", "description": "No",
                                              "confirm": True, "request_id": "no"})])
        self.assertTrue(all(t["annotations"]["readOnlyHint"] for t in result[1]["result"]["tools"]))
        self.assertTrue(result[2]["result"]["isError"])
        admin = self.rpc(self.admin, [INIT, INITIALIZED, req(2, "tools/list"),
                                     call(3, "workboard_status")], write=True)
        self.assertEqual(admin[1]["error"]["code"], -32603)
        self.assertTrue(admin[2]["result"]["isError"])

    def test_exact_runner_checkpoint_review_and_no_claim(self):
        c = boardctl.Client(self.url, self.agent["token"], "demo")
        state = self.root / "runner.json"
        reg = boardctl.parser().parse_args(["runner", "register", "--state", str(state),
                                          "--kind", "cli", "--label", "Fixture MCP", "--participate"])
        rid = runnerclient.execute(reg, c)["runner"]["id"]
        self.a.request("PATCH", "/projects/demo/runners/" + rid, {"enabled": True})
        self.a.request("PATCH", "/projects/demo/routing", {"mode": "mixed", "runner_id": None})
        task = self.add()
        other = self.add()
        claimed = c.request("POST", "/projects/demo/agent/claim", {"runner_id": rid})[0]
        lease = claimed["lease_id"]
        extras = {"BOARD_TASK_ID": task, "BOARD_LEASE": lease, "BOARD_RUNNER_STATE": str(state)}
        checkpoint = {"task_id": task, "note": "Fixture checkpoint", "confirm": True, "request_id": "cp"}
        review = {"task_id": task, "summary": "Fixture result", "evidence": ["Fixture verified"],
                  "confirm": True, "request_id": "review"}
        results = self.rpc(self.agent["token"], [INIT, INITIALIZED, req(2, "tools/list"),
            call(3, "workboard_checkpoint", {**checkpoint, "task_id": other}),
            call(4, "workboard_checkpoint", checkpoint),
            call(5, "workboard_submit_review", review),
            call(6, "workboard_submit_review", review),
            call(7, "workboard_claim_next"),
        ], write=True, extra=extras)
        tool_names = {t["name"] for t in results[1]["result"]["tools"]}
        self.assertIn("workboard_checkpoint", tool_names)
        self.assertNotIn("workboard_claim_next", tool_names)
        self.assertTrue(results[2]["result"]["isError"])
        self.assertEqual(payload(results[3])["status"], "in_progress")
        self.assertEqual(payload(results[4])["status"], "review")
        self.assertEqual(payload(results[5])["status"], "review")
        self.assertEqual(results[6]["error"]["code"], -32602)
        self.assertEqual(self.show(task)["status"], "review")
        self.assertEqual(self.show(other)["status"], "ready")
        self.assertNotIn(lease, json.dumps(results))

    def test_malformed_and_oversized_protocol(self):
        results = self.rpc(self.agent["token"], ['{"jsonrpc":"2.0","id":1,"id":2,"method":"ping"}',
            "[]", '{"jsonrpc":"2.0","id":true,"method":"ping"}', "NaN",
            INIT, INITIALIZED, req(2, "tools/list", {"cursor": []}),
            call(3, "workboard_list_tasks", {"limit": 9999})])
        self.assertEqual([x["error"]["code"] for x in results[:4]], [-32700, -32600, -32600, -32700])
        self.assertEqual(results[5]["error"]["code"], -32602)
        self.assertTrue(results[6]["result"]["isError"])

    def test_oversized_stdio_line_closes_without_mutation(self):
        message = json.dumps(call(1, "workboard_create_task", {"title": "Synthetic", "description": "x" * (130 * 1024),
                                "request_id": "oversized", "confirm": True})) + "\n"
        p = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), "--allow-write"],
                           env=self.env(self.agent["token"]), cwd=self.root, input=message,
                           capture_output=True, text=True, encoding="utf-8", timeout=10)
        self.assertEqual(p.returncode, 1)
        self.assertEqual(json.loads(p.stdout)["error"]["code"], -32700)
        self.assertEqual(self.a.request("GET", "/projects/demo/stats")[0]["total"], 0)

    def test_legacy_earlier_version_negotiates(self):
        init = req(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "fixture", "version": "1"}})
        results = self.rpc(self.viewer["token"], [init, INITIALIZED, req(2, "tools/list")])
        self.assertEqual(results[0]["result"]["protocolVersion"], "2025-06-18")
        self.assertIn("tools", results[1]["result"])
        self.assertNotIn("resultType", results[1]["result"])

    def test_revocation_rechecked_each_call(self):
        p = subprocess.Popen([sys.executable, "-I", "-B", str(SCRIPT)], env=self.env(self.agent["token"]),
                             cwd=self.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, encoding="utf-8")
        try:
            def send(message, read=True):
                p.stdin.write(json.dumps(message) + "\n")
                p.stdin.flush()
                return json.loads(p.stdout.readline()) if read else None
            self.assertIn("result", send(INIT))
            send(INITIALIZED, read=False)
            self.assertFalse(send(call(2, "workboard_status"))["result"]["isError"])
            self.a.request("DELETE", "/tokens/" + self.agent["id"])
            self.assertTrue(send(call(3, "workboard_status"))["result"]["isError"])
        finally:
            p.stdin.close()
            p.wait(timeout=15)
            p.stdout.close()
            p.stderr.close()


if __name__ == "__main__":
    unittest.main()
