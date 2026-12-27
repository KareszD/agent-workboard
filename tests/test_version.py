import concurrent.futures
from http.client import IncompleteRead
import json
import threading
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

    def test_manual_refresh_replaces_old_release_without_waiting_twelve_hours(self):
        with patch.object(version, "installed_version", return_value="0.5.2"), \
                patch.object(version, "_fetch_release", side_effect=[stable("v0.5.2"), stable("v0.5.3")]) as fetch:
            self.assertFalse(version.get_version(check=True)["update_available"])
            # Simulate the real stale cache: old enough for manual refresh,
            # but still <12h automatic TTL. No sleep/network in the fixture.
            version._cached_at -= version.MANUAL_COOLDOWN_SECONDS + 1
            self.assertEqual(version.get_version(check=True)["latest_version"], "0.5.2")
            refreshed = version.get_version(check=True, manual=True)
            self.assertEqual(refreshed["latest_version"], "0.5.3")
            self.assertTrue(refreshed["update_available"])
            self.assertEqual(refreshed["check_action"], "attempted")
            self.assertEqual(refreshed["last_success_at"], refreshed["checked_at"])
            self.assertEqual(version.get_version()["latest_version"], "0.5.3")
            self.assertNotIn("check_action", version.get_version())
            again=version.get_version(check=True, manual=True)
            self.assertEqual(again["check_action"], "cooldown")
            self.assertTrue(1 <= again["retry_after_seconds"] <= version.MANUAL_COOLDOWN_SECONDS)
            self.assertEqual(fetch.call_count, 2)

    def test_simultaneous_manual_checks_share_one_network_attempt(self):
        entered=threading.Event(); release=threading.Event(); barrier=threading.Barrier(8)
        def fetch_once():
            entered.set()
            self.assertTrue(release.wait(5))
            return stable("v0.2.0")
        def tap():
            barrier.wait(timeout=5)
            return version.get_version(check=True,manual=True)
        with patch.object(version,"_fetch_release",side_effect=fetch_once) as fetch:
            with concurrent.futures.ThreadPoolExecutor(8) as pool:
                futures=[pool.submit(tap) for _ in range(8)]
                try:self.assertTrue(entered.wait(5))
                finally:release.set()
                values=[f.result(timeout=5) for f in futures]
            self.assertEqual(sum(r["check_action"]=="attempted" for r in values),1)
            self.assertEqual(sum(r["check_action"]=="cooldown" for r in values),7)
            self.assertTrue(all(r["latest_version"]=="0.2.0" for r in values))
            fetch.assert_called_once()

    def test_failed_manual_refresh_retains_last_known_metadata_but_disables_install(self):
        with patch.object(version,"_fetch_release",side_effect=[stable("v0.2.0"),URLError("offline"),stable("v0.3.0")]) as fetch:
            good=version.get_version(check=True,manual=True)
            version._cached_at-=version.MANUAL_COOLDOWN_SECONDS+1
            failed=version.get_version(check=True,manual=True)
            self.assertEqual(failed["check_status"],"offline")
            self.assertEqual(failed["latest_version"],good["latest_version"])
            self.assertEqual(failed["release_url"],good["release_url"])
            self.assertEqual(failed["last_success_at"],good["last_success_at"])
            self.assertFalse(failed["update_available"])
            self.assertEqual(version.get_version()["check_status"],"offline")
            self.assertEqual(version.get_version(check=True,manual=True)["check_action"],"cooldown")
            self.assertEqual(version.get_version(check=True)["check_status"],"offline")
            self.assertEqual(fetch.call_count,2)
            version._cached_at-=version.MANUAL_COOLDOWN_SECONDS+1
            recovered=version.get_version(check=True,manual=True)
            self.assertEqual(recovered["latest_version"],"0.3.0")
            self.assertTrue(recovered["update_available"])
            self.assertEqual(fetch.call_count,3)

    def test_protocol_and_nested_json_failures_consume_manual_cooldown(self):
        # Exercise the actual bounded parser/response reader, not just a
        # mocked exception at get_version's boundary.
        opener=MagicMock()
        response=opener.open.return_value.__enter__.return_value
        response.read.side_effect=[json.dumps(stable("v0.2.0")).encode(),
                                   IncompleteRead(b'{"tag_name":',32),
                                   b"["*10000+b"0"+b"]"*10000]
        with patch.object(version.request,"build_opener",return_value=opener):
            good=version.get_version(check=True,manual=True)
            self.assertTrue(good["update_available"])
            for i,expected in enumerate(("offline","error"),2):
                version._cached_at-=version.MANUAL_COOLDOWN_SECONDS+1
                failed=version.get_version(check=True,manual=True)
                self.assertEqual(failed["check_status"],expected)
                self.assertEqual(failed["latest_version"],good["latest_version"])
                self.assertEqual(failed["last_success_at"],good["last_success_at"])
                self.assertFalse(failed["update_available"])
                self.assertEqual(version.get_version()["check_status"],expected)
                self.assertEqual(version.get_version(check=True,manual=True)["check_action"],"cooldown")
                self.assertEqual(response.read.call_count,i)

    def test_unexpected_fault_propagates_but_cannot_leave_eligible_cache(self):
        with patch.object(version,"_fetch_release",side_effect=[stable("v0.2.0"),RuntimeError("fixture fault")]) as fetch:
            good=version.get_version(check=True,manual=True)
            version._cached_at-=version.MANUAL_COOLDOWN_SECONDS+1
            with self.assertRaises(RuntimeError):version.get_version(check=True,manual=True)
            result=version.get_version()
            self.assertEqual(result["latest_version"],good["latest_version"])
            self.assertEqual(result["last_success_at"],good["last_success_at"])
            self.assertEqual(result["check_status"],"error")
            self.assertFalse(result["update_available"])
            self.assertEqual(version.get_version(check=True,manual=True)["check_action"],"cooldown")
            self.assertEqual(fetch.call_count,2)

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
