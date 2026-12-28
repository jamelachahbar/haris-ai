from datetime import date
from decimal import Decimal

import pandas as pd

from services.focus_kpis import NON_COMPUTABLE_KPIS, compute_kpis as legacy_compute_kpis
from services.metrics import compute_focus_metrics
from services.metrics.kpi_catalog import compute_kpis


def test_distinct_focus_cost_columns_and_absent_costs_are_preserved():
    frame = pd.DataFrame(
        {
            "BilledCost": ["1.25", Decimal("2.75")],
            "EffectiveCost": [3, "4.5"],
            "ListCost": [10, 20],
            "ContractedCost": [8, 15],
        }
    )

    result = compute_focus_metrics(frame)

    assert result["totals"] == {
        "BilledCost": 4.0,
        "EffectiveCost": 7.5,
        "ListCost": 30.0,
        "ContractedCost": 23.0,
    }
    assert result["missing_cost_columns"] == []
    missing = compute_focus_metrics(pd.DataFrame({"EffectiveCost": [2]}))
    assert missing["totals"]["BilledCost"] is None
    assert missing["totals"]["ListCost"] is None
    assert missing["totals"]["ContractedCost"] is None
    assert missing["missing_cost_columns"] == ["BilledCost", "ListCost", "ContractedCost"]


def test_legacy_kpi_facade_preserves_formula_and_catalog_contract():
    aggregate = {
        "total_effective": 80,
        "total_billed": 90,
        "total_list": 100,
        "untagged_effective": 10,
        "committed_effective": 40,
        "credits_effective": -2,
        "day_count": 4,
    }

    assert legacy_compute_kpis(aggregate, currency="EUR") == compute_kpis(aggregate, currency="EUR")
    result = {item["id"]: item for item in legacy_compute_kpis(aggregate)}
    assert abs(result["effective-savings-rate"]["value"] - 0.2) < 1e-12
    assert result["commitment-coverage"]["value"] == 0.5
    assert result["untagged-cost"]["value"] == 0.125
    assert result["daily-burn-rate"]["value"] == 20
    assert {item["id"] for item in NON_COMPUTABLE_KPIS} >= {"commitment-utilization", "unit-cost"}



def test_dataframe_kpis_apply_canonical_savings_tagging_commitment_and_burn_formulas():
    frame = pd.DataFrame(
        {
            "ChargePeriodStart": ["2026-04-01", "2026-04-02"],
            "EffectiveCost": [80, 20],
            "ListCost": [100, 25],
            "BilledCost": [75, 20],
            "Tags": [{}, {"team": "platform"}],
            "CommitmentDiscountId": ["reservation-1", None],
        }
    )

    result = compute_focus_metrics(frame)
    kpis = {item["id"]: item for item in result["kpis"]}

    assert abs(kpis["effective-savings-rate"]["value"] - 0.2) < 1e-12
    assert kpis["commitment-coverage"]["value"] == 0.8
    assert kpis["untagged-cost"]["value"] == 0.8
    assert kpis["daily-burn-rate"]["value"] == 50
    assert kpis["amortization-delta"]["value"] == 5


def test_commitment_coverage_and_utilization_do_not_invent_inventory():
    no_inventory = compute_focus_metrics(
        pd.DataFrame({"EffectiveCost": [100], "CommitmentDiscountId": [None]})
    )
    kpis = {item["id"]: item for item in no_inventory["kpis"]}
    assert kpis["commitment-coverage"]["computable"] is True
    assert kpis["commitment-coverage"]["value"] == 0
    assert no_inventory["commitment_utilization"]["computable"] is False
    assert no_inventory["commitment_utilization"]["missing_inputs"] == [
        "commitment used inventory", "commitment total inventory"
    ]

    with_inventory = compute_focus_metrics(
        pd.DataFrame(
            {"CommitmentUsedQuantity": [2, 1], "CommitmentTotalQuantity": [3, 2]}
        )
    )
    assert with_inventory["commitment_utilization"]["value"] == 0.6
    assert with_inventory["commitment_utilization"]["computable"] is True


def test_date_ranges_mtd_and_equal_length_period_comparison():
    frame = pd.DataFrame(
        {
            "ChargePeriodStart": [
                date(2026, 1, 27), "2026-01-28T00:00:00Z", 20260129, pd.Timestamp("2026-01-30"),
                "2026-01-31", "2026-02-01", "2026-02-02", "2026-02-03",
            ],
            "EffectiveCost": [10, 10, 10, 10, 20, 20, 20, 20],
        }
    )

    result = compute_focus_metrics(frame)

    assert result["date_range"] == {
        "start": "2026-01-27", "end": "2026-02-03", "day_count": 8, "missing_inputs": []
    }
    assert result["mtd"]["month"] == "2026-02"
    assert result["mtd"]["start"] == "2026-02-01"
    assert result["mtd"]["end"] == "2026-02-03"
    assert result["mtd"]["totals"]["EffectiveCost"] == 60
    assert result["month_to_date"] == result["mtd"]
    assert result["period_over_period"]["current"] == 80
    assert result["period_over_period"]["previous"] == 40
    assert result["period_over_period"]["delta"] == 40


def test_forecasts_top_n_and_pareto_are_deterministic():
    frame = pd.DataFrame(
        {
            "ChargePeriodStart": pd.date_range("2026-02-17", periods=16, freq="D"),
            "EffectiveCost": [10] * 12 + [60, 20, 10, 10],
            "ResourceName": [f"prior-{index}" for index in range(12)]
            + ["api", "db", "cache", "worker"],
        }
    )

    first = compute_focus_metrics(frame)
    second = compute_focus_metrics(frame)

    assert first["forecast"] == second["forecast"]
    assert first["forecast"]["horizon_days"] == 30
    assert first["forecast"]["simple_linear"]["total"] is not None
    assert first["forecast"]["linear"] == first["forecast"]["simple_linear"]
    assert first["forecast"]["seasonal_naive"]["total"] is not None
    assert first["totals_by_metric"]["EffectiveCost"] == 220
    assert first["daily_burn_rate"] == first["daily"]["daily_burn_rate"]
    assert first["run_rate"] == first["daily"]["run_rate_30d"]
    assert first["period_over_period"]["delta"] == 60
    assert first["top_n"]["items"][0]["name"] == "api"
    assert first["top_n"]["items"][0]["share"] == 60 / 220
    assert first["pareto"]["threshold"] == 0.8
    assert first["period_over_period"]["delta"] == 60
    kpi_ids = {item["id"] for item in first["kpis"]}
    assert {"effective-savings-rate", "commitment-coverage", "commitment-utilization",
            "untagged-cost", "daily-burn-rate", "run-rate", "mtd-effective-cost",
            "forecast-linear-30d", "forecast-seasonal-naive-30d",
            "period-over-period-delta"} <= kpi_ids


def test_forecast_horizon_is_configurable_without_changing_30_day_run_rate():
    frame = pd.DataFrame(
        {
            "ChargePeriodStart": pd.date_range("2026-03-01", periods=10, freq="D"),
            "EffectiveCost": [10] * 10,
        }
    )

    result = compute_focus_metrics(frame, forecast_days=7)

    assert result["forecast"]["horizon_days"] == 7
    assert len(result["forecast"]["linear"]["daily_values"]) == 7
    assert len(result["forecast"]["seasonal_naive"]["daily_values"]) == 7
    assert result["run_rate"] == 300
    kpi_ids = {item["id"] for item in result["kpis"]}
    assert "forecast-linear-7d" in kpi_ids
    assert "forecast-seasonal-naive-7d" in kpi_ids


def test_stable_top_level_metric_keys_preserve_unavailable_values():
    frame = pd.DataFrame({"BilledCost": ["1.5"]})

    result = compute_focus_metrics(frame)

    assert result["totals_by_metric"] == {
        "BilledCost": 1.5,
        "EffectiveCost": None,
        "ListCost": None,
        "ContractedCost": None,
    }
    assert result["kpis"]
    assert result["daily_burn_rate"] is None
    assert result["run_rate"] is None
    assert result["month_to_date"]["totals"]["EffectiveCost"] is None
    assert result["forecast"]["linear"] is None
    assert result["forecast"]["simple_linear"] is None
    assert result["forecast"]["seasonal_naive"] is None
    assert result["top_n"]["items"] == []
    assert result["pareto"]["reaches_threshold"] is None
    assert result["period_over_period"] is None


def test_service_category_and_daily_trend_match_focus_summarize_records():
    frame = pd.DataFrame(
        {
            "ServiceCategory": ["Storage", "Compute", "Compute", None],
            "ChargePeriodStart": ["2026-05-02", "2026-05-01", "2026-05-01", "2026-05-02"],
            "EffectiveCost": [5, 7, 3, 2],
            "BilledCost": [4, 6, 2, 1],
        }
    )

    result = compute_focus_metrics(frame)

    assert result["by_service_category"] == [
        {"category": "Compute", "effective": 10.0, "billed": 8.0, "list": None, "items": 2},
        {"category": "Storage", "effective": 5.0, "billed": 4.0, "list": None, "items": 1},
        {"category": None, "effective": 2.0, "billed": 1.0, "list": None, "items": 1},
    ]
    assert result["daily_trend"] == [
        {"date": "2026-05-01", "effective": 10.0, "billed": 8.0},
        {"date": "2026-05-02", "effective": 7.0, "billed": 5.0},
    ]

    absent_columns = compute_focus_metrics(
        pd.DataFrame({"ChargePeriodStart": ["2026-05-01"], "EffectiveCost": [3]})
    )
    assert absent_columns["by_service_category"] == []
    assert absent_columns["daily_trend"] == [
        {"date": "2026-05-01", "effective": 3.0, "billed": None}
    ]


def test_requested_horizon_forecasts_each_available_cost_metric_independently():
    frame = pd.DataFrame(
        {
            "ChargePeriodStart": pd.date_range("2026-06-01", periods=7, freq="D"),
            "BilledCost": [10, 20, 30, 40, 50, 60, 70],
            "EffectiveCost": [7, 7, 7, 7, 7, 7, 7],
            "ContractedCost": [5, 10, 15, 20, 25, 30, 35],
        }
    )

    result = compute_focus_metrics(frame, forecast_days=5)
    by_metric = result["forecast"]["by_metric"]

    assert result["forecast"]["horizon_days"] == 5
    assert by_metric["BilledCost"]["horizon_days"] == 5
    assert len(by_metric["BilledCost"]["linear"]["daily_values"]) == 5
    assert by_metric["BilledCost"]["linear"]["total"] != by_metric["EffectiveCost"]["linear"]["total"]
    assert by_metric["BilledCost"]["seasonal_naive"]["total"] == 150
    assert by_metric["ContractedCost"]["seasonal_naive"]["total"] == 75
    assert by_metric["ListCost"] is None
    assert result["forecast"]["linear"] == by_metric["EffectiveCost"]["linear"]
    assert result["forecast"]["seasonal_naive"] == by_metric["EffectiveCost"]["seasonal_naive"]
