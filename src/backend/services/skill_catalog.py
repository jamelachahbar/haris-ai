"""Verified packaged skills and approved tenant catalogs."""

import hashlib
import json
import logging
import re
import stat
import threading
import time
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath

import yaml
from agent_framework import Skill, SkillResource, SkillsProvider

logger = logging.getLogger(__name__)
_BACKEND = Path(__file__).resolve().parent.parent
_CATALOG = _BACKEND / "skills_catalog"
_MANIFEST = _BACKEND / "skills_catalog.manifest.json"
_FRONTMATTER = re.compile(r"\A\ufeff?---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.S)
MAX_SKILL_BYTES = 256 * 1024
MAX_RESOURCE_BYTES = 1024 * 1024
MAX_TENANT_SKILLS = 256


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if not isinstance(key, str) or key in result:
            raise ValueError("Invalid or duplicate key")
        result[key] = value
    return result


class _UniqueKeyLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        return _unique_pairs(self.construct_pairs(node, deep=deep))


def skill_metadata(content: str) -> dict:
    if not isinstance(content, str) or len(content.encode()) > MAX_SKILL_BYTES:
        raise ValueError("Invalid skill content")
    match = _FRONTMATTER.match(content)
    if not match or not content[match.end():].strip():
        raise ValueError("Invalid skill frontmatter or body")
    try:
        metadata = yaml.load(match[1], Loader=_UniqueKeyLoader)
    except (yaml.YAMLError, RecursionError) as exc:
        raise ValueError("Invalid skill frontmatter") from exc
    if not isinstance(metadata, dict):
        raise ValueError("Invalid skill frontmatter")
    return metadata


def parse_skill(content: str, expected_name: str | None = None) -> tuple[str, str, str]:
    metadata = skill_metadata(content)
    name, description = metadata.get("name"), metadata.get("description")
    if (not isinstance(name, str) or len(name) > 64 or "--" in name
            or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", name)
            or (expected_name is not None and name != expected_name)):
        raise ValueError("Invalid skill name")
    if not isinstance(description, str) or not description.strip() or len(description) > 1024:
        raise ValueError("Invalid skill description")
    return name, description, content


def _read_packaged_file(relative: str, digest: str) -> str:
    path = PurePosixPath(relative)
    if (not path.parts or path.is_absolute() or path.as_posix() != relative or ".." in path.parts
            or "\\" in relative or ":" in relative):
        raise ValueError("Invalid packaged path")
    current = _CATALOG
    for part in ("", *path.parts):
        current /= part
        if current.is_symlink() or current.is_junction():
            raise ValueError("Linked packaged path")
    info = current.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_RESOURCE_BYTES:
        raise ValueError("Invalid packaged file")
    data = current.read_bytes().replace(b"\r\n", b"\n")
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Packaged file integrity check failed")
    return data.decode()


def packaged_skills() -> list[Skill]:
    if _MANIFEST.is_symlink() or _MANIFEST.stat().st_size > MAX_RESOURCE_BYTES:
        raise ValueError("Invalid skill manifest")
    manifest = json.loads(_MANIFEST.read_text(encoding="utf-8"), object_pairs_hook=_unique_pairs)
    if not isinstance(manifest, dict) or not manifest or len(manifest) > 1024:
        raise ValueError("Invalid skill manifest")
    paths = {key: PurePosixPath(key) for key in manifest}
    roots = {path.parent for path in paths.values() if path.name == "SKILL.md"}
    if not roots:
        raise ValueError("Empty skill catalog")
    counts = Counter(root.name for root in roots)
    grouped: dict[PurePosixPath, list[str]] = {root: [] for root in roots}
    for key, path in paths.items():
        root = next((parent for parent in path.parents if parent in grouped), None)
        if root is None:
            logger.warning("Skipping packaged resource with no owning skill")
            continue
        grouped[root].append(key)
    skills = []
    verified = False
    for root in sorted(roots):
        try:
            if counts[root.name] != 1:
                raise ValueError("Duplicate packaged name")
            files = {paths[key]: _read_packaged_file(key, manifest[key]) for key in grouped[root]}
            verified = True
            name, description, content = parse_skill(files.pop(root / "SKILL.md"), root.name)
            resources = {}
            for path, text in files.items():
                relative = path.relative_to(root).as_posix()
                if relative.casefold() in resources:
                    raise ValueError("Duplicate skill resource")
                resources[relative.casefold()] = SkillResource(name=relative, content=text)
            skills.append(Skill(name=name, description=description, content=content,
                                path=_CATALOG / root, resources=list(resources.values())))
        except (TypeError, ValueError):
            logger.warning("Skipping invalid or duplicate packaged skill: %s", root.name)
    if not verified:
        raise ValueError("No verified packaged skills")
    return skills


@dataclass(frozen=True)
class SkillVersion:
    version_hash: str
    builtin: bool
    created_at: str | None = None
    approved_updates: int = 0


@dataclass(frozen=True)
class Snapshot:
    provider: SkillsProvider
    entries: list[dict]
    expires: float
    versions: dict[str, SkillVersion]
    skills: tuple[Skill, ...]


_snapshots: dict[str | None, Snapshot] = {}
_locks: dict[str | None, threading.Lock] = {}


def _build(template: str, builtins: list[Skill], tenant: str | None) -> Snapshot:
    from services import skill_store

    skills = {skill.name: skill for skill in builtins}
    versions = {skill.name: SkillVersion(hashlib.sha256(skill.content.encode()).hexdigest(), True)
                for skill in builtins}
    entries: dict[str, dict] = {
        skill.name: dict(name=skill.name, description=skill.description) for skill in builtins
    }
    records = skill_store.get_skill_store().list_by_status("active") if tenant else []
    records = [doc for doc in records if isinstance(doc, dict) and isinstance(doc.get("name"), str)]
    counts = Counter(doc["name"] for doc in records)
    for doc in sorted(records, key=lambda row: row["name"]):
        try:
            name, description, content = parse_skill(doc.get("content"), doc["name"])
            if (doc.get("tenantId") not in (tenant, skill_store.legacy_tenant(tenant))
                    or doc.get("status") != "active"
                    or not skill_store.valid_category(doc.get("category"))
                    or counts[name] != 1 or not doc.get("etag")):
                raise ValueError("Invalid or duplicate active skill")
            builtin = skills.get(name)
            skills[name] = Skill(name=name, description=description, content=content,
                                 path=builtin.path if builtin else None,
                                 resources=builtin.resources if builtin else [])
            entries[name] = dict(name=name, description=description, category=doc["category"],
                                 etag=doc["etag"], builtin_override=builtin is not None)
            versions[name] = SkillVersion(hashlib.sha256(content.encode()).hexdigest(),
                                          builtin is not None, doc.get("created_at"),
                                          doc.get("approved_updates", 0))
        except (KeyError, ValueError, TypeError):
            logger.warning("Skipping invalid or duplicate runtime skill")
    ordered = tuple(skills[name] for name in sorted(skills))
    provider = SkillsProvider(skills=list(ordered), instruction_template=template)
    return Snapshot(provider, list(entries.values()), time.monotonic() + 60, versions, ordered)


def snapshot_skills(*, include_tenant: bool = True) -> list[Skill]:
    from services.owner_context import current_owner_id, has_current_owner_context
    from services.skill_store import team

    builtins = packaged_skills()
    if not include_tenant or not has_current_owner_context() or current_owner_id() == "default":
        return builtins
    try:
        tenant = team()
    except PermissionError:
        return builtins
    return list(_build("{skills}", builtins, tenant).skills)


def snapshot(template: str, *, include_tenant: bool = True, refresh: bool = False,
             require_current: bool = False) -> Snapshot:
    from services.skill_store import team

    try:
        tenant = team() if include_tenant else None
    except PermissionError:
        if require_current:
            raise
        tenant = None
    with _locks.setdefault(tenant, threading.Lock()):
        previous = _snapshots.get(tenant)
        if not refresh and previous and previous.expires > time.monotonic():
            return previous
        builtins = []
        try:
            builtins = packaged_skills()
            current = _build(template, builtins, tenant)
        except Exception:
            if require_current:
                raise
            logger.warning("Skill refresh failed; retaining last verified catalog")
            return previous or _build(template, builtins, None)
        _snapshots[tenant] = current
        return current


def invalidate(tenant: str) -> None:
    with _locks.setdefault(tenant, threading.Lock()):
        if tenant in _snapshots:
            _snapshots[tenant] = replace(_snapshots[tenant], expires=0)
