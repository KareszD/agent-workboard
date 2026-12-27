"""Independent updater security tests with disposable SQLite and loopback HTTP.

No official release is fetched. All release metadata/artifacts are synthetic,
never user data or production credentials.
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request
import uuid
import warnings
import zipfile

from board.http import WorkboardServer
from board.auth import Auth
from board.domain import Board
from board import version as version_module
from scripts import supervisor as updater

ROOT = Path(__file__).resolve().parents[1]
TARGET = "9.9.9"  # fictional newer stable release, never downloaded
DENIED = (400, 401, 403, 404, 409, 422, 423, 503)
SUCCESS = (200, 201, 202)


def put_json(path: Path, obj: dict) -> None:
    # Mimic the actual immutable supervisor writer, including its bounded
    # retry for Windows file handles without delete sharing. A bare replace
    # can stop the synthetic heartbeat permanently on transient contention.
    updater.atomic_json(path, obj)


def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def wait_for(predicate, seconds=5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return bool(predicate())


class Fixture:
    """Fake supervisor heartbeat + real API server, not a local service install."""

    def __init__(self, managed=True):
        self.temp = tempfile.TemporaryDirectory(prefix="update-security-")
        self.directory = Path(self.temp.name)
        self.db = self.directory / "board.sqlite3"
        self.managed_dir = self.directory / "managed"
        self.managed = managed
        self.instance = "test-" + uuid.uuid4().hex
        self.stop_heartbeat = threading.Event()
        self.heartbeat_error = None
        self.thread = None
        self.hb_thread = None
        self.server = None
        self.release_metadata = {
            "installed_version": version_module.installed_version(),
            "latest_version": TARGET,
            "update_available": True,
            "check_status": "ok",
            "checked_at": "2026-01-01T00:00:00Z",
            "release_url": "https://github.com/KareszD/agent-workboard/releases/tag/v" + TARGET,
        }

    def __enter__(self):
        try:
            self.managed_dir.mkdir()
            env = {"BOARD_MANAGED_DIR": str(self.managed_dir) if self.managed else "",
                   "BOARD_UPDATE_CHECKS": "off"}
            self.environment = patch.dict(os.environ, env)
            self.environment.start()
            self.version_mock = patch.object(
                version_module, "get_version",
                side_effect=lambda *args, **kwargs: dict(self.release_metadata)
            )
            self.version_mock.start()
            if self.managed:
                put_json(self.managed_dir / "managed.json",
                         {"schema": 1, "instance_id": self.instance})
                self.beat()
                put_json(self.managed_dir / "status.json", {
                    "request_id": None, "state": "idle",
                    "installed_version": self.release_metadata["installed_version"],
                    "target_version": None, "message": "",
                    "updated_at": time.time(),
                })
                self.hb_thread = threading.Thread(target=self.heartbeat_loop, daemon=True)
                self.hb_thread.start()
            self.server = WorkboardServer(("127.0.0.1", 0), self.db, ROOT / "web")
            self.base = f"http://127.0.0.1:{self.server.server_address[1]}/api/v1"
            self.admin = self.server.auth.init("Synthetic update admin")["token"]
            self.thread = threading.Thread(
                target=lambda: self.server.serve_forever(poll_interval=0.05), daemon=True
            )
            self.thread.start()
            code, _, _ = self.call("POST", "/projects", self.admin,
                                   {"id": "test-update", "name": "Synthetic update project"})
            if code not in SUCCESS:
                raise RuntimeError(f"Synthetic project setup failed (HTTP {code})")
            self.owner = self.server.auth.create_token("Synthetic owner", "owner", "test-update")["token"]
            self.worker = self.server.auth.create_token("Synthetic agent", "agent", "test-update")["token"]
            self.viewer = self.server.auth.create_token("Synthetic viewer", "viewer", "test-update")["token"]
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def beat(self):
        put_json(self.managed_dir / "heartbeat.json",
                 {"instance_id": self.instance, "at": time.time()})

    def heartbeat_loop(self):
        while not self.stop_heartbeat.wait(0.25):
            try:
                self.beat()
            except (OSError, updater.UpdateError) as error:
                self.heartbeat_error = type(error).__name__
                return

    def __exit__(self, *exc):
        self.stop_heartbeat.set()
        if self.hb_thread:
            self.hb_thread.join(timeout=3)
        if self.server and self.thread:
            # serve_forever may already have stopped (e.g. stale heartbeat).
            if self.thread.is_alive():
                self.server.shutdown()
            self.thread.join(timeout=5)
        if self.server:
            self.server.server_close()
            # serve_forever sets the watchdog stop event; wait for its
            # final control-file read before removing the fixture on Windows.
            if self.server.update.thread:
                self.server.update.thread.join(timeout=3)
                if self.server.update.thread.is_alive():
                    raise RuntimeError("Synthetic update watchdog did not stop")
        if hasattr(self, "version_mock"):
            self.version_mock.stop()
        if hasattr(self, "environment"):
            self.environment.stop()
        self.temp.cleanup()
        if self.heartbeat_error and exc[0] is None:
            raise AssertionError("Synthetic supervisor heartbeat failed: "+self.heartbeat_error)

    def call(self, method, path, token=None, body=None, key=None, headers=None):
        h = {"Accept": "application/json"}
        if token:
            h["Authorization"] = "Bearer " + token
        if key:
            h["Idempotency-Key"] = key
        if body is not None:
            h["Content-Type"] = "application/json"
            payload = json.dumps(body).encode("utf-8")
        else:
            payload = None
        h.update(headers or {})
        req = urllib.request.Request(self.base + path, data=payload, headers=h, method=method)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            response = opener.open(req, timeout=8)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            raw = response.read(2_000_000)
            try:
                result = json.loads(raw)
            except (UnicodeDecodeError, ValueError):
                result = {"non_json": True}
            return response.status, result, response.headers

    def task(self, title="Synthetic task", **fields):
        code, result, _ = self.call("POST", "/projects/test-update/tasks", self.owner,
                                    {"title": title, **fields})
        if code not in SUCCESS:
            raise RuntimeError(f"Synthetic task setup failed (HTTP {code})")
        return result["task"]["id"]

    def action(self, task, action, body, token=None, **kw):
        return self.call("POST", f"/projects/test-update/tasks/{task}/{action}",
                         token or self.worker, body, **kw)

    def claim(self, t):
        code, reply, _ = self.action(t, "claim", {"lease_seconds": 120})
        if code not in SUCCESS:
            raise RuntimeError(f"Synthetic lease setup failed (HTTP {code})")
        return reply["lease_id"]

    def install(self, version=TARGET, body=None, token=None, **kw):
        return self.call("POST", "/update/install", token or self.admin,
                         body if body is not None else {"version": version}, **kw)

    def clear_marker(self, name, *, missing_ok=False):
        # Serialize only the synthetic marker removal, not the subsequent
        # HTTP assertion; terminal-receipt interleavings stay observable.
        with self.server.update.lock:
            updater._retry_windows_sharing(lambda: (self.managed_dir/name).unlink(missing_ok=missing_ok))
    def request_id(self):
        return load_json(self.managed_dir / "request.json")["id"]

    def quiesce(self):
        put_json(self.managed_dir / "quiesce.json", {"id": self.request_id()})

    def quiesced(self):
        try:
            return load_json(self.managed_dir / "quiesced.json").get("id") == self.request_id()
        except (OSError, ValueError, KeyError):
            return False


class UpdateApiSecurity(unittest.TestCase):
    def assert_status(self, response, allowed):
        # Record only exact known gate errors; never emit arbitrary payloads.
        detail=response[1].get("error") if isinstance(response[1],dict) else None
        known={"managed supervisor is unavailable","could not persist supervisor control state",
               "supervisor control state is invalid","board is paused for a verified update; retry after restart"}
        self.assertIn(response[0], allowed, f"Unexpected HTTP {response[0]} ({detail if isinstance(detail,str) and detail in known else 'unclassified'})")
        return response[1]

    def test_normal_server_cannot_install_or_create_pending_job(self):
        with Fixture(managed=False) as f:
            s = self.assert_status(f.call("GET", "/update/status", f.admin), (200,))
            self.assertFalse(s["managed"])
            self.assertFalse(s["can_install"])
            self.assert_status(f.install(), (409,))
            self.assertFalse((f.managed_dir / "request.json").exists())

    def test_admin_only_install_and_cancel_and_same_origin(self):
        with Fixture() as f:
            self.assert_status(f.call("GET", "/update/status"), (401, 403))
            self.assert_status(f.call("POST", "/update/install", body={"version": TARGET}),
                               (401, 403))
            for token in (f.owner, f.worker, f.viewer):
                self.assert_status(f.install(token=token), (401, 403))
                self.assert_status(f.call("POST", "/update/cancel", token, {}), (401, 403))
            self.assert_status(f.install(headers={"Origin": "https://untrusted.invalid"}), (403,))
            self.assertFalse((f.managed_dir / "request.json").exists())
            self.assert_status(f.install(), (202,))
            self.assertTrue((f.managed_dir / "request.json").is_file())
            state = load_json(f.managed_dir / "request.json")
            self.assertEqual(state["target_version"], TARGET)
            serialized = json.dumps(state)
            for credential in (f.admin, f.owner, f.worker, f.viewer):
                self.assertNotIn(credential, serialized)

    def test_install_rejects_unspecified_versions_and_command_or_url_fields(self):
        with Fixture() as f:
            for body in (
                {}, {"version": "https://illegal.invalid/asset.zip"},
                {"version": "v" + TARGET}, {"version": TARGET + "-beta"},
                {"version": "1.0.0"}, {"version": "../9.9.9"},
                {"version": TARGET, "url": "https://illegal.invalid/artifact.zip"},
                {"version": TARGET, "command": ["arbitrary", "operation"]},
                {"version": TARGET, "path": "../arbitrary"},
            ):
                with self.subTest(body=body):
                    self.assert_status(f.install(body=body), DENIED)
                    self.assertFalse((f.managed_dir / "request.json").exists())
            f.release_metadata.update(update_available=False, check_status="offline", latest_version=None)
            self.assert_status(f.install(), DENIED)
            self.assertFalse((f.managed_dir / "request.json").exists())

    def test_concurrent_install_single_pending_job_and_cancellation(self):
        with Fixture() as f:
            other_admin = f.server.auth.create_token("Synthetic second admin", "admin", None)["token"]
            barrier = threading.Barrier(2)
            def attempt(token):
                barrier.wait(timeout=3)
                return f.install(token=token, key="install-" + uuid.uuid4().hex)
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(attempt, (f.admin, other_admin)))
            self.assertTrue(any(r[0] == 202 for r in results))
            self.assertTrue(all(r[0] in (202, 409) for r in results))
            request_id = f.request_id()
            # A second accepted reply may be an explicit replay of the same job,
            # but it must never replace that job with a new request ID.
            for code, reply, _ in results:
                if code == 202 and reply.get("request_id"):
                    self.assertEqual(reply["request_id"], request_id)
            self.assert_status(f.call("POST", "/update/cancel", f.admin, {}), SUCCESS)
            self.assertEqual(load_json(f.managed_dir / "cancel.json")["id"], request_id)

    def test_drain_blocks_new_claims_but_retains_existing_worker_rights(self):
        with Fixture() as f:
            t = f.task("Existing work")
            new = f.task("Ready but not admitted")
            lease = f.claim(t)
            self.assert_status(f.install(), (202,))
            # No new claims can sneak in after the pending request is accepted.
            self.assert_status(f.action(new, "claim", {}), (409, 423, 503))
            self.assert_status(f.call("POST", "/projects/test-update/tasks/claim-next",
                                      f.worker, {}), (409, 423, 503))
            self.assert_status(f.action(t, "heartbeat", {"lease_id": lease}), (200,))
            self.assert_status(f.action(t, "checkpoint",
                               {"lease_id": lease, "note": "Synthetic checkpoint"}), (200,))
            f.quiesce()
            time.sleep(0.4)
            self.assertFalse(f.quiesced(), "Freeze acknowledged while active lease still exists")
            self.assert_status(f.action(t, "submit", {"lease_id": lease,
                               "summary": "Synthetic handoff", "review_kind": "review"}), (200,))
            self.assertTrue(wait_for(f.quiesced), "No quiesced ACK after worker drained")
            logical_before = logical_db(f.db)
            # After freeze, even GETs that normally mutate heartbeat/lease state are blocked.
            for path in ("/projects", "/projects/test-update/tasks",
                         "/projects/test-update/tasks/" + t, "/projects/test-update/workers",
                         "/projects/test-update/events", "/projects/test-update/stats"):
                self.assert_status(f.call("GET", path, f.admin), (503,))
            for method, path, body in (
                ("POST", "/projects", {"id": "bad", "name": "Must not write"}),
                ("POST", "/projects/test-update/tasks", {"title": "Must not write"}),
                ("POST", "/tokens", {"name": "Must not write", "role": "admin"}),
                ("POST", "/projects/test-update/tasks/"+t+"/comments", {"body": "Must not write"}),
                ("PATCH", "/projects/test-update/tasks/"+new, {"title": "Must not write"}),
                ("POST", "/projects/test-update/tasks/"+t+"/approve", {"note": "Must not write"}),
                ("POST", "/projects/test-update/tasks/"+new+"/claim", {}),
            ):
                self.assert_status(f.call(method, path, f.admin, body,
                                             key="freeze-" + uuid.uuid4().hex), (503,))
            self.assert_status(f.call("POST", "/setup",
                                      body={"name": "Must not write", "setup_token": "none"}), (503,))
            self.assert_status(f.call("POST", "/update/cancel", f.admin, {}), (409, 503))
            self.assert_status(f.call("GET", "/health"), (200,))
            return_data = self.assert_status(f.call("GET", "/update/status", f.admin), (200,))
            self.assertEqual(return_data["request_id"], f.request_id())
            # Neither a prohibited mutation nor a read/authorization/idempotency
            # path is allowed to change the database after quiesce.
            self.assertEqual(logical_before, logical_db(f.db))
            cp = subprocess.run(
                [sys.executable, "-B", "-m", "board", "token", "--db", str(f.db),
                 "--name", "must-not-create", "--role", "agent", "--project", "test-update"],
                cwd=ROOT, capture_output=True, timeout=10,
            )
            self.assertNotEqual(cp.returncode, 0, "Local maintenance command wrote during freeze")
            self.assertEqual(logical_before, logical_db(f.db))

    def test_quiesce_waits_for_inflight_committed_release_to_exit_gate(self):
        with Fixture() as f:
            t = f.task()
            lease = f.claim(t)
            self.assert_status(f.install(), (202,))
            committed = threading.Event()
            allow_return = threading.Event()
            original = f.server.board.dispatch

            def delayed(*args, **kwargs):
                result = original(*args, **kwargs)
                # The real release has committed to SQLite, so active leases
                # are already zero. Pause before HTTP/API admission gate exits.
                if len(args) >= 3 and args[0] == "POST" and args[2] == ["tasks", t, "release"]:
                    committed.set()
                    if not allow_return.wait(5):
                        raise RuntimeError("Synthetic gate test timed out")
                return result

            f.server.board.dispatch = delayed
            try:
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(f.action, t, "release",
                                         {"lease_id": lease, "note": "Synthetic checkpoint"})
                    try:
                        self.assertTrue(committed.wait(3), "Release never reached post-commit pause")
                        f.quiesce()
                        time.sleep(0.5)
                        self.assertFalse(f.quiesced(),
                                         "Freeze acknowledged before admitted mutation exited")
                    finally:
                        allow_return.set()
                    self.assert_status(future.result(timeout=5), (200,))
                self.assertTrue(wait_for(f.quiesced), "No freeze ACK after admitted request settled")
            finally:
                allow_return.set()
                f.server.board.dispatch = original

    def test_fake_heartbeat_writer_survives_reader_contention(self):
        # The previous fake writer threw WinError5/32 on a held Windows read
        # handle and permanently stopped heartbeat. The real atomic writer
        # waits for that reader and never publishes a partial marker.
        with tempfile.TemporaryDirectory(prefix="fixture-heartbeat-sharing-") as directory:
            target=Path(directory)/"heartbeat.json"
            put_json(target,{"instance_id":"synthetic","at":1})
            started=threading.Event()
            errors=[]
            def write():
                started.set()
                try:put_json(target,{"instance_id":"synthetic","at":2})
                except (OSError,updater.UpdateError) as error:errors.append(type(error).__name__)
            with target.open("rb") as reader:
                worker=threading.Thread(target=write)
                worker.start()
                self.assertTrue(started.wait(3))
                time.sleep(.12)
                self.assertEqual(json.loads(reader.read()),{"instance_id":"synthetic","at":1})
            worker.join(3)
            self.assertFalse(worker.is_alive())
            self.assertEqual(errors,[])
            self.assertEqual(load_json(target),{"instance_id":"synthetic","at":2})
    def test_candidate_restarts_frozen_until_durable_marker_release(self):
        with Fixture() as f:
            original = f.task("Preserve through restart")
            self.assert_status(f.install(), (202,))
            f.quiesce()
            self.assertTrue(wait_for(f.quiesced))
            request_id = f.request_id()
            logical_before = logical_db(f.db)
            f.server.shutdown()
            f.thread.join(timeout=5)
            f.server.server_close()
            # Simulate candidate boot with persisted control state. It must not
            # accept any domain writes before the supervisor clears the gate.
            f.server = WorkboardServer(("127.0.0.1", 0), f.db, ROOT / "web")
            f.base = f"http://127.0.0.1:{f.server.server_address[1]}/api/v1"
            f.thread = threading.Thread(
                target=lambda: f.server.serve_forever(poll_interval=0.05), daemon=True
            )
            f.thread.start()
            health = self.assert_status(f.call("GET", "/health"), (200,))
            self.assertTrue(health["quiesced"])
            self.assertEqual(health["quiesce_id"], request_id)
            self.assert_status(f.call("POST", "/projects/test-update/tasks", f.owner,
                                      {"title": "Must remain frozen"}), (503,))
            self.assertEqual(logical_before, logical_db(f.db))
            # The supervisor's explicit durable commit is tested separately;
            # here emulate its removal of the admission markers only.
            with f.server.update.lock:
                for name in ("quiesced.json", "quiesce.json", "request.json"):
                    f.clear_marker(name)
            code, result, _ = f.call("GET", "/projects/test-update/tasks/" + original, f.owner)
            self.assertEqual(code, 200)
            self.assertEqual(result["task"]["title"], "Preserve through restart")

    def test_terminal_receipt_waits_for_control_cleanup(self):
        # The immutable v0.2.0 supervisor durably publishes the terminal
        # receipt BEFORE removing quiesce/ack/request, one file at a time.
        # Pin that exact interleaving instead of relying on scheduler timing.
        for terminal in ("completed", "rolled_back", "cancelled"):
            with self.subTest(terminal=terminal), Fixture() as f:
                self.assert_status(f.install(), (202,))
                request_id = f.request_id()
                if terminal == "cancelled":
                    self.assert_status(f.call("POST", "/update/cancel", f.admin, {}), (202,))
                else:
                    f.quiesce()
                    self.assertTrue(wait_for(f.quiesced))
                put_json(f.managed_dir / "status.json", {
                    "request_id": request_id, "state": terminal,
                    "installed_version": f.release_metadata["installed_version"],
                    "target_version": TARGET, "message": "",
                    "updated_at": "2026-01-01T00:00:00Z",
                })
                s = self.assert_status(f.call("GET", "/update/status", f.admin), (200,))
                self.assertEqual(s["state"], "verifying")
                self.assertEqual(s["request_id"], request_id)
                self.assertFalse(s["can_install"])
                self.assertFalse(s["can_cancel"])
                self.assert_status(f.call("POST", "/projects/test-update/tasks/claim-next",
                                          f.worker, {"lease_seconds": 120}), (503,))
                # Keep the durable receipt unchanged while supervisor removes
                # each control marker in its original safe order.
                for name in ("quiesce.json", "quiesced.json", "cancel.json"):
                    f.clear_marker(name, missing_ok=True)
                    s = self.assert_status(f.call("GET", "/update/status", f.admin), (200,))
                    self.assertEqual(s["state"], "verifying")
                    self.assertTrue(s["draining"])
                    self.assertFalse(s["can_install"])
                    self.assertFalse(s["can_cancel"])
                    self.assert_status(f.call("POST", "/projects/test-update/tasks/claim-next",
                                              f.worker, {"lease_seconds": 120}), (503,))
                f.clear_marker("request.json")
                s = self.assert_status(f.call("GET", "/update/status", f.admin), (200,))
                self.assertEqual(s["state"], terminal)
                self.assertEqual(s["request_id"], request_id)
                self.assertFalse(s["draining"])
                health = self.assert_status(f.call("GET", "/health"), (200,))
                self.assertFalse(health["maintenance"])
                self.assertFalse(health["quiesced"])

    def test_failed_receipt_remains_visible_with_recovery_gate(self):
        with Fixture() as f:
            self.assert_status(f.install(), (202,))
            f.quiesce()
            self.assertTrue(wait_for(f.quiesced))
            put_json(f.managed_dir / "status.json", {
                "request_id": f.request_id(), "state": "failed",
                "target_version": TARGET, "updated_at": "2026-01-01T00:00:00Z",
            })
            s = self.assert_status(f.call("GET", "/update/status", f.admin), (200,))
            self.assertEqual(s["state"], "failed")
            self.assertFalse(s["can_install"])
            self.assertFalse(s["can_cancel"])
            self.assertTrue(self.assert_status(f.call("GET", "/health"), (200,))["maintenance"])
            self.assert_status(f.call("POST", "/projects/test-update/tasks/claim-next",
                                      f.worker, {"lease_seconds": 120}), (503,))

    def test_status_payload_does_not_expose_local_paths_or_credentials(self):
        with Fixture() as f:
            s = self.assert_status(f.call("GET", "/update/status", f.viewer), (200,))
            text = json.dumps(s)
            self.assertFalse(s["can_install"])
            self.assertNotIn(str(f.directory), text)
            for token in (f.admin, f.owner, f.worker, f.viewer):
                self.assertNotIn(token, text)


def logical_db(path: Path) -> str:
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
    try:
        # Hash exact logical database state so a failure doesn't emit synthetic
        # token hashes or fixture content to logs.
        return hashlib.sha256("\n".join(conn.iterdump()).encode("utf-8")).hexdigest()
    finally:
        conn.close()


class ReleaseArtifactSecurity(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="artifact-security-")
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.releases = self.directory / "releases"
        self.releases.mkdir()
        # Inert synthetic source only. Never executed in archive parser tests.
        names = {
            "VERSION", "LICENSE", "boardctl.py", "board/__init__.py",
            "board/__main__.py", "board/auth.py", "board/domain.py", "board/http.py",
            "board/version.py", "board/maintenance.py", "web/index.html",
        }
        self.runtime = {name: b"# synthetic inert fixture\n" for name in names}
        self.runtime["VERSION"] = (TARGET + "\n").encode("ascii")
        self.runtime["web/index.html"] = b"<h1>synthetic fixture</h1>"

    def manifest(self, files=None, version=TARGET):
        return {"schema": 1, "supervisor_api": 1, "version": version,
                "tag": "v" + version,
                "files": {n: hashlib.sha256(v).hexdigest()
                          for n, v in (self.runtime if files is None else files).items()}}

    def archive(self, files=None, manifest=None, extras=(), modes=None):
        data = self.runtime if files is None else files
        raw_manifest = self.manifest(data) if manifest is None else manifest
        if not isinstance(raw_manifest, bytes):
            raw_manifest = json.dumps(raw_manifest, sort_keys=True).encode("utf-8")
        path = self.directory / (uuid.uuid4().hex + ".zip")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as z:
                for n, body in list(data.items()) + [("manifest.json", raw_manifest)] + list(extras):
                    info = zipfile.ZipInfo(n)
                    info.create_system = 3
                    info.external_attr = ((modes or {}).get(n, stat.S_IFREG | 0o644)) << 16
                    info.compress_type = zipfile.ZIP_DEFLATED
                    z.writestr(info, body)
        return path

    def digest(self, path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def reject(self, path, expected=None, target=TARGET):
        with self.assertRaises((updater.UpdateError, ValueError, OSError)):
            updater.verify_and_stage(path, expected or self.digest(path), target, self.releases)
        self.assertEqual(list(self.releases.iterdir()), [], "A rejected artifact left a code slot")

    def test_digest_version_and_manifest_must_match(self):
        self.reject(self.archive(), "0" * 64)
        self.reject(self.archive(manifest=self.manifest(version="8.8.8")))
        changed = dict(self.runtime)
        changed["web/index.html"] = b"changed after manifest"
        self.reject(self.archive(changed, self.manifest()))
        bad = dict(self.runtime)
        bad["VERSION"] = b"8.8.8\n"
        self.reject(self.archive(bad))
        duplicate_json = json.dumps(self.manifest()).replace(
            '"schema": 1', '"schema": 0, "schema": 1', 1).encode("utf-8")
        self.reject(self.archive(manifest=duplicate_json))

    def test_artifact_rejects_traversal_and_ambiguous_platform_paths(self):
        for name in ("../escape.py", "web/../escape.js", "/escape.py", "C:/escape.py",
                     r"web\escape.js", "web/CON.js", "web/file.js:ads",
                     "web/trailing.js.", "web/.secret.js", "web//alias.js"):
            with self.subTest(name=name):
                files = dict(self.runtime)
                files[name] = b"inert fixture"
                self.reject(self.archive(files))
        self.assertFalse((self.directory / "escape.py").exists())

    def test_artifact_rejects_duplicate_casefold_hidden_nul_and_unlisted_files(self):
        files = dict(self.runtime)
        files["web/Logo.svg"] = b"<svg/>"
        files["web/logo.svg"] = b"<svg/>"
        self.reject(self.archive(files))
        self.reject(self.archive(extras=[("web/index.html", b"duplicate")]))
        self.reject(self.archive(extras=[("web/unlisted.js", b"unlisted")]))
        files = dict(self.runtime)
        files["data/workboard.sqlite3"] = b"synthetic forbidden DB path"
        self.reject(self.archive(files))
        # ZIP APIs truncate NUL names. Forge the raw local/central filename
        # bytes of an inert fixture and recompute the archive digest; parser
        # must compare original name, not merely a truncated safe alias.
        files = dict(self.runtime)
        files["web/marker.js"] = b"inert NUL alias"
        actual = dict(files)
        actual["web/marker.jsX"] = actual.pop("web/marker.js")
        path = self.archive(actual, self.manifest(files))
        raw = path.read_bytes()
        self.assertEqual(raw.count(b"web/marker.jsX"), 2)
        path.write_bytes(raw.replace(b"web/marker.jsX", b"web/marker.js\x00"))
        self.reject(path)

    def test_artifact_rejects_symlink_special_mode_and_oversized_member(self):
        files = dict(self.runtime)
        files["web/link.js"] = b"../synthetic-target"
        self.reject(self.archive(files, modes={"web/link.js": stat.S_IFLNK | 0o777}))
        self.reject(self.archive(files, modes={"web/link.js": stat.S_IFIFO | 0o644}))
        self.assertLessEqual(updater.MAX_MEMBER, 16 * 1024 * 1024)
        files["web/large.js"] = b"x" * (updater.MAX_MEMBER + 1)
        self.reject(self.archive(files))

    def test_candidate_must_include_gate_module(self):
        files = dict(self.runtime)
        files.pop("board/maintenance.py")
        self.reject(self.archive(files))

    def test_verified_archive_cannot_reuse_different_self_consistent_slot(self):
        path = self.archive()
        pointer = updater.verify_and_stage(path, self.digest(path), TARGET, self.releases)
        slot = self.releases / pointer["slot"]
        self.assertEqual((slot / "web/index.html").read_bytes(), self.runtime["web/index.html"])
        # A pre-existing slot with a self-consistent forged manifest is NOT
        # equivalent to the official archive. Test this without executing code.
        replacement = b"<h1>different local bytes</h1>"
        (slot / "web/index.html").write_bytes(replacement)
        manifest = load_json(slot / "manifest.json")
        manifest["files"]["web/index.html"] = hashlib.sha256(replacement).hexdigest()
        put_json(slot / "manifest.json", manifest)
        try:
            pointer2 = updater.verify_and_stage(path, self.digest(path), TARGET, self.releases)
        except updater.UpdateError:
            return  # refuse the existing slot; safe
        actual = self.releases / pointer2["slot"] / "web/index.html"
        self.assertEqual(actual.read_bytes(), self.runtime["web/index.html"],
                         "Existing slot was accepted based on its own untrusted manifest")


class OfficialMetadataSecurity(unittest.TestCase):
    def asset(self, **overrides):
        name = f"agent-workboard-v{TARGET}.zip"
        a = {"name": name, "browser_download_url": f"{updater.DOWNLOAD_BASE}/v{TARGET}/{name}",
             "size": 20, "state": "uploaded", "digest": "sha256:" + "a" * 64}
        a.update(overrides)
        return a

    def metadata(self, assets=None, **overrides):
        data = {"tag_name": "v" + TARGET, "draft": False, "prerelease": False,
                "assets": [self.asset()] if assets is None else assets}
        data.update(overrides)
        return data

    def test_only_exact_stable_asset_with_official_digest_is_accepted(self):
        good, _ = updater.release_asset(self.metadata(), TARGET)
        self.assertEqual(good["digest"], "a" * 64)
        for meta in (
            self.metadata(tag_name="v8.8.8"), self.metadata(draft=True),
            self.metadata(prerelease=True), self.metadata(assets=[]),
            self.metadata(assets=[self.asset(digest=None)]),
            self.metadata(assets=[self.asset(digest="sha256:invalid")]),
            self.metadata(assets=[self.asset(size=updater.MAX_ARCHIVE + 1)]),
            self.metadata(assets=[self.asset(state="new")]),
            self.metadata(assets=[self.asset(browser_download_url="https://invalid.example/asset.zip")]),
            self.metadata(assets=[self.asset(browser_download_url=good["url"]+"?anything")]),
            self.metadata(assets=[self.asset(), self.asset()]),
        ):
            with self.subTest(metadata=meta):
                with self.assertRaises(updater.UpdateError):
                    updater.release_asset(meta, TARGET)

    def test_redirect_policy_cannot_be_substituted_to_arbitrary_origin(self):
        exact = self.asset()["browser_download_url"]
        handler = updater._AssetRedirect(exact)
        req = urllib.request.Request(exact)
        for url in (
            "http://release-assets.githubusercontent.com/forbidden",
            "https://release-assets.githubusercontent.com.invalid.example/forbidden",
            "https://other.invalid/example.zip",
            "https://github.com/other/project/releases/download/asset.zip",
            "https://user:password@release-assets.githubusercontent.com/object",
            "https://release-assets.githubusercontent.com:8443/object",
            "https://release-assets.githubusercontent.com/object#fragment",
        ):
            with self.subTest(url=url):
                with self.assertRaises(updater.UpdateError):
                    handler.redirect_request(req, None, 302, "redirect", {}, url)
        allowed = handler.redirect_request(req, None, 302, "redirect", {},
                   "https://release-assets.githubusercontent.com/objects/fictional?sig=example")
        self.assertEqual(allowed.host, "release-assets.githubusercontent.com")
        self.assertNotIn("Authorization", allowed.headers)

    def test_fetch_metadata_has_fixed_origin_no_bearer_and_verifies_actual_bytes(self):
        blob = b"inert synthetic release attachment"
        digest = hashlib.sha256(blob).hexdigest()
        asset = self.asset(size=len(blob), digest="sha256:" + digest)
        meta = self.metadata(assets=[asset])
        observed = []

        class FakeResponse(io.BytesIO):
            def __init__(self, value, url):
                super().__init__(value)
                self.url = url
            def geturl(self):
                return self.url

        class FakeOpener:
            def open(self, req, timeout=None):
                observed.append((req.full_url, req.header_items(), req.data))
                if req.full_url == updater.API_BASE + "/latest":
                    return FakeResponse(json.dumps(meta).encode("utf-8"), req.full_url)
                if req.full_url == asset["browser_download_url"]:
                    return FakeResponse(blob, req.full_url)
                raise AssertionError("Unexpected update network destination")

        with tempfile.TemporaryDirectory(prefix="fixture-fetch-") as tmp:
            with patch.object(updater.request, "build_opener", return_value=FakeOpener()):
                path, sha = updater.fetch_official(TARGET, Path(tmp))
            self.assertEqual(path.read_bytes(), blob)
            self.assertEqual(sha, digest)
        self.assertEqual([x[0] for x in observed],
                         [updater.API_BASE + "/latest", asset["browser_download_url"]])
        for _, headers, payload in observed:
            self.assertIsNone(payload)
            self.assertFalse(any(k.lower() in {"authorization", "cookie", "proxy-authorization"}
                                 for k, _ in headers))


class JournalRecoverySecurity(unittest.TestCase):
    """Crash-boundary unit tests using real SQLite snapshots and inert slots.

    Full child-process success/failure continuity is exercised by the separate
    continuity integration suite. No server process is launched in these cases.
    """
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="journal-security-")
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.db = root / "board.sqlite3"
        self.supervisor = updater.Supervisor(
            self.db, root / "managed", "127.0.0.1", 8765, source=ROOT,
            fetcher=lambda *_: self.fail("Recovery must never fetch a release"))
        self.supervisor._prepare_dirs()
        board = Board(str(self.db))
        auth = Auth(self.db)
        credential = auth.init("Synthetic recovery owner")["token"]
        principal = auth.authenticate("Bearer " + credential)
        board.create_project({"id": "recovery", "name": "Synthetic recovery"}, principal)
        board.dispatch("POST", "recovery", ["tasks"], {},
                       {"title": "Original committed task"}, principal)
        self.old = self.inert_slot("1.0.0", root / "old.zip")
        self.new = self.inert_slot(TARGET, root / "new.zip")
        self.req = {"id": "test-" + uuid.uuid4().hex,
                    "target_version": TARGET, "created_at": "2026-01-01T00:00:00Z"}
        self.supervisor._set_current(self.old)
        self.backup = self.supervisor._backup_path(self.req)
        updater.snapshot_db(self.db, self.backup)
        self.before = logical_db(self.db)
        self.backup_digest = hashlib.sha256(self.backup.read_bytes()).hexdigest()

    def inert_slot(self, version, path):
        files = {name: b"# inert synthetic release source\n"
                 for name in updater.REQUIRED_FILES}
        files["VERSION"] = (version + "\n").encode("ascii")
        manifest = {"schema": 1, "supervisor_api": 1, "version": version,
                    "tag": "v" + version,
                    "files": {name: hashlib.sha256(data).hexdigest()
                              for name, data in files.items()}}
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as z:
            for name, data in files.items():
                z.writestr(name, data)
            z.writestr("manifest.json", json.dumps(manifest))
        return updater.verify_and_stage(path, hashlib.sha256(path.read_bytes()).hexdigest(),
                                        version, self.supervisor.releases)

    def change_title(self, title):
        conn = sqlite3.connect(self.db)
        try:
            conn.execute("UPDATE workboard_tasks SET title=? WHERE project_id='recovery'",
                         (title,))
            conn.commit()
        finally:
            conn.close()

    def assert_backup_unchanged(self):
        self.assertEqual(hashlib.sha256(self.backup.read_bytes()).hexdigest(), self.backup_digest)

    def test_precommit_crash_recovers_when_failed_candidate_slot_itself_corrupt(self):
        sup = self.supervisor
        sup._ensure_gate(self.req)
        sup._journal("trial", self.req, self.old, self.new, self.backup.name)
        # Simulate crash after selecting candidate/mutation, but before durable
        # commit; the candidate's code may itself be corrupt or missing.
        sup._set_current(self.new)
        self.change_title("Candidate failed migration")
        (sup.releases / self.new["slot"] / "web/index.html").write_bytes(b"corrupt")
        def verify_before_launch(req):
            self.assertEqual(req["id"], self.req["id"])
            self.assertEqual(sup.current, self.old)
            self.assertTrue(sup._matches("quiesced.json", req))
            self.assertEqual(logical_db(self.db), self.before)
            sup.child = object()  # simulate a successful gated old child boot
        try:
            # Exercise the actual supervisor initialization entrypoint, not
            # merely its recovery helper: current pointer refers to corruption.
            with patch.object(sup, "_start_current", side_effect=verify_before_launch):
                sup.initialize()
        finally:
            sup.child = None  # inert object is not a real process
            sup.close()
        self.assertEqual(sup.current, self.old)
        self.assertEqual(sup._read("journal.json")["stage"], "rolled_back")
        self.assertEqual(logical_db(self.db), self.before)
        self.assertFalse(sup._p("quiesce.json").exists())
        self.assert_backup_unchanged()

    def test_committed_crash_never_restores_postcommit_work_even_if_old_slot_corrupt(self):
        sup = self.supervisor
        sup._set_current(self.new)
        sup._journal("committed", self.req, self.old, self.new, self.backup.name)
        self.change_title("Newly admitted post-commit work")
        postcommit = logical_db(self.db)
        self.assertNotEqual(postcommit, self.before)
        (sup.releases / self.old["slot"] / "web/index.html").write_bytes(b"old slot unavailable")
        with patch.object(updater, "restore_snapshot",
                          side_effect=AssertionError("Committed journal must not roll back")):
            sup._recover(sup._read("journal.json", optional=False))
        self.assertEqual(sup.current, self.new)
        self.assertEqual(logical_db(self.db), postcommit)
        self.assertEqual(sup._read("status.json")["state"], "completed")
        self.assert_backup_unchanged()

    def test_prepared_crash_preserves_old_progress_without_restoring_backup(self):
        sup = self.supervisor
        sup._ensure_gate(self.req)
        sup._journal("prepared", self.req, self.old, self.new)
        self.change_title("Old work committed before candidate start")
        current = logical_db(self.db)
        with patch.object(updater, "restore_snapshot",
                          side_effect=AssertionError("Prepared journal must not restore")):
            sup._recover(sup._read("journal.json", optional=False))
        self.assertEqual(sup.current, self.old)
        self.assertEqual(logical_db(self.db), current)
        self.assertEqual(sup._read("journal.json")["stage"], "aborted")

    def test_terminal_recovery_does_not_clear_new_request_generation(self):
        sup = self.supervisor
        sup._set_current(self.new)
        sup._journal("committed", self.req, self.old, self.new, self.backup.name)
        another = {"id": "new-" + uuid.uuid4().hex, "target_version": "10.0.0",
                   "created_at": "2026-01-01T00:00:00Z"}
        sup._write("request.json", another)
        sup._recover(sup._read("journal.json", optional=False))
        self.assertEqual(sup._read("request.json"), another)
        sup._write("quiesce.json", {"id": another["id"]})
        with self.assertRaises(updater.UpdateError):
            sup._recover(sup._read("journal.json", optional=False))
        self.assertEqual(sup._read("request.json"), another)
        self.assertEqual(sup._read("quiesce.json"), {"id": another["id"]})

    def test_backup_cannot_be_overwritten(self):
        self.change_title("Later fixture change")
        with self.assertRaises(updater.UpdateError):
            updater.snapshot_db(self.db, self.backup)
        self.assert_backup_unchanged()


if __name__ == "__main__":
    unittest.main(verbosity=2)
