"""MCP tool and prompt discovery, cache, and approval-mode registration."""

import asyncio
from concurrent import futures as concurrent_futures
import contextvars
import copy
import functools
import json
import logging
import os
import queue
import time
from typing import Any, Dict, Optional

from agent_framework._tools import FunctionTool
from core import config
from core.mcp_catalog import ARM_LEGACY_TOOL_ALIASES
from mcp_handlers.mcp_client import ServerConnection
from . import runner as core
from . import toolbox_policy
from . import native_mcp
from services.store_identity import store_identity
from services.feature_policy import feature_enabled
from services.owner_context import (
    current_identity_tenant_id, current_owner_id, has_current_owner_context,
)
from services.mcp_native_policy import (
    ARM_MCP_URL, ARM_READ_TOOLS, NativeConnectionError, canonical_url, validate_connection_target,
)
from services.runtime_scope import (
    catalog_scope, ui_context, runtime_scope, runtime_state, discovery_scope,
)

logger = logging.getLogger(__name__)

def _is_transient_error(exc: Exception) -> bool:
    """Check if an MCP error is transient and worth retrying."""
    if isinstance(exc, (concurrent_futures.TimeoutError, asyncio.TimeoutError,
                       ConnectionError, OSError)):
        return True
    err_str = str(exc)
    if any(code in err_str for code in ("502", "503", "504")):
        return True
    return False

def get_mcp_tool_functions_from_server(mcp_server_url, transport_type="sse", approval_mode=None, headers=None,
                                       toolbox=False, toolbox_sources=None, server_key=None):
    """
    Load MCP tool definitions and create FunctionTool wrappers from a single server.
    Returns (tools, definitions) where tools are FunctionTool instances with proper schemas.
    """
    tools_list: list = []
    definitions: list = []

    if not mcp_server_url:
        return tools_list, definitions

    bound_identity = store_identity()
    bound_scope = catalog_scope.get()
    headers = dict(headers or {})
    approval_cache = toolbox_policy.ToolboxApprovals() if toolbox else None

    async def _load():
        nonlocal tools_list, definitions
        conn = None
        try:
            discovery_url = mcp_server_url
            if toolbox:
                config.validate_toolbox_endpoint(mcp_server_url, config.PROJECT_ENDPOINT)
                discovery_url = await toolbox_policy.versioned_toolbox_url(mcp_server_url, headers)
                sources = set(toolbox_sources if toolbox_sources is not None else config.MCP_TOOLBOX_SERVERS)
                await toolbox_policy.validate_toolbox_membership(discovery_url, headers, sources)
            conn = ServerConnection(discovery_url, transport_type=transport_type, headers=headers)
            if not await conn.connect():
                raise ConnectionError("MCP discovery connection failed")
            tools = await conn.list_tools()
            if approval_cache is not None:
                approval_cache.record(mcp_server_url, tools)
            for tool_info in tools:
                name = tool_info.get("name", "")
                fn_name = toolbox_policy.function_name(name)
                description = tool_info.get("description", "")
                if toolbox and name == toolbox_policy.SEARCH_TOOL:
                    description = toolbox_policy.TOOL_SEARCH_HINT + (description or "")
                input_schema = tool_info.get("inputSchema", {}) or tool_info.get("input_schema", {})

                needs_approval = toolbox_policy.requires_approval(tool_info, approval_mode, toolbox, mcp_server_url)
                revalidate = (approval_cache is not None
                              and str(approval_mode or "").strip().lower() == "toolbox"
                              and name != toolbox_policy.SEARCH_TOOL and not needs_approval)

                def make_handler(tool_name, server_url, transport, revalidate_approval,
                                 approved_call=False, exposed_name=None):
                    public_name = exposed_name or toolbox_policy.function_name(tool_name)

                    def blocked(reason):
                        return core.safe_tool_output(
                            {"isError": True, "content": [{"type": "text", "text": reason}]},
                            tool_name=tool_name,
                        )

                    async def _async_call(**kwargs):
                        def current_headers():
                            """Refuse a changed catalog. Tools are cached, so sign in with the token of now."""
                            if store_identity() != bound_identity:
                                raise ValueError("MCP tool identity changed; start a new request")
                            if bound_scope is None:
                                return headers
                            effective = core.get_effective_mcp_servers()
                            if runtime_scope(effective) != bound_scope:
                                raise ValueError("MCP catalog/auth changed; reload tools in a new request")
                            return dict(effective[server_key].get("headers") or {}) if server_key else headers

                        auth = current_headers()

                        # Filter out framework-injected kwargs that MCP tools don't expect
                        clean_kwargs = {
                            k: v for k, v in kwargs.items()
                            if k not in ("session", "conversation_id", "agent_name")
                        }
                        logger.debug(
                            f"MCP tool '{tool_name}' raw kwargs keys: {list(kwargs.keys())}, "
                            f"clean_kwargs keys: {list(clean_kwargs.keys())}"
                        )
                        execution_url = server_url
                        if approval_cache is not None:
                            current_url = await toolbox_policy.versioned_toolbox_url(server_url, auth)
                            if current_url != discovery_url:
                                core.clear_mcp_cache()
                                return blocked("Toolbox version changed. Start a new request to refresh tools and approval.")
                            execution_url = discovery_url
                        if approval_cache is not None and revalidate_approval:
                            target_args = (clean_kwargs if tool_name == toolbox_policy.CALL_TOOL
                                           else {"name": tool_name})
                            refusal = toolbox_policy.check_call_tool(
                                server_url, target_args, approval_mode, approval_cache
                            )
                            if refusal:
                                return blocked(refusal)
                            target = toolbox_policy.call_tool_target(target_args)
                            if not target:
                                return blocked("Toolbox target is missing. Run tool_search first.")
                            fresh = await core.mcp_pool.execute_tool(
                                execution_url, transport, toolbox_policy.SEARCH_TOOL,
                                {"query": target, "limit": 10}, headers=auth, allow_retries=False,
                            )
                            current = toolbox_policy.ToolboxApprovals()
                            current.record(execution_url, fresh)
                            refusal = toolbox_policy.check_call_tool(
                                execution_url, target_args, approval_mode, current
                            )
                            if refusal:
                                return blocked(refusal)
                        elif approval_cache is not None and approved_call:
                            target = toolbox_policy.call_tool_target(clean_kwargs)
                            if not target:
                                return blocked("Toolbox target is missing. Run tool_search first.")
                            fresh = await core.mcp_pool.execute_tool(
                                execution_url, transport, toolbox_policy.SEARCH_TOOL,
                                {"query": target, "limit": 10}, headers=auth, allow_retries=False,
                            )
                            current = toolbox_policy.ToolboxApprovals()
                            current.record(execution_url, fresh)
                            if not current.contains(execution_url, target):
                                return blocked("Toolbox target was not found. Run tool_search again.")
                        auth = current_headers()
                        options = {"allow_retries": False} if approval_cache is not None else {}
                        result = await core.mcp_pool.execute_tool(
                            execution_url, transport, tool_name, clean_kwargs, headers=auth, **options
                        )
                        if approval_cache is not None and tool_name == toolbox_policy.SEARCH_TOOL:
                            approval_cache.record(server_url, result)
                        # Emit mcp_ui SSE event if _meta.ui.resourceUri present
                        request_ui = ui_context.get()
                        if request_ui is not None and isinstance(result, dict):
                            core._extract_and_emit_mcp_ui(
                                result,
                                tool_name,
                                request_ui[0],
                                tool_input=clean_kwargs,
                                request_state=request_ui[1],
                            )
                        return core.safe_tool_output(result, tool_name=tool_name)

                    def handler(**kwargs):
                        """MCP tool handler (callable wrapper) with retry for transient errors."""
                        max_attempts = 1 if approval_cache is not None else 2
                        last_error = None

                        for attempt in range(max_attempts):
                            try:
                                # All warm pooled transports live on the dedicated MCP loop.
                                future = asyncio.run_coroutine_threadsafe(
                                    _async_call(**kwargs), core._get_mcp_loop()
                                )
                                return future.result(timeout=300)

                            except Exception as e:
                                last_error = e
                                if attempt < max_attempts - 1 and _is_transient_error(e):
                                    logger.warning(
                                        f"MCP tool '{tool_name}' transient error (attempt {attempt + 1}/{max_attempts}): {e}"
                                    )
                                    time.sleep(2)
                                    logger.info(f"Retrying MCP tool '{tool_name}' (attempt {attempt + 2}/{max_attempts})")
                                    continue

                                # Non-transient or final attempt — return error
                                if isinstance(e, (concurrent_futures.TimeoutError, asyncio.TimeoutError)):
                                    logger.warning(f"MCP tool '{tool_name}' timed out after 300s (server: {server_url})")
                                    return core.safe_tool_output(
                                        f"MCP tool '{public_name}' timed out after 300s. The server may be starting up — try again.",
                                        tool_name=tool_name,
                                    )
                                logger.warning(f"MCP tool '{tool_name}' failed: {e}")
                                return core.safe_tool_output(
                                    f"MCP tool '{public_name}' failed: {e}",
                                    tool_name=tool_name,
                                )

                        # Safety net
                        return core.safe_tool_output(
                            f"MCP tool '{public_name}' failed after {max_attempts} attempts: {last_error}",
                            tool_name=tool_name,
                        )

                    handler.__name__ = public_name
                    handler.__doc__ = description or f"MCP tool: {tool_name}"
                    return handler

                tool_handler = make_handler(
                    name, mcp_server_url, transport_type, revalidate,
                    approved_call=bool(approval_cache is not None and needs_approval and name == toolbox_policy.CALL_TOOL),
                )

                # Wrap as FunctionTool with proper input_model schema so the
                # Agent Framework exposes correct parameters to the model
                ft_kwargs = dict(
                    name=fn_name,
                    description=description or f"MCP tool: {name}",
                    func=tool_handler,
                    input_model=input_schema if input_schema else None,
                )
                if needs_approval:
                    ft_kwargs["approval_mode"] = "always_require"
                ft = FunctionTool(**ft_kwargs)
                ft._haris_runtime_scope = bound_scope
                ft._haris_mcp_server_url = mcp_server_url
                ft._haris_mcp_tool_name = name
                if toolbox:
                    ft._haris_toolbox_version = discovery_url
                tools_list.append(ft)
                definitions.append({
                    "type": "function",
                    "name": fn_name,
                    "description": description,
                    "parameters": input_schema,
                })
                if (toolbox and name == toolbox_policy.CALL_TOOL
                        and str(approval_mode or "").strip().lower() == "toolbox"):
                    approved_description = (
                        "Call a Toolbox tool after human approval. Use for search results requiring approval."
                    )
                    approved = FunctionTool(
                        name=toolbox_policy.APPROVED_CALL_TOOL,
                        description=approved_description,
                        func=make_handler(name, mcp_server_url, transport_type, False, approved_call=True,
                                          exposed_name=toolbox_policy.APPROVED_CALL_TOOL),
                        input_model=input_schema if input_schema else None,
                        approval_mode="always_require",
                    )
                    approved._haris_runtime_scope = bound_scope
                    approved._haris_toolbox_version = discovery_url
                    tools_list.append(approved)
                    definitions.append({"type": "function", "name": toolbox_policy.APPROVED_CALL_TOOL,
                                        "description": approved_description, "parameters": input_schema})
            logger.info(f"Loaded {len(tools_list)} MCP tools from {mcp_server_url}")
        finally:
            if conn is not None:
                await conn.cleanup()

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop and loop.is_running():
        # We're inside an async context (e.g. uvicorn) – schedule and await
        with concurrent_futures.ThreadPoolExecutor() as pool:
            pool.submit(contextvars.copy_context().run, asyncio.run, _load()).result()
    else:
        asyncio.run(_load())

    return tools_list, definitions

def _builtin_server_headers(server_key: str, server_cfg: dict) -> Optional[dict]:
    """Static headers for a built-in server, plus an Entra token when it needs one.

    Static headers matter on their own: the ARM MCP server's
    `x-mcp-toolset: CostManagement,Pricing` opt-in silently disables those
    toolsets if dropped.
    """
    headers = dict(server_cfg.get("headers") or {})
    if server_cfg.get("toolbox"):
        config.validate_toolbox_endpoint(server_cfg.get("url") or "", config.PROJECT_ENDPOINT)
    if server_cfg.get("auth_mode") == "entra_client_credentials":
        from services.mcp_server_store import entra_auth_headers

        auth = entra_auth_headers(
            server_cfg.get("entra_audience"),
            server_cfg.get("entra_scope"),
            label=server_key,
        )
        if auth:
            headers.update(auth)
    return headers or None

def _entra_target(auth_mode, audience, scope) -> Optional[list]:
    """What a server's Entra token is for. This identifies the login; the token itself changes with each renewal."""
    return [audience, scope] if auth_mode == "entra_client_credentials" else None


def get_effective_mcp_servers() -> dict:
    """Merge static built-in servers (config.MCP_SERVERS) with user-added
    custom servers and persisted enable/disable overrides.

    Returns a dict keyed by server_key with normalized fields:
        {url, name, transport, approval_mode, headers, enabled, builtin}

    Built-in servers honor any enabled override saved via the MCP catalog UI.
    Custom servers carry their bearer-token auth headers (if configured).
    """
    servers: dict = {}
    native_servers = native_mcp.configured_servers()
    if set(native_servers) - set(getattr(config, "MCP_SERVERS", None) or {}):
        raise ValueError("Native MCP can only reference configured built-in servers")

    # Built-in servers from static config, with persisted overrides applied.
    builtin_overrides: dict = {}
    store_unavailable = False
    has_toolbox = any(cfg.get("toolbox") for cfg in (getattr(config, "MCP_SERVERS", None) or {}).values())
    try:
        from services.mcp_server_store import get_mcp_server_store
        store = get_mcp_server_store()
        builtin_overrides = store.builtin_overrides(strict=True) if has_toolbox or native_servers else store.builtin_overrides()
    except Exception:
        logger.warning("Could not load MCP server overrides; shared Toolbox and native MCP will be disabled")
        store_unavailable = True
        store = None

    for server_key, server_cfg in (getattr(config, "MCP_SERVERS", None) or {}).items():
        native_settings = native_servers.get(server_key)
        if native_settings:
            native_mcp.validate_server({**server_cfg, "native_mcp": native_settings})
        enabled = server_cfg.get("enabled", False)
        if server_key in builtin_overrides:
            enabled = builtin_overrides[server_key]
        if native_settings and store_unavailable:
            enabled = False
        if server_cfg.get("toolbox") and (
            store_unavailable or config.toolbox_sources_disabled(server_cfg, builtin_overrides)
        ):
            enabled = False
            if not store_unavailable:
                logger.info("Foundry Toolbox disabled for an owner with a disabled routed MCP source")
        servers[server_key] = {
            "url": server_cfg.get("url"),
            "name": server_cfg.get("name", server_key),
            "transport": server_cfg.get("transport", "sse"),
            "approval_mode": server_cfg.get("approval_mode"),
            "toolbox": bool(server_cfg.get("toolbox")),
            "toolbox_sources": server_cfg.get("toolbox_sources", []),
            "supports_prompts": False if native_settings else server_cfg.get("supports_prompts", True),
            "headers": (dict(server_cfg.get("headers") or {}) or None) if native_settings else (
                _builtin_server_headers(server_key, server_cfg) if enabled else dict(server_cfg.get("headers") or {})
            ),
            "entra": _entra_target(server_cfg.get("auth_mode"), server_cfg.get("entra_audience"),
                                   server_cfg.get("entra_scope")),
            "enabled": enabled,
            "builtin": True,
        }
        if native_settings:
            servers[server_key]["native_mcp"] = native_settings

    # Custom, user-added servers from the store.
    if store is not None:
        try:
            for cs in store.list_custom():
                if cs.key in native_servers:
                    raise ValueError("Custom servers cannot replace a configured native MCP server")
                if getattr(cs, "execution_mode", "local") == "foundry":
                    if os.getenv("HARIS_MCP_EXECUTION", "foundry").strip().lower() == "local":
                        continue
                    from services.mcp_native_policy import connection_policy, validate_custom
                    from services.runtime_scope import fingerprint

                    cfg = cs.to_dict(redact_token=False)
                    try:
                        validate_custom(cfg)
                    except ValueError:
                        if cs.enabled:
                            raise NativeConnectionError("Native MCP administrator policy changed. Start a new request after administrator review.") from None
                        continue
                    cfg.pop("bearer_token", None)
                    servers[cs.key] = {
                        **cfg, "supports_prompts": False,
                        "native_policy_fingerprint": fingerprint(connection_policy()),
                        "native_mcp": {"connection_id": cs.project_connection_id,
                                       "allowed_tools": list(cs.allowed_tools)},
                    }
                    continue
                servers[cs.key] = {
                    "url": cs.url,
                    "name": cs.name,
                    "transport": cs.transport,
                    "approval_mode": cs.approval_mode,
                    "headers": cs.headers() if cs.enabled else None,
                    "entra": _entra_target(cs.auth_mode, cs.entra_audience, cs.entra_scope),
                    "enabled": cs.enabled,
                    "builtin": False,
                }
        except NativeConnectionError:
            raise
        except Exception as e:
            logger.warning(f"Failed to load custom MCP servers: {e}")

    if not servers and getattr(config, "MCP_SERVER_URL", ""):
        servers["legacy"] = {"url": config.MCP_SERVER_URL, "name": "legacy", "transport": "sse", "enabled": True, "headers": None,
                             "approval_mode": "never"}
    return servers

def get_mcp_tool_functions_for_all_servers():
    """Compatibility entry point through the scoped discovery cache."""
    return get_mcp_tool_functions_cached()


def get_mcp_tool_functions_cached():
    effective = core.get_effective_mcp_servers()
    scope = runtime_scope(effective)
    state = runtime_state(scope)
    if state is None:
        return [], []
    with state.lock, discovery_scope(scope):
        enabled = {k: v for k, v in effective.items() if v.get("enabled") and v.get("url")}
        state.failed.intersection_update(enabled)
        for key, cfg in enabled.items():
            settings = cfg.get("native_mcp")
            if settings and settings.get("connection_id"):
                if cfg.get("execution_mode") == "foundry":
                    from services.mcp_native_policy import validate_custom

                    try:
                        validate_custom(cfg)
                    except ValueError:
                        raise NativeConnectionError("Native MCP administrator policy changed. Start a new request after administrator review.") from None
                validate_connection_target(settings["connection_id"], cfg["url"])
            if key in state.tools and key not in state.failed:
                continue
            if cfg.get("native_mcp"):
                tool = native_mcp.make_tool(key, cfg)
                tool._haris_runtime_scope = scope
                state.tools[key] = ([tool], [{
                    "name": key, "description": cfg.get("name", key), "type": "mcp",
                }])
                state.failed.discard(key)
                continue
            try:
                extra = ({"toolbox": True, "toolbox_sources": cfg.get("toolbox_sources", [])}
                         if cfg.get("toolbox") else {})
                state.tools[key] = core.get_mcp_tool_functions_from_server(
                    cfg["url"], transport_type=cfg.get("transport", "sse"),
                    approval_mode=cfg.get("approval_mode"), headers=cfg.get("headers"), server_key=key, **extra)
                state.failed.discard(key)
            except Exception:
                state.failed.add(key)
                logger.warning("MCP tool discovery failed for %s; retry on next request", key)
        handlers, definitions = [], []
        native_labels = set()
        for key in enabled:
            h, d = state.tools.get(key, ([], []))
            for tool in h:
                contract = native_mcp.tool_contract(tool)
                if contract is not None:
                    label = contract["server_label"]
                    if label in native_labels:
                        raise NativeConnectionError(
                            "Two enabled Foundry MCP connections use the same model label. "
                            "Disable one connection and start a new request."
                        )
                    native_labels.add(label)
            handlers.extend(h)
            definitions.extend(d)
        return handlers, definitions

def _discover_mcp_prompts_from_server(server_key: str, server_url: str, transport_type: str = "sse", headers: Optional[Dict[str, str]] = None) -> list:
    """Discover available prompts from a single MCP server. Returns list of prompt metadata dicts."""
    prompts: list = []
    if not server_url:
        return prompts

    async def _load():
        nonlocal prompts
        conn = ServerConnection(server_url, transport_type=transport_type, headers=headers)
        try:
            if not await conn.connect():
                raise ConnectionError("MCP prompt discovery connection failed")
            prompts = await conn.list_prompts()
        finally:
            await conn.cleanup()

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop and loop.is_running():
        with concurrent_futures.ThreadPoolExecutor() as pool:
            pool.submit(contextvars.copy_context().run, asyncio.run, _load()).result()
    else:
        asyncio.run(_load())

    return prompts

def _discover_all_mcp_prompts() -> Dict[str, list]:
    return get_mcp_prompts_cached()


def get_mcp_prompts_cached() -> Dict[str, list]:
    effective = core.get_effective_mcp_servers()
    scope = runtime_scope(effective)
    state = runtime_state(scope)
    if state is None:
        return {}
    with state.lock:
        enabled = {
            k: v for k, v in effective.items()
            if v.get("enabled") and v.get("url") and v.get("supports_prompts", True)
        }
        state.prompt_failed.intersection_update(enabled)
        for key, cfg in enabled.items():
            if key in state.prompts and key not in state.prompt_failed:
                continue
            try:
                state.prompts[key] = _discover_mcp_prompts_from_server(
                    key, cfg["url"], cfg.get("transport", "sse"), headers=cfg.get("headers"))
                state.prompt_failed.discard(key)
            except Exception:
                state.prompt_failed.add(key)
                logger.debug("MCP prompt discovery failed for %s; retry on next request", key)
        return {key: state.prompts[key] for key in enabled if state.prompts.get(key)}

def list_mcp_tools() -> str:
    """List all available tools from connected MCP servers.

    Returns a JSON summary of tools grouped by server, including each tool's
    name, description, and parameters.
    This shows what the agent can do across all enabled MCP servers.
    """
    effective = core.get_effective_mcp_servers()
    try:
        handlers, definitions = core.get_mcp_tool_functions_cached()
    except Exception as e:
        return json.dumps({"error": f"Failed to load MCP tools: {str(e)}"})

    servers_checked = [
        key for key, cfg in effective.items() if cfg.get("enabled")
    ]
    if not definitions:
        return json.dumps({
            "message": "No MCP tools available.",
            "servers_checked": servers_checked,
            "tools_by_server": {},
            "all_tools": []
        })

    summary: Dict[str, Any] = {
        "total_tools": 0,
        "tools_by_server": {},
        "all_tools": []
    }

    scope = runtime_scope(effective)
    state = runtime_state(scope)
    grouped_count = 0

    if state is not None:
        with state.lock:
            for server_key, cfg in effective.items():
                if not cfg.get("enabled") or not cfg.get("url"):
                    continue
                if server_key in state.failed:
                    continue

                pair = state.tools.get(server_key)
                if not pair:
                    continue
                _, server_definitions = pair
                if not server_definitions:
                    continue

                display_name = str(cfg.get("name") or server_key)
                server_tools = []
                for tool_def in server_definitions:
                    tool_info = {
                        "name": tool_def.get("name", "unknown"),
                        "description": tool_def.get("description", ""),
                        "parameters": tool_def.get("parameters", {})
                    }
                    server_tools.append(tool_info)
                    summary["all_tools"].append({**tool_info, "server_name": display_name})
                    grouped_count += 1
                summary["tools_by_server"].setdefault(display_name, []).extend(server_tools)

    if grouped_count == 0:
        for tool_def in definitions:
            tool_info = {
                "name": tool_def.get("name", "unknown"),
                "description": tool_def.get("description", ""),
                "parameters": tool_def.get("parameters", {})
            }
            summary["all_tools"].append({**tool_info, "server_name": "unknown"})
        summary["total_tools"] = len(summary["all_tools"])
    else:
        summary["total_tools"] = grouped_count

    return json.dumps(summary, indent=2)
def list_mcp_prompts() -> str:
    """List all available prompts from connected MCP servers.

    Returns a JSON summary of prompts grouped by server, including each prompt's
    name, description, and required arguments.
    Use get_mcp_prompt to retrieve a specific prompt's content.
    """
    catalog = core.get_mcp_prompts_cached()
    if not catalog:
        return json.dumps({"message": "No MCP servers expose prompts.", "servers_checked": list(
            k for k, v in core.get_effective_mcp_servers().items() if v.get("enabled")
        )})
    # Build a readable summary
    summary: Dict[str, Any] = {}
    for server_key, prompts in catalog.items():
        server_name = core.get_effective_mcp_servers().get(server_key, {}).get("name", server_key)
        summary[server_name] = [
            {
                "name": p.get("name", ""),
                "description": p.get("description", ""),
                "arguments": p.get("arguments", []),
            }
            for p in prompts
        ]
    return json.dumps(summary, indent=2)

def get_mcp_prompt(server_name: str, prompt_name: str, arguments: str = "") -> str:
    """Retrieve a specific prompt from an MCP server by name.

    Args:
        server_name: The server key or display name (e.g. 'aro_mcp' or 'Haris ARO MCP Server').
        prompt_name: The exact prompt name as returned by list_mcp_prompts.
        arguments: Optional JSON string of arguments to fill prompt template variables, e.g. '{"cluster_name": "my-cluster"}'.

    Returns:
        The prompt messages as JSON (list of {role, content} objects).
    """
    # Resolve server key from name or key
    effective = core.get_effective_mcp_servers()
    server_key = None
    for k, cfg in effective.items():
        if k == server_name or cfg.get("name", "") == server_name:
            server_key = k
            break
    if not server_key:
        return json.dumps({"error": f"Unknown MCP server: {server_name}"})

    server_cfg = effective[server_key]
    if not server_cfg.get("enabled") or not server_cfg.get("url"):
        return json.dumps({"error": f"Server '{server_name}' is not enabled or has no URL"})

    # Parse arguments
    parsed_args = None
    if arguments and arguments.strip():
        try:
            parsed_args = json.loads(arguments)
        except json.JSONDecodeError:
            return json.dumps({"error": f"Invalid JSON in arguments: {arguments}"})

    async def _fetch():
        conn = ServerConnection(
            server_cfg["url"],
            transport_type=server_cfg.get("transport", "sse"),
            headers=server_cfg.get("headers")
        )
        try:
            if not await conn.connect():
                raise ConnectionError("MCP prompt connection failed")
            return await conn.get_prompt(prompt_name, parsed_args)
        finally:
            await conn.cleanup()

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    try:
        if loop and loop.is_running():
            with concurrent_futures.ThreadPoolExecutor() as pool:
                messages = pool.submit(contextvars.copy_context().run, asyncio.run, _fetch()).result()
        else:
            messages = asyncio.run(_fetch())
        return json.dumps(messages, indent=2)
    except Exception as e:
        logger.error(f"Failed to get prompt '{prompt_name}' from {server_key}: {e}")
        return json.dumps({"error": str(e)})


def _adx_configured() -> bool:
    from user_functions import query_adx_strict

    return bool(query_adx_strict.ADX_CLUSTER_URL and query_adx_strict.ADX_DATABASE)


def _arm_mcp_covered_tools(mcp_handlers: list) -> set[str]:
    """Names of local ARM-modeled tools that a connected ARM MCP tool already provides."""
    names: set[str] = set()
    for tool in mcp_handlers:
        contract = native_mcp.tool_contract(tool)
        if contract is None:
            if not isinstance(tool, FunctionTool):
                continue
            contract = {
                "server_url": getattr(tool, "_haris_mcp_server_url", ""),
                "allowed_tools": [getattr(tool, "_haris_mcp_tool_name", "")],
            }
        try:
            if canonical_url(str(contract.get("server_url") or "")) != ARM_MCP_URL:
                continue
        except ValueError:
            continue
        for name in contract.get("allowed_tools") or ():
            remote_name = str(name).rsplit("__", 1)[-1]
            names.update(ARM_LEGACY_TOOL_ALIASES.get(remote_name, (remote_name,)))
    return names & ARM_READ_TOOLS


def _build_tools_list(event_queue: queue.Queue, request_ui_state: dict[str, bool]) -> list:
    """Assemble local functions, MCP wrappers, and opt-in native MCP tools."""
    from services.weekly_digest_access import get_latest_weekly_digest

    local_tool_functions = [
        core.query_adx_database,
        core.query_resource_graph,
        core.generate_azure_resource_csv,
        core.generate_azure_resource_json,
        core.generate_advisor_recommendations_json,
        core._wrap_chart_tool(core.robust_analyze_timeseries_anomalies, event_queue, request_ui_state),
        core._wrap_chart_tool(core.analyze_multivariate_anomalies, event_queue, request_ui_state),
        core.rank_anomaly_drivers,
        core.correlate_changes_with_anomalies,
        core.get_kql_reference,
        core.propose_new_skill,
        core.propose_skill_update,
        list_mcp_tools,
        list_mcp_prompts,
        get_mcp_prompt,
        core.session_search,
        core.session_scroll,
        core.session_recent,
        core.remember,
        core.remember_correction,
        core.update_memory,
        FunctionTool(name="forget", func=core.forget, approval_mode="always_require"),
        core.list_cost_datasets,
        core.summarize_cost_dataset,
        core.query_cost_items,
        core.analyze_cost_kpis,
        core.analyze_live_cost_kpis,
        # ARM-modeled Cost Management & Pricing tools (in-process, managed identity)
        core.forecast_costs,
        core.list_dimensions,
        core.list_budgets,
        core.get_budget,
        core.list_alerts,
        core.list_benefit_utilization,
        core.get_benefit_recommendations,
        core.list_reservation_transactions,
        core.get_retail_prices,
        # Haris Preflight: grounded IaC cost review of a pull request
        core.review_iac_change,
        # Demo-data-driven FinOps harness tools (w2-capabilities)
        core.forecast_month_end,
        core.forecast_costs_demo,
        core.forecast_confidence_bands,
        core.calculate_budget_variance,
        core.analyze_azure_ai_costs,
        core.analyze_ptu_payg_break_even,
        core.suggest_ai_model_mix_optimization,
        core.estimate_ai_conversation_cost,
        core.analyze_commitment_savings,
        core.allocate_costs,
        core.calculate_unit_costs,
        core.get_carbon_impact,
        # Action proposals (create-only; execution is a separate human-approved step)
        core.propose_action,
    ]

    if has_current_owner_context() and feature_enabled(
        "weekly_insights", current_owner_id(), current_identity_tenant_id(),
    ):
        local_tool_functions.insert(0, get_latest_weekly_digest)

    if getattr(config, "WIDGETS_ENABLED", True):
        from user_functions.render_widget_tool import make_render_widget
        local_tool_functions.append(make_render_widget(event_queue, request_ui_state))

    mcp_handlers: list = []
    try:
        cached_handlers, _ = core.get_mcp_tool_functions_cached()
        for cached in cached_handlers:
            if not isinstance(cached, FunctionTool):
                mcp_handlers.append(cached)
                continue
            request_tool = copy.copy(cached)
            def bind_ui(func):
                @functools.wraps(func)
                def call(**kwargs):
                    token = ui_context.set((event_queue, request_ui_state))
                    try:
                        return func(**kwargs)
                    finally:
                        ui_context.reset(token)
                return call
            request_tool.func = bind_ui(cached.func)
            mcp_handlers.append(request_tool)
    except NativeConnectionError:
        raise
    except Exception as mcp_err:
        if native_mcp.configured_servers():
            raise
        logger.warning(f"MCP tool init failed (continuing without MCP tools): {mcp_err}")

    if not _adx_configured():
        # Without a cluster these tools can only fail, and offering them invites a dead-end fallback.
        adx_only = {id(core.query_adx_database), id(core.get_kql_reference)}
        local_tool_functions = [t for t in local_tool_functions if id(t) not in adx_only]

    covered = _arm_mcp_covered_tools(mcp_handlers)
    if covered:
        superseded = {id(getattr(core, name)) for name in covered}
        local_tool_functions = [t for t in local_tool_functions if id(t) not in superseded]
        logger.info("ARM MCP connected; local duplicates disabled: %s", sorted(covered))

    return local_tool_functions + mcp_handlers
