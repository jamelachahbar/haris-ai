"""
MCP Server Store — user-managed catalog of Model Context Protocol servers.

Companion to memory_store.py. Where memory_store persists agent notes, this
store persists the *connections* an operator wants the agent to reach: extra
MCP servers added at runtime via the UI (Settings → MCP Servers), plus
enable/disable overrides for the built-in servers shipped in core/config.py.

Two concepts:

  built-in servers   — defined statically in config.MCP_SERVERS. Always shown
                       in the catalog. Cannot be deleted, but can be toggled
                       on/off (override persisted here).
  custom servers     — added by a user at runtime (name + URL + transport +
                       optional bearer token). Full CRUD.

Architecture:

  McpServerStore (singleton)
    ├── list_custom() -> list[CustomServer]        # user-added servers
    ├── get_custom(key) -> CustomServer | None
    ├── add(name, url, transport, ...) -> CustomServer
    ├── update(key, **fields) -> CustomServer | None
    ├── remove(key) -> bool
    ├── set_enabled(key, enabled)                  # custom servers
    ├── builtin_overrides() -> dict[str, bool]     # key -> enabled
    ├── set_builtin_enabled(key, enabled)
    └── effective_servers() -> dict                # merged view for agent loading

Stored in the same skill_eval.sqlite (SKILL_EVAL_DB) used by memory_store, for
ops simplicity (one DB to back up).

  Tables:
    mcp_servers(key, name, url, transport, enabled, approval_mode,
                bearer_token, timeout_seconds, created_at, updated_at)
    mcp_builtin_overrides(key, enabled, updated_at)

Operations are scoped by owner and tenant (matches memory_store). Bearer tokens are stored at rest
in the local SQLite DB — same trust boundary as the rest of the agent's data.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional

from core.persistence_policy import initialization_failed, require_cosmos_store, select_backend
from services.mcp_native_policy import validate_custom
from services.store_identity import migrate_catalog_table, store_identity

logger = logging.getLogger(__name__)


# Transports accepted by mcp_handlers.mcp_client.ServerConnection.
VALID_TRANSPORTS = {"sse", "http", "streamable-http"}

# Approval modes understood by the Agent Framework FunctionTool wrapper.
VALID_APPROVAL_MODES = {"never", "always", "auto"}

# Auth modes supported by the custom MCP catalog.
VALID_AUTH_MODES = {"none", "bearer", "entra_client_credentials"}


# ============================================================================
# Configuration
# ============================================================================


def _is_disabled() -> bool:
    return os.environ.get("MCP_SERVER_STORE_DISABLE", "").strip() in {"1", "true", "yes"}


def _default_db_path() -> Path:
    # Reuse the skill_eval DB so we have one connection pool / one backup target.
    override = os.environ.get("SKILL_EVAL_DB")
    if override:
        return Path(override)
    home = Path(os.environ.get("HARIS_HOME") or Path.home() / ".haris")
    home.mkdir(parents=True, exist_ok=True)
    return home / "skill_eval.sqlite"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _slugify(name: str) -> str:
    """Derive a stable, filesystem/tool-name-safe key from a display name."""
    slug = re.sub(r"[^a-z0-9]+", "_", (name or "").strip().lower()).strip("_")
    return slug or "server"


def _in_current_project(server: CustomServer) -> bool:
    if not server.project_scope or server.execution_mode != "foundry":
        return True
    from services.mcp_native_policy import policy_scope

    return server.project_scope == policy_scope()


# ============================================================================
# SQLite schema (extends skill_eval.sqlite)
# ============================================================================


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS mcp_servers (
    key             TEXT NOT NULL,
    owner_id        TEXT NOT NULL,
    tenant_id       TEXT NOT NULL,
    name            TEXT NOT NULL,
    url             TEXT NOT NULL,
    transport       TEXT NOT NULL,
    auth_mode       TEXT NOT NULL DEFAULT 'none',
    enabled         INTEGER NOT NULL DEFAULT 1,
    approval_mode   TEXT,
    bearer_token    TEXT,
    entra_audience  TEXT,
    entra_scope     TEXT,
    auth_connected  INTEGER NOT NULL DEFAULT 0,
    auth_principal  TEXT,
    auth_connected_at TEXT,
    timeout_seconds INTEGER,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    native_config   TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY(owner_id, tenant_id, key)
);

CREATE TABLE IF NOT EXISTS mcp_builtin_overrides (
    key        TEXT NOT NULL,
    owner_id   TEXT NOT NULL,
    tenant_id  TEXT NOT NULL,
    enabled    INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(owner_id, tenant_id, key)
);

CREATE TABLE IF NOT EXISTS mcp_admin_policies (
    scope TEXT PRIMARY KEY,
    records TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mcp_connect_operations (
    scope TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    record TEXT NOT NULL,
    PRIMARY KEY(scope, owner_id, tenant_id, operation_id)
);
"""


# ============================================================================
# Data class
# ============================================================================


@dataclass
class CustomServer:
    key: str
    name: str
    url: str
    transport: str
    auth_mode: str
    enabled: bool
    approval_mode: Optional[str]
    bearer_token: Optional[str]
    entra_audience: Optional[str]
    entra_scope: Optional[str]
    auth_connected: bool
    auth_principal: Optional[str]
    auth_connected_at: Optional[str]
    timeout_seconds: Optional[int]
    created_at: str
    updated_at: str
    execution_mode: str = "local"
    project_connection_id: str | None = None
    allowed_tools: list[str] = field(default_factory=list)
    static_headers: dict[str, str] = field(default_factory=dict)
    project_scope: str | None = None

    def to_dict(self, *, redact_token: bool = True) -> Dict[str, object]:
        """Serialize for API responses.

        By default the bearer token is redacted to ``has_token: True`` so it is
        never echoed back to the client after being saved.
        """
        return {
            "key": self.key,
            "name": self.name,
            "url": self.url,
            "transport": self.transport,
            "auth_mode": self.auth_mode,
            "enabled": self.enabled,
            "approval_mode": self.approval_mode,
            "has_token": bool(self.bearer_token),
            "has_entra": bool(self.entra_audience or self.entra_scope),
            "bearer_token": None if redact_token else self.bearer_token,
            "entra_audience": self.entra_audience,
            "entra_scope": self.entra_scope,
            "auth_connected": self.auth_connected,
            "auth_principal": self.auth_principal,
            "auth_connected_at": self.auth_connected_at,
            "timeout_seconds": self.timeout_seconds,
            "builtin": False,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "execution_mode": self.execution_mode,
            "project_connection_id": self.project_connection_id,
            "allowed_tools": list(self.allowed_tools),
            "headers": dict(self.static_headers),
            "origin": "native" if self.execution_mode == "foundry" else "local",
            "configuration_status": "configured",
            "discovery_status": "not_tested",
            "cost_status": "not_tested",
            "tested_fingerprint": None,
            "tested_at": None,
        }

    def headers(self) -> Optional[Dict[str, str]]:
        """Auth headers for the connection based on configured auth mode."""
        if self.execution_mode == "foundry":
            raise ValueError("Native MCP cannot use backend authentication")
        if self.auth_mode == "none":
            return None
        if self.auth_mode == "bearer":
            if self.bearer_token:
                return {"Authorization": f"Bearer {self.bearer_token}"}
            return None
        if self.auth_mode == "entra_client_credentials":
            return entra_auth_headers(self.entra_audience, self.entra_scope, label=self.key)
        return None


def entra_auth_headers(
    audience: Optional[str],
    scope: Optional[str] = None,
    *,
    label: str = "mcp",
) -> Optional[Dict[str, str]]:
    """Mint an Authorization header from the ambient managed identity.

    Returns None rather than raising so a misconfigured server degrades to an
    unauthenticated attempt instead of breaking every agent turn.
    """
    resolved = (scope or "").strip()
    aud = (audience or "").strip().rstrip("/")
    if not resolved and aud:
        resolved = f"{aud}/.default"
    if not resolved:
        logger.error(
            "MCP server '%s' is configured for Entra auth but has no audience or scope. "
            "Requests will go out unauthenticated and the server will reject them, so its "
            "tools will silently be missing.",
            label,
        )
        return None
    try:
        from utils.cached_clients import get_azure_credential

        token = get_azure_credential().get_token(resolved)
        if token and token.token:
            return {"Authorization": f"Bearer {token.token}"}
    except Exception as exc:
        logger.error(
            "Failed to acquire an Entra token for MCP server '%s' (scope %s): %s. "
            "The call will be attempted unauthenticated and will almost certainly be "
            "rejected, leaving this server's tools unavailable.",
            label,
            resolved,
            exc,
        )
    return None


# ============================================================================
# Store
# ============================================================================


class SqliteMcpServerStore:
    """Persistent catalog of user-added MCP servers + built-in toggles (SQLite).

    Default backend. For multi-replica Azure deployments prefer the Cosmos DB
    backend (``MEMORY_BACKEND=cosmos`` / ``MCP_STORE_BACKEND=cosmos``) so the
    catalog survives restarts and is shared across replicas — SQLite on /tmp is
    ephemeral and per-replica.
    """

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = db_path or _default_db_path()
        self._init_lock = threading.Lock()
        self._initialized = False

    def connection_approvals(self, scope: str) -> dict:
        if _is_disabled():
            raise RuntimeError("MCP policy storage is disabled")
        self._ensure_schema()
        with self._connect() as conn:
            row = conn.execute("SELECT records FROM mcp_admin_policies WHERE scope = ?", (scope,)).fetchone()
        return json.loads(row[0]) if row else {}

    def save_connection_approval(self, scope: str, name: str, record: dict, *, expected_record=...) -> None:
        if _is_disabled():
            raise RuntimeError("MCP policy storage is disabled")
        self._ensure_schema()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT records FROM mcp_admin_policies WHERE scope = ?", (scope,)).fetchone()
            records = json.loads(row[0]) if row else {}
            if expected_record is not ... and records.get(name) != expected_record:
                raise ValueError("Policy changed concurrently")
            records[name] = record
            if len(records) > 100:
                raise ValueError("Maximum 100 managed connections per project")
            conn.execute(
                "INSERT INTO mcp_admin_policies(scope, records) VALUES (?, ?) "
                "ON CONFLICT(scope) DO UPDATE SET records = excluded.records",
                (scope, json.dumps(records)),
            )

    # ---- Custom servers ----

    def connect_operation(self, scope: str, operation_id: str, proposed: dict | None = None) -> dict | None:
        if _is_disabled():
            raise RuntimeError("MCP storage is disabled")
        self._ensure_schema()
        identity = store_identity()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT record FROM mcp_connect_operations WHERE scope=? AND owner_id=? "
                "AND tenant_id=? AND operation_id=?", (scope, *identity, operation_id),
            ).fetchone()
            if row:
                return json.loads(row[0])
            if proposed is None:
                return None
            count = conn.execute(
                "SELECT COUNT(*) FROM mcp_connect_operations WHERE scope=? AND owner_id=? AND tenant_id=?",
                (scope, *identity),
            ).fetchone()[0]
            if count >= 100:
                raise ValueError("Maximum 100 connect operations per owner/project")
            conn.execute("INSERT INTO mcp_connect_operations VALUES (?, ?, ?, ?, ?)",
                         (scope, *identity, operation_id, json.dumps(proposed)))
            return proposed

    def ensure_native_owner(self, scope: str, name: str, native: dict) -> CustomServer:
        if _is_disabled():
            raise RuntimeError("MCP storage is disabled")
        url = native["url"]
        native = validate_custom(native)
        self._ensure_schema()
        connection = native["project_connection_id"]
        key = "native_" + hashlib.sha256(f"{scope}|{connection}".encode()).hexdigest()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT key, name, url, transport, enabled, approval_mode, auth_mode, bearer_token, "
                "entra_audience, entra_scope, auth_connected, auth_principal, auth_connected_at, "
                "timeout_seconds, created_at, updated_at, native_config FROM mcp_servers "
                "WHERE owner_id=? AND tenant_id=?", store_identity(),
            ).fetchall()
            matches = [self._row_to_server(row) for row in rows if row[0] == key or (
                json.loads(row[-1]).get("project_connection_id") == connection
                and json.loads(row[-1]).get("project_scope", scope) == scope)]
            if len(matches) > 1:
                raise ValueError("Duplicate native rows require review")
            if matches:
                return matches[0]
            now = _now()
            conn.execute(
                "INSERT INTO mcp_servers (key, owner_id, tenant_id, name, url, transport, auth_mode, "
                "enabled, approval_mode, created_at, updated_at, native_config) "
                "VALUES (?, ?, ?, ?, ?, 'streamable-http', 'none', 1, 'always', ?, ?, ?)",
                (key, *store_identity(), name, url, now, now,
                 json.dumps({**native, "project_scope": scope})),
            )
        return self.get_custom(key, strict=True)

    def list_custom(self, *, strict: bool = False) -> list[CustomServer]:
        if _is_disabled():
            if strict:
                raise RuntimeError("MCP storage is disabled")
            return []
        try:
            self._ensure_schema()
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT key, name, url, transport, enabled, approval_mode,
                              auth_mode, bearer_token, entra_audience, entra_scope,
                              auth_connected, auth_principal, auth_connected_at,
                              timeout_seconds, created_at, updated_at, native_config
                    FROM mcp_servers
                    WHERE owner_id = ? AND tenant_id = ?
                    ORDER BY created_at ASC
                    """, store_identity()
                ).fetchall()
        except Exception as exc:
            logger.warning("mcp_server_store.list_custom failed: %s", exc)
            if strict:
                raise
            return []
        return [server for row in rows if _in_current_project(server := self._row_to_server(row))]

    def get_custom(self, key: str, *, strict: bool = False) -> CustomServer | None:
        if _is_disabled():
            if strict:
                raise RuntimeError("MCP storage is disabled")
            return None
        try:
            self._ensure_schema()
            with self._connect() as conn:
                row = conn.execute(
                    """
                    SELECT key, name, url, transport, enabled, approval_mode,
                              auth_mode, bearer_token, entra_audience, entra_scope,
                              auth_connected, auth_principal, auth_connected_at,
                              timeout_seconds, created_at, updated_at, native_config
                    FROM mcp_servers WHERE key = ? AND owner_id = ? AND tenant_id = ?
                    """,
                    (key, *store_identity()),
                ).fetchone()
        except Exception as exc:
            logger.warning("mcp_server_store.get_custom failed: %s", exc)
            if strict:
                raise
            return None
        return self._row_to_server(row) if row else None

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
        """Create a new custom server. Raises ValueError on invalid input."""
        if _is_disabled():
            raise RuntimeError("MCP server store is disabled")

        name = (name or "").strip()
        url = (url or "").strip()
        transport = (transport or "streamable-http").strip().lower()
        auth_mode = (auth_mode or "none").strip().lower()
        entra_audience = (entra_audience or "").strip() or None
        entra_scope = (entra_scope or "").strip() or None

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

        native = validate_custom({
            "url": url, "transport": transport, "auth_mode": auth_mode,
            "bearer_token": bearer_token, "entra_audience": entra_audience,
            "entra_scope": entra_scope, "approval_mode": approval_mode,
            "execution_mode": execution_mode, "project_connection_id": project_connection_id,
            "allowed_tools": allowed_tools or [], "headers": headers or {},
        })
        if execution_mode == "foundry":
            approval_mode = "always"
        self._ensure_schema()
        key = self._unique_key(_slugify(name))
        now = _now()
        connected_at = auth_connected_at or (now if auth_connected else None)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO mcp_servers
                    (key, name, url, transport, auth_mode, enabled, approval_mode,
                     bearer_token, entra_audience, entra_scope,
                     auth_connected, auth_principal, auth_connected_at,
                     timeout_seconds, created_at, updated_at, owner_id, tenant_id, native_config)
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    key, name, url, transport, auth_mode, 1 if enabled else 0,
                    approval_mode, bearer_token or None, entra_audience, entra_scope,
                    1 if auth_connected else 0, auth_principal, connected_at,
                    timeout_seconds, now, now, *store_identity(), json.dumps(native),
                ),
            )
        logger.info("Added custom MCP server '%s' (%s)", key, url)
        return CustomServer(
            key=key, name=name, url=url, transport=transport, enabled=enabled,
            auth_mode=auth_mode, approval_mode=approval_mode, bearer_token=bearer_token or None,
            entra_audience=entra_audience, entra_scope=entra_scope,
            auth_connected=auth_connected, auth_principal=auth_principal,
            auth_connected_at=connected_at,
            timeout_seconds=timeout_seconds, created_at=now, updated_at=now,
            execution_mode=native["execution_mode"], project_connection_id=native["project_connection_id"],
            allowed_tools=native["allowed_tools"], static_headers=native["headers"],
        )

    def update(self, key: str, **fields: object) -> Optional[CustomServer]:
        """Patch a custom server. Only known, non-None fields are applied.

        Pass ``bearer_token=""`` to explicitly clear a stored token.
        """
        if _is_disabled():
            return None
        existing = self.get_custom(key)
        if existing is None:
            return None

        name = fields.get("name")
        url = fields.get("url")
        transport = fields.get("transport")
        auth_mode = fields.get("auth_mode")
        enabled = fields.get("enabled")
        approval_mode = fields.get("approval_mode")
        bearer_token = fields.get("bearer_token")
        entra_audience = fields.get("entra_audience")
        entra_scope = fields.get("entra_scope")
        auth_connected = fields.get("auth_connected")
        auth_principal = fields.get("auth_principal")
        auth_connected_at = fields.get("auth_connected_at")
        timeout_seconds = fields.get("timeout_seconds")

        new_name = existing.name if name is None else str(name).strip()
        new_url = existing.url if url is None else str(url).strip()
        new_transport = (
            existing.transport if transport is None else str(transport).strip().lower()
        )
        new_auth_mode = (
            existing.auth_mode if auth_mode is None else str(auth_mode).strip().lower()
        )
        new_enabled = existing.enabled if enabled is None else bool(enabled)
        new_approval = (
            existing.approval_mode if approval_mode is None else (str(approval_mode) or None)
        )
        # bearer_token: None = leave unchanged, "" = clear, value = replace
        if bearer_token is None:
            new_token = existing.bearer_token
        else:
            new_token = str(bearer_token).strip() or None
        # Entra fields: None = leave unchanged, "" = clear, value = replace
        if entra_audience is None:
            new_entra_audience = existing.entra_audience
        else:
            new_entra_audience = str(entra_audience).strip() or None
        if entra_scope is None:
            new_entra_scope = existing.entra_scope
        else:
            new_entra_scope = str(entra_scope).strip() or None
        new_connected = existing.auth_connected if auth_connected is None else bool(auth_connected)
        if auth_principal is None:
            new_principal = existing.auth_principal
        else:
            new_principal = str(auth_principal).strip() or None
        if auth_connected_at is None:
            new_connected_at = existing.auth_connected_at
        else:
            new_connected_at = str(auth_connected_at).strip() or None
        new_timeout = (
            existing.timeout_seconds
            if timeout_seconds is None
            else int(timeout_seconds)  # type: ignore[arg-type]
        )

        if not new_name:
            raise ValueError("name cannot be empty")
        if not new_url or not re.match(r"^https?://", new_url, re.IGNORECASE):
            raise ValueError("url must be an absolute http(s) URL")
        if new_transport not in VALID_TRANSPORTS:
            raise ValueError(f"transport must be one of {sorted(VALID_TRANSPORTS)}")
        if new_auth_mode not in VALID_AUTH_MODES:
            raise ValueError(f"auth_mode must be one of {sorted(VALID_AUTH_MODES)}")
        if new_approval and new_approval not in VALID_APPROVAL_MODES:
            raise ValueError(f"approval_mode must be one of {sorted(VALID_APPROVAL_MODES)}")
        if new_auth_mode == "entra_client_credentials" and not (new_entra_scope or new_entra_audience):
            raise ValueError("entra_scope or entra_audience is required for auth_mode=entra_client_credentials")

        native = validate_custom({
            **existing.to_dict(redact_token=False),
            **{name: value for name, value in fields.items() if value is not None
               or name == "project_connection_id"},
            "url": new_url, "transport": new_transport, "auth_mode": new_auth_mode,
            "bearer_token": new_token, "entra_audience": new_entra_audience,
            "entra_scope": new_entra_scope, "approval_mode": new_approval,
        })
        if native["execution_mode"] == "foundry":
            new_approval = "always"
            if existing.project_scope:
                native["project_scope"] = existing.project_scope
        now = _now()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE mcp_servers
                SET name = ?, url = ?, transport = ?, auth_mode = ?, enabled = ?,
                    approval_mode = ?, bearer_token = ?,
                    entra_audience = ?, entra_scope = ?,
                    auth_connected = ?, auth_principal = ?, auth_connected_at = ?,
                    timeout_seconds = ?,
                    updated_at = ?, native_config = ?
                WHERE key = ? AND owner_id = ? AND tenant_id = ?
                """,
                (
                    new_name, new_url, new_transport, new_auth_mode, 1 if new_enabled else 0,
                    new_approval, new_token,
                    new_entra_audience, new_entra_scope,
                    1 if new_connected else 0, new_principal, new_connected_at,
                    new_timeout, now, json.dumps(native), key, *store_identity(),
                ),
            )
        logger.info("Updated custom MCP server '%s'", key)
        return CustomServer(
            key=key, name=new_name, url=new_url, transport=new_transport,
            auth_mode=new_auth_mode, enabled=new_enabled, approval_mode=new_approval,
            bearer_token=new_token, entra_audience=new_entra_audience,
            entra_scope=new_entra_scope, auth_connected=new_connected,
            auth_principal=new_principal, auth_connected_at=new_connected_at,
            timeout_seconds=new_timeout, created_at=existing.created_at, updated_at=now,
            execution_mode=native["execution_mode"], project_connection_id=native["project_connection_id"],
            allowed_tools=native["allowed_tools"], static_headers=native["headers"],
            project_scope=existing.project_scope,
        )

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
            self._ensure_schema()
            with self._connect() as conn:
                cur = conn.execute("DELETE FROM mcp_servers WHERE key = ? AND owner_id = ? AND tenant_id = ?", (key, *store_identity()))
                deleted = (cur.rowcount or 0) > 0
        except Exception as exc:
            logger.warning("mcp_server_store.remove failed: %s", exc)
            return False
        if deleted:
            logger.info("Removed custom MCP server '%s'", key)
        return deleted

    def set_enabled(self, key: str, enabled: bool) -> Optional[CustomServer]:
        return self.update(key, enabled=enabled)

    # ---- Built-in overrides ----

    def builtin_overrides(self, *, strict: bool = False) -> Dict[str, bool]:
        """Map of built-in server key -> enabled override (only those set)."""
        if _is_disabled():
            return {}
        try:
            self._ensure_schema()
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT key, enabled FROM mcp_builtin_overrides WHERE owner_id = ? AND tenant_id = ?", store_identity()
                ).fetchall()
        except Exception as exc:
            logger.warning("mcp_server_store.builtin_overrides failed: %s", exc)
            if strict:
                raise
            return {}
        return {key: bool(enabled) for key, enabled in rows}

    def set_builtin_enabled(self, key: str, enabled: bool) -> bool:
        if _is_disabled():
            return False
        try:
            self._ensure_schema()
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO mcp_builtin_overrides(key, enabled, updated_at, owner_id, tenant_id)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(owner_id, tenant_id, key) DO UPDATE SET enabled = excluded.enabled,
                                                   updated_at = excluded.updated_at
                    """,
                    (key, 1 if enabled else 0, _now(), *store_identity()),
                )
            logger.info("Set built-in MCP server '%s' enabled=%s", key, enabled)
            return True
        except Exception as exc:
            logger.warning("mcp_server_store.set_builtin_enabled failed: %s", exc)
            return False

    # ---- Internal ----

    def _row_to_server(self, row) -> CustomServer:
        (key, name, url, transport, enabled, approval_mode,
         auth_mode, bearer_token, entra_audience, entra_scope,
         auth_connected, auth_principal, auth_connected_at,
         timeout_seconds, created_at, updated_at, native_config) = row
        native = json.loads(native_config or "{}")
        return CustomServer(
            key=key, name=name, url=url, transport=transport,
            auth_mode=auth_mode or "none", enabled=bool(enabled), approval_mode=approval_mode,
            bearer_token=bearer_token, entra_audience=entra_audience,
            entra_scope=entra_scope, auth_connected=bool(auth_connected),
            auth_principal=auth_principal, auth_connected_at=auth_connected_at,
            timeout_seconds=timeout_seconds,
            created_at=created_at, updated_at=updated_at,
            execution_mode=native.get("execution_mode", "local"),
            project_connection_id=native.get("project_connection_id"),
            allowed_tools=native.get("allowed_tools", []), static_headers=native.get("headers", {}),
            project_scope=native.get("project_scope"),
        )

    def _unique_key(self, base: str) -> str:
        """Ensure the slug doesn't collide with an existing custom row."""
        with self._connect() as conn:
            existing = {
                r[0] for r in conn.execute("SELECT key FROM mcp_servers WHERE owner_id = ? AND tenant_id = ?", store_identity()).fetchall()
            }
        if base not in existing:
            return base
        i = 2
        while f"{base}_{i}" in existing:
            i += 1
        return f"{base}_{i}"

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _ensure_schema(self) -> None:
        if self._initialized:
            return
        with self._init_lock:
            if self._initialized:
                return
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            with self._connect() as conn:
                conn.executescript(_SCHEMA_SQL)
                conn.execute("BEGIN IMMEDIATE")
                # Lightweight forward-compatible migrations for existing DBs.
                cols = {
                    r[1] for r in conn.execute("PRAGMA table_info(mcp_servers)").fetchall()
                }
                if "auth_mode" not in cols:
                    conn.execute("ALTER TABLE mcp_servers ADD COLUMN auth_mode TEXT NOT NULL DEFAULT 'none'")
                if "entra_audience" not in cols:
                    conn.execute("ALTER TABLE mcp_servers ADD COLUMN entra_audience TEXT")
                if "entra_scope" not in cols:
                    conn.execute("ALTER TABLE mcp_servers ADD COLUMN entra_scope TEXT")
                if "auth_connected" not in cols:
                    conn.execute("ALTER TABLE mcp_servers ADD COLUMN auth_connected INTEGER NOT NULL DEFAULT 0")
                if "auth_principal" not in cols:
                    conn.execute("ALTER TABLE mcp_servers ADD COLUMN auth_principal TEXT")
                if "auth_connected_at" not in cols:
                    conn.execute("ALTER TABLE mcp_servers ADD COLUMN auth_connected_at TEXT")
                if "native_config" not in cols:
                    conn.execute("ALTER TABLE mcp_servers ADD COLUMN native_config TEXT NOT NULL DEFAULT '{}'")
                migrate_catalog_table(conn, "mcp_servers", _SCHEMA_SQL)
                migrate_catalog_table(conn, "mcp_builtin_overrides", _SCHEMA_SQL)
            self._initialized = True


# ============================================================================
# Singleton
# ============================================================================

# Backward-compatible alias: historically the SQLite store was the only store
# and was named ``McpServerStore``. Keep the name working for existing imports.
McpServerStore = SqliteMcpServerStore


_store: Optional["SqliteMcpServerStore"] = None
_store_lock = threading.Lock()


def _mcp_backend() -> str:
    return select_backend("MCP_STORE_BACKEND", default="sqlite")


def _build_store():
    """Construct the configured MCP server store backend.

    Development retains SQLite fallback; production/staging fail explicitly.
    """
    if _mcp_backend() in {"cosmos", "cosmosdb", "azure-cosmos"}:
        try:
            from services.mcp_server_store_cosmos import CosmosMcpServerStore

            store = CosmosMcpServerStore()
            logger.info("MCP server store backend: Cosmos DB (%s)", store.db_path)
            return store
        except Exception as exc:
            initialization_failed("MCP_STORE_BACKEND")
            logger.error(
                "MCP_STORE_BACKEND=cosmos requested but Cosmos init failed (%s); "
                "falling back to SQLite. Custom MCP servers will NOT persist "
                "across replicas/restarts.",
                exc,
            )
    return SqliteMcpServerStore()


def get_mcp_server_store():
    global _store
    select_backend("MCP_STORE_BACKEND")
    require_cosmos_store(_store, "MCP_STORE_BACKEND")
    if _store is None:
        with _store_lock:
            if _store is None:
                _store = _build_store()
    return require_cosmos_store(_store, "MCP_STORE_BACKEND")
