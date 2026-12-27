#!/usr/bin/env python3
"""Opt-in local Workboard supervisor. The release slot never replaces this file.

The only network update source is this project's official stable GitHub release.
The board's data directory is separate from all versioned code slots. A durable
journal and a maintenance gate keep candidate code from serving user writes
until its version/health have been verified.
"""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from urllib import error, request
from urllib.parse import urlsplit
import zipfile


BASE_DIR = Path(__file__).resolve().parents[1]
SCRIPT_PATH = Path(__file__).resolve()
REPO = "KareszD/agent-workboard"
API_BASE = f"https://api.github.com/repos/{REPO}/releases"
DOWNLOAD_BASE = f"https://github.com/{REPO}/releases/download"
ALLOWED_ASSET_HOSTS = {"github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"}
MAX_METADATA = 256 * 1024
MAX_ARCHIVE = 32 * 1024 * 1024
MAX_UNPACKED = 64 * 1024 * 1024
MAX_MEMBER = 16 * 1024 * 1024
MAX_FILES = 256
MAX_MANIFEST = 128 * 1024
MANIFEST = "manifest.json"
ROOT_FILES = {"VERSION", "LICENSE", "README.md", "AGENTS.md", "boardctl.py", "scripts/restore_db.py"}
REQUIRED_FILES = {"VERSION", "LICENSE", "boardctl.py", "board/__init__.py", "board/__main__.py",
                  "board/auth.py", "board/domain.py", "board/http.py", "board/version.py", "board/maintenance.py", "web/index.html"}
WEB_SUFFIXES = {".html", ".css", ".js", ".svg", ".png", ".webp", ".ico", ".woff2"}
_STABLE = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")
_SLOT = re.compile(r"v(?:0|[1-9][0-9]{0,8})\.(?:0|[1-9][0-9]{0,8})\.(?:0|[1-9][0-9]{0,8})-[a-f0-9]{16}")
_WIN_DEV = re.compile(r"^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", re.I)
_HEALTH_TIMEOUT = 18.0
_HEARTBEAT_SECS = 2.0


class UpdateError(Exception):
    """Sanitized operator-facing update failure."""


class StopRequested(Exception):
    pass


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_version(value: str) -> tuple[int, int, int]:
    if not isinstance(value, str) or not (m := _STABLE.fullmatch(value)):
        raise UpdateError("Expected a stable semantic version")
    return tuple(map(int, m.groups()))


def _unique_pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise UpdateError("Duplicate JSON field")
        result[key] = value
    return result


def decode_json(data: bytes):
    try:
        return json.loads(data.decode("utf-8"), object_pairs_hook=_unique_pairs,
                          parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (UnicodeError, ValueError, RecursionError):
        raise UpdateError("Invalid JSON document") from None


def _regular(path: Path) -> bool:
    return path.is_file() and not path.is_symlink() and not getattr(path, "is_junction", lambda: False)()


def _sync_dir(path: Path) -> None:
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _retry_windows_sharing(operation):
    # Windows readers may briefly hold a file without delete-share. Retrying
    # the same local rename/unlink is safe, unlike rerunning an update phase.
    for attempt in range(12):
        try:
            return operation()
        except PermissionError:
            if os.name != "nt" or attempt == 11:
                raise
            time.sleep(min(0.02 * (attempt + 1), 0.15))


def atomic_json(path: Path, value: dict) -> None:
    raw = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")
    fd, filename = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    tmp = Path(filename)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        _retry_windows_sharing(lambda: os.replace(tmp, path))
        _sync_dir(path.parent)
    finally:
        tmp.unlink(missing_ok=True)


def read_json(path: Path, *, optional: bool = True, max_bytes: int = 64 * 1024):
    if not path.exists():
        if optional:
            return None
        raise UpdateError("Required update state is missing")
    if not _regular(path):
        raise UpdateError("Invalid update state file")
    with path.open("rb") as stream:
        raw = stream.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise UpdateError("Update state exceeds size limit")
    value = decode_json(raw)
    if not isinstance(value, dict):
        raise UpdateError("Invalid update state object")
    return value


def remove_file(path: Path) -> None:
    if path.exists() or path.is_symlink():
        if not _regular(path):
            raise UpdateError("Refusing to remove non-regular update state")
        _retry_windows_sharing(path.unlink)
        _sync_dir(path.parent)


def _path_name(name: str) -> str:
    if (not isinstance(name, str) or not name or len(name) > 512 or name.startswith("/") or "\\" in name
            or re.search(r'[:*?"<>|\x00-\x1f\x7f]', name) or not name.isascii()):
        raise UpdateError("Unsafe release file path")
    parts = name.split("/")
    if any(not p or p in (".", "..") or p.startswith(".") or p != p.strip()
           or p.endswith(".") or _WIN_DEV.match(p) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", p) for p in parts):
        raise UpdateError("Unsafe release path component")
    return name


def allowed_file(name: str) -> bool:
    _path_name(name)
    if name in ROOT_FILES:
        return True
    p = PurePosixPath(name)
    if len(p.parts) == 2 and p.parts[0] == "board" and p.suffix == ".py":
        return bool(re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*\.py", p.name))
    return len(p.parts) >= 2 and p.parts[0] == "web" and p.suffix.lower() in WEB_SUFFIXES


def hash_file(path: Path, limit: int = MAX_ARCHIVE) -> str:
    if not _regular(path):
        raise UpdateError("Release input must be a regular file")
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            total += len(chunk)
            if total > limit:
                raise UpdateError("Release exceeds size limit")
            digest.update(chunk)
    return digest.hexdigest()


def validate_manifest(raw: bytes, version: str) -> dict[str, str]:
    if len(raw) > MAX_MANIFEST:
        raise UpdateError("Release manifest is too large")
    obj = decode_json(raw)
    if (not isinstance(obj, dict) or set(obj) != {"schema", "supervisor_api", "version", "tag", "files"}
            or type(obj["schema"]) is not int or obj["schema"] != 1
            or type(obj["supervisor_api"]) is not int or obj["supervisor_api"] != 1
            or obj["version"] != version or obj["tag"] != "v" + version or not isinstance(obj["files"], dict)):
        raise UpdateError("Release manifest/version or supervisor protocol mismatch")
    files = obj["files"]
    if not REQUIRED_FILES.issubset(files) or not 1 <= len(files) <= MAX_FILES:
        raise UpdateError("Release files are incomplete or exceed count limit")
    seen: set[str] = set()
    for name, digest in files.items():
        if not allowed_file(name) or not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
            raise UpdateError("Release contains an unapproved file or digest")
        key = name.casefold()
        if key in seen:
            raise UpdateError("Case-insensitive release file collision")
        seen.add(key)
    return files


def _manifest_for(version: str, files: dict[str, str]) -> bytes:
    return (json.dumps({"schema": 1, "supervisor_api": 1, "version": version, "tag": "v" + version,
                        "files": files}, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")


def _safe_slot(releases: Path, pointer: dict) -> Path:
    version, slot = pointer.get("version"), pointer.get("slot")
    parse_version(version)
    if not isinstance(slot, str) or not _SLOT.fullmatch(slot) or not slot.startswith("v" + version + "-"):
        raise UpdateError("Invalid installed release pointer")
    path = releases / slot
    if not path.is_dir() or path.is_symlink() or getattr(path, "is_junction", lambda: False)() or path.resolve().parent != releases.resolve():
        raise UpdateError("Selected release slot is missing or unsafe")
    return path


def verify_slot(releases: Path, pointer: dict) -> Path:
    root = _safe_slot(releases, pointer)
    manifest_path = root / MANIFEST
    if not _regular(manifest_path):
        raise UpdateError("Installed release has no verified manifest")
    with manifest_path.open("rb") as stream:
        raw_manifest = stream.read(MAX_MANIFEST + 1)
    files = validate_manifest(raw_manifest, pointer["version"])
    if not isinstance(pointer.get("manifest_sha256"), str) or hashlib.sha256(raw_manifest).hexdigest() != pointer["manifest_sha256"]:
        raise UpdateError("Installed manifest does not match the durable verified pointer")
    actual = set()
    for item in root.rglob("*"):
        if item.is_symlink() or getattr(item, "is_junction", lambda: False)():
            raise UpdateError("Unsafe installed release entry")
        if item.is_file():
            name = item.relative_to(root).as_posix()
            if name != MANIFEST:
                actual.add(name)
        elif not item.is_dir():
            raise UpdateError("Unsafe installed release entry")
    if actual != set(files):
        raise UpdateError("Installed release contains unverified or missing files")
    total = 0
    for name, digest in files.items():
        item = root.joinpath(*PurePosixPath(name).parts)
        total += item.stat().st_size
        if total > MAX_UNPACKED or hash_file(item, MAX_MEMBER) != digest:
            raise UpdateError("Installed release file digest mismatch")
    if (root / "VERSION").read_text(encoding="utf-8").strip() != pointer["version"]:
        raise UpdateError("Installed release version mismatch")
    return root


def verify_and_stage(zip_path: Path, expected_digest: str, target_version: str, releases: Path) -> dict:
    """Verify a pinned archive and publish only a completely verified code slot."""
    parse_version(target_version)
    if not isinstance(expected_digest, str) or not _DIGEST.fullmatch(expected_digest):
        raise UpdateError("Official release SHA-256 digest is missing or malformed")
    if hash_file(zip_path, MAX_ARCHIVE) != expected_digest:
        raise UpdateError("Downloaded archive SHA-256 mismatch")
    pointer = {"version": target_version, "slot": f"v{target_version}-{expected_digest[:16]}"}
    release_root = releases.resolve()
    target = release_root / pointer["slot"]
    stage = Path(tempfile.mkdtemp(prefix=".incoming-", dir=release_root))
    try:
        with zipfile.ZipFile(zip_path) as z:
            infos = z.infolist()
            if not 1 <= len(infos) <= MAX_FILES + 1:
                raise UpdateError("Release archive file count is invalid")
            by_name = {}
            casefold = set()
            total = 0
            for info in infos:
                name = _path_name(info.filename)
                # Compare original name too; ZipInfo.filename truncates NUL names.
                if info.orig_filename != name or name.casefold() in casefold:
                    raise UpdateError("Duplicate or unsafe release archive entry")
                casefold.add(name.casefold())
                mode = (info.external_attr >> 16) & 0xFFFF
                if (info.is_dir() or stat.S_IFMT(mode) not in (0, stat.S_IFREG)
                        or info.flag_bits & 1 or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                        or info.file_size < 0 or info.file_size > MAX_MEMBER):
                    raise UpdateError("Release archive contains a link, special, encrypted or oversized entry")
                if name != MANIFEST and not allowed_file(name):
                    raise UpdateError("Release archive has an unapproved file")
                total += info.file_size
                if total > MAX_UNPACKED:
                    raise UpdateError("Release archive expands beyond size limit")
                by_name[name] = info
            if MANIFEST not in by_name or by_name[MANIFEST].file_size > MAX_MANIFEST:
                raise UpdateError("Release archive missing a bounded manifest")
            manifest = z.read(by_name[MANIFEST])
            files = validate_manifest(manifest, target_version)
            if set(by_name) != set(files) | {MANIFEST}:
                raise UpdateError("Release archive differs from manifest")
            pointer["manifest_sha256"] = hashlib.sha256(manifest).hexdigest()
            for name, digest in files.items():
                dest = stage.joinpath(*PurePosixPath(name).parts)
                dest.parent.mkdir(parents=True, exist_ok=True)
                actual = hashlib.sha256()
                count = 0
                with z.open(by_name[name]) as src, dest.open("xb") as dst:
                    while chunk := src.read(65536):
                        count += len(chunk)
                        if count > by_name[name].file_size or count > MAX_MEMBER:
                            raise UpdateError("Release member exceeds declared size")
                        actual.update(chunk)
                        dst.write(chunk)
                    dst.flush()
                    os.fsync(dst.fileno())
                if actual.hexdigest() != digest or count != by_name[name].file_size:
                    raise UpdateError("Release member SHA-256 mismatch")
            with (stage / MANIFEST).open("xb") as out:
                out.write(manifest)
                out.flush()
                os.fsync(out.fileno())
        if (stage / "VERSION").read_text(encoding="utf-8").strip() != target_version:
            raise UpdateError("Release VERSION file does not match tag")
        if target.exists():
            verified = verify_slot(release_root, pointer)
            if (verified / MANIFEST).read_bytes() != manifest:
                raise UpdateError("Existing release slot differs from the official archive manifest")
            return pointer
        # Rename rather than merge; no files from another release are overwritten.
        for directory in sorted((p for p in stage.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
            _sync_dir(directory)
        _sync_dir(stage)
        _retry_windows_sharing(lambda: os.rename(stage, target))
        _sync_dir(release_root)
        verify_slot(release_root, pointer)
        return pointer
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, UnicodeError) as exc:
        raise UpdateError("Invalid release archive") from exc
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def stage_baseline(source: Path, releases: Path) -> dict:
    """Snapshot only approved local app files; the supervisor itself is immutable."""
    version_path = source / "VERSION"
    if not _regular(version_path):
        raise UpdateError("Initial VERSION file missing")
    version = version_path.read_text(encoding="utf-8").strip()
    parse_version(version)
    names = {name for name in ROOT_FILES if (source / name).is_file()}
    for dirname in ("board", "web"):
        parent = source / dirname
        if parent.is_symlink() or getattr(parent, "is_junction", lambda: False)():
            raise UpdateError("Unsafe initial source directory")
        for item in parent.rglob("*"):
            if item.is_symlink() or getattr(item, "is_junction", lambda: False)():
                raise UpdateError("Unsafe initial source entry")
            if item.is_file():
                name = item.relative_to(source).as_posix()
                # Skip local caches and non-runtime files; never copy them.
                if not any(p.startswith(".") or p == "__pycache__" for p in PurePosixPath(name).parts) and allowed_file(name):
                    names.add(name)
    files = {name: hash_file(source / name, MAX_MEMBER) for name in sorted(names)}
    manifest = _manifest_for(version, files)
    validate_manifest(manifest, version)
    pointer = {"version": version, "slot": f"v{version}-{hashlib.sha256(manifest).hexdigest()[:16]}",
               "manifest_sha256": hashlib.sha256(manifest).hexdigest()}
    target = releases / pointer["slot"]
    if target.exists():
        verify_slot(releases, pointer)
        return pointer
    stage = Path(tempfile.mkdtemp(prefix=".baseline-", dir=releases))
    try:
        total = 0
        for name, digest in files.items():
            src = source / name
            dest = stage / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            total += src.stat().st_size
            if total > MAX_UNPACKED:
                raise UpdateError("Initial source exceeds size limit")
            shutil.copyfile(src, dest)
            if hash_file(dest, MAX_MEMBER) != digest:
                raise UpdateError("Initial source changed during snapshot")
            with dest.open("rb+") as stream:
                os.fsync(stream.fileno())
        with (stage / MANIFEST).open("xb") as stream:
            stream.write(manifest)
            stream.flush()
            os.fsync(stream.fileno())
        for directory in sorted((p for p in stage.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
            _sync_dir(directory)
        _sync_dir(stage)
        _retry_windows_sharing(lambda: os.rename(stage, target))
        _sync_dir(releases)
        verify_slot(releases, pointer)
        return pointer
    finally:
        if stage.exists():
            shutil.rmtree(stage)


class _NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _asset_url_ok(url: str, exact: str) -> bool:
    try:
        p = urlsplit(url)
        return (p.scheme == "https" and p.hostname in ALLOWED_ASSET_HOSTS
                and p.username is None and p.password is None and p.port in (None, 443)
                and not p.fragment and (p.hostname != "github.com" or url == exact))
    except (ValueError, TypeError):
        return False


class _AssetRedirect(request.HTTPRedirectHandler):
    max_redirections = 4
    max_repeats = 1

    def __init__(self, exact: str):
        self.exact = exact

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _asset_url_ok(newurl, self.exact):
            raise UpdateError("Release asset attempted an untrusted redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def release_asset(metadata: dict, version: str) -> tuple[dict, dict | None]:
    parse_version(version)
    if (not isinstance(metadata, dict) or metadata.get("tag_name") != "v" + version
            or metadata.get("draft") is not False or metadata.get("prerelease") is not False):
        raise UpdateError("Official stable release no longer matches requested version")
    assets = metadata.get("assets")
    if not isinstance(assets, list) or not 1 <= len(assets) <= 100:
        raise UpdateError("Official release asset list is invalid")
    expected = f"agent-workboard-v{version}.zip"
    chosen = []
    for name in (expected, expected + ".sha256"):
        matching = [a for a in assets if isinstance(a, dict) and a.get("name") == name]
        if len(matching) > 1:
            raise UpdateError("Official release has duplicate asset names")
        if not matching:
            chosen.append(None)
            continue
        a = matching[0]
        exact = f"{DOWNLOAD_BASE}/v{version}/{name}"
        if a.get("browser_download_url") != exact or a.get("state", "uploaded") != "uploaded":
            raise UpdateError("Official release asset URL/state is invalid")
        size = a.get("size")
        bound = 1024 if name.endswith(".sha256") else MAX_ARCHIVE
        if type(size) is not int or not 1 <= size <= bound:
            raise UpdateError("Official release asset size exceeds limit")
        digest = a.get("digest")
        if digest is not None:
            if not isinstance(digest, str) or not digest.startswith("sha256:") or not _DIGEST.fullmatch(digest[7:]):
                raise UpdateError("Official release asset digest is invalid")
            digest = digest[7:]
        if name == expected and digest is None:
            raise UpdateError("Official release asset has no SHA-256 digest; use manual upgrade")
        chosen.append({"name": name, "url": exact, "size": size, "digest": digest})
    if chosen[0] is None:
        raise UpdateError("Official stable release has no managed upgrade asset")
    return chosen[0], chosen[1]


def _request(url: str) -> request.Request:
    return request.Request(url, headers={"Accept": "application/vnd.github+json",
                                        "User-Agent": "Agent-Workboard-Managed-Updater"})


def _download_asset(asset: dict, dest: Path, limit: int, deadline: float) -> str:
    opener = request.build_opener(_AssetRedirect(asset["url"]))
    req = request.Request(asset["url"], headers={"Accept": "application/octet-stream",
                                                "User-Agent": "Agent-Workboard-Managed-Updater"})
    count = 0
    digest = hashlib.sha256()
    with opener.open(req, timeout=12) as response, dest.open("xb") as stream:
        if not _asset_url_ok(response.geturl(), asset["url"]):
            raise UpdateError("Release asset response origin is invalid")
        while chunk := response.read(65536):
            if time.monotonic() > deadline:
                raise UpdateError("Release download exceeded time limit")
            count += len(chunk)
            if count > limit or count > asset["size"]:
                raise UpdateError("Release downloaded beyond declared size")
            digest.update(chunk)
            stream.write(chunk)
        stream.flush()
        os.fsync(stream.fileno())
    result = digest.hexdigest()
    if count != asset["size"] or (asset["digest"] is not None and asset["digest"] != result):
        raise UpdateError("Official release size or SHA-256 mismatch")
    return result


def fetch_official(version: str, staging_dir: Path) -> tuple[Path, str]:
    """Download only the specifically requested official latest stable artifact."""
    deadline = time.monotonic() + 120
    opener = request.build_opener(_NoRedirect())
    try:
        with opener.open(_request(API_BASE + "/latest"), timeout=8) as response:
            metadata_raw = response.read(MAX_METADATA + 1)
        if len(metadata_raw) > MAX_METADATA:
            raise UpdateError("Official release metadata exceeds limit")
        asset, checksum = release_asset(decode_json(metadata_raw), version)
        dest = staging_dir / asset["name"]
        digest = _download_asset(asset, dest, MAX_ARCHIVE, deadline)
        if checksum is not None:
            checksum_path = staging_dir / checksum["name"]
            _download_asset(checksum, checksum_path, 1024, deadline)
            try:
                line = checksum_path.read_text(encoding="ascii").strip()
            except UnicodeError:
                raise UpdateError("Official checksum companion is malformed") from None
            expected_line = re.fullmatch(r"([0-9a-f]{64})[ \t]+\*?([A-Za-z0-9_.-]+)", line)
            if not expected_line or expected_line[1] != digest or expected_line[2] != asset["name"]:
                raise UpdateError("Official checksum companion does not match release asset")
        return dest, digest
    except (error.URLError, TimeoutError, OSError):
        raise UpdateError("Official release download failed; current version unchanged") from None


def _verify_db(path: Path) -> None:
    if not _regular(path):
        raise UpdateError("Workboard database is missing")
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise UpdateError("Database integrity check failed")
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"workboard_projects", "workboard_tasks", "auth_tokens"}.issubset(names):
            raise UpdateError("Database does not contain expected Workboard tables")
    finally:
        conn.close()


def snapshot_db(source: Path, destination: Path) -> None:
    """SQLite backup includes committed WAL pages, never overwrites a backup."""
    if destination.exists() or destination.is_symlink() or source.resolve() == destination.resolve():
        raise UpdateError("Snapshot target already exists or is unsafe")
    if not _regular(source):
        raise UpdateError("Workboard database is missing")
    fd, filename = tempfile.mkstemp(prefix=".snapshot-", suffix=".sqlite3", dir=destination.parent)
    os.close(fd)
    temporary = Path(filename)
    src = dst = None
    try:
        src = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        dst = sqlite3.connect(temporary, timeout=5)
        src.backup(dst)
        dst.close()
        dst = None
        src.close()
        src = None
        _verify_db(temporary)
        with temporary.open("rb+") as stream:
            os.fsync(stream.fileno())
        # Atomic no-overwrite publication where the supported native/container FS
        # supports hard links. Fail closed if it doesn't.
        os.link(temporary, destination)
        _sync_dir(destination.parent)
    finally:
        if dst is not None:
            dst.close()
        if src is not None:
            src.close()
        temporary.unlink(missing_ok=True)


def restore_snapshot(backup: Path, target: Path) -> None:
    """Restore only while all managed child processes are stopped.

    The caller keeps a durable pre-commit journal; a crash before this method
    finishes will retry from the unchanged, verified backup before serving.
    """
    _verify_db(backup)
    if target.is_symlink() or backup.resolve() == target.resolve():
        raise UpdateError("Unsafe rollback target")
    fd, filename = tempfile.mkstemp(prefix=".rollback-", suffix=".sqlite3", dir=target.parent)
    os.close(fd)
    stage = Path(filename)
    stage.unlink()
    try:
        snapshot_db(backup, stage)
        # All managed processes were stopped. Reject a live SQLite writer/reader
        # detected by checkpoint, rather than deleting an active sidecar.
        if target.is_file():
            conn = None
            try:
                conn = sqlite3.connect(target, timeout=3)
                result = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                if result and result[0]:
                    raise UpdateError("Database is still in use; rollback paused")
            except sqlite3.DatabaseError as exc:
                # A failed candidate can corrupt SQLite; the verified snapshot is
                # still recoverable. Busy/locked is never treated as corruption.
                if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                    raise UpdateError("Database is still in use; rollback paused") from None
            finally:
                if conn is not None:
                    conn.close()
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(target) + suffix)
            if sidecar.exists() or sidecar.is_symlink():
                if not _regular(sidecar):
                    raise UpdateError("Unsafe SQLite sidecar")
                sidecar.unlink()
        os.replace(stage, target)
        _sync_dir(target.parent)
        _verify_db(target)
    finally:
        stage.unlink(missing_ok=True)


class RuntimeLock:
    """A second supervisor cannot drive the same update state concurrently."""
    def __init__(self, path: Path):
        self.path = path
        self.stream = None

    def acquire(self) -> None:
        if self.path.is_symlink():
            raise UpdateError("Unsafe supervisor lock")
        stream = self.path.open("a+b")
        try:
            if stream.seek(0, os.SEEK_END) == 0:
                stream.write(b"\0")
                stream.flush()
            stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            stream.close()
            raise UpdateError("Another supervisor owns this update state") from None
        self.stream = stream

    def close(self) -> None:
        if self.stream is not None:
            self.stream.close()
            self.stream = None


class Supervisor:
    """Managed update lifecycle. fetcher is an in-process test seam, not a CLI option."""
    def __init__(self, db: Path, state: Path, host: str, port: int,
                 source: Path = BASE_DIR, fetcher=None):
        raw_db = Path(db).expanduser()
        if raw_db.is_symlink() or getattr(raw_db, "is_junction", lambda: False)():
            raise UpdateError("Managed database must not be a link")
        self.db = raw_db.resolve()
        raw_state = Path(state).expanduser()
        if raw_state.is_symlink() or getattr(raw_state, "is_junction", lambda: False)():
            raise UpdateError("Managed update directory must not be a link")
        self.state = raw_state.resolve()
        self.source = Path(source).resolve()
        if (self.db.is_relative_to(self.state)
                or any(self.state.is_relative_to(self.source / x) for x in ("board", "web", "scripts", ".git"))):
            raise UpdateError("Use a dedicated managed state directory separate from the live database and web/source files")
        if host == "localhost":
            host = "127.0.0.1"
        try:
            if ipaddress.ip_address(host).version != 4:
                raise ValueError()
        except ValueError:
            raise UpdateError("Managed bind address must be an IPv4 address or localhost") from None
        if type(port) is not int or not 1 <= port <= 65535:
            raise UpdateError("Use a stable managed port from 1 to 65535")
        self.host = host
        self.port = port
        self.releases = self.state / "releases"
        self.backups = self.state / "backups"
        self.staging = self.state / "staging"
        self.fetcher = fetcher or fetch_official
        self.stop_requested = threading.Event()
        self._stop_heartbeat = threading.Event()
        self.instance_id = secrets.token_hex(16)
        self.lock = RuntimeLock(self.state / "supervisor.lock")
        self.heartbeat_thread = None
        self.child = None
        self.current = None
        self._last_request = None
        self.health_timeout = _HEALTH_TIMEOUT

    def _p(self, name: str) -> Path:
        return self.state / name

    def _write(self, name: str, data: dict) -> None:
        p = self._p(name)
        if p.is_symlink():
            raise UpdateError("Unsafe update control state")
        atomic_json(p, data)

    def _read(self, name: str, *, optional=True):
        return read_json(self._p(name), optional=optional)

    def _status(self, state: str, message: str, req: dict | None = None,
                installed: str | None = None) -> None:
        request_id = req.get("id") if req else None
        target = req.get("target_version") if req else None
        local = installed or (self.current or {}).get("version")
        self._write("status.json", {"request_id": request_id, "state": state,
                                    "installed_version": local, "target_version": target,
                                    "message": message, "updated_at": now_iso()})
        print(f"Update {state}: {message}", flush=True)

    def _check_stop(self) -> None:
        if self.stop_requested.is_set():
            raise StopRequested()

    def _wait(self, seconds: float) -> None:
        if self.stop_requested.wait(seconds):
            raise StopRequested()

    def _heartbeat(self) -> None:
        self._write("heartbeat.json", {"instance_id": self.instance_id, "at": time.time()})

    def _heartbeat_loop(self) -> None:
        while not self._stop_heartbeat.wait(_HEARTBEAT_SECS):
            try:
                self._heartbeat()
            except (UpdateError, OSError):
                # The child watchdog will fail closed if heartbeat stays stale.
                print("Managed supervisor could not refresh heartbeat", file=sys.stderr, flush=True)

    def _prepare_dirs(self) -> None:
        for directory in (self.state, self.releases, self.backups, self.staging):
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            if directory.is_symlink() or getattr(directory, "is_junction", lambda: False)():
                raise UpdateError("Managed state contains a link")
            if directory != self.state and directory.resolve().parent != self.state:
                raise UpdateError("Managed state directory escapes control root")
            if os.name == "posix":
                metadata = directory.stat()
                if metadata.st_uid != os.getuid() or metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                    raise UpdateError("Managed state must be protected and owned by the service user")
        self.db.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

    @staticmethod
    def _validate_request(value):
        if (not isinstance(value, dict) or set(value) != {"id", "target_version", "created_at"}
                or not isinstance(value["id"], str) or not _ID.fullmatch(value["id"])
                or not isinstance(value["created_at"], str) or len(value["created_at"]) > 40):
            raise UpdateError("Invalid queued update request")
        parse_version(value["target_version"])
        try:
            if datetime.fromisoformat(value["created_at"].replace("Z", "+00:00")).tzinfo is None:
                raise ValueError()
        except (ValueError, OverflowError):
            raise UpdateError("Invalid queued request timestamp") from None
        return value

    def _request(self):
        value = self._read("request.json")
        return self._validate_request(value) if value is not None else None

    def _matches(self, name: str, req: dict) -> bool:
        value = self._read(name)
        return bool(value and set(value) == {"id"} and value["id"] == req["id"])

    def _clear_control(self, req: dict) -> None:
        queued = self._request()
        if queued and queued["id"] != req["id"]:
            raise UpdateError("Unexpected update request generation; refusing to clear it")
        # Commit/rollback journal is always durable before removing quiesce.
        # Remove it first; the board treats an ACK with no quiesce as stale.
        for name in ("quiesce.json", "quiesced.json", "cancel.json", "request.json"):
            remove_file(self._p(name))

    def _ensure_gate(self, req: dict) -> None:
        # Recovery may run after a crash during state cleanup; reconstruct exact
        # freeze generation before touching the database or starting old code.
        self._validate_request(req)
        queued = self._request()
        if queued and queued["id"] != req["id"]:
            raise UpdateError("Recovery generation conflicts with a queued request")
        self._write("request.json", req)
        self._write("quiesce.json", {"id": req["id"]})
        self._write("quiesced.json", {"id": req["id"]})

    def _journal(self, stage: str, req: dict, old: dict, new: dict, backup: str | None = None) -> None:
        self._write("journal.json", {"schema": 1, "stage": stage, "request": req,
                                     "old": old, "new": new, "backup": backup, "updated_at": now_iso()})

    def _set_current(self, pointer: dict) -> None:
        verify_slot(self.releases, pointer)
        self._write("current.json", pointer)
        self.current = pointer

    @staticmethod
    def _health_url(host: str, port: int) -> str:
        return f"http://{'127.0.0.1' if host == '0.0.0.0' else host}:{port}"

    def _launch(self, pointer: dict, db: Path, host: str, port: int):
        slot = verify_slot(self.releases, pointer)
        # Release code needs operating-system basics, not credentials from an
        # agent shell (BOARD_TOKEN, model-provider keys, GH_TOKEN, PYTHONPATH...).
        keep = {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "TMPDIR",
                "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "USER", "USERNAME", "LOGNAME",
                "LANG", "LANGUAGE", "TZ", "SSL_CERT_FILE", "SSL_CERT_DIR", "BOARD_UPDATE_CHECKS", "BOARD_BROWSER_ORIGIN"}
        env = {k: v for k, v in os.environ.items() if k.upper() in keep or k.upper().startswith("LC_")}
        if os.environ.get("BOARD_SETUP_TOKEN"):
            # Bootstrap secret is not needed once any administrator is created.
            setup_needed = not db.exists()
            if db.exists():
                conn = sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=3)
                try:
                    table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='auth_tokens'").fetchone()
                    setup_needed = not table or not conn.execute("SELECT 1 FROM auth_tokens LIMIT 1").fetchone()
                finally:
                    conn.close()
            if setup_needed:
                env["BOARD_SETUP_TOKEN"] = os.environ["BOARD_SETUP_TOKEN"]
        env.update({"BOARD_MANAGED_DIR": str(self.state), "BOARD_SUPERVISOR_INSTANCE": self.instance_id})
        # The trusted parent owns a pipe. Abrupt parent exit closes it, causing
        # the child to exit even if the operating system would otherwise orphan it.
        cmd = [sys.executable, "-I", "-B", "-u", str(SCRIPT_PATH), "--child", "--slot", str(slot),
               "--db", str(db), "--host", host, "--port", str(port)]
        return subprocess.Popen(cmd, cwd=slot, env=env, stdin=subprocess.PIPE, close_fds=True)

    @staticmethod
    def _stop_child(proc) -> None:
        if proc is None:
            return
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except OSError:
                pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

    def _stop_current_child(self) -> None:
        if self.child is not None:
            self._stop_child(self.child)
            self.child = None

    def _wait_health(self, proc, pointer: dict, host: str, port: int,
                     quiesce_id: str | None = None) -> None:
        deadline = time.monotonic() + self.health_timeout
        url = self._health_url(host, port)
        opener = request.build_opener(request.ProxyHandler({}), _NoRedirect())
        while time.monotonic() < deadline:
            self._check_stop()
            if proc.poll() is not None:
                raise UpdateError("Board child exited during version/health verification")
            try:
                with opener.open(url + "/health", timeout=1.0) as response:
                    raw = response.read(16 * 1024 + 1)
                if len(raw) > 16 * 1024:
                    raise UpdateError("Candidate health response too large")
                value = decode_json(raw)
                if not isinstance(value, dict) or value.get("status") != "ok":
                    raise UpdateError("Candidate health response is invalid")
                if (value.get("version") != pointer["version"] or value.get("managed") is not True
                        or type(value.get("update_protocol")) is not int or value.get("update_protocol") != 1):
                    raise UpdateError("Candidate version or managed update protocol mismatch")
                if quiesce_id is not None:
                    if (value.get("maintenance") is not True or value.get("quiesced") is not True
                            or value.get("quiesce_id") != quiesce_id):
                        raise UpdateError("Candidate did not prove its maintenance gate")
                    # An ungated setup would not answer the pre-auth 503
                    # maintenance rejection. Never supply a token or real task.
                    try:
                        with opener.open(request.Request(url + "/api/v1/setup", data=b"{}", method="POST", headers={"Content-Type":"application/json"}), timeout=1.0):
                            raise UpdateError("Candidate accepted a paused domain route")
                    except error.HTTPError as exc:
                        if exc.code != 503:
                            raise UpdateError("Candidate maintenance admission check failed") from None
                elif value.get("maintenance") is not False:
                    raise UpdateError("Unexpected maintenance gate during ordinary startup")
                return
            except (error.URLError, TimeoutError, OSError):
                self._wait(0.15)
        raise UpdateError("Board child did not become healthy within the startup deadline")

    def _start_current(self, req: dict | None = None) -> None:
        self.child = self._launch(self.current, self.db, self.host, self.port)
        try:
            self._wait_health(self.child, self.current, self.host, self.port, req["id"] if req else None)
        except BaseException:
            self._stop_current_child()
            raise

    def _active_leases(self) -> int:
        if not _regular(self.db):
            raise UpdateError("Managed database is missing")
        conn = sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            return conn.execute(
                "SELECT COUNT(*) FROM workboard_tasks WHERE status='in_progress' AND lease_expires>?",
                (time.time(),)
            ).fetchone()[0]
        finally:
            conn.close()

    def _backup_path(self, req: dict, name: str | None = None) -> Path:
        expected = req["id"] + ".sqlite3"
        if name is not None and name != expected:
            raise UpdateError("Invalid rollback backup reference")
        return self.backups / expected

    def _preflight(self, pointer: dict, backup: Path, req: dict, workspace: Path) -> None:
        # Trial on an independent, verified DB copy, private loopback port and
        # the same frozen maintenance generation. No public socket is opened.
        import socket
        database = workspace / f"preflight-{req['id']}.sqlite3"
        snapshot_db(backup, database)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        proc = self._launch(pointer, database, "127.0.0.1", port)
        try:
            self._wait_health(proc, pointer, "127.0.0.1", port, req["id"])
            _verify_db(database)
        finally:
            self._stop_child(proc)

    def _rollback(self, req: dict, old: dict, new: dict, backup_name: str,
                  message: str = "Candidate failed; previous version and database restored") -> None:
        self._stop_current_child()
        self._ensure_gate(req)
        self._journal("rolling_back", req, old, new, backup_name)
        backup = self._backup_path(req, backup_name)
        restore_snapshot(backup, self.db)
        self._set_current(old)
        self._start_current(req)
        self._journal("rolled_back", req, old, new, backup_name)
        self._status("rolled_back", message, req)
        self._clear_control(req)

    def _recover(self, journal: dict) -> None:
        if (set(journal) != {"schema", "stage", "request", "old", "new", "backup", "updated_at"}
                or type(journal.get("schema")) is not int or journal["schema"] != 1) or journal.get("stage") not in (
            "prepared", "backup_ready", "trial", "rolling_back", "committed", "rolled_back", "aborted"
        ):
            raise UpdateError("Unknown update journal; refusing to start a possibly mismatched database")
        req, old, new = journal.get("request"), journal.get("old"), journal.get("new")
        self._validate_request(req)
        if not isinstance(old, dict) or not isinstance(new, dict):
            raise UpdateError("Invalid journal release pointers")
        if (new.get("version") != req["target_version"] or
                parse_version(old.get("version")) >= parse_version(new.get("version"))):
            raise UpdateError("Journal target release is inconsistent")
        for pointer in (old, new):
            slot = pointer.get("slot")
            digest = pointer.get("manifest_sha256")
            if (not isinstance(slot, str) or not _SLOT.fullmatch(slot)
                    or not slot.startswith("v" + pointer["version"] + "-")
                    or not isinstance(digest, str) or not _DIGEST.fullmatch(digest)):
                raise UpdateError("Invalid journal pointer metadata")
        stage = journal["stage"]
        # Only the slot that will actually execute must still be intact. A
        # corrupt/missing failed candidate must not prevent a verified rollback;
        # a committed version must not depend on retaining its predecessor.
        verify_slot(self.releases, new if stage == "committed" else old)
        backup = journal.get("backup")
        if stage in ("backup_ready", "trial", "rolling_back"):
            if not isinstance(backup, str):
                raise UpdateError("Pre-commit journal missing rollback snapshot")
            self._rollback(req, old, new, backup,
                           "Interrupted pre-commit update recovered; previous version and database restored")
            return
        if stage == "prepared":
            # Candidate was never started. Preserve every committed old-version
            # database write and simply reopen the old version.
            self._set_current(old)
            self._journal("aborted", req, old, new)
            self._status("failed", "Interrupted before candidate startup; current version preserved", req)
            self._clear_control(req)
            return
        # A committed/rolled-back/aborted journal is terminal. In particular,
        # NEVER restore a snapshot after a durable commit may have admitted writes.
        chosen = new if stage == "committed" else old
        self._set_current(chosen)
        queued = self._request()
        if queued is None or queued["id"] == req["id"]:
            previous_status = self._read("status.json") or {}
            # A subsequent download failure/cancellation may leave the last
            # durable committed journal untouched. Do not overwrite that newer
            # terminal status or an already recorded cancellation on restart.
            newer_terminal = (queued is None and previous_status.get("request_id") != req["id"]
                              and previous_status.get("state") in {"completed", "failed", "rolled_back", "cancelled"})
            cancelled = stage == "aborted" and previous_status.get("request_id") == req["id"] and previous_status.get("state") == "cancelled"
            if not newer_terminal and not cancelled:
                if stage == "committed":
                    self._status("completed", "Verified update completed", req)
                elif stage == "rolled_back":
                    self._status("rolled_back", "Previous version and database restored", req)
                else:
                    self._status("failed", "Previous version preserved", req)
            self._clear_control(req)
        elif self._p("quiesce.json").exists() or self._p("quiesced.json").exists():
            raise UpdateError("Terminal journal conflicts with a new quiesce generation")

    def initialize(self) -> None:
        self._prepare_dirs()
        self.lock.acquire()
        self._write("managed.json", {"schema": 1, "instance_id": self.instance_id})
        self._heartbeat()
        self.heartbeat_thread = threading.Thread(target=self._heartbeat_loop, daemon=True)
        self.heartbeat_thread.start()
        # A previous supervisor may have died while its child was still exiting.
        # The child holds this independent OS lock for its whole lifetime and
        # checks the parent generation before accessing SQLite. Do not recover
        # or replace a database until the previous child is demonstrably gone.
        prior = RuntimeLock(self.state / "child.lock")
        deadline = time.monotonic() + 12.0
        while True:
            self._check_stop()
            try:
                prior.acquire()
                prior.close()
                break
            except UpdateError:
                if time.monotonic() >= deadline:
                    raise UpdateError("Previous managed child has not exited; recovery paused") from None
                self._wait(0.1)
        pointer = self._read("current.json")
        journal = self._read("journal.json")
        if pointer is None:
            if journal is not None:
                raise UpdateError("Update journal exists without an installed release pointer")
            pointer = stage_baseline(self.source, self.releases)
        if journal:
            # A precommit crash may have written a new pointer immediately before
            # its journal commit, so recovery chooses the safe slot first.
            self._recover(journal)
        else:
            self._set_current(pointer)
            if self._p("quiesce.json").exists() or self._p("quiesced.json").exists():
                raise UpdateError("Unexpected maintenance state without recovery journal")
        if self.child is None:
            self._start_current()
        if self._read("status.json") is None:
            self._status("idle", "Managed board ready")



    def process_once(self) -> bool:
        """Handle at most one queued exact-version update, or return idle."""
        req = self._request()
        if req is None:
            return False
        old = self.current
        new = None
        backup_name = None
        backup_ready = False
        committed = False
        workspace = Path(tempfile.mkdtemp(prefix=".request-", dir=self.staging))
        try:
            self._check_stop()
            if parse_version(req["target_version"]) <= parse_version(old["version"]):
                raise UpdateError("Only a newer exact stable version may be installed")
            if self._matches("cancel.json", req):
                self._status("cancelled", "Queued update cancelled", req)
                self._clear_control(req)
                return True
            self._status("downloading", "Fetching the official stable release and verifying its digest", req)
            archive, digest = self.fetcher(req["target_version"], workspace)
            self._check_stop()
            if self._matches("cancel.json", req):
                self._status("cancelled", "Queued update cancelled", req)
                self._clear_control(req)
                return True
            new = verify_and_stage(Path(archive), digest, req["target_version"], self.releases)
            self._journal("prepared", req, old, new)
            self._status("draining", "New claims paused; waiting for current workers to complete or release leases", req)
            while self._active_leases() != 0:
                if self.child is None or self.child.poll() is not None:
                    raise UpdateError("Current board exited during lease drain")
                if self._matches("cancel.json", req):
                    self._journal("aborted", req, old, new)
                    self._status("cancelled", "Queued update cancelled before backup", req)
                    self._clear_control(req)
                    return True
                self._wait(0.25)
            self._check_stop()
            # New claims are already blocked by request.json. The server
            # acknowledges only under its HTTP transaction/admission lock.
            self._write("quiesce.json", {"id": req["id"]})
            deadline = time.monotonic() + 30.0
            while not self._matches("quiesced.json", req):
                if self._matches("cancel.json", req):
                    self._journal("aborted", req, old, new)
                    self._status("cancelled", "Queued update cancelled before backup", req)
                    self._clear_control(req)
                    return True
                if self.child is None or self.child.poll() is not None:
                    raise UpdateError("Current board exited before acknowledging quiescence")
                if time.monotonic() > deadline:
                    raise UpdateError("Current board did not acknowledge a drained maintenance gate")
                self._wait(0.15)
            if self._matches("cancel.json", req):
                self._journal("aborted", req, old, new)
                self._status("cancelled", "Queued update cancelled before backup", req)
                self._clear_control(req)
                return True
            if self._active_leases() != 0:
                raise UpdateError("Maintenance acknowledgement still has active leases")
            self._wait_health(self.child, old, self.host, self.port, req["id"])
            self._status("quiesced", "All admitted requests have drained; writes remain frozen", req)
            self._stop_current_child()
            self._check_stop()
            self._status("backing_up", "Creating and verifying a consistent SQLite snapshot", req)
            backup = self._backup_path(req)
            snapshot_db(self.db, backup)
            backup_name = backup.name
            self._journal("backup_ready", req, old, new, backup_name)
            backup_ready = True
            self._status("installing", "Checking the verified candidate privately against a copy of the snapshot", req)
            self._preflight(new, backup, req, workspace)
            self._check_stop()
            self._journal("trial", req, old, new, backup_name)
            self._status("restarting", "Starting the verified release with the live database still frozen", req)
            self.child = self._launch(new, self.db, self.host, self.port)
            self._status("verifying", "Verifying the expected release and maintenance generation", req)
            self._wait_health(self.child, new, self.host, self.port, req["id"])
            _verify_db(self.db)
            self._check_stop()

            # Commit point: pointer and journal are durable before admitting
            # any post-update writes. No rollback is allowed after this point.
            self._set_current(new)
            self._journal("committed", req, old, new, backup_name)
            committed = True
            self._status("completed", "Verified release installed; database and project progress preserved", req)
            self._clear_control(req)
            return True
        except StopRequested:
            # Leave any pre-commit journal and snapshot intact; initialize()
            # will recover before opening another child or admitting writes.
            raise
        except Exception as exc:
            message = str(exc) if isinstance(exc, UpdateError) else f"Update failed ({type(exc).__name__})"
            print(message, file=sys.stderr, flush=True)
            if committed:
                # A cleanup error after commit must not undo new work. The
                # terminal journal is recovered on the next supervisor start.
                raise UpdateError("Committed update requires supervisor restart to finish cleanup") from None
            if backup_ready:
                try:
                    self._rollback(req, old, new, backup_name)
                except StopRequested:
                    raise
                except Exception:
                    self._status("failed", "Rollback requires recovery; maintenance remains closed", req)
                    raise UpdateError("Pre-commit rollback incomplete; restart supervisor to recover") from None
            else:
                # No candidate has ever used the real database. Never restore
                # a stale snapshot over the current version's valid progress.
                if new is not None:
                    self._journal("aborted", req, old, new)
                self._set_current(old)
                self._status("failed", message, req)
                self._clear_control(req)
                if self.child is None or self.child.poll() is not None:
                    self._stop_current_child()
                    self._start_current()
            return True
        finally:
            # All trial processes have been stopped in _preflight before its
            # temporary copied database and sidecars are removed.
            if workspace.exists():
                shutil.rmtree(workspace)

    def close(self) -> None:
        try:
            self._stop_current_child()
        finally:
            self._stop_heartbeat.set()
            if self.heartbeat_thread is not None:
                self.heartbeat_thread.join(timeout=3)
            self.lock.close()

    def run(self) -> int:
        try:
            self.initialize()
            while not self.stop_requested.is_set():
                if self.child is None or self.child.poll() is not None:
                    raise UpdateError("Managed board child stopped; restart supervisor for recovery")
                if not self.process_once():
                    self._wait(0.25)
            return 0
        except StopRequested:
            return 0
        finally:
            self.close()


def _child_main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("--slot", required=True)
    p.add_argument("--db", required=True)
    p.add_argument("--host", required=True)
    p.add_argument("--port", required=True, type=int)
    args = p.parse_args(argv)
    slot = Path(args.slot).resolve()
    if not os.environ.get("BOARD_MANAGED_DIR") or not (slot / MANIFEST).is_file():
        return 2

    def parent_watch():
        # Unbuffered OS read avoids interpreter-shutdown lock hazards if
        # candidate startup fails while a daemon thread waits on stdin.
        try:
            while os.read(0, 1):
                pass
        except OSError:
            pass
        os._exit(0)

    threading.Thread(target=parent_watch, daemon=True).start()
    state = Path(os.environ["BOARD_MANAGED_DIR"])
    instance = os.environ.get("BOARD_SUPERVISOR_INSTANCE")
    lock = RuntimeLock(state / "child.lock")
    try:
        marker = read_json(state / "managed.json", optional=False)
        if not instance or marker.get("instance_id") != instance:
            return 2
        lock.acquire()
        marker = read_json(state / "managed.json", optional=False)
        if marker.get("instance_id") != instance:
            return 2
        os.chdir(slot)
        sys.path.insert(0, str(slot))
        from board.__main__ import main as board_main
        sys.argv = ["board", "serve", "--db", args.db, "--host", args.host, "--port", str(args.port),
                    "--web", str(slot / "web")]
        return board_main()
    except Exception as exc:
        print(f"Managed child startup failed ({type(exc).__name__})", file=sys.stderr, flush=True)
        return 1
    finally:
        lock.close()


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "--child":
        return _child_main(argv[1:])
    if os.name == "posix":
        os.umask(0o077)
        if os.geteuid() == 0:
            print("Run the managed supervisor as a dedicated non-root service user", file=sys.stderr)
            return 2
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db", default=os.environ.get("BOARD_DB", "data/board.sqlite3"))
    p.add_argument("--state", default=os.environ.get("BOARD_MANAGED_DIR"),
                   help="private managed control, code slots and backup directory (default DB parent/.workboard-updates)")
    p.add_argument("--host", default=os.environ.get("BOARD_HOST", "127.0.0.1"))
    p.add_argument("--port", default=os.environ.get("BOARD_PORT", "8765"), type=int)
    args = p.parse_args(argv)
    db = Path(args.db).expanduser().resolve()
    state = Path(args.state).expanduser() if args.state else db.parent / ".workboard-updates"
    try:
        supervisor = Supervisor(db, state, args.host, args.port)
        def stop(signum, frame):
            supervisor.stop_requested.set()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, stop)
        return supervisor.run()
    except (UpdateError, OSError, sqlite3.Error) as exc:
        print(str(exc) if isinstance(exc, UpdateError) else f"Managed supervisor failed ({type(exc).__name__})",
              file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
