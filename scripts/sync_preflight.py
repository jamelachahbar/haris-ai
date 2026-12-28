#!/usr/bin/env python3
"""Vendor a released Haris Preflight into src/backend/haris_preflight.

Haris uses Preflight in chat (`review_iac_change`) and the MCP server. The package lives in
jamelachahbar/haris-preflight; this copies one tagged release into the backend so the Docker
build needs no extra credentials, and records the tag and commit in VERSION.

    python scripts/sync_preflight.py v1.6.0          # needs GH_TOKEN/GITHUB_TOKEN while the repo is private
"""

from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tarfile
from pathlib import Path
from urllib.request import Request, urlopen

REPO = "jamelachahbar/haris-preflight"
TARGET = Path(__file__).resolve().parents[1] / "src" / "backend" / "haris_preflight"


def _get(url: str) -> bytes:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "haris-sync"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with urlopen(Request(url, headers=headers), timeout=60) as resp:
        return resp.read()


def main(tag: str) -> int:
    ref = json.loads(_get(f"https://api.github.com/repos/{REPO}/commits/{tag}"))["sha"]
    archive = tarfile.open(fileobj=io.BytesIO(_get(f"https://api.github.com/repos/{REPO}/tarball/{ref}")))
    members = [m for m in archive.getmembers() if "/src/haris_preflight/" in m.name and "__pycache__" not in m.name]
    if not members:
        print("No src/haris_preflight in the release", file=sys.stderr)
        return 1
    if TARGET.exists():
        shutil.rmtree(TARGET)
    for m in members:
        rel = m.name.split("/src/haris_preflight/", 1)[1]
        if not rel or ".." in Path(rel).parts:
            continue
        dest = TARGET / rel
        if m.isdir():
            dest.mkdir(parents=True, exist_ok=True)
        elif m.isfile():
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(archive.extractfile(m).read())
    (TARGET / "VERSION").write_text(f"{tag} {ref}\n", encoding="utf-8")
    print(f"Vendored {REPO} {tag} ({ref[:7]}) into {TARGET}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "v1"))
