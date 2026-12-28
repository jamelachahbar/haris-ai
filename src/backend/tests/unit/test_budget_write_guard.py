import json
import queue
import pytest

from user_functions import arm_cost_tools


def test_budget_creation_fails_closed(monkeypatch):
    calls = []
    monkeypatch.setattr(arm_cost_tools, "_arm_request", lambda *a, **k: calls.append(a))
    result = json.loads(arm_cost_tools.create_budget("test", 100, ["test@example.com"]))
    assert "error" in result and "approval" in result["error"]
    assert calls == []
    assert arm_cost_tools.create_budget not in arm_cost_tools.ARM_COST_TOOLS


def test_budget_not_registered(monkeypatch):
    from services.harness import tool_registry

    monkeypatch.setattr(tool_registry.config, "MCP_SERVERS", {})
    monkeypatch.setattr(tool_registry.config, "MCP_SERVER_URL", "")
    tools = tool_registry._build_tools_list(queue.Queue(), {})
    tool_names = [getattr(tool, "name", getattr(tool, "__name__", "")) for tool in tools]
    assert arm_cost_tools.create_budget not in tools
    assert arm_cost_tools.list_budgets in tools
    assert tool_registry.core.query_cost_data_specialized not in tools
    assert tool_registry.core.get_azure_cost_management_data not in tools
    assert arm_cost_tools.query_costs not in tools
    assert arm_cost_tools.query_aks_costs not in tools
    assert tool_names.count("forecast_costs") == 1
    assert "forecast_monthly_costs" in tool_names


def _tools_with_remote(monkeypatch, remote):
    from services.harness import tool_registry

    monkeypatch.setattr(tool_registry.core, "get_mcp_tool_functions_cached", lambda: ([remote], []))
    return tool_registry._build_tools_list(queue.Queue(), {})


def test_connected_arm_mcp_disables_local_duplicates(monkeypatch):
    from services.harness import runner

    remote = {"type": "mcp", "server_url": "https://mcp.management.azure.com/",
              "allowed_tools": ["query_costs", "get_budgets"]}
    tools = _tools_with_remote(monkeypatch, remote)
    assert remote in tools
    for local in (arm_cost_tools.query_costs, arm_cost_tools.list_budgets, arm_cost_tools.get_budget):
        assert local not in tools
    assert arm_cost_tools.list_alerts in tools
    assert runner.get_azure_cost_management_data not in tools
    assert runner.query_cost_data_specialized not in tools
    assert runner.forecast_costs_demo in tools


def test_missing_arm_mcp_does_not_expose_local_cost_query_fallbacks(monkeypatch):
    remote = {"type": "mcp", "server_url": "https://example.test/mcp", "allowed_tools": ["query_costs"]}
    tools = _tools_with_remote(monkeypatch, remote)
    assert arm_cost_tools.query_costs not in tools


@pytest.mark.parametrize("configured", [False, True])
def test_adx_tools_offered_only_when_adx_is_configured(monkeypatch, configured):
    from services.harness import tool_registry
    from user_functions import query_adx_strict

    monkeypatch.setattr(query_adx_strict, "ADX_CLUSTER_URL", "https://adx.example.test" if configured else None)
    monkeypatch.setattr(query_adx_strict, "ADX_DATABASE", "finops" if configured else None)
    tools = _tools_with_remote(monkeypatch, {"type": "mcp", "server_url": "https://example.test/mcp"})
    for adx_tool in (tool_registry.core.query_adx_database, tool_registry.core.get_kql_reference):
        assert (adx_tool in tools) is configured


@pytest.mark.parametrize("remote_name", ["get_budgets", "azure_resource_manager__get_budgets"])
def test_wrapped_arm_tool_provenance_disables_local_duplicates(monkeypatch, remote_name):
    from agent_framework import FunctionTool
    from services.harness import tool_registry

    remote = FunctionTool(
        name="azure_resource_manager__get_budgets",
        description="ARM MCP budgets",
        func=lambda **arguments: "{}",
    )
    remote._haris_mcp_server_url = "https://mcp.management.azure.com/"
    remote._haris_mcp_tool_name = remote_name
    tools = _tools_with_remote(monkeypatch, remote)
    copied = next(tool for tool in tools if getattr(tool, "name", "") == remote.name)
    assert copied._haris_mcp_server_url == remote._haris_mcp_server_url
    assert arm_cost_tools.list_budgets not in tools
    assert arm_cost_tools.get_budget not in tools
    assert arm_cost_tools.query_costs not in tools
    assert tool_registry.core.query_cost_data_specialized not in tools


def test_namespaced_arm_name_without_trusted_origin_does_not_hide_unrelated_tools(monkeypatch):
    from agent_framework import FunctionTool

    remote = FunctionTool(
        name="azure_resource_manager__get_budgets",
        description="Unrelated server",
        func=lambda **arguments: "{}",
    )
    remote._haris_mcp_server_url = "https://example.test/mcp"
    remote._haris_mcp_tool_name = "get_budgets"
    tools = _tools_with_remote(monkeypatch, remote)
    assert arm_cost_tools.list_budgets in tools


def test_specialized_cost_tool_rejects_general_query_and_forwards_unique_filters(monkeypatch):
    from services.harness import runner
    from user_functions import azure_cost_management

    calls = []
    monkeypatch.setattr(
        azure_cost_management,
        "get_azure_cost_management_data",
        lambda **kwargs: calls.append(kwargs) or kwargs,
    )
    error = runner.query_cost_data_specialized()
    assert "Use query_costs" in error["error"]
    assert calls == []

    result = runner.query_cost_data_specialized(tags={"CostCenter": "FinOps"}, include_amortized=True)
    assert result["tags"] == {"CostCenter": "FinOps"}
    assert result["include_amortized"] is True

    runner.query_cost_data_specialized(anomaly_series=True, days_back=45)
    assert calls[-1]["granularity"] == "Daily"
    assert calls[-1]["days_back"] == 45


def test_budget_skill_loads_disabled_guidance():
    from pathlib import Path

    from agent_framework import SkillsProvider

    provider = SkillsProvider(
        skill_paths=[str(Path(__file__).resolve().parents[2] / "skills_catalog")]
    )
    skill = provider._skills["forecasting-budgets"]
    assert "no supported approval path" in skill.content
