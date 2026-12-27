"""Continuity tests for managed one-click updates, using synthetic data only.

The fixture uses the real HTTP board and SQLite backup to prove projects, task
metadata, comments, checkpoints, review states, scoped tokens, browser sessions
and replay fences
survive candidate startup/rollback. Never uses an existing installation or real
release credentials.
"""
from __future__ import annotations

import hashlib
import http.cookiejar
import json
import os
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path

import boardctl

ROOT = Path(__file__).resolve().parents[1]
CORE_TABLES = (
    "workboard_projects",
    "workboard_tasks",
    "workboard_comments",
    "workboard_events",
    "workboard_workers",
    "auth_tokens",
    "browser_sessions",
    "request_fences",
)


def snapshot(db: Path, columns: dict[str, tuple[str, ...]] | None = None):
    """Read exact rows (or a previous schema's exact columns) from disposable DB."""
    result = {}
    uri = db.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
        with conn:
            conn.execute("BEGIN")
            for table in CORE_TABLES:
                names = (columns or {}).get(table)
                if names is None:
                    names = tuple(row[1] for row in conn.execute(f'PRAGMA table_info("{table}")'))
                if not names:
                    raise AssertionError(f"Missing fixture table {table}")
                # Table names are fixed above; column names come from a trusted fixture schema.
                quoted = ",".join('"' + name.replace('"', '""') + '"' for name in names)
                order = ",".join(str(i + 1) for i in range(len(names)))
                rows = tuple(conn.execute(f'SELECT {quoted} FROM "{table}" ORDER BY {order}'))
                result[table] = (names, rows)
            # Sequence values matter for durable non-reused event/comment IDs.
            result["domain_sequences"] = (
                ("name", "seq"),
                tuple(conn.execute(
                    "SELECT name,seq FROM sqlite_sequence WHERE name IN "
                    "('workboard_events','workboard_comments') ORDER BY name"
                )),
            )
    return result


def entire_database(db: Path):
    """All existing schema and rows, including empty tables; no raw values logged."""
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro",uri=True,timeout=5)) as c:
        c.execute("BEGIN")
        schema=tuple(c.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"))
        tables={}
        for kind,name,_,_ in schema:
            if kind=="table":
                quoted='"'+name.replace('"','""')+'"'
                count=len(tuple(c.execute(f'PRAGMA table_info({quoted})')))
                order=','.join(str(i+1) for i in range(count))
                tables[name]=tuple(c.execute(f'SELECT * FROM {quoted} ORDER BY {order}'))
        return schema,tables


def compare_snapshot(case: unittest.TestCase, before, db: Path, label: str):
    """Compare exact values, but do not dump raw synthetic tokens or fences in logs."""
    columns = {table: value[0] for table, value in before.items() if table in CORE_TABLES}
    after = snapshot(db, columns)
    for table in before:
        case.assertTrue(before[table] == after[table],
                        f"{label}: {table} differs (expected {len(before[table][1])} "
                        f"rows, got {len(after[table][1])})")


def integrity(case: unittest.TestCase, db: Path):
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
        case.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        case.assertEqual(tuple(conn.execute("PRAGMA foreign_key_check")), ())


class BoardFixture:
    def __init__(self, case: unittest.TestCase, url: str, admin: str):
        self.case = case
        self.url = url
        self.admin = admin
        self.tokens = {}
        self.ids = {}
        self.leases = {}
        self.browser_jar = http.cookiejar.CookieJar()
        self.browser_opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(self.browser_jar))
        self.browser_identity = None
        self.browser_meta = None
        self.replay_key = "continuity-create-replay-fixture"
        self.replay_body = {
            "title": "Replay-safe ready task",
            "description": "Synthetic idempotency receipt must persist",
            "priority": "P2",
            "touches": ["src/replay.py"],
        }

    def request(self, token: str, method: str, path: str, body=None, *,
                expected=None, request_id=None, auth=True):
        # Synthetic localhost fixture only: loaded Windows CI seeds a
        # disposable SQLite/HTTP server and can take >3s per request.
        # Allow bounded transport latency without retries or weakening any
        # update/rollback, exact row, fencing or terminal-state assertions.
        client = boardctl.Client(self.url, token, None, timeout=12)
        if expected is not None:
            with self.case.assertRaises(boardctl.BoardError) as err:
                client.request(method, path, body, auth=auth, request_id=request_id)
            self.case.assertEqual(err.exception.status, expected)
            return None
        response, _ = client.request(method, path, body, auth=auth, request_id=request_id)
        return response

    def browser_request(self, method, path, body=None, candidate=None):
        headers={"Accept":"application/json"}
        data=None
        if method=="POST":
            headers.update({"Origin":self.url,"X-Workboard-Browser":"1","Content-Type":"application/json"})
            if self.browser_identity:
                headers["X-Workboard-Identity"]=self.browser_identity
            data=json.dumps(body).encode()
        if candidate:
            headers["Authorization"]="Bearer "+candidate
        req=urllib.request.Request(self.url+"/api/v1"+path, data=data, headers=headers, method=method)
        try:
            response=self.browser_opener.open(req,timeout=12)
        except urllib.error.HTTPError as error:
            response=error
        with response:
            return response.status,json.loads(response.read())

    def seed_browser(self):
        code,result=self.browser_request("POST","/session/login",{"remember":True},
                                         candidate=self.tokens["alpha-viewer"])
        self.case.assertEqual(code,200)
        self.browser_identity=result["me"]["id"]
        self.browser_meta=result["session"]
        self.case.assertTrue(self.browser_meta["persistent"])
        self.assert_browser()

    def assert_browser(self):
        code,me=self.browser_request("GET","/me")
        self.case.assertEqual(code,200)
        self.case.assertEqual(me["id"],self.browser_identity)
        self.case.assertEqual(me["role"],"viewer")
        self.case.assertEqual(me["project"],"alpha")
        self.case.assertEqual(me["session"],self.browser_meta)
        self.case.assertEqual(self.browser_request("GET",self.project_path("beta")+"/stats")[0],403)

    def project_path(self, project: str):
        return "/projects/" + project

    def task_path(self, project: str, task_id: str | None = None):
        return self.project_path(project) + "/tasks" + ("/" + task_id if task_id else "")

    def issue(self, name, role, project):
        data = self.request(self.admin, "POST", "/tokens",
                            {"name": name, "role": role, "project": project})
        self.tokens[name] = data["token"]
        return data["id"]

    def add(self, project, name, **kwargs):
        data = self.request(self.admin, "POST", self.task_path(project),
                            {"title": name, "description": "Synthetic continuity task: " + name,
                             **kwargs})
        return data["task"]["id"]

    def claim(self, project, task_id, worker):
        result = self.request(self.tokens[worker], "POST",
                              self.task_path(project, task_id) + "/claim",
                              {"lease_seconds": 900, "branch": "worker/" + worker})
        self.case.assertTrue(bool(result.get("lease_id")), "Claim fixture receipt missing")
        return result["lease_id"]

    def action(self, project, task_id, token, action, body, *, expected=None):
        return self.request(token, "POST", self.task_path(project, task_id) + "/" + action,
                            body, expected=expected)

    def seed(self):
        for project in ("alpha", "beta"):
            self.request(self.admin, "POST", "/projects",
                         {"id": project, "name": "Synthetic " + project,
                          "description": "Isolated update continuity fixture"})
        self.issue("alpha-owner", "owner", "alpha")
        self.issue("alpha-agent", "agent", "alpha")
        self.issue("alpha-viewer", "viewer", "alpha")
        self.issue("beta-agent", "agent", "beta")
        revoked = self.issue("revoked-viewer", "viewer", "beta")
        self.request(self.admin, "DELETE", "/tokens/" + revoked)
        self.seed_browser()

        p = "alpha"
        active = self.add(p, "Active core task", priority="P0", feature="updater-fixture",
                          model_hint="D3", touches=["src/core"])
        dependent = self.add(p, "Follow-up task", priority="P1", depends_on=[active],
                             touches=["src/followup.py"])
        overlap = self.add(p, "Overlapping lock", priority="P1",
                           touches=["src/core/parser.py"])
        review = self.add(p, "Await independent review", touches=["src/review.py"])
        playtest = self.add(p, "Await human testing", touches=["src/playtest.py"])
        done = self.add(p, "Verified completed work", touches=["src/done.py"])
        blocked = self.add(p, "Explicitly blocked work", status="blocked")
        held = self.add(p, "Owner held", owner_hold=True)
        replay = self.request(self.admin, "POST", self.task_path(p), self.replay_body,
                              request_id=self.replay_key)["task"]["id"]
        self.ids.update(alpha_active=active, alpha_dependent=dependent,
                        alpha_overlap=overlap, alpha_review=review, alpha_playtest=playtest,
                        alpha_done=done, alpha_blocked=blocked, alpha_held=held,
                        alpha_replay=replay)
        for task_id, kind in ((review, "review"), (playtest, "playtest"), (done, "review")):
            lease = self.claim(p, task_id, "alpha-agent")
            self.action(p, task_id, self.tokens["alpha-agent"], "checkpoint",
                        {"lease_id": lease, "note": "Original synthetic retained checkpoint",
                         "branch": "worker/fixture", "commit_sha": "abc1234"})
            self.action(p, task_id, self.tokens["alpha-agent"], "submit",
                        {"lease_id": lease, "summary": "Original synthetic review",
                         "evidence": ["Fixture proof A", "Fixture proof B"],
                         "commit_sha": "abc1234", "review_kind": kind})
        self.action(p, done, self.tokens["alpha-owner"], "approve",
                    {"note": "Synthetic acceptance, not gameplay"})
        self.action(p, review, self.tokens["alpha-agent"], "comments",
                    {"body": "Original synthetic review comment"})
        self.action(p, playtest, self.tokens["alpha-owner"], "comments",
                    {"body": "Original synthetic human handoff comment"})
        beta = self.add("beta", "Separate project active task", touches=["src/core"])
        beta_ready = self.add("beta", "Separate ready task", touches=["src/independent.py"])
        self.ids.update(beta_active=beta, beta_ready=beta_ready)
        # IDs overlap across projects and path locks do not overlap across projects.
        self.case.assertEqual(active, beta)
        for project, task_id, worker in ((p, active, "alpha-agent"), ("beta", beta, "beta-agent")):
            lease = self.claim(project, task_id, worker)
            self.leases[project] = lease
            self.action(project, task_id, self.tokens[worker], "checkpoint",
                        {"lease_id": lease, "note": "Initial retained active checkpoint",
                         "branch": "worker/fixture", "commit_sha": "def4567"})
            self.action(project, task_id, self.tokens[worker], "comments",
                        {"body": "Original synthetic active-task comment"})
        self.assert_roles()

    def assert_roles(self):
        for name, role, project in (("alpha-owner", "owner", "alpha"),
                                    ("alpha-agent", "agent", "alpha"),
                                    ("alpha-viewer", "viewer", "alpha"),
                                    ("beta-agent", "agent", "beta")):
            identity = self.request(self.tokens[name], "GET", "/me")
            self.case.assertEqual(identity["role"], role)
            self.case.assertEqual(identity["project"], project)
        self.case.assertEqual(self.request(self.admin, "GET", "/me")["role"], "admin")
        self.request(self.tokens["revoked-viewer"], "GET", "/me", expected=401)
        self.request(self.tokens["alpha-agent"], "GET", self.project_path("beta") + "/stats",
                     expected=403)
        self.request(self.tokens["beta-agent"], "GET", self.project_path("alpha") + "/stats",
                     expected=403)
        # Viewer must not mutate even with a valid scoped token.
        self.request(self.tokens["alpha-viewer"], "POST", self.task_path("alpha"),
                     {"title": "Forbidden synthetic write"}, expected=403)

    def assert_waiting_gate(self):
        """Both projects' live claims must count; new work cannot start during drain."""
        status = self.request(self.admin, "GET", "/update/status")
        self.case.assertTrue(status["managed"])
        self.case.assertTrue(status["draining"])
        self.case.assertEqual(status["active_leases"], 2)
        for project, worker, ready_id in (
            ("alpha", "alpha-agent", self.ids["alpha_replay"]),
            ("beta", "beta-agent", self.ids["beta_ready"]),
        ):
            token = self.tokens[worker]
            self.request(token, "POST", self.task_path(project) + "/claim-next",
                         {"lease_seconds": 900}, expected=503)
            self.action(project, ready_id, token, "claim",
                        {"lease_seconds": 900}, expected=503)

    def release_during_drain(self, project):
        worker = project + "-agent"
        task_id = self.ids[project + "_active"]
        token, lease = self.tokens[worker], self.leases[project]
        self.action(project, task_id, token, "heartbeat",
                    {"lease_id": lease, "lease_seconds": 900})
        self.action(project, task_id, token, "checkpoint",
                    {"lease_id": lease, "note": "Drained active work; exact retained checkpoint",
                     "branch": "worker/update-drain", "commit_sha": "0011223"})
        self.action(project, task_id, token, "release",
                    {"lease_id": lease, "status": "ready", "note": "Safe update handoff"})

    def assert_post_restart(self):
        self.assert_roles()
        self.assert_browser()
        self.case.assertEqual(self.browser_request("POST","/session/logout",{})[0],200)
        self.case.assertEqual(self.browser_request("GET","/me")[0],401)
        self.case.assertEqual(self.request(self.tokens["alpha-viewer"],"GET","/me")["role"],"viewer")
        for project in ("alpha", "beta"):
            worker, task_id = project + "-agent", self.ids[project + "_active"]
            lease = self.leases[project]
            self.action(project, task_id, self.tokens[worker], "heartbeat",
                        {"lease_id": lease, "lease_seconds": 900}, expected=409)
            self.action(project, task_id, self.tokens[worker], "submit",
                        {"lease_id": lease, "summary": "Forbidden stale result"}, expected=409)
            task = self.request(self.admin, "GET", self.task_path(project, task_id))["task"]
            self.case.assertEqual(task["status"], "ready")
            self.case.assertIn("Drained active work", json.dumps(task["checkpoint"]))
            fresh = self.claim(project, task_id, worker)
            self.case.assertTrue(fresh != lease, "Restart did not fence the old receipt")
            self.action(project, task_id, self.tokens[worker], "release",
                        {"lease_id": fresh, "status": "ready", "note": "Post-update fixture release"})
        replayed = self.request(self.admin, "POST", self.task_path("alpha"), self.replay_body,
                                request_id=self.replay_key)
        self.case.assertEqual(replayed["task"]["id"], self.ids["alpha_replay"])
        changed = dict(self.replay_body, title="Reject changed idempotency payload")
        self.request(self.admin, "POST", self.task_path("alpha"), changed,
                     request_id=self.replay_key, expected=409)


def copy_fixture_release(destination: Path, version: str, latest: str) -> None:
    """Copy only allowlisted source assets from this local checkout."""
    from scripts.build_release import collect

    destination.mkdir(parents=True)
    for name, data in collect(ROOT).items():
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    # The supervisor is a trusted local executable, not downloaded candidate code.
    supervisor = ROOT / "scripts" / "supervisor.py"
    if supervisor.is_file():
        shutil.copyfile(supervisor, destination / "scripts" / "supervisor.py")
    (destination / "VERSION").write_text(version + "\n", encoding="ascii")
    # Simulate a previously checked stable release cache in *fixture source only*.
    # No actual GitHub call or test hook exists in production code.
    version_file = destination / "board" / "version.py"
    with version_file.open("a", encoding="utf-8") as file:
        file.write("\n\n# Synthetic update fixture: verified local metadata, no network.\n")
        file.write(f"_cached = {{**_default(installed_version()), 'latest_version': {latest!r}, "
                   f"'update_available': (installed_version() != {latest!r}), "
                   "'checked_at': 'fixture', 'check_status': 'ok'}\n")
        file.write("_cached_at = time.monotonic()\n")
        file.write("_checks_enabled = lambda: True\n")


def make_bad_candidate(candidate: Path, actual_db: Path, marker: Path) -> None:
    """A *synthetic* candidate mutates only its temporary fixture DB and fails startup."""
    target = candidate / "board" / "http.py"
    with target.open("a", encoding="utf-8") as file:
        file.write("\n\n# Test-only candidate corruption in a disposable local database.\n")
        file.write("import sqlite3 as _fixture_sqlite\n")
        file.write("from contextlib import closing as _fixture_closing\n")
        file.write("_fixture_orig_init = WorkboardServer.__init__\n")
        file.write("def _fixture_bad_init(self, address, db, web_dir, *args, **kwargs):\n")
        file.write("    _fixture_orig_init(self, address, db, web_dir, *args, **kwargs)\n")
        file.write(f"    if Path(db).resolve() == Path({str(actual_db)!r}).resolve():\n")
        file.write("        with _fixture_closing(_fixture_sqlite.connect(str(db))) as c:\n")
        file.write("            c.execute(\"UPDATE workboard_tasks SET description=? "
                   "WHERE project_id='alpha' AND id='T-1'\", ('intentional fixture mutation',))\n")
        file.write("            c.execute(\"DELETE FROM browser_sessions\")\n")
        file.write("            c.commit()\n")
        file.write(f"        Path({str(marker)!r}).write_text('mutated fixture database', encoding='ascii')\n")
        file.write("        self.server_close()\n")
        file.write("        raise RuntimeError('intentional synthetic candidate startup failure')\n")
        file.write("WorkboardServer.__init__ = _fixture_bad_init\n")


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_for(predicate, message, *, timeout=25):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            result = predicate()
            if result:
                return result
        except (boardctl.BoardError, OSError, ValueError):
            pass
        time.sleep(0.1)
    raise AssertionError(message)


class ManagedUpdateContinuityTests(unittest.TestCase):
    def run_scenario(self, *, bad_candidate=False):
        from board.auth import Auth
        from scripts.build_release import build
        from scripts.supervisor import Supervisor, UpdateError

        old_version = "0.4.1"
        new_version = (ROOT / "VERSION").read_text(encoding="ascii").strip()  # synthetic upgrade using this checkout
        with tempfile.TemporaryDirectory(prefix="workboard-update-continuity-") as tmp:
            root = Path(tmp)
            db = root / "data.sqlite3"
            state = root / "managed"
            # Every source/runtime/data path here is a temporary fixture; no real release access.
            source = root / "source"
            candidate = root / "candidate"
            marker = root / "candidate-mutated-live-db.txt"
            copy_fixture_release(source, old_version, new_version)
            copy_fixture_release(candidate, new_version, new_version)
            if bad_candidate:
                make_bad_candidate(candidate, db, marker)
            artifact, _, digest = build(candidate, root / "artifacts", "v" + new_version)
            self.assertEqual(hashlib.sha256(artifact.read_bytes()).hexdigest(), digest)
            allow_fetch = threading.Event()
            fetched = []

            def fetch(version, staging):
                if version != new_version:
                    raise AssertionError("Unexpected synthetic target release")
                fetched.append(version)
                if not allow_fetch.wait(timeout=20):
                    raise AssertionError("Continuity fixture never released its snapshot barrier")
                # Copy into the supervisor-owned staging dir as the real fetcher would.
                staging = Path(staging)
                staging.mkdir(parents=True, exist_ok=True)
                output = staging / artifact.name
                shutil.copyfile(artifact, output)
                return output, digest

            admin = Auth(db).init("Synthetic update admin")["token"]
            port = free_port()
            url = f"http://127.0.0.1:{port}"
            fixture = BoardFixture(self, url, admin)
            supervisor = Supervisor(db=db, state=state, host="127.0.0.1", port=port,
                                    source=source, fetcher=fetch)
            errors = []

            def run_supervisor():
                try:
                    supervisor.run()
                except BaseException as exc:
                    if isinstance(exc, UpdateError):
                        message = str(exc).replace(str(root), "<fixture>")
                        for value in (admin, *fixture.tokens.values(), *fixture.leases.values()):
                            if value:
                                message = message.replace(value, "[redacted]")
                        detail = " ".join(message.split())[:300]
                        errors.append(f"{type(exc).__name__}: {detail}")
                    else:
                        # Unexpected exceptions may contain arbitrary paths or secrets.
                        errors.append(type(exc).__name__)

            thread = threading.Thread(target=run_supervisor, daemon=True)
            thread.start()
            try:
                def healthy(version):
                    response = fixture.request("", "GET", "/health", auth=False)
                    return response if (response.get("version") == version
                                        and response.get("managed") is True
                                        and response.get("update_protocol") == 1
                                        and response.get("maintenance") is False
                                        and response.get("quiesced") is False) else None

                wait_for(lambda: healthy(old_version), "Managed fixture server never became healthy")
                original_pointer = json.loads((state / "current.json").read_text(encoding="utf-8"))
                self.assertEqual(original_pointer["version"], old_version)
                fixture.seed()
                active_snapshot = snapshot(db)

                # Only a true administrator may request an installation.
                fixture.request(fixture.tokens["alpha-owner"], "POST", "/update/install",
                                {"version": new_version}, expected=403)
                fixture.request(fixture.tokens["alpha-agent"], "POST", "/update/install",
                                {"version": new_version}, expected=403)
                fixture.request(admin, "POST", "/update/install", {"version": "0.9.9"}, expected=409)
                queued = fixture.request(admin, "POST", "/update/install", {"version": new_version})
                repeat_queue = fixture.request(admin, "POST", "/update/install", {"version": new_version})
                self.assertEqual(queued["request_id"], repeat_queue["request_id"],
                                 "Repeated one-click request created duplicate job")
                status = wait_for(lambda: (
                    s if (s := fixture.request(admin, "GET", "/update/status")).get("draining") else None
                ), "Accepted update did not enable a global drain gate")
                request_id = status["request_id"]
                self.assertTrue(bool(request_id), "Queued installation has no durable request ID")
                self.assertEqual(request_id, queued["request_id"])
                self.assertEqual(status["target_version"], new_version)
                self.assertEqual(status["installed_version"], old_version)
                fixture.assert_waiting_gate()
                self.assertTrue(active_snapshot["workboard_tasks"] == snapshot(db)["workboard_tasks"],
                                "Update queue changed an existing task or active lease")
                # A nonadmin must not learn cross-project lease counts.
                scoped_status = fixture.request(fixture.tokens["alpha-owner"], "GET", "/update/status")
                self.assertIsNone(scoped_status["active_leases"])

                fixture.release_during_drain("alpha")
                one_left = fixture.request(admin, "GET", "/update/status")
                self.assertTrue(one_left["draining"])
                self.assertEqual(one_left["active_leases"], 1)
                self.assertEqual(one_left["installed_version"], old_version)
                fixture.request(fixture.tokens["alpha-agent"], "POST",
                                fixture.task_path("alpha") + "/claim-next",
                                {"lease_seconds": 900}, expected=503)
                fixture.release_during_drain("beta")
                # Fetcher cannot produce candidate until we capture exact drained state.
                drained = snapshot(db)
                all_drained = entire_database(db)
                self.assertFalse(any(name.startswith("oauth_") for name in all_drained[1]))
                allow_fetch.set()

                expected_state = "rolled_back" if bad_candidate else "completed"
                expected_version = old_version if bad_candidate else new_version

                def terminal():
                    s = fixture.request(admin, "GET", "/update/status")
                    if (s.get("state") in {"completed", "rolled_back", "failed", "cancelled"}
                            and s.get("draining") is False
                            and s.get("quiesced") is not True
                            and not (state / "request.json").exists()
                            and not (state / "quiesce.json").exists()
                            and healthy(s.get("installed_version"))):
                        return s
                    return None

                finished = wait_for(terminal, "Supervisor did not reach a durable terminal state",
                                    timeout=60)
                self.assertEqual(finished["request_id"], request_id)
                self.assertEqual(finished["state"], expected_state,
                                 "Unexpected managed update terminal state")
                self.assertEqual(finished["installed_version"], expected_version)
                self.assertFalse(finished["draining"])
                wait_for(lambda: not (state / "request.json").exists() and healthy(expected_version),
                         "Expected version did not actually answer HTTP with update gate cleared after restart")
                installed_pointer = json.loads((state / "current.json").read_text(encoding="utf-8"))
                self.assertEqual(installed_pointer["version"], expected_version)
                if bad_candidate:
                    self.assertEqual(installed_pointer, original_pointer)
                else:
                    self.assertNotEqual(installed_pointer, original_pointer)
                self.assertEqual((source / "VERSION").read_text(encoding="ascii").strip(), old_version)
                self.assertEqual(fetched, [new_version])
                if bad_candidate:
                    self.assertTrue(marker.exists(),
                                    "Bad candidate did not actually mutate the disposable live DB")
                else:
                    self.assertFalse(marker.exists())
                backup = state / "backups" / (request_id + ".sqlite3")
                self.assertTrue(backup.is_file(), "Missing durable pre-update backup")
                integrity(self, backup)
                integrity(self, db)
                compare_snapshot(self, drained, backup, "pre-update backup")
                compare_snapshot(self, drained, db, "live DB after terminal update")
                self.assertTrue(all_drained == entire_database(backup),"Full disabled-hosted backup changed schema or rows")
                self.assertTrue(all_drained == entire_database(db),"Disabled-hosted restart changed existing schema or rows")
                self.assertIsNone(healthy(expected_version).get("hosted_mcp"))
                fixture.assert_post_restart()
            finally:
                allow_fetch.set()
                supervisor.stop_requested.set()
                thread.join(timeout=30)
                self.assertFalse(thread.is_alive(), "Fixture supervisor failed to stop cleanly")
                self.assertEqual(errors, [], "Supervisor loop failed")

    def test_successful_candidate_preserves_all_board_state(self):
        self.run_scenario(bad_candidate=False)

    def test_failed_live_candidate_restores_exact_backup_and_old_version(self):
        self.run_scenario(bad_candidate=True)


if __name__ == "__main__":
    unittest.main()
