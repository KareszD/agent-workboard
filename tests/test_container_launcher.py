from pathlib import Path
import tempfile
import unittest

from scripts.run_board import launch_plan


class ContainerLauncherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.state = root / "update"
        self.env = {"BOARD_DB": str(root / "board.sqlite3"), "BOARD_MANAGED_DIR": str(self.state)}

    def test_auto_starts_unmanaged_first(self):
        args, env = launch_plan(self.env)
        self.assertEqual(args[-3:], ["-m", "board", "serve"])
        self.assertNotIn("BOARD_MANAGED_DIR", env)
        self.assertFalse(self.state.exists())

    def test_opt_in_persists_through_recreate(self):
        args, env = launch_plan(dict(self.env, BOARD_MANAGED_UPDATES="on"))
        self.assertTrue(any("supervisor.py" in arg for arg in args))
        self.assertTrue((self.state / ".managed-enabled").is_file())
        args2, env2 = launch_plan(self.env)
        self.assertEqual(args, args2)
        self.assertEqual(env["BOARD_MANAGED_DIR"], env2["BOARD_MANAGED_DIR"])

    def test_refuse_downgrade(self):
        launch_plan(dict(self.env, BOARD_MANAGED_UPDATES="on"))
        with self.assertRaises(ValueError):
            launch_plan(dict(self.env, BOARD_MANAGED_UPDATES="off"))

    def test_nonempty_state_without_marker_fails_closed(self):
        self.state.mkdir()
        (self.state / "stale.json").write_text("{}", encoding="utf-8")
        for mode in ("auto", "on", "off"):
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                launch_plan(dict(self.env, BOARD_MANAGED_UPDATES=mode))

    def test_invalid_marker_refused(self):
        self.state.mkdir()
        (self.state / ".managed-enabled").write_text("wrong", encoding="utf-8")
        with self.assertRaises(ValueError):
            launch_plan(self.env)

    def test_state_cannot_contain_db(self):
        with self.assertRaises(ValueError):
            launch_plan(dict(self.env, BOARD_MANAGED_DIR=str(self.state.parent),
                             BOARD_MANAGED_UPDATES="on"))

    def test_invalid_mode(self):
        with self.assertRaises(ValueError):
            launch_plan(dict(self.env, BOARD_MANAGED_UPDATES="surprise"))


if __name__ == "__main__":
    unittest.main()
