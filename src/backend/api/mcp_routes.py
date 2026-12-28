"""
MCP Server Catalog REST API
===========================

Endpoints for managing the catalog of Model Context Protocol servers the agent
can reach. Surfaces two classes of server:

  built-in  — shipped statically in core/config.MCP_SERVERS. Always listed,
              cannot be deleted, but can be toggled on/off (override persisted).
  custom    — added at runtime by an operator (name + URL + transport +
              optional bearer token). Full CRUD.

Endpoints:
- GET    /api/mcp-servers/health            - no-auth probe
- GET    /api/mcp-servers/                  - list built-in + custom servers
- POST   /api/mcp-servers/                  - add a custom server
- PUT    /api/mcp-servers/{key}             - update a custom server
- DELETE /api/mcp-servers/{key}             - delete a custom server
- POST   /api/mcp-servers/{key}/toggle      - enable/disable (built-in or custom)
- POST   /api/mcp-servers/test              - test a connection (transient, no save)
- GET    /api/mcp-servers/tools             - list all tools from all enabled servers
- GET    /api/mcp-servers/prompts           - list all prompts from all enabled servers

Mutations clear the agent's MCP tool cache so the next run reloads tools.
"""

import asyncio
import logging
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from auth.dependencies import get_current_user
from auth.mcp_admin import require_mcp_admin
from auth.models import UserSession
from core import config
from services import mcp_admin
from services.mcp_server_store import (
    VALID_AUTH_MODES,
    VALID_TRANSPORTS,
    get_mcp_server_store,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/mcp-servers", tags=["mcp-servers"])
_TOOLBOX_SOURCE_PREFIX = "toolbox-source:"
AdminUser = Annotated[UserSession, Depends(require_mcp_admin)]


async def _admin_call(operation, *args, **kwargs):
    from services.mcp_native_policy import NativeConnectionError

    try:
        return await asyncio.to_thread(operation, *args, **kwargs)
    except mcp_admin.McpAdminError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
    except NativeConnectionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ValueError:
        raise HTTPException(status_code=503, detail="MCP administrator configuration is unavailable") from None
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=503, detail="MCP configuration storage is unavailable") from None


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------


class NativeSettings(BaseModel):
    execution_mode: Literal["local", "foundry"] = "local"
    project_connection_id: str | None = Field(default=None, max_length=256)
    allowed_tools: list[str] = Field(default_factory=list, max_length=50)
    headers: dict[str, str] = Field(default_factory=dict, max_length=1)


class ServerCreate(NativeSettings):
    name: str = Field(..., min_length=1, max_length=120)
    url: str = Field(..., min_length=1)
    transport: str = "streamable-http"
    auth_mode: str = "none"
    bearer_token: Optional[str] = None
    entra_audience: Optional[str] = None
    entra_scope: Optional[str] = None
    timeout_seconds: Optional[int] = None
    approval_mode: str = "never"
    enabled: bool = True


class ServerUpdate(BaseModel):
    execution_mode: Literal["local", "foundry"] | None = None
    project_connection_id: str | None = Field(default=None, max_length=256)
    allowed_tools: list[str] | None = Field(default=None, max_length=50)
    headers: dict[str, str] | None = Field(default=None, max_length=1)
    name: Optional[str] = None
    url: Optional[str] = None
    transport: Optional[str] = None
    auth_mode: Optional[str] = None
    # None = leave unchanged, "" = clear, value = replace
    bearer_token: Optional[str] = None
    entra_audience: Optional[str] = None
    entra_scope: Optional[str] = None
    timeout_seconds: Optional[int] = None
    approval_mode: Optional[str] = None
    enabled: Optional[bool] = None


class ToggleRequest(BaseModel):
    enabled: bool


class TestRequest(NativeSettings):
    url: str = Field(..., min_length=1)
    transport: str = "streamable-http"
    auth_mode: str = "none"
    bearer_token: Optional[str] = None
    entra_audience: Optional[str] = None
    entra_scope: Optional[str] = None
    approval_mode: str | None = None
    timeout_seconds: int | None = Field(default=None, ge=1, le=25)


class ConnectRequest(BaseModel):
    # Optional one-shot token update while connecting bearer-mode servers.
    bearer_token: Optional[str] = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _clear_agent_cache() -> None:
    """Best-effort: drop the agent's cached MCP tools so changes take effect."""
    try:
        from services.agent_runner import clear_mcp_cache

        clear_mcp_cache()
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning(f"Failed to clear MCP tool cache: {exc}")


def _builtin_servers(store) -> list:
    """Built-in servers and routed source controls with persisted overrides."""
    servers = getattr(config, "MCP_SERVERS", None) or {}
    overrides = store.builtin_overrides(strict=True)
    out = []

    def append_server(key, cfg, enabled):
        auth_mode = cfg.get("auth_mode") or "none"
        out.append({
            "key": key,
            "name": cfg.get("name", key),
            "url": cfg.get("url"),
            "transport": cfg.get("transport", "sse"),
            "auth_mode": auth_mode,
            "approval_mode": cfg.get("approval_mode") or "never",
            "enabled": enabled,
            "builtin": True,
            "has_token": False,
            "has_entra": auth_mode == "entra_client_credentials",
            "entra_audience": cfg.get("entra_audience"),
            "entra_scope": cfg.get("entra_scope"),
            "auth_connected": False,
            "auth_principal": None,
            "auth_connected_at": None,
            "timeout_seconds": None,
            "description": cfg.get("description"),
            "origin": "builtin",
            "configuration_status": "configured",
            "discovery_status": "not_tested",
            "cost_status": "not_tested",
            "tested_fingerprint": None,
            "tested_at": None,
        })

    for key, cfg in servers.items():
        enabled = overrides.get(key, cfg.get("enabled", False))
        if cfg.get("toolbox"):
            enabled = enabled and not config.toolbox_sources_disabled(cfg, overrides)
            cfg = {**cfg, "description": (
                "Shared Toolbox: enable all listed sources to use it."
            )}
        append_server(key, cfg, enabled)
        if cfg.get("toolbox"):
            names = cfg.get("toolbox_source_names", {})
            for source in cfg.get("toolbox_sources", ()):
                source_cfg = {**cfg, "name": f"{names.get(source, source)} (Toolbox source)",
                              "description": "Disabling any source disables the shared Toolbox for your account."}
                append_server(_TOOLBOX_SOURCE_PREFIX + source, source_cfg, overrides.get(source, True))
    return out


def _build_auth_headers(
    *,
    auth_mode: str,
    bearer_token: Optional[str] = None,
    entra_audience: Optional[str] = None,
    entra_scope: Optional[str] = None,
) -> Optional[dict]:
    mode = (auth_mode or "none").strip().lower()
    if mode not in VALID_AUTH_MODES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"auth_mode must be one of {sorted(VALID_AUTH_MODES)}",
        )
    if mode == "none":
        return None
    if mode == "bearer":
        token = (bearer_token or "").strip()
        if not token:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="bearer_token is required for auth_mode=bearer",
            )
        return {"Authorization": f"Bearer {token}"}

    scope = (entra_scope or "").strip()
    audience = (entra_audience or "").strip().rstrip("/")
    if not scope and audience:
        scope = f"{audience}/.default"
    if not scope:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="entra_scope or entra_audience is required for auth_mode=entra_client_credentials",
        )
    try:
        from utils.cached_clients import get_azure_credential

        token = get_azure_credential().get_token(scope)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Failed to acquire Entra token: {exc}",
        )
    return {"Authorization": f"Bearer {token.token}"}


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.get("/health")
async def mcp_servers_health():
    """No-auth health probe."""
    from core.config import store_backend_diagnostics

    store = get_mcp_server_store()
    return {
        "service": "mcp-servers",
        "status": "healthy",
        "db_path": str(store.db_path),
        **store_backend_diagnostics(store, "MCP_STORE_BACKEND", "COSMOS_MCP_CONTAINER"),
    }


@router.get("/")
async def list_servers(user=Depends(get_current_user)):
    """List built-in and custom MCP servers."""
    store = get_mcp_server_store()

    # builtin_overrides() + list_custom() are sync store reads (Cosmos network
    # calls when MCP_STORE_BACKEND=cosmos) — run them off the event loop.
    def _gather():
        import os

        from services.mcp_native_policy import validate_custom

        customs = []
        for server in store.list_custom(strict=True):
            data = server.to_dict(redact_token=True)
            ready = False
            if server.execution_mode == "foundry":
                try:
                    validate_custom(server.to_dict(redact_token=False))
                    ready = server.enabled and os.getenv("HARIS_MCP_EXECUTION", "foundry").strip().lower() == "foundry"
                except ValueError:
                    data["configuration_status"] = "review_required"
            data["next_request_ready"] = ready
            customs.append(data)
        return _builtin_servers(store), customs

    builtins, customs = await _admin_call(_gather)
    return {
        "builtin": builtins,
        "custom": customs,
        "transports": sorted(VALID_TRANSPORTS),
        "auth_modes": sorted(VALID_AUTH_MODES),
        # Only the two meaningful modes are OFFERED to the UI. "auto" is still
        # accepted on write for backward-compat, but it behaves like "never"
        # (no forced approval) — the framework has no "auto" approval concept.
        "approval_modes": ["never", "always"],
    }


@router.post("/", status_code=status.HTTP_201_CREATED)
async def add_server(body: ServerCreate, user=Depends(get_current_user)):
    """Add a custom MCP server."""
    store = get_mcp_server_store()
    try:
        server = await asyncio.to_thread(
            lambda: store.add(
                name=body.name,
                url=body.url,
                transport=body.transport,
                auth_mode=(body.auth_mode or ("bearer" if body.bearer_token else "none")),
                enabled=body.enabled,
                approval_mode=("always" if body.execution_mode == "foundry"
                               and "approval_mode" not in body.model_fields_set else body.approval_mode),
                bearer_token=body.bearer_token,
                entra_audience=body.entra_audience,
                entra_scope=body.entra_scope,
                timeout_seconds=body.timeout_seconds,
                execution_mode=body.execution_mode,
                project_connection_id=body.project_connection_id,
                allowed_tools=body.allowed_tools,
                headers=body.headers,
            )
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    _clear_agent_cache()
    return server.to_dict(redact_token=True)


@router.get("/foundry-connections")
async def foundry_connections(user=Depends(get_current_user)):
    """Read administrator-approved choices only; never enumerate project secrets."""
    import os

    from services.mcp_native_policy import ARM_MCP_URL, ARM_READ_TOOLS, connection_policy

    try:
        policy = connection_policy()
    except ValueError:
        raise HTTPException(status_code=503, detail="Native MCP administrator connection policy is invalid")
    choices = []
    for connection, settings in sorted(policy.items()):
        cap = settings.get("allowed_tools")
        if settings["url"] == ARM_MCP_URL:
            cap = sorted(ARM_READ_TOOLS if cap is None else ARM_READ_TOOLS.intersection(cap))
        choices.append({"project_connection_id": connection, "url": settings["url"],
                        "allowed_tools": cap})
    return {"connections": choices,
            "execution_enabled": os.getenv("HARIS_MCP_EXECUTION", "foundry").strip().lower() == "foundry"}


@router.get("/admin/managed-identities", response_model=mcp_admin.ManagedIdentityList)
async def admin_managed_identities(request: Request, user: AdminUser):
    if request.query_params:
        raise HTTPException(status_code=422, detail="Identity selectors are not supported; use the configured project")
    return await _admin_call(mcp_admin.managed_identities, user)


@router.get("/connectors", response_model=mcp_admin.ConnectorList)
async def connector_presets(user: Annotated[UserSession, Depends(get_current_user)]):
    return await _admin_call(mcp_admin.connectors)


@router.get("/admin/existing-connections", response_model=mcp_admin.ExistingConnectionList)
async def existing_connection_choices(user: AdminUser):
    return await _admin_call(mcp_admin.existing_connections, user)


@router.post("/admin/connect", response_model=mcp_admin.ConnectResult)
async def unified_connect(
    body: mcp_admin.UnifiedConnectRequest,
    user: Annotated[UserSession, Depends(get_current_user)],
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=36, max_length=36)],
):
    from uuid import UUID

    try:
        operation_id = str(UUID(idempotency_key))
    except ValueError:
        return JSONResponse(status_code=422, content=mcp_admin.ConnectResult(
            operation_id=idempotency_key, error=mcp_admin.ConnectError(
                code="invalid_idempotency_key", retryable=False)).model_dump())
    result, code = await asyncio.to_thread(mcp_admin.connect, user, body, operation_id)
    if result.status == "complete":
        _clear_agent_cache()
    return JSONResponse(status_code=code, content=result.model_dump())


@router.get("/admin/capabilities", response_model=mcp_admin.Capabilities)
async def admin_capabilities(user: Annotated[UserSession, Depends(get_current_user)]):
    return mcp_admin.capabilities(user)


@router.get("/admin/foundry-connections", response_model=mcp_admin.ConnectionList)
async def admin_connections(user: AdminUser):
    return await _admin_call(mcp_admin.list_connections, user)


@router.post("/admin/foundry-connections", status_code=201, response_model=mcp_admin.ConnectionRecord)
async def admin_create_connection(body: mcp_admin.ConnectionSetup, user: AdminUser):
    return await _admin_call(mcp_admin.setup_connection, user, body, create=True)


@router.post("/admin/foundry-connections/import", status_code=201, response_model=mcp_admin.ConnectionRecord)
async def admin_import_connection(body: mcp_admin.ConnectionSetup, user: AdminUser):
    return await _admin_call(mcp_admin.setup_connection, user, body, create=False)


@router.post("/admin/foundry-connections/{name}/test", response_model=mcp_admin.DiscoveryResult,
             response_model_exclude_none=True)
async def admin_test_connection(name: str, user: AdminUser):
    try:
        return await mcp_admin.test_connection(user, name)
    except mcp_admin.McpAdminError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
    except ValueError:
        raise HTTPException(status_code=409, detail="Connection metadata could not be verified") from None


@router.put("/admin/foundry-connections/{name}/approval",
            response_model=mcp_admin.ConnectionRecord | mcp_admin.RevocationRecord)
async def admin_connection_approval(name: str, body: mcp_admin.ApprovalRequest, user: AdminUser):
    result = await _admin_call(mcp_admin.set_approval, user, name, body)
    _clear_agent_cache()
    return result


@router.put("/{key}")
async def update_server(key: str, body: ServerUpdate, user=Depends(get_current_user)):
    """Update a custom MCP server. Built-in servers cannot be edited here."""
    store = get_mcp_server_store()
    fields = body.model_dump(exclude_unset=True)

    # Bundle the lookup + write so the sync store I/O runs in one worker thread.
    def _do():
        if store.get_custom(key) is None:
            # Disallow editing built-ins via this route (use /toggle for enable state).
            if key in (getattr(config, "MCP_SERVERS", None) or {}):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Built-in servers cannot be edited; use the toggle endpoint.",
                )
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Server not found")
        try:
            updated = store.update(key, **fields)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
        if updated is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Server not found")
        return updated

    updated = await asyncio.to_thread(_do)
    _clear_agent_cache()
    return updated.to_dict(redact_token=True)


@router.delete("/{key}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_server(key: str, user=Depends(get_current_user)):
    """Delete a custom MCP server. Built-in servers cannot be deleted."""
    store = get_mcp_server_store()

    def _do():
        if store.get_custom(key) is None and key in (getattr(config, "MCP_SERVERS", None) or {}):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Built-in servers cannot be deleted; disable them instead.",
            )
        if not store.remove(key):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Server not found")

    await asyncio.to_thread(_do)
    _clear_agent_cache()
    return None


@router.post("/{key}/toggle")
async def toggle_server(key: str, body: ToggleRequest, user=Depends(get_current_user)):
    """Enable or disable a server. Works for both built-in and custom servers."""
    store = get_mcp_server_store()

    def _do():
        servers = getattr(config, "MCP_SERVERS", None) or {}
        routed_sources = {source for cfg in servers.values() if cfg.get("toolbox")
                          for source in cfg.get("toolbox_sources", ())}
        source = key.removeprefix(_TOOLBOX_SOURCE_PREFIX) if key.startswith(_TOOLBOX_SOURCE_PREFIX) else None
        if source in routed_sources:
            if not store.set_builtin_enabled(source, body.enabled):
                raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                                    detail="Could not update Toolbox source preference")
        elif key in servers and store.get_custom(key) is None:
            cfg = servers[key]
            if cfg.get("toolbox") and body.enabled:
                overrides = store.builtin_overrides(strict=True)
                if config.toolbox_sources_disabled(cfg, overrides):
                    raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                                        detail="Enable all Toolbox sources before enabling the shared Toolbox")
            if not store.set_builtin_enabled(key, body.enabled) and cfg.get("toolbox"):
                raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                                    detail="Could not update Toolbox preference")
        elif not store.set_enabled(key, body.enabled):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Server not found")

    await asyncio.to_thread(_do)
    _clear_agent_cache()
    return {"key": key, "enabled": body.enabled}


@router.post("/test")
async def test_connection(body: TestRequest, user=Depends(get_current_user)):
    """Try to connect to an MCP server and list its tools. Nothing is saved."""
    from services.mcp_native_policy import validate_custom

    try:
        validate_custom(body.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if body.execution_mode == "foundry":
        from services.mcp_foundry_test import test_foundry_connection

        return await test_foundry_connection(body.model_dump())
    from mcp_handlers.mcp_client import ServerConnection

    transport = (body.transport or "streamable-http").strip().lower()
    if transport not in VALID_TRANSPORTS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"transport must be one of {sorted(VALID_TRANSPORTS)}",
        )

    headers = _build_auth_headers(
        auth_mode=body.auth_mode or ("bearer" if body.bearer_token else "none"),
        bearer_token=body.bearer_token,
        entra_audience=body.entra_audience,
        entra_scope=body.entra_scope,
    )

    conn = ServerConnection(body.url, transport_type=transport, headers=headers)
    result = {"execution_mode": "local", "test_kind": "local_discovery"}
    try:
        connected = await conn.connect()
        if not connected:
            return {**result, "ok": False, "connected": False, "status": "failed", "error": "Failed to connect to server"}
        tools = await conn.list_tools()
        tool_names = [tool.get("name", "unknown") if isinstance(tool, dict)
                      else getattr(tool, "name", "unknown") for tool in (tools or [])]
        return {**result, "ok": True, "connected": True, "status": "discovered",
                "tool_count": len(tool_names), "tools": tool_names[:50]}
    except Exception as exc:
        logger.info(f"MCP test connection failed for {body.url}: {exc}")
        return {**result, "ok": False, "connected": False, "status": "failed", "error": str(exc)}
    finally:
        try:
            await conn.cleanup()
        except Exception:
            pass


@router.post("/{key}/connect")
async def connect_server(key: str, body: ConnectRequest, user=Depends(get_current_user)):
    """Establish/authenticate a stored custom MCP server and persist auth state."""
    from mcp_handlers.mcp_client import ServerConnection

    store = get_mcp_server_store()

    def _resolve_server():
        server = store.get_custom(key)
        if server is None:
            if key in (getattr(config, "MCP_SERVERS", None) or {}):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Built-in servers do not support manual connect.",
                )
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Server not found")
        if body.bearer_token is not None:
            if server.execution_mode == "foundry":
                raise HTTPException(status_code=400, detail="Foundry MCP does not accept backend tokens")
            updated = store.update(key, bearer_token=body.bearer_token)
            if updated is not None:
                return updated
        return server

    server = await asyncio.to_thread(_resolve_server)

    if server.execution_mode == "foundry":
        from services.mcp_foundry_test import test_foundry_connection

        try:
            return await test_foundry_connection(server.to_dict(redact_token=False))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    headers = _build_auth_headers(
        auth_mode=server.auth_mode,
        bearer_token=server.bearer_token,
        entra_audience=server.entra_audience,
        entra_scope=server.entra_scope,
    )

    conn = ServerConnection(server.url, transport_type=server.transport, headers=headers)
    try:
        connected = await conn.connect()
        if not connected:
            await asyncio.to_thread(store.set_auth_connection, key, False, None)
            return {"ok": False, "error": "Failed to connect to server"}
        tools = await conn.list_tools()
        await asyncio.to_thread(
            store.set_auth_connection,
            key,
            True,
            "Managed identity" if server.auth_mode == "entra_client_credentials" else "Connected",
        )
        return {
            "ok": True,
            "tool_count": len(tools or []),
            "connected": True,
        }
    except HTTPException:
        await asyncio.to_thread(store.set_auth_connection, key, False, None)
        raise
    except Exception as exc:
        await asyncio.to_thread(store.set_auth_connection, key, False, None)
        return {"ok": False, "error": str(exc), "connected": False}
    finally:
        try:
            await conn.cleanup()
        except Exception:
            pass


@router.post("/{key}/disconnect")
async def disconnect_server(key: str, user=Depends(get_current_user)):
    """Clear persisted auth/connect state for a stored custom MCP server."""
    store = get_mcp_server_store()

    def _disconnect():
        server = store.get_custom(key)
        if server is None:
            if key in (getattr(config, "MCP_SERVERS", None) or {}):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Built-in servers do not support manual disconnect.",
                )
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Server not found")
        updated = store.set_auth_connection(key, False, None)
        if updated is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Server not found")
        return updated

    updated = await asyncio.to_thread(_disconnect)
    return {"ok": True, "key": updated.key, "connected": updated.auth_connected}


@router.get("/tools")
async def list_all_tools(user=Depends(get_current_user)):
    """List all tools from all enabled MCP servers."""
    from services.agent_runner import get_mcp_tool_functions_cached

    try:
        handlers, definitions = get_mcp_tool_functions_cached()
        return {
            "total_tools": len(definitions),
            "tools": [
                {
                    "name": tool.get("name", "unknown"),
                    "description": tool.get("description", ""),
                    "parameters": tool.get("parameters", {}),
                }
                for tool in definitions
            ],
        }
    except Exception as exc:
        logger.error(f"Failed to list MCP tools: {exc}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to load MCP tools: {str(exc)}",
        )


@router.get("/prompts")
async def list_all_prompts(user=Depends(get_current_user)):
    """List all prompts from all enabled MCP servers."""
    from services.agent_runner import get_mcp_prompts_cached

    try:
        prompts_by_server = get_mcp_prompts_cached()
        all_prompts = []
        for server_key, prompts in prompts_by_server.items():
            for prompt in prompts:
                all_prompts.append({
                    "server": server_key,
                    "name": prompt.get("name", "unknown"),
                    "description": prompt.get("description", ""),
                    "arguments": prompt.get("arguments", []),
                })
        return {
            "total_prompts": len(all_prompts),
            "prompts_by_server": prompts_by_server,
            "prompts": all_prompts,
        }
    except Exception as exc:
        logger.error(f"Failed to list MCP prompts: {exc}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to load MCP prompts: {str(exc)}",
        )
