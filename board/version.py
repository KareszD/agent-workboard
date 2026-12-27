"""Installed version and optional, bounded GitHub release metadata check."""
from __future__ import annotations

from datetime import datetime, timezone
from http.client import HTTPException
import json
import math
import os
from pathlib import Path
import re
import threading
import time
from urllib import error, request

RELEASES_URL = "https://github.com/KareszD/agent-workboard/releases"
LATEST_API = "https://api.github.com/repos/KareszD/agent-workboard/releases/latest"
VERSION_FILE = Path(__file__).resolve().parents[1] / "VERSION"
CACHE_SECONDS = 12 * 60 * 60
# Shared across automatic/manual callers and all projects. Limit outbound
# attempts to at most 40 per hour per running board even after failures.
MANUAL_COOLDOWN_SECONDS = 90
MAX_RESPONSE_BYTES = 262144
# Stable semantic versions only. A bounded digit count also avoids giant ints.
_STABLE = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")
_lock = threading.Lock()
_cached: dict | None = None
_cached_at = 0.0


def _parse_version(value: str) -> tuple[int, int, int] | None:
    if not isinstance(value, str):
        return None
    match = _STABLE.fullmatch(value)
    return tuple(map(int, match.groups())) if match else None


def installed_version() -> str:
    try:
        version = VERSION_FILE.read_text(encoding="utf-8").strip()
        if _parse_version(version):
            return version
    except OSError:
        pass
    return "0.1.0"


class _NoRedirect(request.HTTPRedirectHandler):
    """Fixed-origin check; never follow an arbitrary redirect."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _fetch_release() -> dict:
    req = request.Request(LATEST_API, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "Agent-Workboard-UpdateCheck",
    })
    # No credentials, project, task or token data is supplied to GitHub.
    opener = request.build_opener(_NoRedirect())
    with opener.open(req, timeout=3) as response:
        body = response.read(MAX_RESPONSE_BYTES + 1)
    if len(body) > MAX_RESPONSE_BYTES:
        raise ValueError("release metadata too large")
    result = json.loads(body)
    if not isinstance(result, dict):
        raise ValueError("release metadata must be an object")
    return result


def _default(version: str) -> dict:
    return {
        "installed_version": version,
        "latest_version": None,
        "update_available": False,
        "checked_at": None,
        "release_url": RELEASES_URL + "/latest",
        "check_status": "not_checked",
    }


def _checks_enabled() -> bool:
    return os.environ.get("BOARD_UPDATE_CHECKS", "on").strip().lower() not in {
        "0", "false", "off", "no", "disabled",
    }


def get_version(check: bool = False, *, manual: bool = False) -> dict:
    """GET stays cache-only; manual checks bypass the long TTL, not cooldown.

    The lock spans the bounded fixed-origin fetch, preventing concurrent
    refreshes. The shared completion timestamp limits every caller, including
    automatic checks and failed attempts. Manual response hints are transient;
    they never change install eligibility or persisted domain state.
    """
    global _cached, _cached_at
    current = installed_version()
    baseline = _default(current)
    if not _checks_enabled():
        return {**baseline, "check_status": "disabled"}
    with _lock:
        cache_matches = _cached is not None and _cached["installed_version"] == current
        if not check:
            return dict(_cached) if cache_matches else baseline
        if cache_matches:
            age = max(0.0, time.monotonic() - _cached_at)
            ttl = MANUAL_COOLDOWN_SECONDS if manual else CACHE_SECONDS
            if age < ttl:
                result = dict(_cached)
                if manual:
                    result.update(check_action="cooldown", retry_after_seconds=math.ceil(ttl-age))
                return result
        # Start fail-closed. Even an unexpected exception must invalidate
        # old install eligibility and consume the shared attempt cooldown.
        # Unexpected programming faults still propagate; only expected
        # protocol/parse failures become normal offline/error responses.
        result = {**baseline, "check_status": "error"}
        try:
            release = _fetch_release()
            tag = release.get("tag_name")
            if (not isinstance(tag, str) or not tag.startswith("v")
                    or release.get("draft") is not False or release.get("prerelease") is not False):
                raise ValueError("no valid stable release")
            latest = tag[1:]
            latest_tuple = _parse_version(latest)
            current_tuple = _parse_version(current)
            if latest_tuple is None or current_tuple is None:
                raise ValueError("invalid version")
            result = {
                **baseline, "latest_version": latest,
                "update_available": latest_tuple > current_tuple,
                "release_url": RELEASES_URL + "/tag/" + tag,
                "check_status": "ok",
            }
        except (error.URLError, TimeoutError, OSError, HTTPException):
            result = {**baseline, "check_status": "offline"}
        except (ValueError, TypeError, RecursionError):
            result = {**baseline, "check_status": "error"}
        finally:
            result["checked_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            if result["check_status"] == "ok":
                result["last_success_at"] = result["checked_at"]
            elif cache_matches and _cached.get("latest_version"):
                # Keep the last known verified metadata for display, but never
                # claim it is current or enable installation after a failed check.
                result.update(latest_version=_cached["latest_version"],
                              release_url=_cached["release_url"],
                              last_success_at=_cached.get("last_success_at") or (_cached.get("checked_at") if _cached.get("check_status")=="ok" else None))
            _cached = result
            _cached_at = time.monotonic()
        return {**result, "check_action":"attempted"} if manual else dict(result)
