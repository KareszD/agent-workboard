"""Replay retention regression tests with synthetic identities, no network."""
import tempfile
import unittest
from pathlib import Path

from board.auth import Auth, AuthError


class ReplayFenceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="awb-fences-")
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "board.sqlite3"
        self.auth = Auth(self.db)
        self.principal = self.auth.init("Synthetic administrator")["id"]

    def reserve(self, key, fingerprint="fingerprint"):
        return self.auth.reserve_request(self.principal, key, fingerprint)

    def test_completed_replay_survives_process_restart(self):
        self.assertIsNone(self.reserve("mutation-1"))
        self.auth.complete_request(self.principal, "mutation-1", 201, {"task": {"id": "T-1"}})
        self.auth = Auth(self.db)
        self.assertEqual(self.reserve("mutation-1"), (201, {"task": {"id": "T-1"}}))
        with self.assertRaises(AuthError) as err:
            self.reserve("mutation-1", "different")
        self.assertEqual(err.exception.status, 409)

    def test_pending_replay_fails_closed_even_after_restart(self):
        self.assertIsNone(self.reserve("maybe-committed"))
        self.auth = Auth(self.db)
        with self.assertRaises(AuthError) as err:
            self.reserve("maybe-committed")
        self.assertEqual(err.exception.status, 409)
        self.assertIn("unknown", str(err.exception))

    def test_old_response_compacts_without_reusing_key(self):
        self.assertIsNone(self.reserve("old-completed"))
        self.auth.complete_request(self.principal, "old-completed", 201, {"large": "discard"})
        self.assertIsNone(self.reserve("old-uncertain"))
        with self.auth.connect() as conn:
            conn.execute("UPDATE request_fences SET created_at=1")
        self.assertIsNone(self.reserve("new-operation"))
        with self.auth.connect() as conn:
            row = conn.execute("SELECT status,response FROM request_fences WHERE key='old-completed'").fetchone()
            self.assertEqual(tuple(row), (-1, None))
        for key in ["old-completed", "old-uncertain"]:
            with self.assertRaises(AuthError) as err:
                self.reserve(key)
            self.assertEqual(err.exception.status, 409)

    def test_principal_quota_preserves_existing_receipt(self):
        with self.auth.connect() as conn:
            conn.execute("BEGIN")
            conn.executemany(
                "INSERT INTO request_fences(principal,key,fingerprint,created_at,status,response) VALUES(?,?,?,?,?,?)",
                ((self.principal, f"k{i}", "fingerprint", 1, -1, None) for i in range(10000)),
            )
            conn.commit()
        with self.assertRaises(AuthError) as err:
            self.reserve("new-key")
        self.assertEqual(err.exception.status, 429)
        with self.assertRaises(AuthError) as err:
            self.reserve("k9999")
        self.assertEqual(err.exception.status, 409)

    def test_same_replay_key_can_be_used_by_different_token_scope(self):
        other = self.auth.create_token("Synthetic agent", "agent", "mock")["id"]
        self.assertIsNone(self.reserve("local-1"))
        self.assertIsNone(self.auth.reserve_request(other, "local-1", "other fingerprint"))


if __name__ == "__main__":
    unittest.main()
