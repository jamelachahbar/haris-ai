"""Tenant-shared skills. Mutations require the reviewed revision."""

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from core.persistence_policy import (
    COSMOS_ALIASES, PersistenceUnavailableError, reject_local_path, require_cosmos_store,
    select_backend, strict_persistence,
)
from services import owner_context, skill_catalog

logger = logging.getLogger(__name__)
SKILLS_OWNER = os.getenv("SKILLS_PARTITION_OWNER") or "default"
_COUNTER_ID = "tenant-skill-counter-v1"


class SkillConflict(ValueError):
    """The reviewed state no longer permits the requested operation."""


class SkillOutcomeUnknown(PersistenceUnavailableError):
    """A submitted batch could not be confirmed by operation ID."""

    def __init__(self) -> None:
        super().__init__("Skill transaction outcome unknown. Inspect proposed and active skills before retrying.")


PASSWORD_TEAM = "haris:password:v1"


def team(*, cosmos: bool = False) -> str:
    tenant = owner_context.current_identity_tenant_id()
    owner = owner_context.current_owner_id()
    source = owner_context.current_auth_source()
    if source == "password":
        if (tenant is not None or not owner_context.has_current_owner_context()
                or not isinstance(owner, str) or not owner.strip() or owner != owner.strip()
                or owner.casefold() in {"default", "local-demo-user"}):
            raise PermissionError("Verified password owner required")
        return PASSWORD_TEAM
    if (tenant == PASSWORD_TEAM or (source == "entra" and (not tenant or tenant == "default"))
            or (source not in (None, "entra") and tenant not in (None, "default"))):
        raise PermissionError("Verified team required")
    if (not strict_persistence() and owner == "default" and tenant in (None, "default")
            and owner_context.current_tenant_id() == "default"):
        return "default"
    if (not cosmos and tenant is None and owner_context.has_current_owner_context()
            and owner.strip() and owner != "default" and not strict_persistence()
            and select_backend("SKILLS_BACKEND") == "sqlite"):
        return "default"
    if (not owner_context.has_current_owner_context() or not isinstance(tenant, str)
            or not tenant or tenant.strip() != tenant or tenant.lower() == "default"
            or not isinstance(owner, str) or not owner.strip() or owner.lower() == "default"):
        raise PermissionError("Authenticated owner and tenant required")
    return tenant


def legacy_tenant(tenant: str) -> str:
    """Tenant value on records from before teams existed. Password sessions had no tenant and used ``default``."""
    return "default" if tenant == PASSWORD_TEAM else tenant


def _partition(tenant: str) -> str:
    return "skill-tenant-" + hashlib.sha256(tenant.encode()).hexdigest()


def _tenant_doc_id(kind: str, category: str, name: str, owner: str = "") -> str:
    identity = [kind, owner, category, name] if kind == "draft" else [kind, name]
    return f"tenant-skill-{kind}-" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def valid_category(category: str) -> bool:
    return (isinstance(category, str) and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", category))
            and not re.fullmatch(r"(?i:con|prn|aux|nul|com[1-9]|lpt[1-9])", category))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _check_create(category: str, name: str, content: str) -> None:
    if not valid_category(category):
        raise ValueError("Invalid category")
    skill_catalog.parse_skill(content, name)
    if any(skill.name == name for skill in skill_catalog.packaged_skills()):
        raise SkillConflict("Packaged skill already exists")


def _base(name: str, rows: list[dict]) -> dict:
    active = [row for row in rows if row["name"] == name and row["status"] == "active"]
    if len(active) > 1:
        raise SkillConflict("Ambiguous live skill")
    if active:
        live = active[0]
        content, category = live["content"], live["category"]
        partition, identity, revision = live["ownerId"], live["id"], live["etag"]
    else:
        builtin = next((item for item in skill_catalog.packaged_skills() if item.name == name), None)
        if not builtin:
            raise SkillConflict("Skill no longer exists")
        content = builtin.content
        category = skill_catalog.skill_metadata(content).get("category", "builtin")
        partition, identity, revision = _partition(team()), None, "packaged"
    skill_catalog.parse_skill(content, name)
    return dict(category=category, ownerId=partition, base_id=identity, base_etag=revision,
                base_content=content, base_hash=hashlib.sha256(content.encode()).hexdigest())


def _draft(category: str, name: str, content: str, reason: str, base: dict | None = None,
           *, review: bool = False) -> dict:
    tenant = team()
    if base is None:
        _check_create(category, name, content)
    else:
        skill_catalog.parse_skill(content, name)
        if category != base["category"] or not valid_category(category) or not reason.strip():
            raise ValueError("Invalid skill update")
    now = _now()
    owner = "session-review" if review else owner_context.current_owner_id()
    draft = dict(id=f"proposal::{uuid4()}", docType="tenant-skill-v1", ownerId=_partition(tenant),
                 tenantId=tenant, owner=owner, proposer=owner, action="create", category=category,
                 name=name, content=content, reason=reason, base_hash=None, authored_by="llm",
                 status="tenant_draft", created_at=now, updated_at=now)
    if base is not None:
        draft.update(action="update", ownerId=base["ownerId"], base_id=base["base_id"],
                     base_etag=base["base_etag"], base_hash=base["base_hash"],
                     base_content=base["base_content"])
    return draft


def _private_draft(draft: dict, *, review: bool) -> dict:
    owner = owner_context.current_owner_id()
    if not owner_context.has_current_owner_context() or not owner or owner == "default":
        raise PermissionError("Authenticated owner required")
    draft.update(id=_tenant_doc_id("draft", draft["category"], draft["name"], owner),
                 owner=owner, proposer=owner, privateDraftVersion=1)
    if review:
        draft["source"] = "session-review"
    return draft


def _check_base(draft: dict, rows: list[dict]) -> None:
    if draft.get("action") == "update":
        try:
            current = _base(draft["name"], rows)
        except (ValueError, KeyError, TypeError):
            raise SkillConflict("Skill changed; request a new proposal") from None
        if not _proposal_id(draft["id"]) or any(draft.get(key) != value for key, value in current.items()):
            raise SkillConflict("Skill changed; request a new proposal")
    elif (draft.get("action", "create") != "create" or draft.get("base_hash")
          or draft.get("observedActiveEtag") is not None or any(row["status"] == "active" for row in rows)):
        raise SkillConflict("Skill already exists or proposal is invalid")


def is_private_draft(doc: dict) -> bool:
    identity = doc.get("id")
    return (doc["status"] == "proposed" and isinstance(identity, str)
            and identity.startswith("tenant-skill-draft-"))


def can_share_private_draft(doc: dict) -> bool:
    if not is_private_draft(doc) or not _visible(doc) or doc["ownerId"] != _partition(team()):
        return False
    try:
        metadata = skill_catalog.skill_metadata(doc.get("content"))
    except ValueError:
        return False
    if (metadata.get("status", "proposed") != "proposed"
            or any("rewrite" in str(source.get("authored_by", "")).lower() for source in (doc, metadata))
            or doc.get("observedActiveEtag") is not None):
        return False
    action = doc.get("action", "create")
    if action == "update":
        return (doc.get("privateDraftVersion") == 1
                and metadata.get("action", "update") == "update"
                and all(key in doc for key in ("base_id", "base_etag", "base_hash", "base_content")))
    return (action == metadata.get("action", "create") == "create"
            and all(doc.get(key) is None for key in ("base_id", "base_etag", "base_hash", "base_content")))


def _shared_draft(doc: dict, rows: list[dict]) -> dict:
    if any(row["status"] == "proposed" and not is_private_draft(row) for row in rows):
        raise SkillConflict("Private draft missing or skill already reserved")
    if not can_share_private_draft(doc):
        raise SkillConflict("Legacy updates require a new update proposal")
    base = None
    if doc.get("action") == "update":
        base = {key: doc[key] for key in ("category", "ownerId", "base_id", "base_etag",
                                           "base_hash", "base_content")}
    draft = _draft(doc["category"], doc["name"], doc["content"], doc.get("reason", ""), base)
    _check_base(draft, rows)
    draft["authored_by"] = doc.get("authored_by")
    return draft


def _review(rows: list[dict], category: str, name: str, proposal_id: str | None, etag: str,
            action: str) -> dict:
    status = "active" if action == "retire" else "proposed"
    matches = [row for row in rows if _visible(row) and row["status"] == status
               and row["name"] == name and row["category"] == category
               and (action == "retire" or row["id"] == proposal_id)]
    if len(matches) != 1 or not _specific(etag) or matches[0]["etag"] != etag:
        raise SkillConflict("Skill missing or changed; review the latest revision")
    doc = matches[0]
    if action == "withdraw" and not is_private_draft(doc):
        raise SkillConflict("Only private drafts can be withdrawn")
    if action == "reject" and is_private_draft(doc):
        raise SkillConflict("Private drafts require confirmed withdrawal by their owner")
    if action == "promote":
        if is_private_draft(doc):
            raise SkillConflict("Private drafts must be shared before approval")
        _check_base(doc, rows)
        if doc.get("action") == "update":
            skill_catalog.parse_skill(doc["content"], name)
        else:
            _check_create(category, name, doc["content"])
    return doc


def _live(draft: dict, previous: dict | None, *, legacy: bool = False) -> dict:
    doc = {key: value for key, value in draft.items()
           if not key.startswith(("_", "base_")) and key != "etag"}
    identity = draft["id"] if legacy else _tenant_doc_id("active", draft["category"], draft["name"])
    if previous:
        identity = previous["id"]
        if previous.get("created_at"):
            doc["created_at"] = previous["created_at"]
        doc["claimProposalId"] = previous.get("claimProposalId", previous.get("approvedDraftId"))
    return dict(doc, id=identity, status="active" if legacy else "tenant_active", updated_at=_now(),
                approved_updates=(previous or {}).get("approved_updates", 0) + int(draft.get("action") == "update"),
                approvedDraftId=draft["id"], approvedEtag=draft["etag"])


class _SkillStore:
    enabled = True

    def list_by_status(self, status: str) -> list[dict]:
        raise NotImplementedError

    def _mutate(self, action, category, name, proposal_id, etag) -> dict | None:
        raise NotImplementedError

    def update_base(self, name: str) -> dict:
        return _base(name, self.list_by_status("active"))

    def catalog(self, *, drafts: bool = False) -> dict[str, str]:
        """Name and description of every skill the team can use now, and of the drafts the caller can see."""
        catalog = {skill.name: skill.description for skill in skill_catalog.packaged_skills()}
        for row in [*(self.list_by_status("proposed") if drafts else ()), *self.list_by_status("active")]:
            try:
                key, summary, _ = skill_catalog.parse_skill(row.get("content"), row["name"])
            except ValueError:
                continue
            catalog[key] = summary
        return catalog

    def matching_skill(self, name: str, description: str) -> str | None:
        def words(text: str) -> tuple[str, ...]:
            return tuple(re.findall(r"\w+", text.casefold().replace("_", " ")))

        catalog = self.catalog()
        if name in catalog:
            return name
        requested = (words(name), words(description))
        for key, summary in catalog.items():
            for candidate in (words(key), words(summary)):
                for phrase in requested:
                    if phrase and (phrase == candidate or (
                        min(len(phrase), len(candidate)) >= 3
                        and len(set(phrase) & set(candidate)) >= 0.8 * len(set(phrase) | set(candidate))
                    )):
                        return key
        return None

    def propose_update(self, *, name: str, content: str, reason: str, base: dict | None = None,
                       review: bool = False) -> dict:
        if base is None:
            base = self.update_base(name)
        return self.propose(name=name, category=base["category"], content=content, reason=reason,
                            base=base, review=review)

    def propose_private(self, *, name: str, category: str, content: str, reason: str,
                        base: dict | None = None, review: bool = False) -> dict:
        raise NotImplementedError

    def exists(self, name: str) -> bool:
        return (any(skill.name == name for skill in skill_catalog.packaged_skills())
                or any(doc["name"] == name for status in ("active", "proposed")
                       for doc in self.list_by_status(status)))

    def promote(self, *, category: str, name: str, proposal_id: str, etag: str) -> None:
        self._mutate("promote", category, name, proposal_id, etag)
        skill_catalog.invalidate(team())

    def share(self, *, category: str, name: str, proposal_id: str, etag: str, confirm_share: bool) -> dict:
        if confirm_share is not True:
            raise ValueError("Sharing requires explicit confirmation")
        shared = self._mutate("share", category, name, proposal_id, etag)
        if shared is None:
            raise PersistenceUnavailableError("Missing shared proposal revision")
        return shared

    def reject(self, *, category: str, name: str, proposal_id: str, etag: str) -> None:
        self._mutate("reject", category, name, proposal_id, etag)

    def withdraw(self, *, category: str, name: str, proposal_id: str, etag: str, confirm_withdraw: bool) -> None:
        if confirm_withdraw is not True:
            raise ValueError("Withdrawal requires explicit confirmation")
        self._mutate("withdraw", category, name, proposal_id, etag)

    def retire(self, *, category: str, name: str, etag: str) -> None:
        self._mutate("retire", category, name, None, etag)
        skill_catalog.invalidate(team())


class SQLiteSkillStore(_SkillStore):
    def __init__(self, path: Path | None = None):
        reject_local_path()
        home = Path(os.getenv("HARIS_HOME") or Path.home() / ".haris")
        self.db_path = Path(path or os.getenv("SKILL_EVAL_DB") or home / "skill_eval.sqlite")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._transaction() as connection:
            columns = connection.execute("PRAGMA table_info(runtime_skills)").fetchall()
            migrate = any(column[1] == "name" and column[5] for column in columns)
            if migrate:
                connection.execute("ALTER TABLE runtime_skills RENAME TO runtime_skills_v1")
            connection.execute("""CREATE TABLE IF NOT EXISTS runtime_skills (
                tenant TEXT NOT NULL, name TEXT NOT NULL, id TEXT NOT NULL, body TEXT NOT NULL,
                version INTEGER NOT NULL, PRIMARY KEY(tenant,id))""")
            connection.execute("DROP INDEX IF EXISTS runtime_skill_slot")
            connection.execute("""CREATE UNIQUE INDEX runtime_skill_slot
                ON runtime_skills(tenant, name, json_extract(body, '$.status'))
                WHERE id NOT LIKE 'tenant-skill-draft-%'""")
            connection.execute("""CREATE TRIGGER IF NOT EXISTS runtime_skill_revision
                AFTER UPDATE OF body ON runtime_skills WHEN NEW.version = OLD.version
                BEGIN UPDATE runtime_skills SET version=version+1 WHERE rowid=NEW.rowid; END""")
            if migrate:
                connection.execute("""INSERT INTO runtime_skills(tenant,name,id,body,version)
                    SELECT tenant,name,id,body,version FROM runtime_skills_v1""")
                connection.execute("DROP TABLE runtime_skills_v1")

    @contextmanager
    def _transaction(self, *, write: bool = True):
        reject_local_path()
        with closing(sqlite3.connect(self.db_path)) as connection, connection:
            if write:
                connection.execute("BEGIN IMMEDIATE")
            yield connection

    @staticmethod
    def _decode(row: tuple) -> dict:
        body, version = row
        doc = json.loads(body)
        if doc["tenantId"] != team() or doc["ownerId"] != _partition(team()):
            raise ValueError("Invalid skill tenant")
        status = {"tenant_draft": "proposed", "tenant_active": "active"}[doc["status"]]
        return dict(doc, status=status, etag=f"{doc.get('approvedDraftId', doc['id'])}:{version}")

    def list_by_status(self, status: str) -> list[dict]:
        with self._transaction(write=False) as connection:
            rows = connection.execute("SELECT body,version FROM runtime_skills WHERE tenant=?", (team(),))
            return [doc for doc in map(self._decode, rows) if doc["status"] == status and _visible(doc)]

    def _rows(self, connection: sqlite3.Connection, name: str) -> list[dict]:
        rows = connection.execute("SELECT body,version FROM runtime_skills WHERE tenant=? AND name=?",
                                  (team(), name))
        return list(map(self._decode, rows))

    def propose(self, *, category: str, name: str, content: str, reason: str, base=None,
                review: bool = False) -> dict:
        draft = _draft(category, name, content, reason, base, review=review)
        with self._transaction() as connection:
            rows = self._rows(connection, name)
            _check_base(draft, rows)
            if any(row["status"] == "proposed" for row in rows):
                raise SkillConflict("Skill already exists")
            return self._insert_draft(connection, draft)

    def propose_private(self, *, category: str, name: str, content: str, reason: str, base=None,
                        review: bool = False) -> dict:
        draft = _draft(category, name, content, reason, base)
        with self._transaction() as connection:
            rows = self._rows(connection, name)
            _check_base(draft, rows)
            if any(row["status"] == "proposed" and not is_private_draft(row) for row in rows):
                raise SkillConflict("Skill already exists")
            return self._insert_draft(connection, _private_draft(draft, review=review))

    def _insert_draft(self, connection: sqlite3.Connection, draft: dict) -> dict:
        body = json.dumps(draft)
        try:
            connection.execute("INSERT INTO runtime_skills(tenant,name,id,body,version) VALUES(?,?,?,?,1)",
                               (team(), draft["name"], draft["id"], body))
        except sqlite3.IntegrityError:
            raise SkillConflict("Skill already exists") from None
        return self._decode((body, 1))

    def _mutate(self, action, category, name, proposal_id, etag):
        with self._transaction() as connection:
            rows = self._rows(connection, name)
            doc = _review(rows, category, name, proposal_id, etag, action)
            version = int(etag.rsplit(":", 1)[1])
            removed = connection.execute("DELETE FROM runtime_skills WHERE tenant=? AND id=? AND version=?",
                                         (team(), doc["id"], version))
            if removed.rowcount != 1:
                raise SkillConflict("Missing skill revision")
            if action == "share":
                return self._insert_draft(connection, _shared_draft(doc, rows))
            if action != "promote":
                return
            previous = next((row for row in rows if row["status"] == "active"), None)
            live = _live(doc, previous)
            if previous:
                changed = connection.execute(
                    "UPDATE runtime_skills SET body=?,version=version+1 WHERE tenant=? AND id=? AND version=?",
                    (json.dumps(live), team(), live["id"], int(previous["etag"].rsplit(":", 1)[1])))
                if changed.rowcount != 1:
                    raise SkillConflict("Live skill changed")
            else:
                count, = connection.execute(
                    "SELECT COUNT(*) FROM runtime_skills WHERE tenant=? "
                    "AND json_extract(body, '$.status')='tenant_active'", (team(),)
                ).fetchone()
                if count >= skill_catalog.MAX_TENANT_SKILLS:
                    raise SkillConflict(
                        f"Tenant skill capacity reached ({count} active, limit {skill_catalog.MAX_TENANT_SKILLS}); "
                        "retire a skill before approval")
                connection.execute("INSERT INTO runtime_skills(tenant,name,id,body,version) VALUES(?,?,?,?,?)",
                                   (team(), name, live["id"], json.dumps(live), version + 1))


def _proposal_id(value: object) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(
        r"proposal::[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", value))


def _normalize(doc: dict, tenant: str, partition: str, legacy: bool, *, untagged: bool = False) -> dict | None:
    name, category = doc.get("name"), doc.get("category")
    status = doc.get("status")
    if (doc.get("ownerId") != partition or not isinstance(name, str) or not isinstance(status, str)
            or not isinstance(category, str) or not valid_category(category)):
        return None
    if legacy:
        missing = untagged and "tenantId" not in doc
        update = (doc.get("status") == "proposed" and doc.get("action") == "update"
                  and doc.get("docType") == "tenant-skill-v1" and _proposal_id(doc.get("id"))
                  and doc.get("base_id") == f"{category}::{name}" and doc.get("tenantId") == tenant)
        if (not missing and doc.get("tenantId") != tenant) or (not update and doc.get("id") != f"{category}::{name}"):
            return None
    else:
        if doc.get("tenantId") != tenant or doc.get("docType") != "tenant-skill-v1":
            return None
        status = {"tenant_draft": "proposed", "tenant_active": "active"}.get(status)
        owner = doc.get("owner")
        if not isinstance(owner, str) or not owner.strip():
            return None
        draft_id = _tenant_doc_id("draft", category, name, owner)
        source = doc.get("approvedDraftId") if status == "active" else doc.get("id")
        if source != draft_id and not _proposal_id(source):
            return None
        if status == "active" and (doc.get("id") != _tenant_doc_id("active", category, name)
                                    or not _specific(doc.get("approvedEtag"))):
            return None
    if status not in ("proposed", "active") or not _specific(doc.get("_etag")):
        return None
    return dict(doc, tenantId=tenant, status=status, etag=doc["_etag"])


def _specific(value: object) -> bool:
    return isinstance(value, str) and value.strip() not in ("", "*")


def _matches_write(body: dict, operation: tuple) -> bool:
    if not _specific(body.get("_etag")):
        return False
    if operation[0] == "replace" and body["_etag"] == operation[2]["if_match_etag"]:
        return False
    expected = operation[1][-1]
    return (all(isinstance(key, str) and (key.startswith("_") or key in expected) for key in body)
            and all(key in body and type(body[key]) is type(value) and body[key] == value
                    for key, value in expected.items()))


def _confirmed_batch(results: object, operations: list[tuple]) -> dict | None:
    if not isinstance(results, list) or len(results) != len(operations):
        return None
    statuses = {"create": (201,), "replace": (200,), "delete": (204,), "upsert": (200, 201)}
    primary = None
    for result, operation in zip(results, operations):
        if (not isinstance(result, dict) or type(result.get("statusCode")) is not int
                or result["statusCode"] not in statuses[operation[0]]):
            return None
        body = result.get("resourceBody")
        if operation[0] == "delete":
            if body not in (None, {}):
                return None
            continue
        if (not isinstance(body, dict) or not _matches_write(body, operation)
                or result.get("eTag", body["_etag"]) != body["_etag"]):
            return None
        if primary is None:
            primary = body
    return primary


def _visible(doc: dict) -> bool:
    if not is_private_draft(doc):
        return True
    owner = owner_context.current_owner_id()
    return (owner_context.has_current_owner_context() and owner != "default" and doc.get("owner") == owner
            and doc.get("tenantId") == team()
            and doc["id"] == _tenant_doc_id("draft", doc["category"], doc["name"], owner))


class CosmosSkillStore(_SkillStore):
    def __init__(self, endpoint=None, database=None, container=None, credential=None):
        from utils.cached_clients import get_cosmos_container

        endpoint = (endpoint or os.getenv("COSMOS_ENDPOINT", "")).strip()
        if not endpoint:
            raise ValueError("COSMOS_ENDPOINT is required")
        database = database or os.getenv("COSMOS_DATABASE") or "haris"
        container = container or os.getenv("COSMOS_SKILLS_CONTAINER") or "skills"
        self._container = get_cosmos_container(endpoint, database, container, "/ownerId", credential=credential)
        self.db_path = f"cosmos://{endpoint.split('://')[-1].rstrip('/')}/{database}/{container}"

    def _records(self, *, status: str | None = None, name: str | None = None) -> list[dict]:
        tenant = team(cosmos=True)
        records = []
        for legacy, partition in ((False, _partition(tenant)), (True, SKILLS_OWNER)):
            stamped = legacy_tenant(tenant) if legacy else tenant
            untagged = legacy and tenant == partition == "default"
            scope = "c.tenantId = @tenant"
            if untagged:
                scope = f"({scope} OR NOT IS_DEFINED(c.tenantId))"
            query = f"SELECT * FROM c WHERE {scope}"
            params = [{"name": "@tenant", "value": stamped}]
            statuses = {"active": "tenant_active", "proposed": "tenant_draft"}
            if status:
                query += " AND c.status = @status"
                params.append({"name": "@status", "value": status if legacy else statuses[status]})
            else:
                query += (" AND c.status IN ('active','proposed')" if legacy
                          else " AND c.status IN ('tenant_active','tenant_draft')")
            if name is not None:
                query += " AND c.name = @name"
                params.append({"name": "@name", "value": name})
            try:
                rows = self._container.query_items(query=query, parameters=params, partition_key=partition)
                for raw in rows:
                    doc = (_normalize(raw, stamped, partition, legacy, untagged=untagged)
                           if isinstance(raw, dict) else None)
                    if doc is None:
                        logger.warning("Ignoring unverifiable skill record")
                    elif (not status or doc["status"] == status) and (name is None or doc["name"] == name):
                        records.append(doc)
            except Exception:
                raise PersistenceUnavailableError("Skill records unavailable") from None
        return records

    def list_by_status(self, status: str) -> list[dict]:
        return [doc for doc in self._records(status=status) if _visible(doc)]

    def exists(self, name: str) -> bool:
        return (any(skill.name == name for skill in skill_catalog.packaged_skills())
                or any(_visible(doc) for doc in self._records(name=name)))

    def _legacy_slots(self, tenant: str) -> set[str]:
        stamped = legacy_tenant(tenant)
        untagged = tenant == SKILLS_OWNER == "default"
        scope = "c.tenantId = @tenant"
        if untagged:
            scope = f"({scope} OR NOT IS_DEFINED(c.tenantId))"
        try:
            rows = self._container.query_items(
                query=f"SELECT c.tenantId, c.name, c.status FROM c WHERE {scope} "
                      "AND c.status IN ('active','proposed')",
                parameters=[{"name": "@tenant", "value": stamped}], partition_key=SKILLS_OWNER,
            )
            names = {row["name"] for row in rows if row.get("status") in ("active", "proposed")
                     and row.get("tenantId", "default" if untagged else None) == stamped}
        except Exception:
            raise PersistenceUnavailableError("Legacy skill reservations unavailable") from None
        if not all(isinstance(name, str) and name.strip() for name in names):
            raise PersistenceUnavailableError("Invalid legacy skill reservation")
        return names

    def _capacity(self, tenant: str, delta: int) -> tuple[dict | None, int, set[str]]:
        partition = _partition(tenant)
        try:
            current = self._container.read_item(item=_COUNTER_ID, partition_key=partition)
        except Exception as exc:
            if getattr(exc, "status_code", None) != 404:
                raise PersistenceUnavailableError("Skill counter unavailable") from None
            current = None
        else:
            if (not isinstance(current, dict) or not _specific(current.get("_etag"))
                    or current.get("id") != _COUNTER_ID or current.get("docType") != _COUNTER_ID
                    or current.get("ownerId") != partition or current.get("tenantId") != tenant
                    or current.get("state") not in ("ready", "initializing")):
                raise PersistenceUnavailableError("Invalid skill counter")

        try:
            active, = self._container.query_items(
                query="SELECT VALUE COUNT(1) FROM c WHERE c.tenantId = @tenant "
                      "AND c.status = 'tenant_active' AND c.docType = 'tenant-skill-v1'",
                parameters=[{"name": "@tenant", "value": tenant}], partition_key=partition,
            )
        except Exception:
            raise PersistenceUnavailableError("Skill count unavailable") from None
        if type(active) is not int or active < 0 or active + delta < 0:
            raise PersistenceUnavailableError("Invalid skill count")
        reserved = self._legacy_slots(tenant)
        if current and current["state"] == "ready":
            count = current.get("count")
            prior = current.get("legacyReserved", 0)
            if type(count) is not int or type(prior) is not int or not 0 <= prior <= count:
                raise PersistenceUnavailableError("Invalid skill count")
            old_colocated = "legacyReserved" not in current and partition == SKILLS_OWNER
            if delta >= 0 and not old_colocated and count - prior != active:
                raise SkillConflict("Tenant skill capacity counter differs from storage; reconcile before approval")
        total = active + delta + len(reserved)
        if delta >= 0 and total > skill_catalog.MAX_TENANT_SKILLS:
            raise SkillConflict(
                f"Tenant skill capacity exceeded ({active} active, {len(reserved)} legacy slots reserved, "
                f"limit {skill_catalog.MAX_TENANT_SKILLS}); retire skills or reject legacy proposals first")
        return current, total, reserved

    def _counter_change(self, tenant: str, partition: str, delta: int) -> tuple:
        if partition != _partition(tenant):
            raise SkillConflict("Skill capacity requires a tenant partition")
        current, total, reserved = self._capacity(tenant, delta)
        body = dict(id=_COUNTER_ID, docType=_COUNTER_ID, ownerId=partition, tenantId=tenant,
                    state="ready", count=total, legacyReserved=len(reserved), operationId=uuid4().hex)
        if current is None:
            return "create", (body,)
        return "replace", (_COUNTER_ID, body), {"if_match_etag": current["_etag"]}

    def _batch(self, partition: str, operations: list[tuple], *, delta: int = 0) -> dict:
        from azure.cosmos.exceptions import CosmosBatchOperationError

        tenant = team(cosmos=True)
        counted = delta != 0
        if not counted and all(op[0] == "delete" for op in operations):
            _, (removed_id,), condition = operations[0]
            receipt = dict(id=_tenant_doc_id("removal", "", tenant), docType="tenant-skill-removal-v1",
                           tenantId=tenant, ownerId=partition, operationId=uuid4().hex,
                           removedId=removed_id, removedEtag=condition["if_match_etag"])
            operations = [*operations, ("upsert", (receipt,))]
        for _ in range(8):
            batch = [*operations, self._counter_change(tenant, partition, delta)] if counted else operations
            request = [(kind, args, options[0].copy()) if options else (kind, args)
                       for kind, args, *options in batch]
            try:
                results = self._container.execute_item_batch(
                    batch_operations=request, partition_key=partition, retry_write=0)
            except Exception as exc:
                status = getattr(exc, "status_code", None)
                if (counted and isinstance(exc, CosmosBatchOperationError)
                        and exc.error_index == len(operations)
                        and status == (409 if batch[-1][0] == "create" else 412)):
                    continue
                if isinstance(exc, CosmosBatchOperationError) and status in (404, 409, 412):
                    raise SkillConflict("Skill changed or already exists") from None
                if status in (400, 401, 403, 413, 429):
                    raise PersistenceUnavailableError("Skill transaction rejected by storage") from None
            else:
                confirmed = _confirmed_batch(results, batch)
                if confirmed is not None:
                    return confirmed
            break
        else:
            raise PersistenceUnavailableError("Skill counter contention")

        operation = next(op for op in batch if op[0] != "delete")
        expected = operation[1][-1]
        try:
            stored = self._container.read_item(item=expected["id"], partition_key=partition)
        except Exception:
            stored = None
        if isinstance(stored, dict) and expected.get("operationId") and _matches_write(stored, operation):
            return stored
        skill_catalog.invalidate(tenant)
        raise SkillOutcomeUnknown() from None

    def update_base(self, name: str) -> dict:
        return _base(name, self._records(status="active", name=name))

    @staticmethod
    def _claim_id(doc: dict) -> str:
        if doc["status"] != "active" and doc.get("base_id"):
            return _tenant_doc_id("pending", doc["category"], team() + ":" + doc["name"])
        return _tenant_doc_id("claim", doc["category"], doc["name"])

    def propose(self, *, category: str, name: str, content: str, reason: str, base=None,
                review: bool = False) -> dict:
        draft = _draft(category, name, content, reason, base, review=review)
        rows = self._records(name=name)
        _check_base(draft, rows)
        if any(row["status"] == "proposed" for row in rows):
            raise SkillConflict("Skill already exists")
        return self._create_draft(draft, [])

    def propose_private(self, *, category: str, name: str, content: str, reason: str, base=None,
                        review: bool = False) -> dict:
        draft = _draft(category, name, content, reason, base)
        rows = self._records(name=name)
        _check_base(draft, rows)
        if any(row["status"] == "proposed" and not is_private_draft(row) for row in rows):
            raise SkillConflict("Skill already exists")
        draft = _private_draft(draft, review=review)
        if draft["ownerId"] != _partition(team(cosmos=True)):
            raise SkillConflict("Migrate the legacy skill to the tenant partition before proposing an update")
        draft["operationId"] = uuid4().hex
        created = self._batch(draft["ownerId"], [("create", (draft,))])
        return dict(draft, status="proposed", etag=created["_etag"])

    def _create_draft(self, draft: dict, operations: list) -> dict:
        if draft["ownerId"] != _partition(team(cosmos=True)):
            raise SkillConflict("Migrate the legacy skill to the tenant partition before proposing an update")
        if draft.get("base_id") == f"{draft['category']}::{draft['name']}":
            draft["status"] = "proposed"
        draft["operationId"] = uuid4().hex
        claim = dict(id=self._claim_id(draft), ownerId=draft["ownerId"],
                     tenantId=team(), proposal_id=draft["id"])
        operations.extend([("create", (draft,)), ("create", (claim,))])
        created = self._batch(draft["ownerId"], operations)
        return dict(draft, status="proposed", etag=created["_etag"])

    def _mutate(self, action, category, name, proposal_id, etag):
        rows = self._records(name=name)
        doc = _review(rows, category, name, proposal_id, etag, action)
        partition = doc["ownerId"]
        condition = {"if_match_etag": etag}
        legacy = doc["id"] == f"{category}::{name}" or doc.get("base_id") == f"{category}::{name}"
        delta = -1 if action == "retire" and not legacy else 0
        operations: list[tuple] = [("delete", (doc["id"],), condition)]
        if action == "share":
            return self._create_draft(_shared_draft(doc, rows), operations)
        if action == "promote":
            if any(other is not doc and other["status"] == "proposed" and
                   (legacy or other["ownerId"] == SKILLS_OWNER) for other in rows):
                raise SkillConflict("Resolve duplicate skill names before approval")
            previous = next((row for row in rows if row["status"] == "active"), None)
            live = _live(doc, previous, legacy=legacy)
            live["operationId"] = uuid4().hex
            if previous:
                operations.append(("replace", (previous["id"], live), {"if_match_etag": previous["etag"]}))
            elif legacy:
                _, _, reserved = self._capacity(team(cosmos=True), 0)
                if name not in reserved:
                    raise SkillConflict("Legacy skill capacity reservation missing")
                self._batch(partition, [("replace", (doc["id"], live), condition)])
                return
            else:
                delta = 1
                operations.append(("create", (live,)))
        source = doc["id"]
        if action == "retire":
            source = None if legacy else doc.get("claimProposalId", doc.get("approvedDraftId"))
        if _proposal_id(source):
            claim_id = self._claim_id(doc)
            try:
                claim = self._container.read_item(item=claim_id, partition_key=partition)
            except Exception as exc:
                if getattr(exc, "status_code", None) == 404:
                    raise SkillConflict("Skill reservation missing") from None
                raise PersistenceUnavailableError("Skill reservation unavailable") from None
            if not isinstance(claim, dict):
                raise PersistenceUnavailableError("Invalid skill reservation")
            if (claim.get("id") != claim_id or claim.get("tenantId") != team() or claim.get("ownerId") != partition
                    or claim.get("proposal_id") != source or not _specific(claim.get("_etag"))):
                raise SkillConflict("Skill name reservation changed")
            claim_condition = {"if_match_etag": claim["_etag"]}
            if action == "promote" and not doc.get("base_id"):
                reservation = {key: claim[key] for key in ("id", "ownerId", "tenantId", "proposal_id")}
                operations.append(("replace", (claim_id, reservation), claim_condition))
            else:
                operations.append(("delete", (claim_id,), claim_condition))
        self._batch(partition, operations, delta=delta)


_store = None
_store_lock = threading.Lock()


def get_skill_store():
    global _store
    backend = select_backend("SKILLS_BACKEND")
    with _store_lock:
        if _store is None:
            try:
                if backend in COSMOS_ALIASES:
                    store = CosmosSkillStore()
                elif backend == "sqlite":
                    store = SQLiteSkillStore()
                else:
                    raise ValueError("Unknown skill backend")
            except Exception:
                if strict_persistence() or backend not in COSMOS_ALIASES:
                    raise PersistenceUnavailableError("Required skill persistence unavailable") from None
                logger.warning("Cosmos unavailable at initialization; using development SQLite")
                store = SQLiteSkillStore()
            _store = require_cosmos_store(store, "SKILLS_BACKEND")
        return require_cosmos_store(_store, "SKILLS_BACKEND")
