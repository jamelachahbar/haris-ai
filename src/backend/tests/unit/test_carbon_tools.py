from __future__ import annotations

import csv
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from user_functions import carbon_tools


def test_configured_emissions_impact_export_returns_reported_values(tmp_path, monkeypatch):
    export = tmp_path / "emissions.csv"
    today = datetime.now(timezone.utc).date()
    with export.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(
            stream,
            fieldnames=["ChargePeriodStart", "RegionName", "Total Emissions (kgCO2e)", "BilledCost", "BillingCurrency"],
        )
        writer.writeheader()
        writer.writerows(
            [
                {
                    "ChargePeriodStart": today.isoformat(),
                    "RegionName": "eastus", "Total Emissions (kgCO2e)": "23.4",
                    "BilledCost": "50", "BillingCurrency": "USD",
                },
                {
                    "ChargePeriodStart": (today - timedelta(days=1)).isoformat(),
                    "RegionName": "westus", "Total Emissions (kgCO2e)": "1.6",
                    "BilledCost": "25", "BillingCurrency": "USD",
                },
            ]
        )
    monkeypatch.setenv("HARIS_EMISSIONS_IMPACT_EXPORT_PATH", str(export))
    monkeypatch.setenv("HARIS_DEMO_MODE", "true")

    result = carbon_tools.get_carbon_impact()

    assert result["source"] == "emissions-impact-export"
    assert result["emissions_kind"] == "reported"
    assert result["carbon"]["kgco2e"] == 25.0
    assert result["carbon"]["classification"].startswith("reported")
    assert result["cost"]["amount"] == 75.0
    assert result["provenance"]["source"] == "emissions-impact-export"
    assert result["provenance"]["scope"] == "all scopes"
    assert result["provenance"]["window"] == f"{(today - timedelta(days=29)).isoformat()}..{today.isoformat()}"
    assert result["provenance"]["currency"] == "USD"
    assert result["provenance"]["as_of"]


def test_demo_focus_uses_kwh_or_cost_and_labels_estimate(monkeypatch):
    monkeypatch.delenv("HARIS_EMISSIONS_IMPACT_EXPORT_PATH", raising=False)
    monkeypatch.delenv("EMISSIONS_IMPACT_EXPORT_PATH", raising=False)
    monkeypatch.setattr(carbon_tools, "demo_mode_enabled", lambda: True)
    today = datetime.now(timezone.utc).date()
    monkeypatch.setattr(
        carbon_tools,
        "load_demo_cost_rows",
        lambda: (
            [
                {
                    "ChargePeriodStart": today.isoformat(),
                    "RegionName": "eastus", "BilledCost": 100, "BillingCurrency": "USD",
                },
                {
                    "ChargePeriodStart": today.isoformat(),
                    "RegionName": "westeurope", "UsageQuantity": 10,
                    "UsageUnit": "kWh", "BilledCost": 20, "BillingCurrency": "USD",
                },
                {
                    "ChargePeriodStart": (today - timedelta(days=60)).isoformat(),
                    "RegionName": "eastus", "BilledCost": 10000, "BillingCurrency": "USD",
                },
            ],
            "local-focus.csv",
        ),
    )

    result = carbon_tools.get_carbon_impact()

    assert result["source"] == "demo-focus-estimate:local-focus.csv"
    assert result["emissions_kind"] == "estimate"
    assert result["carbon"]["kgco2e"] == 14.0
    assert "not measured" in result["carbon"]["classification"]
    assert result["cost"]["amount"] == 120.0
    assert {entry["region"]: entry["method_counts"] for entry in result["by_region"]} == {
        "eastus": {"kwh": 0, "cost": 1},
        "westeurope": {"kwh": 1, "cost": 0},
    }
    assert result["provenance"]["source"] == "demo-focus-estimate:local-focus.csv"
    assert result["provenance"]["window"].startswith((today - timedelta(days=29)).isoformat())
    assert result["cost"]["provenance"] == result["carbon"]["provenance"]
    assert result["provenance"]["as_of"]


def test_no_source_returns_explicit_error_with_provenance(monkeypatch):
    monkeypatch.delenv("HARIS_EMISSIONS_IMPACT_EXPORT_PATH", raising=False)
    monkeypatch.delenv("EMISSIONS_IMPACT_EXPORT_PATH", raising=False)
    monkeypatch.setattr(carbon_tools, "demo_mode_enabled", lambda: False)

    result = carbon_tools.get_carbon_impact()

    assert "No emissions export is configured" in result["error"]
    assert result["provenance"]["source"] == "azure-cost-management-estimate"
    assert result["provenance"]["as_of"]


def test_live_cost_management_fallback_returns_labeled_estimate(monkeypatch):
    monkeypatch.delenv("HARIS_EMISSIONS_IMPACT_EXPORT_PATH", raising=False)
    monkeypatch.delenv("EMISSIONS_IMPACT_EXPORT_PATH", raising=False)
    monkeypatch.setattr(carbon_tools, "demo_mode_enabled", lambda: False)
    monkeypatch.setitem(
        sys.modules,
        "user_functions.azure_cost_management",
        SimpleNamespace(
            get_azure_cost_management_data=lambda **kwargs: {
                "breakdown": {"ResourceLocation": {"eastus": 100}},
                "currency": "USD",
                "period": {"start": "2026-09-01", "end": "2026-09-30"},
            }
        ),
    )

    result = carbon_tools.get_carbon_impact(scope="/subscriptions/sub-a", days_back=30)

    assert result["emissions_kind"] == "estimate"
    assert result["carbon"]["kgco2e"] == 12
    assert "not measured" in result["carbon"]["classification"]
    assert result["provenance"]["source"] == "azure-cost-management-estimate"
    assert result["provenance"]["scope"] == "/subscriptions/sub-a"
    assert result["provenance"]["window"] == "2026-09-01 to 2026-09-30"


def test_mixed_currency_cost_proxy_is_not_aggregated(monkeypatch):
    monkeypatch.setattr(
        carbon_tools,
        "load_demo_cost_rows",
        lambda: (
            [
                {"RegionName": "eastus", "BilledCost": 100, "BillingCurrency": "USD"},
                {"RegionName": "westus", "BilledCost": 100, "BillingCurrency": "EUR"},
            ],
            "local-focus.csv",
        ),
    )

    rows, _ = carbon_tools.load_demo_cost_rows()
    result = carbon_tools._estimated_emissions(
        rows,
        source="demo-focus-estimate",
    )

    assert "error" in result
    assert "Mixed-currency cost proxies were excluded" in result["error"]


def test_demo_rows_without_dates_or_valid_window_fail_explicitly(monkeypatch):
    monkeypatch.delenv("HARIS_EMISSIONS_IMPACT_EXPORT_PATH", raising=False)
    monkeypatch.delenv("EMISSIONS_IMPACT_EXPORT_PATH", raising=False)
    monkeypatch.setattr(carbon_tools, "demo_mode_enabled", lambda: True)
    monkeypatch.setattr(carbon_tools, "load_demo_cost_rows", lambda: ([{"BilledCost": 5}], "fixture.csv"))

    result = carbon_tools.get_carbon_impact()
    invalid = carbon_tools.get_carbon_impact(days_back=0)

    assert "no recognized charge-period date" in result["error"]
    assert "days_back must be an integer" in invalid["error"]


def test_demo_carbon_scope_filters_full_subscription_and_group_path(monkeypatch):
    monkeypatch.delenv("HARIS_EMISSIONS_IMPACT_EXPORT_PATH", raising=False)
    monkeypatch.delenv("EMISSIONS_IMPACT_EXPORT_PATH", raising=False)
    monkeypatch.setattr(carbon_tools, "demo_mode_enabled", lambda: True)
    today = datetime.now(timezone.utc).date().isoformat()
    monkeypatch.setattr(
        carbon_tools,
        "load_demo_cost_rows",
        lambda: ([
            {
                "ChargePeriodStart": today, "SubscriptionId": "sub-a",
                "ResourceGroupName": "rg-prod",
                "ResourceId": "/subscriptions/sub-a/resourceGroups/rg-prod/providers/Microsoft.Compute/vm/a",
                "RegionName": "eastus", "BilledCost": 100, "BillingCurrency": "USD",
            },
            {
                "ChargePeriodStart": today, "SubscriptionId": "sub-b",
                "ResourceGroupName": "rg-prod",
                "ResourceId": "/subscriptions/sub-b/resourceGroups/rg-prod/providers/Microsoft.Compute/vm/b",
                "RegionName": "eastus", "BilledCost": 10000, "BillingCurrency": "USD",
            },
        ], "fixture.csv"),
    )

    result = carbon_tools.get_carbon_impact(
        scope="/subscriptions/sub-a/resourceGroups/rg-prod"
    )

    assert result["cost"]["amount"] == 100
    assert result["carbon"]["kgco2e"] == 12


def test_configured_emissions_export_honors_scope_and_days_back(tmp_path, monkeypatch):
    export = tmp_path / "scoped-emissions.csv"
    today = datetime.now(timezone.utc).date()
    fields = [
        "ChargePeriodStart", "SubscriptionId", "ResourceGroupName", "ResourceId",
        "RegionName", "Total Emissions (kgCO2e)", "BilledCost", "BillingCurrency",
    ]
    with export.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows([
            {
                "ChargePeriodStart": today.isoformat(), "SubscriptionId": "sub-a",
                "ResourceGroupName": "rg-prod",
                "ResourceId": "/subscriptions/sub-a/resourceGroups/rg-prod/providers/Microsoft.Compute/vm/a",
                "RegionName": "eastus", "Total Emissions (kgCO2e)": "2",
                "BilledCost": "50", "BillingCurrency": "USD",
            },
            {
                "ChargePeriodStart": (today - timedelta(days=60)).isoformat(),
                "SubscriptionId": "sub-a", "ResourceGroupName": "rg-prod",
                "ResourceId": "/subscriptions/sub-a/resourceGroups/rg-prod/providers/Microsoft.Compute/vm/old",
                "RegionName": "eastus", "Total Emissions (kgCO2e)": "100",
                "BilledCost": "1000", "BillingCurrency": "USD",
            },
            {
                "ChargePeriodStart": today.isoformat(), "SubscriptionId": "sub-b",
                "ResourceGroupName": "rg-prod",
                "ResourceId": "/subscriptions/sub-b/resourceGroups/rg-prod/providers/Microsoft.Compute/vm/b",
                "RegionName": "eastus", "Total Emissions (kgCO2e)": "200",
                "BilledCost": "5000", "BillingCurrency": "USD",
            },
        ])
    monkeypatch.setenv("HARIS_EMISSIONS_IMPACT_EXPORT_PATH", str(export))

    result = carbon_tools.get_carbon_impact(
        scope="/subscriptions/sub-a/resourceGroups/rg-prod",
        days_back=30,
    )

    assert result["carbon"]["kgco2e"] == 2
    assert result["cost"]["amount"] == 50
    assert result["provenance"]["scope"] == "/subscriptions/sub-a/resourceGroups/rg-prod"
