#!/usr/bin/env python3
"""Build a deterministic, data-free runtime ZIP and SHA-256 sidecar."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import stat
import tempfile
import zipfile

STABLE = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")
COMPONENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
MODULE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\.py")
ROOT_FILES = ("VERSION", "LICENSE", "README.md", "AGENTS.md", "boardctl.py")
SCRIPT_FILES = ("scripts/restore_db.py",)
WEB_EXTENSIONS = {".html", ".css", ".js", ".svg", ".png", ".webp", ".ico", ".woff2"}
MAX_ARCHIVE_BYTES = 32 * 1024 * 1024
MAX_MANIFEST_BYTES = 128 * 1024
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_FILES = 256
REQUIRED_FILES = {"VERSION", "LICENSE", "boardctl.py", "board/__init__.py",
                  "board/__main__.py", "board/auth.py", "board/domain.py", "board/http.py",
                  "board/version.py", "board/maintenance.py", "web/index.html"}
WIN_DEVICE = re.compile(r"^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", re.I)


def safe_parts(relative: str) -> bool:
    path = PurePosixPath(relative)
    return (len(relative) <= 512 and relative.isascii() and not path.is_absolute() and "\\" not in relative and
            all(COMPONENT.fullmatch(part) and not WIN_DEVICE.match(part) and not part.endswith((".", " "))
                for part in path.parts))


def collect(root: Path) -> dict[str, bytes]:
    """Collect runtime-only source; refuse unexpected web data and symlinks."""
    root = root.resolve()
    names = set(ROOT_FILES + SCRIPT_FILES)
    for folder in ("board", "web", "scripts"):
        if (root / folder).is_symlink() or not (root / folder).is_dir():
            raise ValueError(f"{folder} must be a regular source directory")
    for path in (root / "board").iterdir():
        if path.name == "__pycache__":
            continue
        if path.is_file() and MODULE.fullmatch(path.name):
            names.add("board/" + path.name)
        elif path.suffix not in {".pyc", ".pyo"}:
            raise ValueError(f"unlisted board source path: {path.name}")
    for path in (root / "web").rglob("*"):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink() or not safe_parts(relative):
            raise ValueError(f"unsafe web source path: {relative}")
        if path.is_dir():
            continue
        if not path.is_file() or path.suffix.lower() not in WEB_EXTENSIONS:
            raise ValueError(f"unlisted web source path: {relative}")
        names.add(relative)
    for required in sorted(REQUIRED_FILES):
        if required not in names:
            raise ValueError(f"missing runtime entrypoint: {required}")
    if len(names) > MAX_FILES or len({name.casefold() for name in names}) != len(names):
        raise ValueError("too many or duplicate runtime paths")
    data: dict[str, bytes] = {}
    total = 0
    for name in sorted(names):
        p = root / name
        if not safe_parts(name) or not p.is_file() or p.is_symlink() or not p.resolve().is_relative_to(root):
            raise ValueError(f"missing or unsafe runtime file: {name}")
        # Ancestor symlinks might resolve within the root; disallow those too.
        if any(parent.is_symlink() for parent in p.parents if parent.is_relative_to(root)):
            raise ValueError(f"symlink ancestor: {name}")
        size = p.stat().st_size
        if size > MAX_FILE_BYTES or total + size > MAX_TOTAL_BYTES:
            raise ValueError("runtime archive exceeds size budget")
        data[name] = p.read_bytes()
        if len(data[name]) > MAX_FILE_BYTES:
            raise ValueError(f"runtime file exceeds size budget: {name}")
        total += len(data[name])
    if total > MAX_TOTAL_BYTES:
        raise ValueError("runtime archive exceeds size budget")
    return data


def write_zip(path: Path, data: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9,
                         allowZip64=False) as archive:
        for name, body in sorted(data.items()):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | 0o644) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, body, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)


def build(root: Path, output: Path, tag: str) -> tuple[Path, Path, str]:
    data = collect(root)
    version = data["VERSION"].decode("utf-8").strip()
    if not STABLE.fullmatch(version) or tag != "v" + version:
        raise ValueError("stable tag must exactly match VERSION")
    manifest = {
        "schema": 1,
        "supervisor_api": 1,
        "version": version,
        "tag": tag,
        "files": {name: hashlib.sha256(body).hexdigest() for name, body in data.items()},
    }
    data["manifest.json"] = (json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")
    if len(data["manifest.json"]) > MAX_MANIFEST_BYTES:
        raise ValueError("manifest exceeds size budget")
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    target = output / f"agent-workboard-{tag}.zip"
    sidecar = target.with_suffix(target.suffix + ".sha256")
    if target.exists() or sidecar.exists():
        raise FileExistsError("release artifact already exists; choose an empty output directory")
    with tempfile.TemporaryDirectory(prefix=".release-", dir=output) as temp:
        staging = Path(temp)
        candidate = staging / target.name
        write_zip(candidate, data)
        if candidate.stat().st_size > MAX_ARCHIVE_BYTES:
            raise ValueError("compressed archive exceeds size budget")
        digest = hashlib.sha256(candidate.read_bytes()).hexdigest()
        checksum = staging / sidecar.name
        checksum.write_text(f"{digest}  {target.name}\n", encoding="ascii", newline="\n")
        # Hard-link publication is atomic and refuses an unexpected destination.
        # If the second publication fails, remove only our just-created link.
        import os
        os.link(candidate, target)
        try:
            os.link(checksum, sidecar)
        except BaseException:
            target.unlink(missing_ok=True)
            raise
    return target, sidecar, digest


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    p.add_argument("--output-dir", type=Path, default=Path("dist"))
    p.add_argument("--tag", required=True, help="exact stable tag matching VERSION, e.g. v0.2.0")
    args = p.parse_args()
    archive, checksum, digest = build(args.root, args.output_dir, args.tag)
    print(json.dumps({"archive": str(archive), "sha256_file": str(checksum), "sha256": digest}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
