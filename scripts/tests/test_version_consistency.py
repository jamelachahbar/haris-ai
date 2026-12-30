import json
import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_release_metadata_uses_one_version() -> None:
    pyproject = tomllib.loads((ROOT / "src/backend/pyproject.toml").read_text(encoding="utf-8"))
    uv_lock = tomllib.loads((ROOT / "src/backend/uv.lock").read_text(encoding="utf-8"))
    frontend = json.loads((ROOT / "frontend/package.json").read_text(encoding="utf-8"))
    package_lock = json.loads((ROOT / "frontend/package-lock.json").read_text(encoding="utf-8"))
    azure_yaml = (ROOT / "azure.yaml").read_text(encoding="utf-8")
    template = re.search(r"(?m)^\s*template:\s*haris-api@([^\s#]+)", azure_yaml)

    assert template, "azure.yaml must declare the Haris template version"
    backend_lock = next(
        package["version"]
        for package in uv_lock["package"]
        if package["name"] == pyproject["project"]["name"]
    )
    versions = {
        "pyproject.toml": pyproject["project"]["version"],
        "uv.lock": backend_lock,
        "package.json": frontend["version"],
        "package-lock.json root": package_lock["version"],
        "package-lock.json package": package_lock["packages"][""]["version"],
        "azure.yaml": template.group(1),
    }

    assert len(set(versions.values())) == 1, f"Release versions differ: {versions}"
