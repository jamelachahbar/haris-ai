"""Integrity checks for the packaged skill catalog and its in-memory resources."""

import hashlib
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from agent_framework import SkillsProvider

from services import owner_context, skill_catalog, skill_store


@pytest.fixture
def catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "skills_catalog"
    root.mkdir()
    monkeypatch.setattr(skill_catalog, "_CATALOG", root)
    monkeypatch.setattr(skill_catalog, "_MANIFEST", tmp_path / "manifest.json")
    return root


def _package(root: Path, files: dict[str, str]) -> None:
    manifest = {}
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        manifest[name] = hashlib.sha256(content.encode()).hexdigest()
    skill_catalog._MANIFEST.write_text(json.dumps(manifest), encoding="utf-8")


EXAMPLE = "---\nname: example\ndescription: Example\n---\nTrusted body\n"


def test_parse_skill_rejects_duplicate_metadata() -> None:
    with pytest.raises(ValueError, match="duplicate key"):
        skill_catalog.parse_skill("---\nname: example\nname: other\ndescription: Example\n---\nBody")


@pytest.mark.parametrize("owner,tenant", [("user", None), ("user", "default"), ("default", "team"), ("user", " team ")])
def test_invalid_identity_does_not_read_tenant_store(
    catalog: Path, monkeypatch: pytest.MonkeyPatch, owner: str, tenant: str | None
) -> None:
    _package(catalog, {"example/SKILL.md": EXAMPLE})
    monkeypatch.setattr(skill_catalog, "_snapshots", {})
    monkeypatch.setattr(skill_store, "get_skill_store", lambda: pytest.fail("tenant store accessed"))
    with owner_context.owner_context(owner, tenant):
        owner_context.set_current_auth_source("entra")
        assert set(skill_catalog.snapshot("{skills}").provider._skills) == {"example"}
        assert [skill.name for skill in skill_catalog.snapshot_skills()] == ["example"]
        with pytest.raises(PermissionError):
            skill_catalog.snapshot("{skills}", require_current=True)


def test_legacy_snapshot_is_fresh_and_tenant_scoped(catalog, monkeypatch):
    _package(catalog, {"example/SKILL.md": EXAMPLE})
    store = Mock()
    store.list_by_status.return_value = [{
        "tenantId": "team", "status": "active", "etag": "v1", "category": "cost",
        "name": "tenant-skill", "content": EXAMPLE.replace("example", "tenant-skill"),
    }]
    monkeypatch.setattr(skill_store, "get_skill_store", lambda: store)
    with owner_context.owner_context("reader", "team"):
        assert {skill.name for skill in skill_catalog.snapshot_skills()} == {"example", "tenant-skill"}
        assert [skill.name for skill in skill_catalog.snapshot_skills(include_tenant=False)] == ["example"]
    with owner_context.owner_context("reader", "another"):
        assert [skill.name for skill in skill_catalog.snapshot_skills()] == ["example"]


def test_invalid_records_and_all_duplicate_names_are_excluded(monkeypatch: pytest.MonkeyPatch) -> None:
    def record(name: str, **changes: object) -> dict:
        return {"tenantId": "team", "status": "active", "etag": "v1", "category": "cost",
                "name": name, "content": EXAMPLE.replace("example", name), **changes}

    store = Mock()
    store.list_by_status.return_value = [
        record("valid"), record("duplicate"), record("duplicate", category="other"),
        record("foreign", tenantId="another"), record("draft", status="proposed"),
        record("mismatch", content=EXAMPLE), record("missing-revision", etag=""),
        record("oversized", content="x" * (skill_catalog.MAX_SKILL_BYTES + 1)),
        record("invalid-category", category="../other"),
        record("invalid-description", content=EXAMPLE.replace("example", "invalid-description").replace("Example", "[]")),
    ]
    monkeypatch.setattr(skill_catalog, "_snapshots", {})
    monkeypatch.setattr(skill_catalog, "packaged_skills", list)
    monkeypatch.setattr(skill_store, "get_skill_store", lambda: store)
    with owner_context.owner_context("reader", "team"):
        snapshot = skill_catalog.snapshot("{skills}", require_current=True)
    assert set(snapshot.provider._skills) == {"valid"}
    assert [entry["name"] for entry in snapshot.entries] == ["valid"]
    assert set(snapshot.versions) == {"valid"}


async def test_builtin_resources_and_nested_skill_are_loaded_by_real_provider() -> None:
    provider = SkillsProvider(skills=skill_catalog.packaged_skills())
    assert "azure-commitment-savings-analysis" in provider._skills
    tools = {tool.name: tool for tool in provider._tools}
    directory = skill_catalog._CATALOG / "anomaly-detection"
    reference = "references/anomaly-thresholds.md"
    loaded = tools["load_skill"].func("anomaly-detection")
    assert loaded.strip() == (directory / "SKILL.md").read_text(encoding="utf-8").strip()
    resource = await tools["read_skill_resource"].func("anomaly-detection", reference)
    assert resource == (directory / reference).read_text(encoding="utf-8")
    assert "not found" in await provider._read_skill_resource("anomaly-detection", "../../other")


async def test_packaged_manifest_excludes_untracked_files_and_rejects_tampering(catalog: Path) -> None:
    _package(catalog, {"example/SKILL.md": EXAMPLE})
    (catalog / "example/untracked.md").write_text("untrusted", encoding="utf-8")
    provider = SkillsProvider(skills=skill_catalog.packaged_skills())
    assert "Trusted body" in provider._load_skill("example")
    assert "not found" in await provider._read_skill_resource("example", "untracked.md")
    (catalog / "example/SKILL.md").write_text(EXAMPLE + "tampered", encoding="utf-8")
    with pytest.raises(ValueError, match="No verified packaged skills"):
        skill_catalog.packaged_skills()


async def test_packaged_resource_integrity_and_snapshot(catalog: Path) -> None:
    _package(catalog, {"example/SKILL.md": EXAMPLE, "example/reference.md": "Original"})
    provider = SkillsProvider(skills=skill_catalog.packaged_skills())
    (catalog / "example/reference.md").write_text("Changed", encoding="utf-8")
    assert await provider._read_skill_resource("example", "reference.md") == "Original"
    with pytest.raises(ValueError, match="No verified packaged skills"):
        skill_catalog.packaged_skills()


def test_packaged_symlink_is_rejected(catalog: Path, tmp_path: Path) -> None:
    target = tmp_path / "external"
    target.mkdir()
    (target / "SKILL.md").write_text(EXAMPLE, encoding="utf-8")
    try:
        (catalog / "example").symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("Creating symlinks requires Windows privileges")
    with pytest.raises(ValueError, match="Linked packaged path"):
        skill_catalog._read_packaged_file("example/SKILL.md", hashlib.sha256(EXAMPLE.encode()).hexdigest())


@pytest.mark.parametrize("check", ["is_symlink", "is_junction"])
def test_packaged_symlink_check_rejects_linked_parent(
    catalog: Path, monkeypatch: pytest.MonkeyPatch, check: str
) -> None:
    original = getattr(Path, check)
    monkeypatch.setattr(Path, check, lambda path: path == catalog / "example" or original(path))
    with pytest.raises(ValueError, match="Linked packaged path"):
        skill_catalog._read_packaged_file("example/SKILL.md", "0" * 64)
