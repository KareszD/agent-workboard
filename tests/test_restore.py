import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from contextlib import closing

from scripts.restore_db import offline_restore


def database(path: Path, label: str):
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE workboard_projects (id TEXT)")
        db.execute("CREATE TABLE workboard_tasks (title TEXT)")
        db.execute("CREATE TABLE auth_tokens (hash TEXT)")
        db.execute("INSERT INTO workboard_projects VALUES (?)", (label,))
        db.commit()


def read_label(path: Path) -> str:
    with closing(sqlite3.connect(path)) as db:
        return db.execute("SELECT id FROM workboard_projects").fetchone()[0]


class RestoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.backup = self.root / "backup.sqlite3"
        self.target = self.root / "target.sqlite3"
        database(self.backup, "snapshot")

    def test_restore_new_file(self):
        self.assertIsNone(offline_restore(self.backup, self.target, False))
        self.assertEqual(read_label(self.target), "snapshot")
        if os.name == "posix":
            self.assertEqual(self.target.stat().st_mode & 0o777, 0o600)

    def test_existing_target_not_overwritten_without_flag(self):
        database(self.target, "keep")
        with self.assertRaises(FileExistsError):
            offline_restore(self.backup, self.target, False)
        self.assertEqual(read_label(self.target), "keep")

    def test_replace_preserves_previous_database(self):
        database(self.target, "previous")
        rollback = offline_restore(self.backup, self.target, True)
        self.assertEqual(read_label(self.target), "snapshot")
        self.assertEqual(read_label(rollback), "previous")
        self.assertEqual(read_label(self.backup), "snapshot")

    def test_sidecar_blocks_replacement(self):
        database(self.target, "keep")
        Path(str(self.target) + "-wal").write_bytes(b"untouched")
        with self.assertRaises(ValueError):
            offline_restore(self.backup, self.target, True)
        self.assertEqual(Path(str(self.target) + "-wal").read_bytes(), b"untouched")

    def test_non_database_rejected(self):
        bad = self.root / "fake"
        bad.write_bytes(b"not database")
        with self.assertRaises(ValueError):
            offline_restore(bad, self.target, False)
        self.assertFalse(self.target.exists())

    def test_unrelated_database_rejected(self):
        bad = self.root / "other.sqlite3"
        with closing(sqlite3.connect(bad)) as db:
            db.execute("CREATE TABLE other (id TEXT)")
        with self.assertRaises(ValueError):
            offline_restore(bad, self.target, False)
        self.assertFalse(self.target.exists())

    def managed_state(self, age):
        import json
        import time
        state = self.root / ".workboard-updates"
        state.mkdir()
        (state / "managed.json").write_text(json.dumps({"instance_id": "test-inst"}), encoding="utf-8")
        (state / "heartbeat.json").write_text(json.dumps({"instance_id": "test-inst", "at": time.time() - age}), encoding="utf-8")
        return state

    def test_managed_restore_requires_offline_ack(self):
        self.managed_state(60)
        with self.assertRaises(ValueError):
            offline_restore(self.backup, self.target, False)
        self.assertIsNone(offline_restore(self.backup, self.target, False, offline_managed=True))
        self.assertEqual(read_label(self.target), "snapshot")

    def test_fresh_managed_heartbeat_refuses_restore(self):
        self.managed_state(1)
        with self.assertRaises(ValueError):
            offline_restore(self.backup, self.target, False, offline_managed=True)
        self.assertFalse(self.target.exists())

    def test_pending_managed_update_refuses_restore(self):
        state = self.managed_state(60)
        (state / "request.json").write_text("{}", encoding="utf-8")
        with self.assertRaises(ValueError):
            offline_restore(self.backup, self.target, False, offline_managed=True)
        self.assertFalse(self.target.exists())

    def test_invalid_managed_heartbeat_refuses_restore(self):
        state = self.managed_state(60)
        (state / "heartbeat.json").write_text("{}", encoding="utf-8")
        with self.assertRaises(ValueError):
            offline_restore(self.backup, self.target, False, offline_managed=True)
        self.assertFalse(self.target.exists())

    def test_same_file_rejected(self):
        with self.assertRaises(ValueError):
            offline_restore(self.backup, self.backup, True)
        self.assertEqual(read_label(self.backup), "snapshot")


if __name__ == "__main__":
    unittest.main()
