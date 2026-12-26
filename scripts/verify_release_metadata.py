#!/usr/bin/env python3
"""Verify uploaded release assets before making a GitHub draft stable."""
from __future__ import annotations
import argparse
import hashlib
import json
from pathlib import Path


def validate(metadata: dict, archive: Path, tag: str) -> None:
    if metadata.get("tag_name") != tag or metadata.get("prerelease") is not False:
        raise ValueError("release metadata is not the expected stable tag")
    expected = {p.name: "sha256:" + hashlib.sha256(p.read_bytes()).hexdigest()
                for p in (archive, archive.with_suffix(archive.suffix + ".sha256"))}
    assets = metadata.get("assets")
    if not isinstance(assets, list) or len(assets) != len(expected):
        raise ValueError("expected exactly the runtime ZIP and SHA256 sidecar")
    seen = set()
    for asset in assets:
        name = asset.get("name")
        if name in seen or name not in expected or asset.get("state") != "uploaded":
            raise ValueError("unexpected, incomplete or duplicate release asset")
        seen.add(name)
        if asset.get("digest") != expected[name]:
            raise ValueError("uploaded release asset SHA-256 missing or different")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--metadata", required=True, type=Path)
    parser.add_argument("--archive", required=True, type=Path)
    parser.add_argument("--tag", required=True)
    args = parser.parse_args()
    metadata = json.loads(args.metadata.read_text(encoding="utf-8"))
    validate(metadata, args.archive, args.tag)
    print("Release metadata and uploaded asset SHA-256 digests verified.")


if __name__ == "__main__":
    main()
