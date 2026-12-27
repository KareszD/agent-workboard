"""Machine pairing CLI and local consent, synthetic member/project/token only."""
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import boardctl
from board import pairingclient, runnerclient
from board.http import WorkboardServer

ROOT = Path(__file__).resolve().parents[1]


class PairingClientTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="workboard-pairing-client-")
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
        self.a.request("POST", "/account/profile", {"name": "Fixture owner"})
        value = self.a.request("POST", "/projects/demo/members", {"name": "Fixture member", "role": "agent"})[0]
        self.member_id = value["member"]["id"]
        self.human = value["credential"]["token"]
        self.h = boardctl.Client(self.url, self.human, "demo")

    def code(self, label="Fixture Machine", kind="cli"):
        return self.h.request("POST", "/projects/demo/pairings", {"label": label, "kind": kind})[0]["code"]

    def env(self, token=None, extra=None):
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        for key in ("BOARD_TOKEN", "BOARD_TOKEN_FILE", "BOARD_URL", "BOARD_PROJECT",
                    "BOARD_LEASE", "BOARD_TASK_ID", "BOARD_RUNNER_STATE"):
            env.pop(key, None)
        if token:
            env["BOARD_TOKEN"] = token
        env.update(extra or {})
        return env

    def cli(self, *args, token=None, stdin=None, expected=0, extra=None):
        p = subprocess.run([sys.executable, "-B", str(ROOT / "boardctl.py"), *args],
                           env=self.env(token, extra), cwd=self.root, input=stdin,
                           capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(p.returncode, expected, f"Unexpected CLI exit: {args[:2]}")
        payload = p.stdout if expected == 0 else p.stderr
        for secret in (self.admin, self.human, token, stdin.strip() if stdin else None):
            if secret:
                self.assertNotIn(secret, payload)
        return json.loads(payload)

    def redeem(self, code, path, *, token=None):
        return self.cli("--url", self.url, "pairing", "redeem", "--save-token", str(path),
                        "--code-stdin", stdin=code + "\n", token=token)

    def paired(self, path=None):
        path = path or self.root / "runner.token"
        value = self.redeem(self.code(), path, token=self.human)
        bearer, project, metadata = pairingclient.load_token_file(str(path), self.url)
        return path, value, bearer, metadata

    def test_one_time_protected_token_file_and_origin_scope(self):
        path = self.root / "runner.token"
        code = self.code()
        value = self.redeem(code, path, token=self.human)
        self.assertTrue(value["saved"])
        self.assertFalse(value["registered"])
        bearer, project, metadata = pairingclient.load_token_file(str(path), self.url)
        self.assertEqual(project, "demo")
        self.assertEqual(metadata["member_id"], self.member_id)
        self.assertEqual(metadata["machine_label"], "Fixture Machine")
        doc = path.read_text(encoding="utf-8")
        if os.name == "nt":
            self.assertNotIn(bearer, doc)
            self.assertEqual(value["protection"], "windows-dpapi-user")
        else:
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(code, doc)
        me = self.cli("--url", self.url, "--token-file", str(path), "me")
        self.assertEqual(me["credential_kind"], "runner")
        self.assertEqual(me["machine_label"], "Fixture Machine")
        self.assertEqual(me["project"], "demo")
        env_me = self.cli("--url", self.url, "me", extra={"BOARD_TOKEN_FILE": str(path)})
        self.assertEqual(env_me["id"], me["id"])
        self.cli("--url", self.url, "--project", "other", "--token-file", str(path), "me", expected=4)
        self.cli("--url", "http://127.0.0.1:1", "--token-file", str(path), "me", expected=4)
        self.cli("--url", self.url, "--token-file", str(path), "me", token=self.human, expected=2)
        second = self.root / "second.token"
        self.cli("--url", self.url, "pairing", "redeem", "--save-token", str(second), "--code-stdin",
                 stdin=code + "\n", expected=5)
        self.assertFalse(second.exists())
        self.assertEqual(self.a.request("GET", "/projects/demo/routing")[0]["runners"], [])

    def test_mcp_uses_protected_file_without_raw_env_token(self):
        path, value, token, metadata = self.paired()
        task=self.a.request("POST","/projects/demo/tasks",{"title":"Paired conversation"})[0]["task"]["id"]
        record=self.a.request("POST",f"/projects/demo/tasks/{task}/messages",
              {"type":"discussion","body":"Synthetic protected reader","message_key":"paired-fixture-msg"})[0]["message"]
        messages = [
            {"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"fixture","version":"1"}}},
            {"jsonrpc":"2.0","method":"notifications/initialized"},
            {"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"workboard_status","arguments":{}}},
            {"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"workboard_list_messages","arguments":{"task_id":task}}},
            {"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"workboard_event_feed","arguments":{"since":0}}},
        ]
        data = "\n".join(json.dumps(m) for m in messages) + "\n"
        p = subprocess.run([sys.executable, "-I", "-B", str(ROOT / "board/mcp.py"),
                           "--url", self.url, "--token-file", str(path)],
                           env=self.env(), cwd=self.root, input=data, capture_output=True,
                           text=True, encoding="utf-8", timeout=15)
        self.assertEqual(p.returncode, 0)
        self.assertNotIn(token, p.stdout)
        replies = [json.loads(line) for line in p.stdout.splitlines()]
        status = json.loads(replies[1]["result"]["content"][0]["text"])
        self.assertEqual(status["project"], "demo")
        self.assertEqual(status["credential_kind"], "runner")
        conversation=json.loads(replies[2]["result"]["content"][0]["text"])
        self.assertEqual(conversation["messages"][0]["id"],record["id"])
        feed=json.loads(replies[3]["result"]["content"][0]["text"])
        self.assertIn(record["id"],[e.get("message_id") for e in feed["events"]])

    def test_preexisting_output_does_not_consume_code(self):
        code = self.code()
        old = self.root / "old.token"
        old.write_text("Existing unrelated fixture")
        self.cli("--url", self.url, "pairing", "redeem", "--save-token", str(old), "--code-stdin",
                 stdin=code + "\n", expected=4)
        self.assertEqual(old.read_text(), "Existing unrelated fixture")
        self.assertTrue(self.redeem(code, self.root / "fresh.token")["saved"])

    def test_child_cannot_browser_login_pair_or_claim_before_register(self):
        path, value, token, metadata = self.paired()
        c = boardctl.Client(self.url, token, "demo")
        with self.assertRaises(boardctl.BoardError):
            c.request("POST", "/projects/demo/pairings", {"label": "No", "kind": "cli"})
        with self.assertRaises(boardctl.BoardError):
            c.request("POST", "/projects/demo/agent/claim", {})
        # The actual browser-session auth implementation denies a machine
        # credential even if its bearer is otherwise a valid scoped Agent.
        from board.auth import AuthError
        with self.assertRaises(AuthError):
            self.server.auth.issue_session("Bearer " + token, None, True)
        state = self.root / "runner.json"
        self.cli("--url", self.url, "--token-file", str(path), "runner", "register",
                 "--state", str(state), "--kind", "t3", "--label", "Fixture Machine", expected=5)
        reg = self.cli("--url", self.url, "--token-file", str(path), "runner", "register",
                       "--state", str(state), "--participate")
        self.assertEqual(reg["runner"]["kind"], "cli")
        self.assertEqual(reg["runner"]["label"], "Fixture Machine")
        self.assertFalse(reg["runner"]["enabled"])
        self.assertEqual(reg["runner"]["member_id"], self.member_id)

    def test_local_sharing_generation_and_interactive_ack(self):
        path, value, token, metadata = self.paired()
        state = self.root / "runner.json"
        reg = self.cli("--url", self.url, "--token-file", str(path), "runner", "register",
                       "--state", str(state), "--participate")
        rid = reg["runner"]["id"]
        policy = self.h.request("PATCH", "/projects/demo/runners/" + rid + "/sharing",
                                {"mode": "project", "include_unattributed": False})[0]["runner"]["sharing"]
        generation = policy["generation"]
        self.assertFalse(policy["consented"])
        self.cli("--url", self.url, "--token-file", str(path), "runner", "sharing-consent",
                 "--state", str(state), "--generation", str(generation), "--allow", expected=2, stdin="")
        c = boardctl.Client(self.url, token, "demo")
        args = boardctl.parser().parse_args(["runner", "sharing-consent", "--state", str(state),
                                           "--generation", str(generation), "--allow"])
        class Tty(io.StringIO):
            def isatty(self):
                return True
        with patch("sys.stdin", Tty("ALLOW\n")), patch("sys.stderr", io.StringIO()):
            acknowledged = runnerclient.execute(args, c)
        self.assertTrue(acknowledged["runner"]["sharing"]["consented"])
        self.assertTrue(json.loads(state.read_text())["sharing_allowed"])
        self.assertEqual(json.loads(state.read_text())["sharing_generation"], generation)
        # Policy change invalidates acknowledged generation. No silent consent.
        next_policy = self.h.request("PATCH", "/projects/demo/runners/" + rid + "/sharing",
                      {"mode": "project", "include_unattributed": True})[0]["runner"]["sharing"]
        self.assertGreater(next_policy["generation"], generation)
        self.assertFalse(next_policy["consented"])
        self.cli("--url", self.url, "--token-file", str(path), "runner", "sharing-consent",
                 "--state", str(state), "--generation", str(generation), "--allow", expected=4)
        denied = self.cli("--url", self.url, "--token-file", str(path), "runner", "sharing-consent",
                 "--state", str(state), "--generation", str(next_policy["generation"]), "--deny")
        self.assertFalse(denied["local"]["sharing_allowed"])
        self.assertFalse(denied["runner"]["sharing"]["consented"])

    def test_parent_revocation_cascades_and_token_file_does_not_bypass(self):
        path, value, token, metadata = self.paired()
        pending = self.code("Other Machine")
        self.a.request("DELETE", "/tokens/" + self.h.request("GET", "/me")[0]["id"])
        self.cli("--url", self.url, "--token-file", str(path), "me", expected=5)
        orphan = self.root / "orphan.token"
        self.cli("--url", self.url, "pairing", "redeem", "--save-token", str(orphan),
                 "--code-stdin", stdin=pending + "\n", expected=5)
        self.assertFalse(orphan.exists())


if __name__ == "__main__":
    unittest.main()
