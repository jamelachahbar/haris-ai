"""Focused tests for forecast and budget calculations."""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from types import ModuleType

import pytest

from user_functions import forecast_tools


class FixedDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        fixed = cls(2026, 10, 15, tzinfo=timezone.utc)
        return fixed if tz else fixed.replace(tzinfo=None)


@pytest.fixture
def demo_cost_rows():
    return [
        {"ChargePeriodStart": "2026-07-01", "EffectiveCost": "310", "BillingCurrency": "USD"},
        {"ChargePeriodStart": "2026-08-01", "EffectiveCost": "620", "BillingCurrency": "USD"},
        {"ChargePeriodStart": "2026-09-01", "EffectiveCost": "900", "BillingCurrency": "USD"},
        {"ChargePeriodStart": "2026-10-01", "EffectiveCost": "100", "BillingCurrency": "USD"},
    ]


@pytest.fixture
def demo_mode(monkeypatch, demo_cost_rows):
    monkeypatch.setattr(forecast_tools, "datetime", FixedDateTime)
    monkeypatch.setattr(forecast_tools, "demo_mode_enabled", lambda: True)
    monkeypatch.setattr(
        forecast_tools, "load_demo_cost_rows", lambda: (demo_cost_rows, "fixture.csv")
    )
    return demo_cost_rows


def test_month_end_forecast_and_provenance(demo_mode):
    result = forecast_tools.forecast_month_end(history_months=3)

    assert result["forecasts"] == [{
        "month": "2026-10",
        "actual_to_date": 100.0,
        "forecast": 660.0,
        "lower_bound": 660.0,
        "upper_bound": 660.0,
        "band_available": True,
    }]
    assert result["provenance"]["source"].endswith("fixture.csv")
    assert result["provenance"]["scope"] == "local demo dataset"
    assert result["provenance"]["window"] == "2026-10 through 2026-10 forecast"
    assert result["provenance"]["currency"] == "USD"
    assert result["provenance"]["as_of"]


def test_multi_month_forecast_and_confidence_band_tool(demo_mode):
    assert forecast_tools.forecast_costs.name == "forecast_monthly_costs"
    result = forecast_tools.forecast_costs(months_ahead=3, history_months=3)
    bands = forecast_tools.forecast_confidence_bands(months_ahead=2, history_months=3)

    assert [item["month"] for item in result["forecasts"]] == ["2026-10", "2026-11", "2026-12"]
    assert [item["forecast"] for item in result["forecasts"]] == [660.0, 1200.0, 1395.0]
    assert result["forecasts"][0]["band_available"] is True
    assert result["forecasts"][0]["lower_bound"] <= result["forecasts"][0]["forecast"]
    assert result["forecasts"][0]["upper_bound"] >= result["forecasts"][0]["forecast"]
    assert bands["bands"][0]["lower_bound"] == 660.0
    assert bands["bands"][1]["available"] is True


def test_budget_variance_uses_explicit_amount_or_demo_row_config(demo_mode):
    result = forecast_tools.calculate_budget_variance(budget_amount=80)
    assert result["actual_to_date"] == 100.0
    assert result["variance"] == 20.0
    assert result["variance_percent"] == 25.0
    assert result["remaining_budget"] == -20.0
    assert result["status"] == "over_budget"

    demo_mode[0]["MonthlyBudget"] = "90"
    configured = forecast_tools.calculate_budget_variance()
    assert configured["budget"] == 90.0
    assert configured["variance"] == 10.0


def test_confidence_band_unavailable_with_one_completed_month(demo_mode):
    demo_mode[:] = [
        {"ChargePeriodStart": "2026-09-01", "EffectiveCost": "900"},
        {"ChargePeriodStart": "2026-10-01", "EffectiveCost": "100"},
    ]

    result = forecast_tools.forecast_confidence_bands(months_ahead=1, history_months=1)

    assert result["bands"][0] == {
        "month": "2026-10", "lower_bound": None, "upper_bound": None, "available": False,
    }


def test_forecast_uses_trend_residuals_for_confidence_band(demo_mode):
    demo_mode[:] = [
        {"ChargePeriodStart": "2026-07-01", "EffectiveCost": "310"},
        {"ChargePeriodStart": "2026-08-01", "EffectiveCost": "465"},
        {"ChargePeriodStart": "2026-09-01", "EffectiveCost": "900"},
        {"ChargePeriodStart": "2026-10-01", "EffectiveCost": "100"},
    ]

    result = forecast_tools.forecast_month_end(history_months=3)

    assert result["forecasts"][0]["lower_bound"] < result["forecasts"][0]["forecast"]
    assert result["forecasts"][0]["upper_bound"] > result["forecasts"][0]["forecast"]


def test_demo_mode_without_fixture_returns_actionable_error(monkeypatch):
    monkeypatch.setattr(forecast_tools, "demo_mode_enabled", lambda: True)
    monkeypatch.setattr(forecast_tools, "load_demo_cost_rows", lambda: ([], None))

    result = forecast_tools.forecast_month_end()

    assert "error" in result
    assert "src/backend/demo/data/" in result["error"]
    assert "fabricat" not in result["error"].lower()


def test_invalid_horizon_and_budget_fail_explicitly(demo_mode):
    assert "error" in forecast_tools.forecast_costs(months_ahead=13)
    assert "error" in forecast_tools.calculate_budget_variance(budget_amount=-1)


def test_demo_scope_filters_cost_rows(demo_mode):
    demo_mode[0]["SubscriptionId"] = "sub-a"
    demo_mode[1]["SubscriptionId"] = "sub-b"

    rows, _, error = forecast_tools._load_rows("/subscriptions/sub-a", 3, "EffectiveCost")

    assert error is None
    assert len(rows) == 1
    assert rows[0]["SubscriptionId"] == "sub-a"


def test_demo_resource_group_scope_requires_matching_subscription(monkeypatch):
    monkeypatch.setattr(forecast_tools, "demo_mode_enabled", lambda: True)
    monkeypatch.setattr(
        forecast_tools,
        "load_demo_cost_rows",
        lambda: ([
            {
                "SubscriptionId": "sub-a", "ResourceGroupName": "rg-prod",
                "ResourceId": "/subscriptions/sub-a/resourceGroups/rg-prod/providers/Microsoft.Compute/vm/a",
                "ChargePeriodStart": "2026-09-01", "EffectiveCost": 10,
            },
            {
                "SubscriptionId": "sub-b", "ResourceGroupName": "rg-prod",
                "ResourceId": "/subscriptions/sub-b/resourceGroups/rg-prod/providers/Microsoft.Compute/vm/b",
                "ChargePeriodStart": "2026-09-01", "EffectiveCost": 1000,
            },
        ], "fixture.csv"),
    )

    rows, _, error = forecast_tools._load_rows(
        "/subscriptions/sub-a/resourceGroups/rg-prod", 3, "EffectiveCost"
    )

    assert error is None
    assert [row["EffectiveCost"] for row in rows] == [10]


def test_demo_mixed_currency_forecast_is_rejected(monkeypatch):
    monkeypatch.setattr(forecast_tools, "demo_mode_enabled", lambda: True)
    monkeypatch.setattr(
        forecast_tools,
        "load_demo_cost_rows",
        lambda: ([
            {"ChargePeriodStart": "2026-09-01", "EffectiveCost": 10, "BillingCurrency": "USD"},
            {"ChargePeriodStart": "2026-09-01", "EffectiveCost": 10, "BillingCurrency": "EUR"},
        ], "fixture.csv"),
    )

    result = forecast_tools.forecast_costs()

    assert "Mixed-currency" in result["error"]


def test_live_cost_rows_reuse_existing_cost_management_helper(monkeypatch):
    calls = {}
    module = ModuleType("user_functions.azure_cost_management")
    module.get_azure_cost_management_data = lambda **kwargs: (
        calls.update(kwargs) or {"daily_costs": [{"date": "2026-09-01", "cost": 42}], "currency": "EUR"}
    )
    monkeypatch.setitem(sys.modules, "user_functions.azure_cost_management", module)

    rows, error = forecast_tools._live_cost_rows("/subscriptions/sub-a", 3, "EffectiveCost")

    assert error is None
    assert calls["scope"] == "/subscriptions/sub-a"
    assert calls["include_amortized"] is True
    assert calls["granularity"] == "Daily"
    assert rows[0]["BillingCurrency"] == "EUR"


def test_live_billed_cost_field_preserves_selected_metric(monkeypatch):
    monkeypatch.setattr(forecast_tools, "datetime", FixedDateTime)
    module = ModuleType("user_functions.azure_cost_management")
    module.get_azure_cost_management_data = lambda **kwargs: {
        "daily_costs": [{"date": "2026-09-01", "cost": 42}], "currency": "USD",
    }
    monkeypatch.setitem(sys.modules, "user_functions.azure_cost_management", module)

    rows, error = forecast_tools._live_cost_rows(None, 3, "BilledCost")

    assert error is None
    assert rows[0]["BilledCost"] == 42
    assert "EffectiveCost" not in rows[0]


def test_live_partial_oldest_month_is_normalized_by_covered_calendar_days(monkeypatch):
    monkeypatch.setattr(forecast_tools, "datetime", FixedDateTime)
    module = ModuleType("user_functions.azure_cost_management")
    module.get_azure_cost_management_data = lambda **kwargs: {
        "daily_costs": [
            {"date": "2025-10-15", "cost": 10},
            {"date": "2025-10-31", "cost": 10},
        ],
        "currency": "USD",
    }
    monkeypatch.setitem(sys.modules, "user_functions.azure_cost_management", module)

    rows, error = forecast_tools._live_cost_rows(None, 12, "EffectiveCost")

    assert error is None
    assert sum(row["EffectiveCost"] for row in rows) == pytest.approx(20 * 31 / 17)
    assert all(row["_partial_month_normalized"] for row in rows)


def test_live_budget_variance_resolves_unique_azure_monthly_budget(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(forecast_tools, "datetime", FixedDateTime)
    monkeypatch.setattr(forecast_tools, "demo_mode_enabled", lambda: False)
    monkeypatch.setattr(
        forecast_tools,
        "_live_cost_rows",
        lambda scope, history_months, cost_field: (
            [{"ChargePeriodStart": "2026-10-01", cost_field: 42, "BillingCurrency": "USD"}],
            None,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "user_functions.arm_cost_tools",
        SimpleNamespace(
            list_budgets=lambda scope=None: (
                '{"value":[{"name":"monthly-app","properties":{"timeGrain":"Monthly","amount":500}}]}'
            )
        ),
    )

    result = forecast_tools.calculate_budget_variance(scope="/subscriptions/sub-a")

    assert result["budget_name"] == "monthly-app"
    assert result["budget"] == 500
    assert result["actual_to_date"] == 42
    assert "azure-budget:monthly-app" in result["provenance"]["source"]
