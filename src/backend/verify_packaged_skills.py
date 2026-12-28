"""Verify the Docker build context contains only the packaged skill catalog."""

import json
from pathlib import Path


def verify() -> None:
    root = Path("skills_catalog")
    manifest = json.loads(Path("skills_catalog.manifest.json").read_text(encoding="utf-8"))
    files = {root / name for name in manifest}
    parents = {parent for path in files for parent in path.parents if root in parent.parents}
    if (
        root.is_symlink()
        or set(root.rglob("*")) != files | parents
        or any(path.is_symlink() or not path.is_file() for path in files)
        or any(path.is_symlink() for path in parents)
    ):
        raise SystemExit("Unexpected packaged skill paths; check .dockerignore against the manifest")


if __name__ == "__main__":
    verify()