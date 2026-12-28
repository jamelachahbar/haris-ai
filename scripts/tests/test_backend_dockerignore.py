"""Offline guard for the backend build context's packaged skill allowlist."""

import json
import os
import subprocess
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "src" / "backend"


def test_catalog_allowlist_matches_manifest_and_excludes_runtime_files(tmp_path: Path) -> None:
    manifest = json.loads((BACKEND / "skills_catalog.manifest.json").read_text(encoding="utf-8"))
    paths = {PurePosixPath(path) for path in manifest}
    assert paths
    assert all(
        path.as_posix() in manifest
        and not path.is_absolute()
        and all(part not in {".", "..", "_proposed"} for part in path.parts)
        and not any(character in path.as_posix() for character in "*?[]\\")
        for path in paths
    )
    directories = {parent for path in paths for parent in path.parents if parent != PurePosixPath(".")}
    expected = ["skills_catalog/**"] + [
        f"!skills_catalog/{path.as_posix()}" for path in sorted(directories)
    ] + [f"!skills_catalog/{path.as_posix()}" for path in sorted(paths)]
    ignore = (BACKEND / ".dockerignore").read_text(encoding="utf-8")
    actual = ignore.splitlines()
    start = actual.index("skills_catalog/**")
    assert actual[start:] == expected, "Update the catalog allowlist to:\n" + "\n".join(expected)

    git_env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    git_env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    tracked = subprocess.run(
        ["git", "ls-files", "-z", "--", "src/backend/skills_catalog"],
        cwd=ROOT,
        env=git_env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split("\0")
    assert {f"src/backend/skills_catalog/{path.as_posix()}" for path in paths} <= set(tracked)
    assert all((BACKEND / "skills_catalog" / path).is_file() for path in paths)

    runtime_paths = {
        ".test-tmp-isolation/run.log",
        ".venv-isolated/pyvenv.cfg",
        ".haris-build/cache",
        "skills_catalog/_proposed/private/SKILL.md",
        "skills_catalog/generated-active/SKILL.md",
        "skills_catalog/anomaly-detection/private.txt",
        "skills_catalog/anomaly-detection/references/private.md",
        "skills_catalog/cost-analysis/generated-active/SKILL.md",
    }
    included_paths = {f"skills_catalog/{path.as_posix()}" for path in paths}
    included_paths.add("skills_catalog.manifest.json")
    for path in included_paths | runtime_paths:
        candidate = tmp_path / path
        candidate.parent.mkdir(parents=True, exist_ok=True)
        candidate.write_text("synthetic", encoding="utf-8")
    (tmp_path / ".gitignore").write_text(ignore, encoding="utf-8")
    subprocess.run(["git", "init", "-q", "--template=", str(tmp_path)], env=git_env, check=True, capture_output=True)
    result = subprocess.run(
        ["git", "-c", "core.excludesFile=", "check-ignore", "--no-index", "--stdin", "-z"],
        cwd=tmp_path,
        env=git_env,
        input="\0".join(sorted(included_paths | runtime_paths)) + "\0",
        capture_output=True,
        text=True,
        check=True,
    )
    assert set(result.stdout.rstrip("\0").split("\0")) == runtime_paths
