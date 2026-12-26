"""Managed command and child heartbeat regression tests (synthetic only)."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from board import __version__
from board.http import WorkboardServer

ROOT = Path(__file__).resolve().parents[1]


class ManagedLocalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="awb-local-gate-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / "update"
        self.state.mkdir(mode=0o700)
        self.db = self.root / "board.sqlite3"
        self.env = dict(os.environ, BOARD_MANAGED_DIR=str(self.state),
                        BOARD_MANAGED_UPDATES="auto")

    def write(self, name, data):
        (self.state / name).write_text(json.dumps(data), encoding="utf-8")

    def cli(self, commands, success=True, env=None):
        completed = subprocess.run(
            [sys.executable, "-B", "-m", "board", *commands, "--db", str(self.db)],
            cwd=ROOT, env=self.env if env is None else env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10,
        )
        self.assertEqual(completed.returncode == 0, success, completed.stderr)
        return completed

    def markers(self):
        self.write("managed.json", {"schema": 1, "instance_id": "synthetic-supervisor"})
        self.write("heartbeat.json", {"instance_id": "synthetic-supervisor", "at": time.time()})
        self.write("current.json", {"slot": "base", "version": __version__})

    def test_unenrolled_compose_env_allows_standard_init(self):
        self.cli(["init", "--name", "Synthetic owner"])

    def test_managed_first_init_then_active_local_commands_denied(self):
        self.markers()
        self.cli(["init", "--name", "Synthetic owner"])
        self.cli(["init"], success=False)
        self.cli(["token", "--name", "Denied", "--role", "admin"], success=False)
        self.cli(["backup", "--output", str(self.root / "denied.sqlite3"), "--offline-managed"], success=False)
        env = self.env.copy()
        env.pop("BOARD_MANAGED_DIR")
        self.cli(["serve", "--port", "0"], success=False, env=env)
        self.assertFalse((self.root / "denied.sqlite3").exists())

    def test_offline_flag_never_bypasses_pending_update(self):
        self.markers()
        self.cli(["init"])
        self.write("heartbeat.json", {"instance_id": "synthetic-supervisor", "at": time.time() - 60})
        self.write("request.json", {"id": "request1", "target_version": "9.0.0", "created_at": "2027-01-01T00:00:00Z"})
        self.cli(["token", "--name", "Denied", "--role", "admin", "--offline-managed"], success=False)
        self.cli(["backup", "--output", str(self.root / "denied.sqlite3"), "--offline-managed"], success=False)
        (self.state / "request.json").unlink()
        self.cli(["token", "--name", "Offline recovery", "--role", "admin", "--offline-managed"])
        self.cli(["backup", "--output", str(self.root / "snapshot.sqlite3"), "--offline-managed"])
        self.assertTrue((self.root / "snapshot.sqlite3").is_file())
        self.write("current.json", {"slot": "other", "version": "9.9.9"})
        self.cli(["token", "--name", "Old release", "--role", "admin", "--offline-managed"], success=False)

    def test_stale_heartbeat_is_not_permission_to_bypass_supervisor_lock(self):
        self.markers()
        self.cli(["init"])
        self.write("heartbeat.json", {"instance_id": "synthetic-supervisor", "at": time.time() - 60})
        lock_file = self.state / "supervisor.lock"
        with lock_file.open("w+b") as lock:
            lock.write(bytes([0]))
            lock.flush()
            lock.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.cli(["token", "--name", "Denied", "--role", "admin", "--offline-managed"], success=False)
            self.cli(["backup", "--output", str(self.root / "denied.sqlite3"), "--offline-managed"], success=False)
        self.cli(["backup", "--output", str(self.root / "allowed.sqlite3"), "--offline-managed"])

    def test_heartbeat_expiry_stops_orphan_child(self):
        self.markers()
        # Real loopback server and monitor; shorten only the test timeout.
        with patch.dict(os.environ, self.env, clear=True), patch("board.maintenance.HEARTBEAT_TIMEOUT", 0.3):
            server = WorkboardServer(("127.0.0.1", 0), self.db, ROOT / "web")
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                thread.join(3)
                self.assertFalse(thread.is_alive(), "orphan child did not stop after supervisor heartbeat expired")
            finally:
                if thread.is_alive():
                    server.shutdown()
                    thread.join(2)
                server.server_close()


if __name__ == "__main__":
    unittest.main()
