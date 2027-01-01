"""Known MCP servers, their reviewed read-only tools, and the one tool approval rule.

Add a server or a reviewed tool here and nowhere else. This module imports nothing from Haris,
so config and services can both use it.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum


class Decision(str, Enum):
    ALLOW = "allow"
    ASK = "ask"


@dataclass(frozen=True)
class CatalogServer:
    url: str
    read_tools: tuple[str, ...]
    legacy_read_tools: tuple[str, ...] = ()

    @property
    def reviewed(self) -> frozenset[str]:
        return frozenset(self.read_tools)


ARM_DEFAULT_TOOLS = ("query_costs",)
ARM_LEGACY_TOOL_ALIASES = {
    "cost_query": ("query_costs",),
    "get_cost_details": ("query_costs",),
    "get_cost_forecast": ("forecast_costs",),
    "get_budgets": ("list_budgets", "get_budget"),
}

ARM = CatalogServer(
    url="https://mcp.management.azure.com/",
    read_tools=(
        "query_costs", "query_aks_costs", "forecast_costs", "list_dimensions",
        "list_budgets", "get_budget", "list_alerts", "list_benefit_utilization",
        "get_benefit_recommendations", "list_reservation_transactions", "get_retail_prices",
    ),
    legacy_read_tools=tuple(ARM_LEGACY_TOOL_ALIASES),
)
LEARN = CatalogServer(
    url="https://learn.microsoft.com/api/mcp",
    read_tools=("microsoft_docs_search", "microsoft_docs_fetch", "microsoft_code_sample_search"),
)
CATALOG = {server.url: server for server in (ARM, LEARN)}


def decide(
    url: str | None, tool: str, mode: str | None = None, reviewed_reads: str = "allow"
) -> Decision:
    """Decide whether one MCP tool call needs a person.

    ``mode`` is the operator's explicit choice for a server. Without a recognized choice, only a
    reviewed read-only tool on its exact catalog URL runs without asking.
    """
    choice = (mode or "").strip().lower()
    if choice == "never":
        return Decision.ALLOW
    if choice == "always":
        return Decision.ASK
    server = CATALOG.get(url or "")
    return (
        Decision.ALLOW
        if reviewed_reads == "allow" and server and tool in server.reviewed
        else Decision.ASK
    )


def foundry_require_approval(
    url: str, tools: Iterable[str], reviewed_reads: str = "allow"
) -> str | dict:
    """Foundry's ``require_approval`` value for a server's allowed tools."""
    names = list(tools)
    ask = [name for name in names if decide(url, name, reviewed_reads=reviewed_reads) is Decision.ASK]
    if not names or len(ask) == len(names):
        return "always"
    if not ask:
        return "never"
    allow = [name for name in names if name not in ask]
    return {"always": {"tool_names": ask}, "never": {"tool_names": allow}}
