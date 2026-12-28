"""MCP resource proxy — serves interactive HTML from internal MCP servers."""

import json as _json
import logging
import os
import re

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth.dependencies import get_current_user
from mcp_handlers.connection_pool import mcp_pool, run_on_mcp_loop
from mcp_handlers.mcp_client import _rewrite_chart_url

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/mcp", tags=["mcp-resources"])

# Allowed URI prefixes — prevent SSRF
_ALLOWED_URI_PREFIXES = ("ui://harisai-antvis-mcp/",)


def _chart_connection():
    from services.agent_runner import get_effective_mcp_servers
    catalog = get_effective_mcp_servers()
    cfg = catalog.get("antvis_chart")
    if cfg is not None:
        if not cfg.get("enabled") or not cfg.get("url"):
            raise HTTPException(403, "Chart MCP server is disabled")
        return cfg["url"], cfg.get("transport", "http"), cfg.get("headers")
    url = os.getenv("ANTVIS_CHART_SERVER_URL", "http://localhost:1122/mcp")
    return url, "sse" if url.endswith("/sse") else "http", None


class ResourceReadRequest(BaseModel):
    uri: str


@router.post("/resources/read")
async def proxy_resource_read(request: ResourceReadRequest, user=Depends(get_current_user)):
    """Proxy MCP resources/read — serves interactive HTML for MCP Apps."""
    uri = request.uri

    # Validate URI prefix (SSRF prevention)
    if not any(uri.startswith(prefix) for prefix in _ALLOWED_URI_PREFIXES):
        raise HTTPException(400, "Invalid resource URI prefix")

    # Resolve server URL from environment
    server_url, transport, headers = _chart_connection()

    try:
        result = await run_on_mcp_loop(mcp_pool.read_resource(server_url, transport, uri, headers=headers))
    except Exception as e:
        logger.error(f"Failed to read MCP resource {uri}: {e}")
        raise HTTPException(502, f"MCP server error: {e}")

    if "error" in result:
        raise HTTPException(404, result["error"])

    # Rewrite chart URLs in the HTML so the iframe can load images.
    # The sandboxed blob-URL iframe has an opaque origin, so URLs must be
    # fully absolute pointing to the MCP server (which serves the PNGs).
    # We do NOT use _rewrite_chart_url here (that rewrites to /api/charts/
    # which is relative and won't resolve from blob: origin).
    # Instead, keep the original http://localhost:1122/charts/ URL as-is — 
    # <img> tags in sandboxed iframes can load cross-origin images fine.

    return result


class ToolCallRequest(BaseModel):
    name: str
    arguments: dict = {}


@router.post("/tools/call")
async def proxy_tool_call(request: ToolCallRequest, user=Depends(get_current_user)):
    """Proxy tool calls from MCP Apps Views back to MCP servers."""
    tool_name = request.name

    # Validate tool name (alphanumeric, underscores, hyphens, dots only)
    if not re.match(r'^[a-zA-Z0-9_.\-]+$', tool_name):
        raise HTTPException(400, "Invalid tool name")

    # Request size limit: 100KB max for arguments
    _MAX_ARGS_SIZE = 100 * 1024
    try:
        args_size = len(_json.dumps(request.arguments).encode("utf-8"))
    except (TypeError, ValueError):
        raise HTTPException(400, "Arguments are not JSON-serializable")
    if args_size > _MAX_ARGS_SIZE:
        raise HTTPException(413, f"Arguments too large ({args_size} bytes, max {_MAX_ARGS_SIZE})")

    server_url, transport, headers = _chart_connection()

    # Verify the tool exists on the MCP server and is visible to apps
    try:
        tools = await run_on_mcp_loop(mcp_pool.list_tools(server_url, transport, headers=headers))
    except Exception as e:
        logger.error(f"Failed to list MCP tools: {e}")
        raise HTTPException(502, "Cannot verify tool availability")

    tool_def = next((t for t in tools if t["name"] == tool_name), None)
    if not tool_def:
        raise HTTPException(404, f"Tool '{tool_name}' not found on MCP server")

    # Check visibility: if tool declares visibility, it must include "app"
    visibility = tool_def.get("visibility")
    if visibility is not None and "app" not in visibility:
        raise HTTPException(403, f"Tool '{tool_name}' is not available to apps")

    try:
        result = await run_on_mcp_loop(mcp_pool.execute_tool(server_url, transport, tool_name, request.arguments, headers=headers))
    except Exception as e:
        logger.error(f"Failed to call MCP tool {tool_name}: {e}")
        raise HTTPException(502, f"MCP server error: {e}")

    # Debug aid: log shape of KPI-like payloads to confirm status/detail/formula/thresholds.
    # This is intentionally concise to avoid logging full response bodies.
    if isinstance(result, dict):
        kpis = result.get("kpis")
        if isinstance(kpis, list):
            sample = []
            for kpi in kpis[:6]:
                if not isinstance(kpi, dict):
                    continue
                sample.append({
                    "label": kpi.get("label") or kpi.get("name"),
                    "status": kpi.get("status"),
                    "has_detail": bool(kpi.get("detail")),
                    "has_formula": bool(kpi.get("formula")),
                    "has_thresholds": bool(kpi.get("thresholds")),
                })
            if sample:
                logger.info("[MCP-TOOLS-CALL] %s KPI sample: %s", tool_name, sample)

    if isinstance(result, dict) and "error" in result:
        raise HTTPException(400, result["error"])

    return result
