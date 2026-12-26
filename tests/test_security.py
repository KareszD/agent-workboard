"""Independent black-box security/consistency tests for the agent-first board.

Uses only a disposable SQLite database, fresh synthetic bearer tokens, a random
loopback HTTP port, and the public CLI/API. No production config is read.
"""
from __future__ import annotations

import concurrent.futures
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid

ROOT = Path(__file__).resolve().parents[1]
NO_AUTH = None
OK = (200, 201)
DENIED = (400, 401, 403, 404, 409, 422, 423)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class LocalServer:
    def __init__(self):
        self.temp = tempfile.TemporaryDirectory(prefix="board-security-")
        self.directory = Path(self.temp.name)
        self.db = self.directory / "board.sqlite3"
        self.process = None
        self.log = None
        # The suite never inherits BOARD_* credentials or settings.
        self.env = {k: v for k, v in os.environ.items()
                    if not k.upper().startswith(("BOARD_", "JUNKYARD_"))}
        self.env["PYTHONUNBUFFERED"] = "1"
        self.env["PYTHONDONTWRITEBYTECODE"] = "1"
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect()
        )
        self.secrets = []

    def start(self, initialize=True, setup_secret=None):
        try:
            if setup_secret is not None:
                self.env['BOARD_SETUP_TOKEN'] = setup_secret
                self.secrets.append(setup_secret)
            if initialize:
                proc = subprocess.run(
                    [sys.executable, "-m", "board", "init", "--db", str(self.db),
                     "--name", "synthetic-security-owner"], cwd=ROOT, env=self.env,
                    capture_output=True, text=True, timeout=20,
                )
                if proc.returncode:
                    raise RuntimeError("Disposable init failed; check the board CLI")
                # Provisioning token is intentionally never printed by these tests.
                data = json.loads(proc.stdout.strip())
                self.admin = data["token"]
                self.secrets.append(self.admin)
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            self.base = f"http://127.0.0.1:{port}/api/v1"
            self.log = (self.directory / "server.log").open("w+b")
            self.process = subprocess.Popen(
                [sys.executable, "-m", "board", "serve", "--db", str(self.db),
                 "--host", "127.0.0.1", "--port", str(port)],
                cwd=ROOT, env=self.env, stdout=self.log, stderr=self.log,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if self.process.poll() is not None:
                    raise RuntimeError("Disposable server exited during startup")
                try:
                    code, response, _ = self.request("GET", "/health")
                    if code == 200 and response.get("status") == "ok":
                        return
                except (urllib.error.URLError, OSError):
                    pass
                time.sleep(0.05)
            raise RuntimeError("Disposable local server did not become healthy")
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        if self.log:
            self.log.close()
        self.temp.cleanup()

    def request(self, method, path, body=None, token=NO_AUTH, key=None,
                extra_headers=None):
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        if key is not None:
            headers["Idempotency-Key"] = key
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = (body if isinstance(body, bytes)
                    else json.dumps(body).encode("utf-8"))
        else:
            data = None
        headers.update(extra_headers or {})
        req = urllib.request.Request(
            self.base + path, data=data, headers=headers, method=method
        )
        try:
            response = self.opener.open(req, timeout=8)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            raw = response.read(2_000_000)
            try:
                payload = json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError):
                payload = {"non_json": True}
            return response.status, payload, response.headers

    def provision(self, name, role, project=None):
        payload = {"name": name, "role": role}
        if project is not None:
            payload["project"] = project
        code, result, _ = self.request(
            "POST", "/tokens", payload, self.admin,
            key="fixture-" + uuid.uuid4().hex,
        )
        if code not in OK or "token" not in result:
            raise RuntimeError(f"Synthetic {role} provisioning failed (HTTP {code})")
        self.secrets.append(result["token"])
        return result


class SecurityAcceptance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = LocalServer()
        cls.server.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.close()

    def setUp(self):
        self.project = "p-" + uuid.uuid4().hex[:12]
        self.assert_ok(self.server.request(
            "POST", "/projects", {"id": self.project, "name": "Synthetic project"},
            self.server.admin, key=uuid.uuid4().hex
        ))
        self.owner = self.server.provision("synthetic-owner", "owner", self.project)["token"]
        self.agent = self.server.provision("synthetic-agent", "agent", self.project)["token"]
        self.other = self.server.provision("other-agent", "agent", self.project)["token"]
        self.viewer = self.server.provision("synthetic-viewer", "viewer", self.project)["token"]
        self.prefix = "/projects/" + self.project

    def assert_ok(self, reply):
        code, data, _ = reply
        self.assertIn(code, OK, f"Expected success, got HTTP {code}")
        self.assertNotEqual(data, {"non_json": True}, "Expected JSON")
        return data

    def deny(self, reply, allowed=DENIED):
        code, _, _ = reply
        self.assertIn(code, allowed, f"Expected rejection, got HTTP {code}")

    def req(self, method, path, body=None, token=NO_AUTH, key=None, **kw):
        if method in ("POST", "PATCH", "DELETE") and key is None:
            key = "test-" + uuid.uuid4().hex
        return self.server.request(method, self.prefix + path, body, token, key, **kw)

    def task(self, title="Synthetic task", **fields):
        task = self.assert_ok(self.req("POST", "/tasks",
                                    {"title": title, **fields}, self.owner))["task"]
        self.assertIn("id", task)
        return task["id"]

    def one_task(self, task_id, token=None):
        return self.assert_ok(self.req("GET", "/tasks/" + task_id,
                                    token=token or self.owner))["task"]

    def action(self, task_id, action, body, token, key=None):
        return self.req("POST", f"/tasks/{task_id}/{action}", body, token, key=key)

    def claim(self, task_id, token=None, seconds=120, key=None):
        data = self.assert_ok(self.action(
            task_id, "claim", {"lease_seconds": seconds, "branch": "synthetic/test"},
            token or self.agent, key=key
        ))
        self.assertIsInstance(data["lease_id"], str)
        self.assertTrue(data["lease_id"])
        return data["lease_id"]

    def submit(self, task_id, lease, token=None):
        return self.action(task_id, "submit", {
            "lease_id": lease, "summary": "Synthetic result",
            "commit_sha": "a" * 40, "review_kind": "review",
        }, token or self.agent)

    def test_authentication_required_everywhere(self):
        t = self.task()
        for path in ("/me", "/projects", "/tokens", self.prefix + "/tasks",
                     self.prefix + "/tasks/" + t, self.prefix + "/events",
                     self.prefix + "/stats", self.prefix + "/workers"):
            with self.subTest(path=path):
                self.deny(self.server.request("GET", path), (401, 403, 404))
                self.deny(self.server.request("GET", path, token="invalid-token"),
                          (401, 403, 404))
        self.deny(self.req("POST", "/tasks", {"title": "anonymous"}), (401, 403))
        self.deny(self.action(t, "claim", {}, NO_AUTH), (401, 403))
        self.deny(self.server.request("POST", "/setup",
                  {"name": "unexpected", "setup_token": "bogus"},
                  key=uuid.uuid4().hex), (401, 403, 404, 409))
        # Cookie-only requests must not authenticate; this API uses bearer auth.
        self.deny(self.req("POST", "/tasks", {"title": "cookie-only"},
                           extra_headers={"Cookie": "token=" + self.owner}), (401, 403))

    def test_roles_and_approval_gate_cannot_be_forged(self):
        t = self.task()
        self.deny(self.req("POST", "/tasks", {"title": "viewer edit"}, self.viewer),
                  (401, 403))
        self.deny(self.action(t, "claim", {}, self.viewer), (401, 403))
        self.deny(self.server.request("POST", "/tokens",
                  {"name": "escalation", "role": "admin"}, self.agent,
                  uuid.uuid4().hex), (401, 403))
        self.deny(self.req("PATCH", "/tasks/" + t, {"status": "done"}, self.agent))
        self.deny(self.req("PATCH", "/tasks/" + t, {"status": "done"}, self.owner))
        lease = self.claim(t)
        self.assert_ok(self.submit(t, lease))
        self.assertEqual(self.one_task(t)["status"], "review")
        self.deny(self.action(t, "approve", {"note": "forged approval"},
                             self.agent), (401, 403))
        self.deny(self.action(t, "approve",
                             {"actor": "synthetic-security-owner", "role": "admin", "note": "forged approval"},
                             self.agent), (401, 403))
        self.deny(self.action(t, "approve", {}, self.viewer), (401, 403))
        self.assert_ok(self.action(t, "approve", {"note": "Synthetic review"}, self.owner))
        self.assertEqual(self.one_task(t)["status"], "done")

    def test_project_scoped_isolation(self):
        first = self.task("Private synthetic fixture A")
        second_project = "p-" + uuid.uuid4().hex[:12]
        self.assert_ok(self.server.request("POST", "/projects",
                   {"id": second_project, "name": "Synthetic B"}, self.server.admin,
                   uuid.uuid4().hex))
        other_owner = self.server.provision("owner-b", "owner", second_project)["token"]
        p = "/projects/" + second_project
        other_task = self.assert_ok(self.server.request("POST", p + "/tasks",
                    {"title": "Private synthetic fixture B"}, other_owner, uuid.uuid4().hex))["task"]["id"]
        # The same task identifier across projects must never be treated as global.
        self.assertEqual(first, other_task)
        for token in (self.agent, self.owner, self.viewer):
            for path in ("/tasks", "/tasks/" + other_task, "/events", "/stats", "/workers"):
                self.deny(self.server.request("GET", p + path, token=token),
                          (401, 403, 404))
            self.deny(self.server.request("POST", p + "/tasks/" + other_task + "/claim",
                     {}, token, uuid.uuid4().hex), (401, 403, 404))
        visible = self.assert_ok(self.server.request("GET", "/projects", token=self.agent))
        self.assertNotIn(second_project, json.dumps(visible))
        self.assertEqual(self.one_task(first)["title"], "Private synthetic fixture A")

    def test_bearer_revocation_and_token_records_do_not_disclose_secrets(self):
        minted = self.server.provision("ephemeral-agent", "agent", self.project)
        token = minted["token"]
        self.assert_ok(self.server.request("GET", "/me", token=token))
        listing = self.assert_ok(self.server.request("GET", "/tokens", token=self.server.admin))
        payload = json.dumps(listing)
        self.assertTrue(all(secret not in payload for secret in self.server.secrets),
                        "Token list disclosed a raw credential")
        self.assert_ok(self.server.request("DELETE", "/tokens/" + str(minted["id"]),
                                           token=self.server.admin, key=uuid.uuid4().hex))
        self.deny(self.server.request("GET", "/me", token=token), (401, 403))

    def test_atomic_claim_race_same_task(self):
        task_id = self.task()
        barrier = threading.Barrier(2)
        def attempt(token):
            barrier.wait(timeout=5)
            return self.action(task_id, "claim", {"lease_seconds": 120}, token)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(attempt, (self.agent, self.other)))
        codes = [item[0] for item in result]
        self.assertEqual(sum(c in OK for c in codes), 1, f"Claim race results: {codes}")
        self.assertTrue(all(c in OK or c in (409, 423) for c in codes))
        self.assertEqual(self.one_task(task_id)["status"], "in_progress")

    def test_lease_fence_binds_token_identity_not_display_name(self):
        duplicate = self.server.provision("synthetic-agent", "agent", self.project)["token"]
        task_id = self.task()
        lease = self.claim(task_id)
        # Shared read views must never include a live lease receipt.
        view = json.dumps(self.one_task(task_id, duplicate))
        self.assertNotIn(lease, view)
        # Each body is valid for this exact route, so the rejection must be
        # lease enforcement, not merely an unknown-field parser error.
        for action, fields in (("heartbeat", {}), ("checkpoint", {"note": "forged"}),
                               ("release", {}), ("submit", {"summary": "forged"})):
            self.deny(self.action(task_id, action, {"lease_id": lease, **fields},
                                  duplicate), (401, 403, 409))
        self.deny(self.action(task_id, "heartbeat", {
            "lease_id": lease, "actor": "synthetic-agent", "role": "admin"},
            duplicate))
        self.assertEqual(self.one_task(task_id)["status"], "in_progress")
        self.assert_ok(self.action(task_id, "heartbeat", {"lease_id": lease}, self.agent))

    def test_stale_agent_after_expiry_cannot_mutate_reissued_lease(self):
        t = self.task()
        old = self.claim(t, seconds=1)
        time.sleep(1.6)
        self.deny(self.action(t, "heartbeat", {"lease_id": old}, self.agent))
        new = self.claim(t, self.other)
        self.assertNotEqual(old, new)
        for action, fields in (("heartbeat", {}), ("checkpoint", {"note": "stale"}),
                               ("release", {}), ("submit", {"summary": "stale"})):
            self.deny(self.action(t, action, {"lease_id": old, **fields},
                                  self.agent), (401, 403, 409))
        self.assertEqual(self.one_task(t)["status"], "in_progress")
        self.assert_ok(self.submit(t, new, self.other))

    def test_owner_revocation_fences_previous_worker_immediately(self):
        t = self.task()
        old = self.claim(t)
        self.deny(self.action(t, "revoke", {"note": "forged"}, self.other), (401, 403))
        self.assert_ok(self.action(t, "revoke", {"note": "Synthetic owner revocation"}, self.owner))
        new = self.claim(t, self.other)
        self.assertNotEqual(old, new)
        self.deny(self.action(t, "release", {"lease_id": old}, self.agent))
        self.assert_ok(self.submit(t, new, self.other))

    def test_two_task_lock_race_is_atomic(self):
        first = self.task("Lock race directory", touches=["lib"])
        second = self.task("Lock race child", touches=["lib/test.py"])
        barrier = threading.Barrier(2)
        def attempt(args):
            t, token = args
            barrier.wait(timeout=5)
            return self.action(t, "claim", {}, token)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(attempt, ((first, self.agent), (second, self.other))))
        codes = [item[0] for item in result]
        self.assertEqual(sum(c in OK for c in codes), 1, f"Lock race results: {codes}")
        self.assertTrue(all(c in OK or c in (409, 423) for c in codes))

    def test_idempotency_replay_and_conflicting_payload(self):
        key = "create-" + uuid.uuid4().hex
        original = {"title": "Retry-safe synthetic task"}
        first = self.assert_ok(self.req("POST", "/tasks", original, self.owner, key))
        again = self.assert_ok(self.req("POST", "/tasks", original, self.owner, key))
        self.assertEqual(first["task"]["id"], again["task"]["id"])
        self.deny(self.req("POST", "/tasks", {"title": "Changed payload"},
                           self.owner, key), (409,))
        task_id = first["task"]["id"]
        key2 = "claim-" + uuid.uuid4().hex
        l1 = self.claim(task_id, key=key2)
        l2 = self.claim(task_id, key=key2)
        self.assertEqual(l1, l2)
        self.deny(self.action(task_id, "claim", {"lease_seconds": 300},
                             self.agent, key=key2), (409,))
        listing = self.assert_ok(self.req("GET", "/tasks", token=self.owner))
        self.assertEqual(sum(x["title"] == original["title"] for x in listing["tasks"]), 1)

    def test_concurrent_idempotency_key_only_creates_once(self):
        key = "concurrent-" + uuid.uuid4().hex
        body = {"title": "Concurrent retry"}
        barrier = threading.Barrier(2)
        def attempt(_):
            barrier.wait(timeout=5)
            return self.req("POST", "/tasks", body, self.owner, key)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(attempt, (1, 2)))
        self.assertTrue(any(r[0] in OK for r in result))
        self.assertTrue(all(r[0] in OK or r[0] == 409 for r in result))
        ids = {r[1]["task"]["id"] for r in result if r[0] in OK}
        self.assertEqual(len(ids), 1)
        listing = self.assert_ok(self.req("GET", "/tasks", token=self.owner))
        self.assertEqual(sum(t["title"] == body["title"] for t in listing["tasks"]), 1)
        # Another owner's same key may create a different task; a global replay
        # table must never return the first owner's response to a second token.
        second_owner = self.server.provision("second-owner", "owner", self.project)["token"]
        second = self.assert_ok(self.req("POST", "/tasks", {"title": "Other key owner"},
                                         second_owner, key))
        self.assertNotIn(second["task"]["id"], ids)

    def test_dependency_cycles_and_missing_dependencies_rejected(self):
        a = self.task("Prerequisite")
        b = self.task("Dependent", depends_on=[a])
        self.deny(self.req("PATCH", "/tasks/" + a, {"depends_on": [b]}, self.owner),
                  (400, 409, 422))
        self.deny(self.req("PATCH", "/tasks/" + a, {"depends_on": [a]}, self.owner),
                  (400, 409, 422))
        self.deny(self.req("POST", "/tasks",
                           {"title": "Missing dependency", "depends_on": ["T-9999999"]},
                           self.owner), (400, 409, 422))
        self.deny(self.action(b, "claim", {}, self.agent), (409, 423))
        lease = self.claim(a)
        self.assert_ok(self.submit(a, lease))
        self.assert_ok(self.action(a, "approve", {"note": "Synthetic approval"}, self.owner))
        self.claim(b)

    def test_hierarchical_lock_normalization_and_nonconflicting_prefix(self):
        a = self.task("Directory lock", touches=["src/world"])
        b = self.task("Child lock", touches=["src/world/object.py"])
        c = self.task("Neighbor not overlapping", touches=["src/world2/object.py"])
        lease = self.claim(a)
        self.deny(self.action(b, "claim", {}, self.other), (409, 423))
        neighbor_lease = self.claim(c, self.other)
        self.assert_ok(self.action(c, "release", {"lease_id": neighbor_lease}, self.other))
        alias = self.req("POST", "/tasks",
                         {"title": "Canonical alias", "touches": ["src//world/./alias.py"]},
                         self.owner)
        if alias[0] in OK:
            aid = alias[1]["task"]["id"]
            self.deny(self.action(aid, "claim", {}, self.other), (409, 423))
        else:
            self.deny(alias, (400, 409, 422))
        self.assert_ok(self.action(a, "release", {"lease_id": lease}, self.agent))
        self.claim(b)

    def test_unsafe_lock_paths_rejected(self):
        for bad in ("../outside", "src/../../outside", "/absolute",
                    "C:/outside", r"C:\outside", r"\\host\share\outside",
                    "src/\x00bad"):
            with self.subTest(path=repr(bad)):
                self.deny(self.req("POST", "/tasks",
                                  {"title": "Invalid path", "touches": [bad]},
                                  self.owner), (400, 409, 422))

    def test_json_content_security_and_no_credential_cors(self):
        marker = '<svg onload="window.syntheticSecurityMarker=1">'
        t = self.task(marker, description=marker)
        code, body, headers = self.req("GET", "/tasks/" + t, token=self.owner)
        self.assertEqual(code, 200)
        self.assertEqual(body["task"]["title"], marker)
        self.assertIn("application/json", headers.get("Content-Type", "").lower())
        self.assertEqual(headers.get("X-Content-Type-Options", "").lower(), "nosniff")
        self.assertIn("no-store", headers.get("Cache-Control", "").lower())
        self.assertNotIn(headers.get("Access-Control-Allow-Origin"), ("*", "https://invalid.example"))
        cross = self.req("POST", "/tasks", {"title": "cross-site"}, self.owner,
                         extra_headers={"Origin": "https://invalid.example"})
        self.deny(cross, (403,))
        self.assertNotIn(cross[2].get("Access-Control-Allow-Origin"), ("*", "https://invalid.example"))
        # JSON may syntactically contain lone surrogate escapes, but they must
        # not crash a serializer or be stored as invalid UTF-8.
        self.deny(self.req("POST", "/tasks", br'{"title":"\ud800"}', self.owner),
                  (400, 422))
        self.deny(self.req("POST", "/tasks", b"{bad json", self.owner), (400, 415, 422))

    def test_raw_bearers_not_persisted_or_logged(self):
        # Provisioning used Idempotency-Key intentionally; its replay cache must
        # not persist a generated plaintext bearer. Examine only this fixture DB.
        for path in self.server.directory.iterdir():
            if not path.is_file():
                continue
            raw = path.read_bytes()
            self.assertTrue(all(s.encode("utf-8") not in raw for s in self.server.secrets),
                            f"Raw bearer persisted in synthetic {path.name}")


class BootstrapAcceptance(unittest.TestCase):
    def test_network_setup_disabled_until_explicit_secret(self):
        server = LocalServer()
        try:
            server.start(initialize=False)
            code, health, _ = server.request("GET", "/health")
            self.assertEqual(code, 200)
            self.assertTrue(health["setup_required"])
            code, _, _ = server.request(
                "POST", "/setup", {"name": "synthetic", "setup_token": "unconfigured"}
            )
            self.assertIn(code, (401, 403, 404))
        finally:
            server.close()

    def test_configured_setup_is_atomic_and_once_only(self):
        server = LocalServer()
        try:
            setup_secret = uuid.uuid4().hex + uuid.uuid4().hex
            server.start(initialize=False, setup_secret=setup_secret)
            code, _, _ = server.request(
                "POST", "/setup", {"name": "synthetic", "setup_token": "incorrect"}
            )
            self.assertEqual(code, 403)
            barrier = threading.Barrier(2)
            def attempt(n):
                barrier.wait(timeout=5)
                return server.request("POST", "/setup",
                    {"name": "synthetic-setup-" + str(n), "setup_token": setup_secret})
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(attempt, (1, 2)))
            self.assertEqual(sum(r[0] in OK for r in results), 1)
            self.assertTrue(all(r[0] in OK or r[0] == 409 for r in results))
            token = next(r[1]["token"] for r in results if r[0] in OK)
            server.secrets.append(token)
            self.assertEqual(server.request("GET", "/me", token=token)[0], 200)
            self.assertIn(server.request("POST", "/setup",
                {"name": "again", "setup_token": setup_secret})[0], (403, 409))
            for path in server.directory.iterdir():
                if path.is_file():
                    raw = path.read_bytes()
                    self.assertTrue(all(s.encode("utf-8") not in raw for s in server.secrets),
                                    "Bootstrap bearer/secret persisted")
        finally:
            server.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)

