from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import pytest

from user_functions import allocation_tools


@pytest.fixture
def demo_costs(monkeypatch):
    today = datetime.now(timezone.utc).date()
    rows = [
        {
            "ResourceId": "/subscriptions/main-sub/resourceGroups/app-rg/providers/Microsoft.Compute/virtualMachines/vm-app",
            "EffectiveCost": "40.00",
            "BillingCurrency": "USD",
            "ChargePeriodStart": today.isoformat(),
        },
        {
            "ResourceId": "/subscriptions/main-sub/resourceGroups/shared-rg/providers/Microsoft.Network/loadBalancers/shared-lb",
            "EffectiveCost": "90.00",
            "BillingCurrency": "USD",
            "ChargePeriodStart": (today - timedelta(days=1)).isoformat(),
        },
        {
            "ResourceId": "/subscriptions/subscription-special/resourceGroups/ops-rg/providers/Microsoft.Storage/storageAccounts/archive",
            "EffectiveCost": "10.00",
            "BillingCurrency": "USD",
            "ChargePeriodStart": (today - timedelta(days=2)).isoformat(),
        },
    ]
    monkeypatch.setattr(allocation_tools, "demo_mode_enabled", lambda: True)
    monkeypatch.setattr(allocation_tools, "load_demo_cost_rows", lambda: (rows, "fixture-focus.csv"))
    return rows


@pytest.fixture
def rules_file(tmp_path):
    path = tmp_path / "allocation_rules.yaml"
    path.write_text(
        """shared_split_method: evenly
rules:
  - resource_regex: "/virtualMachines/vm-app$"
    team: app-team
    product: checkout
  - resource_group_regex: "^shared-rg$"
    shared: true
    recipients:
      - {team: app-team, product: checkout, weight: 3}
      - {team: data-team, product: warehouse, weight: 1}
  - subscription_regex: "^subscription-special$"
    team: operations
    product: archive
""",
        encoding="utf-8",
    )
    return path


def _allocation_by_key(result):
    return {(row["team"], row["product"]): row["cost"] for row in result["allocations"]}


def test_regex_rules_attribute_resource_group_and_subscription(demo_costs, rules_file):
    result = allocation_tools.allocate_costs(rules_path=str(rules_file))

    assert "error" not in result
    assert result["total_cost"] == 140.0
    assert _allocation_by_key(result) == {
        ("app-team", "checkout"): 85.0,
        ("data-team", "warehouse"): 45.0,
        ("operations", "archive"): 10.0,
    }
    assert result["unallocated_cost"] == 0
    assert result["provenance"] == {
        "source": "local-focus-demo",
        "scope": "local-focus-demo",
        "window": f"{(datetime.now(timezone.utc).date() - timedelta(days=2)).isoformat()} to {datetime.now(timezone.utc).date().isoformat()}",
        "currency": "USD",
        "as_of": result["provenance"]["as_of"],
    }


def test_demo_allocation_scope_does_not_mix_duplicate_resource_group_names(monkeypatch):
    monkeypatch.setattr(allocation_tools, "demo_mode_enabled", lambda: True)
    today = datetime.now(timezone.utc).date().isoformat()
    monkeypatch.setattr(
        allocation_tools,
        "load_demo_cost_rows",
        lambda: ([
            {
                "ResourceId": "/subscriptions/sub-a/resourceGroups/shared-rg/providers/Microsoft.Compute/vm/a",
                "EffectiveCost": 10, "BillingCurrency": "USD",
                "ChargePeriodStart": today,
            },
            {
                "ResourceId": "/subscriptions/sub-b/resourceGroups/shared-rg/providers/Microsoft.Compute/vm/b",
                "EffectiveCost": 1000, "BillingCurrency": "USD",
                "ChargePeriodStart": today,
            },
        ], "fixture.csv"),
    )

    result = allocation_tools.allocate_costs(
        scope="/subscriptions/sub-a/resourceGroups/shared-rg"
    )

    assert result["total_cost"] == 10
    assert result["provenance"]["scope"] == "/subscriptions/sub-a/resourceGroups/shared-rg"


def test_demo_allocation_honors_requested_window(demo_costs, rules_file):
    result = allocation_tools.allocate_costs(days_back=1, rules_path=str(rules_file))

    assert result["total_cost"] == 40


def test_shared_costs_split_evenly_and_reconcile(demo_costs, rules_file):
    result = allocation_tools.allocate_costs(rules_path=str(rules_file), shared_split_method="evenly")

    amounts = _allocation_by_key(result)
    assert amounts[("app-team", "checkout")] == 85.0
    assert amounts[("data-team", "warehouse")] == 45.0
    assert sum(amounts.values()) == result["total_cost"]


def test_shared_costs_split_proportionally_by_configured_weights(demo_costs, rules_file):
    result = allocation_tools.allocate_costs(rules_path=str(rules_file), shared_split_method="proportionally")

    amounts = _allocation_by_key(result)
    assert amounts[("app-team", "checkout")] == 107.5
    assert amounts[("data-team", "warehouse")] == 22.5
    assert sum(amounts.values()) == result["total_cost"]


def test_unit_cost_uses_explicit_uploaded_metrics_csv(demo_costs, rules_file, tmp_path):
    metrics = tmp_path / "business_metrics.csv"
    metrics.write_text("team,orders\napp-team,20\napp-team,20\ndata-team,15\noperations,5\norphan,1\n", encoding="utf-8")

    result = allocation_tools.calculate_unit_costs(
        metrics_csv_path=str(metrics),
        metric_dimension="team",
        metric_column="orders",
        rules_path=str(rules_file),
        shared_split_method="evenly",
    )

    by_team = {row["team"]: row for row in result["unit_costs"]}
    assert by_team["app-team"]["metric_quantity"] == 40
    assert by_team["app-team"]["unit_cost"] == 2.125
    assert by_team["data-team"]["unit_cost"] == 3.0
    assert by_team["operations"]["unit_cost"] == 2.0
    assert result["metrics_csv_path"] == str(metrics.resolve())
    assert set(result["provenance"]) == {"source", "scope", "window", "currency", "as_of"}
    assert result["unmatched_metric_keys"] == ["orphan"]


def test_live_aggregate_only_response_is_explicit(demo_costs, monkeypatch):
    monkeypatch.setitem(
        sys.modules, "user_functions.azure_cost_management",
        SimpleNamespace(get_azure_cost_management_data=lambda **kwargs: {"total_cost": 100, "breakdown": {}}),
    )

    result = allocation_tools.allocate_costs(source="live")

    assert "per-resource breakdown" in result["error"]
    assert result["provenance"]["source"] == "azure-cost-management"
    assert "as_of" in result["provenance"]

def test_live_resource_breakdown_uses_configured_rules(demo_costs, rules_file, monkeypatch):
    resource = "/subscriptions/subscription-special/resourceGroups/ops-rg/providers/Microsoft.Storage/storageAccounts/archive"
    live_response = {
        "breakdown": {"ResourceId": {resource: 22.0}},
        "period": {"start": "2026-09-01", "end": "2026-09-30"},
    }
    monkeypatch.setitem(
        sys.modules, "user_functions.azure_cost_management",
        SimpleNamespace(get_azure_cost_management_data=lambda **kwargs: live_response),
    )
    result = allocation_tools.allocate_costs(source="live", rules_path=str(rules_file))

    assert result["total_cost"] == 22.0
    assert result["allocations"] == [{"team": "operations", "product": "archive", "cost": 22.0, "currency": "USD"}]

def test_adx_aggregate_only_path_reports_allocation_limitation():
    result = allocation_tools.allocate_costs(source="adx")
    assert "aggregate KPIs only" in result["error"]
    assert result["provenance"]["source"] == "finops-hub-adx"
