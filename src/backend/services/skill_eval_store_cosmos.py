"""Owner-scoped load history and atomic, anonymous team counters."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
from datetime import UTC, datetime


class CosmosSkillEvalStore:
    backend_name = "cosmos"

    def __init__(self, endpoint: str | None = None, database: str | None = None,
                 container: str | None = None, credential=None):
        self._endpoint = (endpoint or os.environ.get("COSMOS_ENDPOINT", "")).strip()
        if not self._endpoint:
            raise ValueError("COSMOS_ENDPOINT is required for the Cosmos skill-eval backend")
        self._database_id = (database or os.environ.get("COSMOS_DATABASE") or "haris").strip()
        self._container_id = (container or os.environ.get("COSMOS_SKILL_EVAL_CONTAINER") or "skilleval").strip()
        from utils.cached_clients import get_cosmos_client, get_cosmos_container
        self._client = get_cosmos_client(self._endpoint, credential=credential)
        self._container = get_cosmos_container(
            self._endpoint, self._database_id, self._container_id, "/ownerId", credential=credential
        )

    @property
    def db_path(self) -> str:
        host = self._endpoint.split("://", 1)[-1].rstrip("/")
        return f"cosmos://{host}/{self._database_id}/{self._container_id}"

    @staticmethod
    def _item_id(tenant_id: str, session_id: str, skill_name: str) -> str:
        raw = json.dumps((tenant_id, session_id, skill_name), separators=(",", ":")).encode("utf-8")
        return f"load:{hashlib.sha256(raw).hexdigest()}"

    @staticmethod
    def _owner_context() -> tuple[str, str]:
        from services.skill_eval import load_scope
        return load_scope(cosmos=True)

    def record_load(self, session_id: str, skill_name: str) -> str:
        owner_id, tenant_id = self._owner_context()
        now = datetime.now(UTC).isoformat()
        doc = {"id": self._item_id(tenant_id, session_id, skill_name), "type": "skill_load",
               "ownerId": owner_id, "tenantId": tenant_id,
               "session_id": session_id, "skill_name": skill_name, "loaded_at": now}
        try:
            self._container.create_item(body=doc)
        except Exception as exc:
            if getattr(exc, "status_code", None) != 409:
                raise
            existing = self._read(owner_id, doc["id"])
            if not existing or any(existing.get(field) != doc[field] for field in (
                    "ownerId", "tenantId", "type", "session_id", "skill_name")):
                raise ValueError("Conflicting private load") from None
            try:
                self._container.patch_item(
                    item=doc["id"], partition_key=owner_id,
                    patch_operations=[{"op": "set", "path": "/loaded_at", "value": now}],
                    filter_predicate=f"FROM c WHERE c.loaded_at < '{now}'",
                )
            except Exception as conflict:
                if getattr(conflict, "status_code", None) != 412:
                    raise
        return now

    def _read(self, team: str, identity: str) -> dict | None:
        try:
            doc: dict = self._container.read_item(item=identity, partition_key=team)
            return doc
        except Exception as exc:
            if getattr(exc, "status_code", None) != 404:
                raise
            return None

    def metric_key(self, team: str) -> bytes:
        partition = "skilleval-internal-" + hashlib.sha256(team.encode()).hexdigest()
        identity = "metric-key:v1"
        try:
            doc = self._read(partition, identity)
            if doc is None:
                doc = {"id": identity, "ownerId": partition, "type": "metric_key",
                       "material": secrets.token_hex(32)}
                try:
                    self._container.create_item(body=doc)
                except Exception as exc:
                    if getattr(exc, "status_code", None) != 409:
                        raise
                    doc = self._read(partition, identity)
            if (doc and doc.get("type") == "metric_key" and doc.get("ownerId") == partition
                    and doc.get("id") == identity and len(doc["material"]) == 64):
                return bytes.fromhex(doc["material"])
        except Exception:
            pass
        raise RuntimeError("Metric key unavailable") from None

    def update_counter(self, team: str, skill_name: str, marker_id: str, *,
                       loaded_at: str | None = None, rating: str | None = None,
                       version: int = 0) -> None:
        counter_id = "counter:" + hashlib.sha256(skill_name.encode()).hexdigest()
        for attempt in range(8):
            previous = self._read(team, marker_id)
            if rating and previous and previous["version"] >= version:
                return
            marker: dict = {"id": marker_id, "ownerId": team, "type": "skill_marker"}
            if rating:
                marker.update(rating=rating, version=version)
            operations: list[tuple] = []
            if not previous:
                operations.append(("create", (marker,)))
            elif rating:
                operations.append(("replace", (marker_id, marker), {"if_match_etag": previous["_etag"]}))

            old = (previous or {}).get("rating")
            delta = {"chats": int(bool(loaded_at) and not previous),
                     "up": (rating == "up") - (old == "up"),
                     "down": (rating == "down") - (old == "down")}
            counter = self._read(team, counter_id)
            if counter is None:
                doc = {"id": counter_id, "ownerId": team, "type": "skill_counter",
                       "skill_name": skill_name, "last_used": loaded_at, **delta}
                operations.append(("create", (doc,)))
            else:
                patch = [{"op": "incr", "path": f"/{key}", "value": value}
                         for key, value in delta.items() if value]
                conditions = {}
                if loaded_at and loaded_at > (counter.get("last_used") or ""):
                    patch.append({"op": "set", "path": "/last_used", "value": loaded_at})
                    conditions["if_match_etag"] = counter["_etag"]
                if patch:
                    operations.append(("patch", (counter_id, patch), conditions))
            if not operations:
                return
            try:
                self._container.execute_item_batch(batch_operations=operations, partition_key=team,
                                                   retry_write=0)
                return
            except Exception as exc:
                if getattr(exc, "status_code", None) not in (409, 412) or attempt == 7:
                    raise

    def record_check(self, doc: dict) -> None:
        self._container.upsert_item(body=doc)

    def _load_page(self, scope: tuple[str, str], cursor: tuple[str, ...],
                   limit: int) -> tuple[list[tuple], tuple[str, ...]]:
        owner, tenant = scope
        after = cursor[0] if cursor else ""
        items = self._container.query_items(
            query=("SELECT TOP @limit c.id, c.ownerId, c.tenantId, c.session_id, c.skill_name, "
                   "c.loaded_at, c.status FROM c WHERE c.type = @type AND c.tenantId = @tenant_id "
                   "AND c.id > @after ORDER BY c.id"),
            parameters=[{"name": "@type", "value": "skill_load"}, {"name": "@tenant_id", "value": tenant},
                        {"name": "@after", "value": after}, {"name": "@limit", "value": limit}],
            partition_key=owner,
        )
        rows = []
        following: tuple[str, ...] = ()
        for item in items:
            following = (item["id"],)
            if (item.get("ownerId") == owner and item.get("tenantId") == tenant
                    and self._successful_load(item)):
                rows.append((item.get("session_id"), item.get("skill_name"), item.get("loaded_at")))
        return rows, following

    @staticmethod
    def _successful_load(item: dict) -> bool:
        return "status" not in item or item["status"] in ("loaded", "success", "succeeded")

    def get_loaded_skills(self, session_id: str) -> list[str]:
        from services.skill_eval import load_tenants

        try:
            owner_id, tenant_id = self._owner_context()
        except PermissionError:
            return []
        loads: dict[str, str] = {}
        for tenant in load_tenants((owner_id, tenant_id)):
            tenant_filter = "c.tenantId = @tenant_id"
            if owner_id == tenant == "default":
                tenant_filter = f"({tenant_filter} OR NOT IS_DEFINED(c.tenantId) OR IS_NULL(c.tenantId) OR c.tenantId = '')"
            query = ("SELECT c.skill_name, c.loaded_at, c.status FROM c "
                     f"WHERE c.type = @type AND {tenant_filter} AND c.session_id = @session_id")
            parameters = [{"name": "@type", "value": "skill_load"},
                          {"name": "@session_id", "value": session_id},
                          {"name": "@tenant_id", "value": tenant}]
            items = self._container.query_items(
                query=query,
                parameters=parameters,
                partition_key=owner_id,
            )
            for item in items:
                if not self._successful_load(item):
                    continue
                key = item["skill_name"]
                timestamp = item["loaded_at"]
                if key not in loads or timestamp > loads[key]:
                    loads[key] = timestamp
        return sorted(loads, key=lambda skill: (loads[skill], skill))

    def record_grade(self, session_id: str, skill_name: str, grade: str,
                     reasoning: str = "", source: str = "manual") -> None:
        from services.skill_eval import evaluation_identity

        owner, tenant = evaluation_identity(cosmos=True)
        if skill_name not in self.get_loaded_skills(session_id):
            raise ValueError("Skill was not loaded in this session")
        raw = json.dumps(["grade", owner, tenant, session_id, skill_name],
                         ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        doc = {"id": "grade:" + hashlib.sha256(raw).hexdigest(), "type": "skill_grade",
               "schemaVersion": 2, "ownerId": owner, "tenantId": tenant,
               "session_id": session_id, "skill_name": skill_name, "grade": grade,
               "reasoning": reasoning, "graded_at": datetime.now(UTC).isoformat(),
               "grade_source": source}
        self._write_personal_document(doc, ("session_id", "skill_name"))

    def record_outcome(self, session_id: str, success_signal: float,
                       transcript_len: int, error_count: int) -> None:
        from services.skill_eval import evaluation_identity

        owner, tenant = evaluation_identity(cosmos=True)
        raw = json.dumps(["outcome", owner, tenant, session_id],
                         ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        doc = {"id": "outcome:" + hashlib.sha256(raw).hexdigest(), "type": "session_outcome",
               "schemaVersion": 2, "ownerId": owner, "tenantId": tenant,
               "session_id": session_id, "success_signal": success_signal,
               "finished_at": datetime.now(UTC).isoformat(), "transcript_len": transcript_len,
               "error_count": error_count}
        self._write_personal_document(doc, ("session_id",))

    def _write_personal_document(self, doc: dict, identity_fields: tuple[str, ...]) -> None:
        owner = doc["ownerId"]
        try:
            self._container.create_item(body=doc)
            return
        except Exception as exc:
            if getattr(exc, "status_code", None) != 409:
                raise
        existing = self._container.read_item(item=doc["id"], partition_key=owner)
        if any(existing.get(field) != doc[field] for field in
               ("id", "type", "schemaVersion", "ownerId", "tenantId", *identity_fields)):
            raise PermissionError("Evaluation document identity mismatch")
        etag = existing.get("_etag")
        if not isinstance(etag, str) or not etag.strip() or etag.strip() == "*":
            raise ValueError("Evaluation document has no valid ETag")
        from azure.core import MatchConditions

        self._container.replace_item(item=doc["id"], body=doc, etag=etag,
                                     match_condition=MatchConditions.IfNotModified)

    def get_recent_grades(self, skill_name: str, limit: int = 20) -> list[dict]:
        from services.skill_eval import evaluation_identity

        if not 1 <= limit <= 100:
            raise ValueError("Grade limit must be between 1 and 100")
        owner, tenant = evaluation_identity(cosmos=True)
        return list(self._container.query_items(
            query=("SELECT c.session_id,c.grade,c.reasoning,c.graded_at,c.grade_source "
                   "FROM c WHERE c.type=@type AND c.skill_name=@skill_name "
                   "AND c.tenantId=@tenant AND c.schemaVersion=2 "
                   "ORDER BY c.graded_at DESC OFFSET 0 LIMIT @limit"),
            parameters=[{"name": "@type", "value": "skill_grade"},
                        {"name": "@skill_name", "value": skill_name},
                        {"name": "@tenant", "value": tenant},
                        {"name": "@limit", "value": limit}],
            partition_key=owner,
        ))

    def get_personal_history(self, tenants: tuple[str, ...], grade_tenant: str) -> tuple[list[tuple], list[tuple]]:
        from services.skill_eval import PERSONAL_HISTORY_LIMIT, evaluation_identity, load_scope, load_tenants

        owner, actual_grade_tenant = evaluation_identity(cosmos=True)
        if grade_tenant != actual_grade_tenant or tenants != load_tenants(load_scope(cosmos=True)):
            raise PermissionError("Evaluation scope mismatch")
        loads = []
        for tenant in tenants:
            items = list(self._container.query_items(
                query=(f"SELECT TOP {PERSONAL_HISTORY_LIMIT + 1} c.session_id,c.skill_name,c.loaded_at,c.status "
                       "FROM c WHERE c.type=@type AND c.tenantId=@tenant"),
                parameters=[{"name": "@type", "value": "skill_load"}, {"name": "@tenant", "value": tenant}],
                partition_key=owner,
            ))
            if len(items) > PERSONAL_HISTORY_LIMIT:
                raise ValueError("Personal evaluation history exceeds the supported limit")
            loads.extend((item["session_id"], item["skill_name"], item["loaded_at"])
                         for item in items if self._successful_load(item))
            if len(loads) > PERSONAL_HISTORY_LIMIT:
                raise ValueError("Personal evaluation history exceeds the supported limit")
        items = self._container.query_items(
            query=(f"SELECT TOP {PERSONAL_HISTORY_LIMIT + 1} c.skill_name,c.grade,c.graded_at FROM c "
                   "WHERE c.type=@type AND c.tenantId=@tenant AND c.schemaVersion=2"),
            parameters=[{"name": "@type", "value": "skill_grade"},
                        {"name": "@tenant", "value": grade_tenant}],
            partition_key=owner,
        )
        grades = [(item["skill_name"], item["grade"], item["graded_at"]) for item in items]
        return loads, grades

    def recent_checks(self, team: str, skill_name: str, version_hash: str) -> list[tuple[str, str, str]]:
        from services.skill_eval import CHECK_RULES

        rows = self._container.query_items(
            query=("SELECT TOP 10 c.result, c.reason, c.checked_at FROM c WHERE c.type = @type "
                   "AND c.skill_name = @skill AND c.version_hash = @version AND c.rules = @rules "
                   "AND c.result IN ('followed', 'problem', 'not_needed') ORDER BY c.checked_at DESC"),
            parameters=[{"name": "@type", "value": "skill_check"}, {"name": "@skill", "value": skill_name},
                        {"name": "@version", "value": version_hash}, {"name": "@rules", "value": CHECK_RULES}],
            partition_key=team,
        )
        return [(row["result"], row["reason"], row["checked_at"]) for row in rows]

    def get_metrics(self, team: str) -> tuple[list[dict], list[dict]]:
        from services.skill_eval import CHECK_RULES

        counters = self._container.query_items(
            query="SELECT c.skill_name, c.chats, c.up, c.down, c.last_used FROM c WHERE c.type = @type",
            parameters=[{"name": "@type", "value": "skill_counter"}], partition_key=team,
        )
        checks = self._container.query_items(
            query=("SELECT c.skill_name, c.version_hash, c.result, COUNT(1) AS total FROM c "
                   "WHERE c.type = @type AND c.rules = @rules "
                   "AND c.result IN ('followed', 'problem', 'not_needed') "
                   "GROUP BY c.skill_name, c.version_hash, c.result"),
            parameters=[{"name": "@type", "value": "skill_check"}, {"name": "@rules", "value": CHECK_RULES}],
            partition_key=team,
        )
        return list(counters), list(checks)
