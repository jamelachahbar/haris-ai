"""FastMCP tools for Haris FinOps analysis."""

from __future__ import annotations

import asyncio
import hmac
import os
import re
import uuid
from datetime import datetime, timezone
from typing import Any

from mcp.server.fastmcp import FastMCP
from starlette.responses import JSONResponse

from services.scheduler.insights import get_insight_store, make_insight
from services.feature_policy import require_feature

mcp = FastMCP("Haris FinOps", stateless_http=True)
_WINDOW_RE = re.compile(r"^([1-9]\d{0,2})d$")
_SCOPE_PREFIXES = (
    "/subscriptions/",
    "/providers/Microsoft.Management/managementGroups/",
    "/providers/Microsoft.Billing/",
)


@mcp.tool()
async def ask_finops(question: str) -> dict[str, Any]:
    """Ask Haris a FinOps question using its existing conversation service."""
    question = question.strip()
    if not question:
        raise ValueError("question must not be empty")
    if not (os.getenv("PROJECT_ENDPOINT") or os.getenv("AZURE_AI_PROJECT_ENDPOINT")):
        return {
            "status": "unavailable",
            "guidance": (
                "Configure PROJECT_ENDPOINT (or AZURE_AI_PROJECT_ENDPOINT) and "
                "AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME to enable agent-backed answers."
            ),
        }
    from services.conversation_service import conversation_service

    return await asyncio.to_thread(
        conversation_service.get_conversation_json,
        question,
        f"mcp-{uuid.uuid4().hex}",
    )


@mcp.tool()
async def get_kpis(scope: str = "", window: str = "30d") -> dict[str, Any]:
    """Get deterministic Azure cost totals and service breakdown for a scope/window."""
    match = _WINDOW_RE.fullmatch(window.strip())
    if not match or not 1 <= int(match.group(1)) <= 365:
        raise ValueError("window must be a day count from 1d through 365d")
    days = int(match.group(1))
    scope = scope.strip()
    if scope and (
        not scope.startswith(_SCOPE_PREFIXES)
        or any(char.isspace() for char in scope)
        or ".." in scope
        or "?" in scope
    ):
        raise ValueError("scope must be a supported Azure ARM scope path")

    from user_functions.azure_cost_management import get_azure_cost_management_data

    result = await asyncio.to_thread(
        get_azure_cost_management_data,
        scope=scope or None,
        days_back=days,
        granularity="Daily",
        group_by=["ServiceName"],
        max_retries=1,
    )
    if not isinstance(result, dict):
        raise RuntimeError("Azure Cost Management returned an invalid response")
    if result.get("error"):
        return {"status": "unavailable", "error": result["error"]}
    summary = result.get("summary") or {}
    if not summary:
        return {
            "status": "unavailable",
            "error": "Azure Cost Management returned no cost summary for the requested scope.",
        }
    return {
        "status": "ok",
        "scope": scope or "configured subscription",
        "window_days": days,
        "total_cost": summary.get("total_cost"),
        "currency": "USD",
        "row_count": summary.get("row_count"),
        "by_service": summary.get("breakdown", {}).get("ServiceName", {}),
    }


@mcp.tool()
async def list_insights(limit: int = 50) -> list[dict[str, Any]]:
    """List recent proactive FinOps insights."""
    require_feature("weekly_insights")
    if not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100")
    return await asyncio.to_thread(get_insight_store().list, limit)


@mcp.tool()
async def propose_action(
    title: str,
    description: str,
    scope: str = "",
) -> dict[str, Any]:
    """Record a proposed action for human review; this tool does not execute it."""
    require_feature("action_center")
    title = title.strip()
    description = description.strip()
    if not title or not description:
        raise ValueError("title and description must not be empty")
    if len(title) > 200 or len(description) > 4000:
        raise ValueError("title must be <=200 characters and description <=4000 characters")
    proposal = make_insight(
        insight_id=f"proposal-{uuid.uuid4().hex}",
        job_name="proposal",
        title=title,
        summary=description,
        details={"scope": scope.strip()},
    )
    proposal["type"] = "proposal"
    proposal["created_at"] = datetime.now(timezone.utc).isoformat()
    await asyncio.to_thread(get_insight_store().create, proposal)
    return {"status": "recorded", "proposal": proposal}


@mcp.tool()
async def review_iac_change(pr_url: str = "", report_json: str = "") -> dict[str, Any]:
    """Explain the cost impact of an infrastructure pull request using its Haris Preflight report.

    Pass a GitHub PR URL (reads the Preflight comment) or the report.json produced by
    `haris-preflight` (vendored as haris_preflight). Answers must quote amounts only from the returned report.
    """
    from haris_preflight.haris import review

    return await asyncio.to_thread(review, pr_url, report_json)


class BearerTokenGate:
    """Small ASGI gate so the optional mounted server is never anonymously exposed."""

    def __init__(self, app, token: str) -> None:
        self._app = app
        self._token = token.encode("utf-8")

    async def __call__(self, scope, receive, send):
        headers = dict(scope.get("headers", []))
        authorization = headers.get(b"authorization", b"").decode("latin-1")
        scheme, _, supplied = authorization.partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(
            supplied.encode("utf-8"), self._token
        ):
            response = JSONResponse(
                {"detail": "Bearer token required"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return
        await self._app(scope, receive, send)


def create_http_app():
    token = os.getenv("HARIS_MCP_HTTP_TOKEN", "").strip()
    if not token:
        raise RuntimeError("HARIS_MCP_HTTP_TOKEN is required when HARIS_MCP_HTTP_ENABLED=true")
    return BearerTokenGate(mcp.streamable_http_app(), token)


def run_stdio() -> None:
    mcp.run(transport="stdio")
