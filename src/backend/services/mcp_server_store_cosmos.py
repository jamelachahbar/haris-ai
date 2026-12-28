"""
Cosmos DB backend for the MCP server catalog (custom servers + built-in toggles).

Drop-in alternative to the default SQLite backend (``services.mcp_server_store``).
Selected via ``MCP_STORE_BACKEND=cosmos`` or the shared ``MEMORY_BACKEND=cosmos``.
Implements the same public surface as ``SqliteMcpServerStore`` so the REST routes
and agent tool-loader need no changes.

Why Cosmos: custom MCP servers added in the UI currently live in the ephemeral
/tmp SQLite DB → they vanish on container restart/redeploy and aren't shared
across replicas. This backend makes them durable and replica-shared.

Reuses the SAME Cosmos account/database as the memory store; only the container
differs (``COSMOS_MCP_CONTAINER``, default ``mcpservers``). Auth is AAD-only via
``get_azure_credential()`` (no keys).

The container retains its /ownerId partition key. Tenant filters and tenant-bound
document IDs isolate catalogs within an owner partition. Legacy IDs are read
only after identity verification; no container or partition migration is needed.

Document shapes:
  custom server  { id: <key>, docType: 'server', key, name, url, transport,
                   enabled, approval_mode, bearer_token, timeout_seconds,
                   created_at, updated_at }
  builtin override { id: <key>, docType: 'override', key, enabled, updated_at }
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from typing import Dict, List, Optional

from services.mcp_native_policy import validate_custom
from services.mcp_server_store import (
    VALID_APPROVAL_MODES,
    VALID_AUTH_MODES,
    VALID_TRANSPORTS,
    CustomServer,
    _in_current_project,
    _is_disabled,
    _now,
    _slugify,
)
from services.store_identity import (
    COSMOS_TENANT_FILTER,
    belongs_to_current_identity,
    store_identity,
    tenant_parameter,
)

logger = logging.getLogger(__name__)

DEFAULT_DATABASE = "haris"
DEFAULT_CONTAINER = "mcpservers"
PARTITION_KEY_PATH = "/ownerId"

_DOC_SERVER = "server"
_DOC_OVERRIDE = "override"


def _server_id(key: str) -> str:
    # Type-prefixed doc id so server + override rows for the same key never
    # collide within the /ownerId partition.
    tenant = hashlib.sha256(store_identity()[1].encode()).hexdigest()
    return f"server::{tenant}::{key}"


def _override_id(key: str) -> str:
    tenant = hashlib.sha256(store_identity()[1].encode()).hexdigest()
    return f"override::{tenant}::{key}"


def _validate_server_fields(
    name: str,
    url: str,
    transport: str,
    approval_mode: Optional[str],
    auth_mode: str,
    entra_audience: Optional[str],
    entra_scope: Optional[str],
) -> None:
    if not name:
        raise ValueError("name is required")
    if not url or not re.match(r"^https?://", url, re.IGNORECASE):
        raise ValueError("url must be an absolute http(s) URL")
    if transport not in VALID_TRANSPORTS:
        raise ValueError(f"transport must be one of {sorted(VALID_TRANSPORTS)}")
    if auth_mode not in VALID_AUTH_MODES:
        raise ValueError(f"auth_mode must be one of {sorted(VALID_AUTH_MODES)}")
    if approval_mode and approval_mode not in VALID_APPROVAL_MODES:
        raise ValueError(f"approval_mode must be one of {sorted(VALID_APPROVAL_MODES)}")
    if auth_mode == "entra_client_credentials" and not (entra_scope or entra_audience):
        raise ValueError("entra_scope or entra_audience is required for auth_mode=entra_client_credentials")


class CosmosMcpServerStore:
    """Durable MCP server catalog backed by Azure Cosmos DB."""

    def __init__(
        self,
        endpoint: Optional[str] = None,
        database: Optional[str] = None,
        container: Optional[str] = None,
        credential=None,
    ) -> None:
        self._endpoint = (endpoint or os.environ.get("COSMOS_ENDPOINT", "")).strip()
        if not self._endpoint:
            raise ValueError("COSMOS_ENDPOINT is required for the Cosmos MCP store backend")
        self._database_id = (database or os.environ.get("COSMOS_DATABASE") or DEFAULT_DATABASE).strip()
        self._container_id = (
            container or os.environ.get("COSMOS_MCP_CONTAINER") or DEFAULT_CONTAINER
        ).strip()

        from utils.cached_clients import get_cosmos_client, get_cosmos_container

        # Shared singleton CosmosClient (reused across the memory/MCP/session
        # stores) — see get_cosmos_client. Same account, different container.
        self._client = get_cosmos_client(self._endpoint, credential=credential)
        # get_cosmos_container skips control-plane create calls in Azure (Bicep
        # provisions the container) and only creates-if-missing locally.
        self._container = get_cosmos_container(
            self._endpoint,
            self._database_id,
            self._container_id,
            PARTITION_KEY_PATH,
            credential=credential,
        )

    # ---- Introspection (used by /health-style callers) ----

    def _connection_policy_doc(self, scope: str) -> dict | None:
        if _is_disabled():
            raise RuntimeError("MCP policy storage is disabled")
        from azure.cosmos.exceptions import CosmosResourceNotFoundError

        try:
            doc = self._container.read_item(item="mcp-admin-policy", partition_key=scope)
        except CosmosResourceNotFoundError:
            return None
        if doc.get("ownerId") != scope or doc.get("docType") != "mcp-admin-policy":
            raise ValueError("Invalid MCP policy document")
        return doc

    def connection_approvals(self, scope: str) -> dict:
        doc = self._connection_policy_doc(scope)
        return doc["records"] if doc else {}

    def save_connection_approval(self, scope: str, name: str, record: dict, *, expected_record=...) -> None:
        from azure.core import MatchConditions

        existing = self._connection_policy_doc(scope)
        records = dict(existing["records"]) if existing else {}
        if expected_record is not ... and records.get(name) != expected_record:
            raise ValueError("Policy changed concurrently")
        records[name] = record
        if len(records) > 100:
            raise ValueError("Maximum 100 managed connections per project")
        doc = {"id": "mcp-admin-policy", "ownerId": scope,
               "docType": "mcp-admin-policy", "records": records}
        if existing:
            self._container.replace_item(
                item=doc["id"], body=doc, etag=existing["_etag"],
                match_condition=MatchConditions.IfNotModified,
            )
        else:
            self._container.create_item(body=doc)

    @property
    def db_path(self) -> str:
        host = self._endpoint.split("://", 1)[-1].rstrip("/")
        return f"cosmos://{host}/{self._database_id}/{self._container_id}"

    # ---- Custom servers ----

    def _server_doc_to_model(self, doc: dict) -> CustomServer:
        return CustomServer(
            key=doc["key"],
            name=doc.get("name", ""),
            url=doc.get("url", ""),
            transport=doc.get("transport", "streamable-http"),
            auth_mode=doc.get("auth_mode", "none"),
            enabled=bool(doc.get("enabled", True)),
            approval_mode=doc.get("approval_mode"),
            bearer_token=doc.get("bearer_token"),
            entra_audience=doc.get("entra_audience"),
            entra_scope=doc.get("entra_scope"),
            auth_connected=bool(doc.get("auth_connected", False)),
            auth_principal=doc.get("auth_principal"),
            auth_connected_at=doc.get("auth_connected_at"),
            timeout_seconds=doc.get("timeout_seconds"),
            created_at=doc.get("created_at", ""),
            updated_at=doc.get("updated_at", ""),
            execution_mode=doc.get("execution_mode", "local"),
            project_connection_id=doc.get("project_connection_id"),
            allowed_tools=doc.get("allowed_tools", []), static_headers=doc.get("headers", {}),
            project_scope=doc.get("project_scope"),
        )

    def _list_server_docs(self) -> List[dict]:
        from services.owner_context import current_owner_id
        return list(
            self._container.query_items(
                # docType leads the ORDER BY so the (docType, created_at) composite
                # index is used (Cosmos skips it if the filtered field isn't first).
                query="SELECT * FROM c WHERE c.docType = @t AND " + COSMOS_TENANT_FILTER + " ORDER BY c.docType, c.created_at ASC",
                parameters=[{"name": "@t", "value": _DOC_SERVER}, tenant_parameter()],
                partition_key=current_owner_id(),
            )
        )

    def connect_operation(self, scope: str, operation_id: str, proposed: dict | None = None) -> dict | None:
        from azure.core import MatchConditions
        from azure.cosmos.exceptions import CosmosResourceExistsError, CosmosResourceNotFoundError

        if _is_disabled():
            raise RuntimeError("MCP storage is disabled")
        owner, tenant = store_identity()
        item_id = "connect::" + hashlib.sha256(f"{tenant}|{scope}".encode()).hexdigest()
        try:
            doc = self._container.read_item(item=item_id, partition_key=owner)
        except CosmosResourceNotFoundError:
            doc = None
        if doc and (not belongs_to_current_identity(doc) or doc.get("scope") != scope
                    or doc.get("docType") != "mcp-connect-operations"):
            raise ValueError("Invalid operation document")
        operations = dict(doc["operations"]) if doc else {}
        if operation_id in operations:
            return operations[operation_id]
        if proposed is None:
            return None
        if len(operations) >= 100:
            raise ValueError("Maximum 100 connect operations per owner/project")
        operations[operation_id] = proposed
        body = {"id": item_id, "ownerId": owner, "tenantId": tenant, "scope": scope,
                "docType": "mcp-connect-operations", "operations": operations}
        if len(json.dumps(body)) > 1_000_000:
            raise ValueError("Connect operation storage limit")
        try:
            if doc:
                self._container.replace_item(item=item_id, body=body, etag=doc["_etag"],
                                             match_condition=MatchConditions.IfNotModified)
            else:
                self._container.create_item(body=body)
        except CosmosResourceExistsError:
            existing = self.connect_operation(scope, operation_id)
            if existing is None:
                raise
            return existing
        return proposed

    def ensure_native_owner(self, scope: str, name: str, native: dict) -> CustomServer:
        from azure.cosmos.exceptions import CosmosResourceExistsError

        if _is_disabled():
            raise RuntimeError("MCP storage is disabled")
        url = native["url"]
        native = validate_custom(native)
        connection = native["project_connection_id"]
        key = "native_" + hashlib.sha256(f"{scope}|{connection}".encode()).hexdigest()
        matches = [doc for doc in self._list_server_docs() if doc["key"] == key or (
            doc.get("project_connection_id") == connection and doc.get("project_scope", scope) == scope)]
        if len(matches) > 1:
            raise ValueError("Duplicate native rows require review")
        if matches:
            return self._server_doc_to_model(matches[0])
        owner, tenant = store_identity()
        now = _now()
        doc = {**native, "id": _server_id(key), "key": key, "ownerId": owner, "tenantId": tenant,
               "docType": _DOC_SERVER, "name": name, "url": url, "transport": "streamable-http",
               "auth_mode": "none", "approval_mode": "always", "enabled": True,
               "created_at": now, "updated_at": now, "project_scope": scope}
        try:
            self._container.create_item(body=doc)
        except CosmosResourceExistsError:
            existing = self._container.read_item(item=_server_id(key), partition_key=owner)
            if (not belongs_to_current_identity(existing) or existing.get("docType") != _DOC_SERVER
                    or existing.get("key") != key or existing.get("project_scope") != scope):
                raise ValueError("Invalid native owner document") from None
            return self._server_doc_to_model(existing)
        return self._server_doc_to_model(doc)

    def list_custom(self, *, strict: bool = False) -> list[CustomServer]:
        if _is_disabled():
            if strict:
                raise RuntimeError("MCP storage is disabled")
            return []
        try:
                return [server for doc in self._list_server_docs()
                    if _in_current_project(server := self._server_doc_to_model(doc))]
        except Exception as exc:
            logger.warning("cosmos mcp_store.list_custom failed: %s", exc)
            if strict:
                raise
            return []

    def _read_server_doc(self, key: str) -> dict | None:
        # Existing IDs remain readable, but only for their stamped tenant.
        for item_id in (_server_id(key), f"server::{key}"):
            try:
                doc = self._container.read_item(item=item_id, partition_key=store_identity()[0])
            except Exception:
                continue
            if belongs_to_current_identity(doc):
                return doc
        return None

    def get_custom(self, key: str) -> Optional[CustomServer]:
        if _is_disabled():
            return None
        doc = self._read_server_doc(key)
        return self._server_doc_to_model(doc) if doc else None

    def _unique_key(self, base: str) -> str:
        existing = {d["key"] for d in self._list_server_docs()}
        if base not in existing:
            return base
        i = 2
        while f"{base}_{i}" in existing:
            i += 1
        return f"{base}_{i}"

    def add(
        self,
        name: str,
        url: str,
        transport: str = "streamable-http",
        *,
        auth_mode: str = "none",
        enabled: bool = True,
        approval_mode: Optional[str] = None,
        bearer_token: Optional[str] = None,
        entra_audience: Optional[str] = None,
        entra_scope: Optional[str] = None,
        auth_connected: bool = False,
        auth_principal: Optional[str] = None,
        auth_connected_at: Optional[str] = None,
        timeout_seconds: Optional[int] = None,
        execution_mode: str = "local",
        project_connection_id: str | None = None,
        allowed_tools: list[str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> CustomServer:
        if _is_disabled():
            raise RuntimeError("MCP server store is disabled")
        name = (name or "").strip()
        url = (url or "").strip()
        transport = (transport or "streamable-http").strip().lower()
        auth_mode = (auth_mode or "none").strip().lower()
        entra_audience = (entra_audience or "").strip() or None
        entra_scope = (entra_scope or "").strip() or None
        _validate_server_fields(
            name, url, transport, approval_mode, auth_mode, entra_audience, entra_scope
        )
        native = validate_custom({
            "url": url, "transport": transport, "auth_mode": auth_mode,
            "bearer_token": bearer_token, "entra_audience": entra_audience,
            "entra_scope": entra_scope, "approval_mode": approval_mode,
            "execution_mode": execution_mode, "project_connection_id": project_connection_id,
            "allowed_tools": allowed_tools or [], "headers": headers or {},
        })
        if execution_mode == "foundry":
            approval_mode = "always"

        key = self._unique_key(_slugify(name))
        now = _now()
        connected_at = auth_connected_at or (now if auth_connected else None)
        from services.owner_context import current_owner_id, current_tenant_id
        doc = {
            **native,
            "id": _server_id(key),
            "ownerId": current_owner_id(),
            "tenantId": current_tenant_id(),
            "docType": _DOC_SERVER,
            "key": key,
            "name": name,
            "url": url,
            "transport": transport,
            "auth_mode": auth_mode,
            "enabled": bool(enabled),
            "approval_mode": approval_mode,
            "bearer_token": bearer_token or None,
            "entra_audience": entra_audience,
            "entra_scope": entra_scope,
            "auth_connected": bool(auth_connected),
            "auth_principal": auth_principal,
            "auth_connected_at": connected_at,
            "timeout_seconds": timeout_seconds,
            "created_at": now,
            "updated_at": now,
        }
        self._container.create_item(body=doc)
        logger.info("Added custom MCP server '%s' (%s) [cosmos]", key, url)
        return self._server_doc_to_model(doc)

    def update(self, key: str, **fields: object) -> Optional[CustomServer]:
        if _is_disabled():
            return None
        doc = self._read_server_doc(key)
        if doc is None:
            return None

        name = fields.get("name")
        url = fields.get("url")
        transport = fields.get("transport")
        enabled = fields.get("enabled")
        approval_mode = fields.get("approval_mode")
        bearer_token = fields.get("bearer_token")
        auth_mode = fields.get("auth_mode")
        entra_audience = fields.get("entra_audience")
        entra_scope = fields.get("entra_scope")
        auth_connected = fields.get("auth_connected")
        auth_principal = fields.get("auth_principal")
        auth_connected_at = fields.get("auth_connected_at")
        timeout_seconds = fields.get("timeout_seconds")

        new_name = doc.get("name", "") if name is None else str(name).strip()
        new_url = doc.get("url", "") if url is None else str(url).strip()
        new_transport = (
            doc.get("transport", "streamable-http")
            if transport is None
            else str(transport).strip().lower()
        )
        new_enabled = bool(doc.get("enabled", True)) if enabled is None else bool(enabled)
        new_approval = (
            doc.get("approval_mode") if approval_mode is None else (str(approval_mode) or None)
        )
        new_auth_mode = (
            doc.get("auth_mode", "none") if auth_mode is None else str(auth_mode).strip().lower()
        )
        # bearer_token: None = leave unchanged, "" = clear, value = replace
        if bearer_token is None:
            new_token = doc.get("bearer_token")
        else:
            new_token = str(bearer_token).strip() or None
        if entra_audience is None:
            new_entra_audience = doc.get("entra_audience")
        else:
            new_entra_audience = str(entra_audience).strip() or None
        if entra_scope is None:
            new_entra_scope = doc.get("entra_scope")
        else:
            new_entra_scope = str(entra_scope).strip() or None
        new_connected = bool(doc.get("auth_connected", False)) if auth_connected is None else bool(auth_connected)
        if auth_principal is None:
            new_principal = doc.get("auth_principal")
        else:
            new_principal = str(auth_principal).strip() or None
        if auth_connected_at is None:
            new_connected_at = doc.get("auth_connected_at")
        else:
            new_connected_at = str(auth_connected_at).strip() or None
        new_timeout = (
            doc.get("timeout_seconds")
            if timeout_seconds is None
            else int(timeout_seconds)  # type: ignore[arg-type]
        )

        _validate_server_fields(
            new_name,
            new_url,
            new_transport,
            new_approval,
            new_auth_mode,
            new_entra_audience,
            new_entra_scope,
        )

        native = validate_custom({
            **doc,
            **{name: value for name, value in fields.items() if value is not None
               or name == "project_connection_id"},
            "url": new_url, "transport": new_transport, "auth_mode": new_auth_mode,
            "bearer_token": new_token, "entra_audience": new_entra_audience,
            "entra_scope": new_entra_scope, "approval_mode": new_approval,
        })
        if native["execution_mode"] == "foundry":
            new_approval = "always"
        now = _now()
        doc.update(
            {
                **native,
                "name": new_name,
                "url": new_url,
                "transport": new_transport,
                "auth_mode": new_auth_mode,
                "enabled": new_enabled,
                "approval_mode": new_approval,
                "bearer_token": new_token,
                "entra_audience": new_entra_audience,
                "entra_scope": new_entra_scope,
                "auth_connected": new_connected,
                "auth_principal": new_principal,
                "auth_connected_at": new_connected_at,
                "timeout_seconds": new_timeout,
                "updated_at": now,
            }
        )
        self._container.replace_item(item=doc["id"], body=doc)
        logger.info("Updated custom MCP server '%s' [cosmos]", key)
        return self._server_doc_to_model(doc)

    def set_auth_connection(self, key: str, connected: bool, principal: Optional[str] = None) -> Optional[CustomServer]:
        """Set connection/auth handshake state for a custom server."""
        now = _now()
        return self.update(
            key,
            auth_connected=connected,
            auth_principal=(principal or None),
            auth_connected_at=(now if connected else None),
        )

    def remove(self, key: str) -> bool:
        if _is_disabled():
            return False
        try:
            from services.owner_context import current_owner_id
            doc = self._read_server_doc(key)
            if doc is None:
                return False
            self._container.delete_item(item=doc["id"], partition_key=current_owner_id())
            logger.info("Removed custom MCP server '%s' [cosmos]", key)
            return True
        except Exception:
            return False

    def set_enabled(self, key: str, enabled: bool) -> Optional[CustomServer]:
        return self.update(key, enabled=enabled)

    # ---- Built-in overrides ----

    def builtin_overrides(self, *, strict: bool = False) -> Dict[str, bool]:
        if _is_disabled():
            return {}
        try:
            from services.owner_context import current_owner_id
            docs = self._container.query_items(
                query="SELECT c.key, c.enabled FROM c WHERE c.docType = @t AND " + COSMOS_TENANT_FILTER,
                parameters=[{"name": "@t", "value": _DOC_OVERRIDE}, tenant_parameter()],
                partition_key=current_owner_id(),
            )
            return {d["key"]: bool(d["enabled"]) for d in docs}
        except Exception as exc:
            logger.warning("cosmos mcp_store.builtin_overrides failed: %s", exc)
            if strict:
                raise
            return {}

    def set_builtin_enabled(self, key: str, enabled: bool) -> bool:
        if _is_disabled():
            return False
        try:
            from services.owner_context import current_owner_id, current_tenant_id
            item_id = _override_id(key)
            try:
                legacy = self._container.read_item(item=f"override::{key}", partition_key=current_owner_id())
                if belongs_to_current_identity(legacy):
                    item_id = legacy["id"]
            except Exception:
                pass
            doc = {
                "id": item_id,
                "ownerId": current_owner_id(),
                "tenantId": current_tenant_id(),
                "docType": _DOC_OVERRIDE,
                "key": key,
                "enabled": bool(enabled),
                "updated_at": _now(),
            }
            self._container.upsert_item(body=doc)
            logger.info("Set built-in MCP server '%s' enabled=%s [cosmos]", key, enabled)
            return True
        except Exception as exc:
            logger.warning("cosmos mcp_store.set_builtin_enabled failed: %s", exc)
            return False


__all__ = ["CosmosMcpServerStore"]
