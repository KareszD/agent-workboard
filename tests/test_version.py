import json
import os
import unittest
from unittest.mock import MagicMock, patch
from urllib.error import URLError

from board import version


def stable(tag):
    return {"tag_name": tag, "prerelease": False, "draft": False,
            "html_url": "https://untrusted.invalid/ignore-me"}


class VersionTests(unittest.TestCase):
    def setUp(self):
        self.cache = patch.multiple(version, _cached=None, _cached_at=0.0)
        self.cache.start()
        self.addCleanup(self.cache.stop)
        self.installed = patch.object(version, "installed_version", return_value="0.1.0")
        self.installed.start()
        self.addCleanup(self.installed.stop)
        self.env = patch.dict(os.environ, {"BOARD_UPDATE_CHECKS": "manual"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_get_is_cache_only(self):
        with patch.object(version, "_fetch_release") as fetch:
            data = version.get_version()
            self.assertEqual(data["check_status"], "not_checked")
            self.assertFalse(data["update_available"])
            fetch.assert_not_called()

    def test_valid_update_and_cache(self):
        with patch.object(version, "_fetch_release", return_value=stable("v0.10.0")) as fetch:
            result = version.get_version(check=True)
            self.assertEqual(result["latest_version"], "0.10.0")
            self.assertTrue(result["update_available"])
            self.assertEqual(result["release_url"], version.RELEASES_URL + "/tag/v0.10.0")
            self.assertEqual(result, version.get_version())
            self.assertEqual(result, version.get_version(check=True))
            fetch.assert_called_once()

    def test_equal_or_older_not_update(self):
        for tag in ("v0.1.0", "v0.0.9"):
            with self.subTest(tag=tag), patch.multiple(version, _cached=None, _cached_at=0):
                with patch.object(version, "_fetch_release", return_value=stable(tag)):
                    self.assertFalse(version.get_version(check=True)["update_available"])

    def test_bad_release_metadata(self):
        invalid = [stable("v0.2.0-beta"), stable("v1000000000.1.0"),
                   stable("https://example.invalid"), {"tag_name": "v0.2.0", "draft": True,
                   "prerelease": False}]
        for metadata in invalid:
            with self.subTest(metadata=metadata), patch.multiple(version, _cached=None, _cached_at=0):
                with patch.object(version, "_fetch_release", return_value=metadata):
                    result = version.get_version(check=True)
                    self.assertEqual(result["check_status"], "error")
                    self.assertFalse(result["update_available"])

    def test_offline(self):
        with patch.object(version, "_fetch_release", side_effect=URLError("offline")):
            result = version.get_version(check=True)
            self.assertEqual(result["check_status"], "offline")
            self.assertIsNone(result["latest_version"])
            self.assertFalse(result["update_available"])

    def test_cache_expires_and_new_version_replaces_old(self):
        with patch.object(version, "_fetch_release", side_effect=[stable("v0.2.0"), stable("v0.3.0")]) as fetch:
            with patch.object(version.time, "monotonic", side_effect=[100.0, 100.0 + version.CACHE_SECONDS, 101.0 + version.CACHE_SECONDS]):
                self.assertEqual(version.get_version(check=True)["latest_version"], "0.2.0")
                self.assertEqual(version.get_version(check=True)["latest_version"], "0.3.0")
            self.assertEqual(fetch.call_count, 2)

    def test_fetch_is_fixed_bounded_and_no_bearer(self):
        opener = MagicMock()
        response = opener.open.return_value.__enter__.return_value
        response.read.return_value = json.dumps(stable("v0.2.0")).encode()
        with patch.object(version.request, "build_opener", return_value=opener) as factory:
            result = version._fetch_release()
        self.assertEqual(result["tag_name"], "v0.2.0")
        self.assertIsInstance(factory.call_args.args[0], version._NoRedirect)
        req = opener.open.call_args.args[0]
        self.assertEqual(req.full_url, version.LATEST_API)
        self.assertIsNone(req.get_header("Authorization"))
        self.assertEqual(opener.open.call_args.kwargs["timeout"], 3)
        response.read.assert_called_once_with(version.MAX_RESPONSE_BYTES + 1)

    def test_fetch_rejects_oversized_response(self):
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value.read.return_value = b"x" * (version.MAX_RESPONSE_BYTES + 1)
        with patch.object(version.request, "build_opener", return_value=opener):
            with self.assertRaises(ValueError):
                version._fetch_release()

    def test_disable(self):
        with patch.dict(os.environ, {"BOARD_UPDATE_CHECKS": "off"}):
            with patch.object(version, "_fetch_release") as fetch:
                self.assertEqual(version.get_version(check=True)["check_status"], "disabled")
                fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
