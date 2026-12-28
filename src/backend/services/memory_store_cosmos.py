"""
Cosmos DB backend for the durable agent + user memory store.

Drop-in alternative to the default SQLite backend (``services.memory_store``).
Selected at runtime via ``MEMORY_BACKEND=cosmos``. Implements the same public
surface as ``SQLiteMemoryStore`` by subclassing ``_BaseMemoryStore``, so the
agent, memory tool, and REST routes need no changes.

Why Cosmos:
  - Durable across container restarts / redeploys (SQLite on /tmp is ephemeral).
  - Safe for multiple Container Apps replicas (no SMB file-locking issues that
    plague SQLite on Azure Files).
  - Multi-tenant ready (partition key carries the scope today; extend to
    ``tenant:scope`` later without touching callers).
  - Serverless tier keeps cost ~cents/month for this low-volume workload, and
    native vector indexing is available later if memory outgrows prompt
    injection — all in one resource (no separate AI Search spend).

Auth:
  AAD / managed identity only (no keys). Reuses ``get_azure_credential()`` so
  it works with the user-assigned MI in Azure and AzureCliCredential locally.
  The identity needs the Cosmos DB **data-plane** role "Cosmos DB Built-in Data
  Contributor" (assigned in Bicep) — control-plane RBAC is not sufficient.

Configuration (env):
  MEMORY_BACKEND=cosmos        - select this backend
  COSMOS_ENDPOINT              - e.g. https://<acct>.documents.azure.com:443/
  COSMOS_DATABASE              - database id (default: "haris")
  COSMOS_MEMORY_CONTAINER      - container id (default: "memory")

Document shape (one per fact):
  {
    "id":         "<uuid hex>",        # partition-unique
    "scope":      "agent" | "user",    # partition key
    "content":    "<the note>",
    "created_at": "<iso8601 utc>",
    "updated_at": "<iso8601 utc>"
  }
"""

from __future__ import annotations

import logging
import os
import uuid
from datetime import UTC, datetime, timezone
from typing import Dict, List, Optional

from services.memory_store import (
    KIND_FACT,
    SCOPE_AGENT,
    SCOPE_USER,
    VALID_KINDS,
    VALID_SCOPES,
    ForgetTarget,
    MemoryEntry,
    _BaseMemoryStore,
    _is_disabled,
    _max_chars_for,
    invalidate_memory_cache,
)
from services.store_identity import (
    COSMOS_TENANT_FILTER, belongs_to_current_identity, store_identity, tenant_parameter,
)

logger = logging.getLogger(__name__)


DEFAULT_DATABASE = "haris"
DEFAULT_CONTAINER = "memory"
PARTITION_KEY_PATH = "/ownerId"


class CosmosMemoryStore(_BaseMemoryStore):
    """Agent + user memory backed by Azure Cosmos DB (SQL/core API).

    Mirrors ``SQLiteMemoryStore`` semantics:
      - ``list_entries`` returns entries newest-first (by created_at).
      - ``replace`` / ``remove`` match the newest entry whose content contains
        the given substring (case-insensitive), like the SQLite ``LIKE`` query.
      - ``reset`` wipes a scope and returns the count deleted.
      - All public methods are no-ops when ``MEMORY_STORE_DISABLE`` is set.
    """

    def __init__(
        self,
        endpoint: Optional[str] = None,
        database: Optional[str] = None,
        container: Optional[str] = None,
        credential=None,
    ) -> None:
        self._endpoint = (endpoint or os.environ.get("COSMOS_ENDPOINT", "")).strip()
        if not self._endpoint:
            raise ValueError("COSMOS_ENDPOINT is required for the Cosmos memory backend")
        self._database_id = (database or os.environ.get("COSMOS_DATABASE") or DEFAULT_DATABASE).strip()
        self._container_id = (
            container or os.environ.get("COSMOS_MEMORY_CONTAINER") or DEFAULT_CONTAINER
        ).strip()

        # Lazy, defensive imports so a misconfigured deploy fails in _build_store
        # (which falls back to SQLite) rather than at module import time.
        from utils.cached_clients import get_cosmos_client, get_cosmos_container

        # Reuse the shared singleton CosmosClient (one per account, app-wide) so
        # the memory / MCP / session stores don't each open their own connection
        # pool. AAD/managed-identity auth is handled inside get_cosmos_client.
        self._client = get_cosmos_client(self._endpoint, credential=credential)
        # Database/container are provisioned by Bicep in Azure; get_cosmos_container
        # skips the control-plane create calls there and only creates-if-missing
        # for local/emulator runs.
        self._container = get_cosmos_container(
            self._endpoint,
            self._database_id,
            self._container_id,
            PARTITION_KEY_PATH,
            credential=credential,
        )

    # ---- Introspection (used by /health) ----

    @property
    def db_path(self) -> str:  # type: ignore[override]
        host = self._endpoint.split("://", 1)[-1].rstrip("/")
        return f"cosmos://{host}/{self._database_id}/{self._container_id}"

    # ---- Storage primitives ----

    def list_entries(self, scope: str, *, strict: bool = False) -> List[MemoryEntry]:
        if _is_disabled() or scope not in VALID_SCOPES:
            return []
        try:
            from services.owner_context import current_owner_id
            items = self._container.query_items(
                query=(
                    "SELECT c.id, c.scope, c.content, c.created_at, c.updated_at, "
                    "c.kind, c.verified_at, c.source_url "
                    # scope leads the ORDER BY so the (scope, created_at) composite
                    # index is used (Cosmos skips it if the filtered field isn't first).
                    "FROM c WHERE c.scope = @scope AND " + COSMOS_TENANT_FILTER + " ORDER BY c.scope, c.created_at DESC"
                ),
                parameters=[{"name": "@scope", "value": scope}, tenant_parameter()],
                partition_key=current_owner_id(),
            )
            return [
                MemoryEntry(
                    id=it.get("id"),
                    scope=it.get("scope", scope),
                    content=it.get("content", ""),
                    created_at=it.get("created_at", ""),
                    updated_at=it.get("updated_at", ""),
                    kind=it.get("kind") or KIND_FACT,
                    verified_at=it.get("verified_at"),
                    source_url=it.get("source_url"),
                )
                for it in items
            ]
        except Exception as exc:
            if strict:
                raise
            logger.warning("cosmos memory.list_entries(%s) failed: %s", scope, type(exc).__name__)
            return []

    def add(
        self,
        scope: str,
        content: str,
        *,
        kind: str = KIND_FACT,
        verified_at: Optional[str] = None,
        source_url: Optional[str] = None,
    ) -> Optional[MemoryEntry]:
        if _is_disabled():
            return None
        if scope not in VALID_SCOPES:
            raise ValueError(f"scope must be one of {sorted(VALID_SCOPES)}, got {scope!r}")
        content = (content or "").strip()
        if not content:
            return None
        if kind not in VALID_KINDS:
            kind = KIND_FACT
        from services.owner_context import current_owner_id, current_tenant_id
        now = datetime.now(timezone.utc).isoformat()
        doc = {
            "id": uuid.uuid4().hex,
            "ownerId": current_owner_id(),
            "tenantId": current_tenant_id(),
            "scope": scope,
            "content": content,
            "created_at": now,
            "updated_at": now,
            "kind": kind,
            "verified_at": verified_at,
            "source_url": source_url,
        }
        try:
            self._container.create_item(body=doc)
            invalidate_memory_cache()
            return MemoryEntry(
                id=doc["id"],
                scope=scope,
                content=content,
                created_at=now,
                updated_at=now,
                kind=kind,
                verified_at=verified_at,
                source_url=source_url,
            )
        except Exception as exc:
            logger.warning("cosmos memory.add failed: %s", type(exc).__name__)
            return None

    def _find_doc_containing(self, scope: str, old_text: str) -> Optional[dict]:
        """Newest doc in scope whose content contains old_text (case-insensitive)."""
        old_lower = old_text.lower()
        try:
            from services.owner_context import current_owner_id
            items = self._container.query_items(
                query=(
                    "SELECT * FROM c WHERE c.scope = @scope "
                    "AND " + COSMOS_TENANT_FILTER + " AND CONTAINS(LOWER(c.content), @needle) "
                    # scope leads the ORDER BY so the (scope, created_at) composite
                    # index is used (Cosmos skips it if the filtered field isn't first).
                    "ORDER BY c.scope, c.created_at DESC OFFSET 0 LIMIT 1"
                ),
                parameters=[
                    {"name": "@scope", "value": scope},
                    {"name": "@needle", "value": old_lower},
                    tenant_parameter(),
                ],
                partition_key=current_owner_id(),
            )
            for it in items:
                return it
        except Exception as exc:
            logger.warning("cosmos memory query (replace/remove) failed: %s", type(exc).__name__)
        return None

    def replace(
        self,
        scope: str,
        old_text: str,
        new_content: str,
        *,
        kind: Optional[str] = None,
        verified_at: Optional[str] = None,
        source_url: Optional[str] = None,
    ) -> Optional[MemoryEntry]:
        if _is_disabled():
            return None
        if scope not in VALID_SCOPES:
            raise ValueError(f"scope must be one of {sorted(VALID_SCOPES)}, got {scope!r}")
        old_text = (old_text or "").strip()
        new_content = (new_content or "").strip()
        if not old_text or not new_content:
            return None
        doc = self._find_doc_containing(scope, old_text)
        if not doc:
            return None
        now = datetime.now(timezone.utc).isoformat()
        doc["content"] = new_content
        doc["updated_at"] = now
        # Preserve existing metadata unless explicitly overridden.
        if kind is not None:
            doc["kind"] = kind if kind in VALID_KINDS else KIND_FACT
        elif not doc.get("kind"):
            doc["kind"] = KIND_FACT
        if verified_at is not None:
            doc["verified_at"] = verified_at
        if source_url is not None:
            doc["source_url"] = source_url
        try:
            self._container.replace_item(item=doc["id"], body=doc)
            invalidate_memory_cache()
            return MemoryEntry(
                id=doc["id"],
                scope=scope,
                content=new_content,
                created_at=doc.get("created_at", now),
                updated_at=now,
                kind=doc.get("kind") or KIND_FACT,
                verified_at=doc.get("verified_at"),
                source_url=doc.get("source_url"),
            )
        except Exception as exc:
            logger.warning("cosmos memory.replace failed: %s", type(exc).__name__)
            return None

    def forget_target(self, note: str) -> ForgetTarget | None:
        if _is_disabled() or not note.strip():
            return None
        identity = store_identity()
        matches = list(self._container.query_items(
            query=(
                "SELECT TOP 2 c.id, c.ownerId, c.tenantId, c.scope, c.content, c._etag "
                "FROM c WHERE c.content = @note AND c.scope IN ('user', 'agent') AND "
                + COSMOS_TENANT_FILTER
            ),
            parameters=[{"name": "@note", "value": note}, tenant_parameter()],
            partition_key=identity[0],
        ))
        if len(matches) != 1:
            return None
        doc = matches[0]
        if (not belongs_to_current_identity(doc) or doc.get("scope") not in VALID_SCOPES
                or doc.get("content") != note or not doc.get("id") or not doc.get("_etag")):
            return None
        return ForgetTarget(identity, doc["scope"], doc["id"], doc["_etag"])

    def replace_exact(self, note: str, replacement: str) -> bool:
        from azure.core import MatchConditions

        target = self.forget_target(note)
        if target is None or not replacement.strip():
            return False
        self._container.patch_item(
            item=target.entry_id, partition_key=target.identity[0], etag=target.revision,
            match_condition=MatchConditions.IfNotModified,
            patch_operations=[
                {"op": "replace", "path": "/content", "value": replacement},
                {"op": "set", "path": "/updated_at", "value": datetime.now(UTC).isoformat()},
            ],
        )
        invalidate_memory_cache()
        return True

    def forget_exact(self, note: str, target: ForgetTarget | None) -> bool:
        from azure.core import MatchConditions

        if target is None or target.identity != store_identity() or self.forget_target(note) != target:
            return False
        try:
            self._container.delete_item(
                item=target.entry_id, partition_key=target.identity[0], etag=target.revision,
                match_condition=MatchConditions.IfNotModified,
            )
        except Exception as exc:
            logger.warning("Conditional memory delete failed: %s", type(exc).__name__)
            return False
        invalidate_memory_cache()
        return True

    def remove(self, scope: str, old_text: str) -> bool:
        if _is_disabled():
            return False
        if scope not in VALID_SCOPES:
            raise ValueError(f"scope must be one of {sorted(VALID_SCOPES)}, got {scope!r}")
        old_text = (old_text or "").strip()
        if not old_text:
            return False
        doc = self._find_doc_containing(scope, old_text)
        if not doc:
            return False
        try:
            from services.owner_context import current_owner_id
            self._container.delete_item(item=doc["id"], partition_key=current_owner_id())
            invalidate_memory_cache()
            return True
        except Exception as exc:
            logger.warning("cosmos memory.remove failed: %s", type(exc).__name__)
            return False

    def reset(self, scope: str) -> int:
        if _is_disabled():
            return 0
        if scope not in VALID_SCOPES:
            raise ValueError(f"scope must be one of {sorted(VALID_SCOPES)}, got {scope!r}")
        deleted = 0
        try:
            from services.owner_context import current_owner_id
            owner = current_owner_id()
            ids = self._container.query_items(
                query="SELECT c.id FROM c WHERE c.scope = @scope AND " + COSMOS_TENANT_FILTER,
                parameters=[{"name": "@scope", "value": scope}, tenant_parameter()],
                partition_key=owner,
            )
            for it in ids:
                try:
                    self._container.delete_item(item=it["id"], partition_key=owner)
                    deleted += 1
                except Exception:
                    pass
        except Exception as exc:
            logger.warning("cosmos memory.reset failed: %s", type(exc).__name__)
        if deleted:
            invalidate_memory_cache()
        return deleted

    def stats(self) -> Dict[str, Dict[str, object]]:
        out: Dict[str, Dict[str, object]] = {}
        if _is_disabled():
            return out
        # Low volume: compute in Python from list_entries for portability across
        # Cosmos aggregate quirks (cross-partition COUNT/MAX edge cases).
        for scope in VALID_SCOPES:
            entries = self.list_entries(scope)
            total_chars = sum(len(e.content or "") for e in entries)
            last_modified = max((e.updated_at for e in entries), default=None)
            out[scope] = {
                "count": len(entries),
                "total_chars": total_chars,
                "max_chars": _max_chars_for(scope),
                "last_modified": last_modified,
            }
        return out


__all__ = ["CosmosMemoryStore", "SCOPE_AGENT", "SCOPE_USER"]
