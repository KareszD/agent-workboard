"""End-to-end contract through the packaged commands, on disposable data only."""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable


class CommandWorkflowTest(unittest.TestCase):
    def test_operator_and_two_workers(self):
        with tempfile.TemporaryDirectory(prefix="workboard-smoke-") as tmp:
            root = Path(tmp)
            db = root / "board.sqlite3"
            env = dict(os.environ, PYTHONIOENCODING="utf-8", BOARD_DB=str(db))
            for name in ("BOARD_TOKEN", "BOARD_PROJECT", "BOARD_URL", "BOARD_LEASE"):
                env.pop(name, None)

            def run(args, extra=None, ok=True):
                result = subprocess.run(
                    [PYTHON, "-B", *args], cwd=ROOT, env=dict(env, **(extra or {})),
                    capture_output=True, text=True, encoding="utf-8", timeout=20,
                )
                if ok:
                    # Do not include process output in assertions because a token may be present.
                    self.assertEqual(result.returncode, 0, f"Command failed: {args[:3]}")
                    return json.loads(result.stdout)
                self.assertNotEqual(result.returncode, 0, f"Unexpected success: {args[:3]}")
                return result

            admin = run(["-m", "board", "init", "--name", "smoke-owner"])["token"]
            run(["-m", "board", "init", "--name", "another"], ok=False)

            server = subprocess.Popen(
                [PYTHON, "-B", "-m", "board", "serve", "--host", "127.0.0.1", "--port", "0"],
                cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8",
            )
            try:
                line = server.stdout.readline()
                match = re.search(r"127\.0\.0\.1:(\d+)", line)
                self.assertIsNotNone(match, "Server did not announce loopback port")
                url = "http://127.0.0.1:" + match.group(1)

                def ctl(token, *args, ok=True, lease=None):
                    flags = {"BOARD_URL": url, "BOARD_TOKEN": token, "BOARD_PROJECT": "smoke"}
                    if lease:
                        flags["BOARD_LEASE"] = lease
                    return run(["boardctl.py", *args], flags, ok=ok)

                ctl(admin, "health")
                ctl(admin, "project-create", "smoke", "Synthetic work")
                a = ctl(admin, "token-create", "worker-a", "--role", "agent")["token"]
                b = ctl(admin, "token-create", "worker-b", "--role", "agent")["token"]
                first = ctl(admin, "--request-id", "create-first", "add", "Design API",
                            "--priority", "P0", "--touches", "src/api")["task"]["id"]
                duplicate = ctl(admin, "--request-id", "create-first", "add", "Design API",
                                "--priority", "P0", "--touches", "src/api")["task"]["id"]
                self.assertEqual(first, duplicate)
                dependent = ctl(admin, "add", "Implement validation",
                                "--depends-on", first, "--touches", "src/validation.py")["task"]["id"]
                overlap = ctl(admin, "add", "Improve endpoint",
                              "--touches", "src/api/handler.py")["task"]["id"]

                lease = ctl(a, "claim", first)["lease_id"]
                ctl(b, "claim", first, ok=False)
                ctl(b, "claim", dependent, ok=False)
                ctl(b, "claim", overlap, ok=False)
                ctl(b, "heartbeat", first, lease=lease, ok=False)
                ctl(a, "heartbeat", first, lease=lease)
                ctl(a, "checkpoint", first, "--note", "Synthetic checkpoint", lease=lease)
                ctl(a, "release", first, "--note", "Pause for handoff", lease=lease)
                new_lease = ctl(b, "claim", first)["lease_id"]
                self.assertNotEqual(lease, new_lease)
                ctl(a, "submit", first, "--summary", "Stale result", lease=lease, ok=False)
                ctl(b, "submit", first, "--summary", "Candidate", lease=new_lease)
                ctl(b, "approve", first, "--note", "Agent cannot self approve", ok=False)
                ctl(admin, "rework", first, "--note", "Clarify acceptance")
                final_lease = ctl(a, "claim", first)["lease_id"]
                ctl(a, "submit", first, "--summary", "Revised candidate", "--evidence", "tests: synthetic", lease=final_lease)
                ctl(admin, "approve", first, "--note", "Synthetic owner acceptance")
                self.assertEqual(ctl(admin, "show", first)["task"]["status"], "done")
                dep_lease = ctl(b, "claim", dependent)["lease_id"]
                ctl(b, "submit", dependent, "--summary", "Dependency completed", lease=dep_lease)
                ctl(admin, "approve", dependent, "--note", "Synthetic owner acceptance")
                stats = ctl(admin, "stats")
                self.assertEqual(stats["total"], 3)
                ctl(admin, "events")
                ctl(admin, "workers")

                backup = root / "backup.sqlite3"
                run(["-m", "board", "backup", "--output", str(backup)])
                self.assertTrue(backup.is_file())
                import sqlite3
                from contextlib import closing
                with closing(sqlite3.connect(backup)) as copy:
                    self.assertEqual(copy.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            finally:
                server.terminate()
                try:
                    server.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.communicate(timeout=10)


if __name__ == "__main__":
    unittest.main()


