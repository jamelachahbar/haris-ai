"""Offline FOCUS 1.2 generator and numeric metric contract regressions."""

import json
from pathlib import Path

import pandas as pd
import pytest

from demo.generate import (
    ANOMALY_DAY, DAYS, SERVICES, SUBSCRIPTIONS, generate_focus_dataframe, load_demo_dataframe,
)
from services.metrics import compute_focus_metrics

GOLDEN = Path(__file__).resolve().parents[2] / "evals" / "golden" / "focus_numeric.json"
CASES = json.loads(GOLDEN.read_text(encoding="utf-8"))


def test_generator_is_repeatable_and_focus_shaped():
    first = generate_focus_dataframe()
    pd.testing.assert_frame_equal(first, generate_focus_dataframe())
    assert len(first) == 1804
    assert set(first["SubAccountId"]) == set(SUBSCRIPTIONS)
    assert set(first["ServiceName"]) == {name for name, _, _ in SERVICES}
    assert set(first.columns) == {
        "BillingCurrency", "BillingAccountId", "BillingPeriodStart", "BillingPeriodEnd",
        "SubAccountId", "SubAccountName", "ChargePeriodStart", "ChargePeriodEnd",
        "ChargeCategory", "ChargeDescription", "ServiceName", "ServiceCategory",
        "ProviderName", "PublisherName", "RegionId", "ResourceId", "ResourceName",
        "SkuId", "ConsumedQuantity", "ConsumedUnit", "PricingQuantity", "PricingUnit",
        "CommitmentDiscountId", "CommitmentDiscountType", "Tags", "ListCost",
        "ContractedCost", "EffectiveCost", "BilledCost", "x_ResourceGroupName",
    }
    assert set(first["x_ResourceGroupName"]) == {"demo"}
    assert set(first["BillingCurrency"]) == {"USD"}
    assert first["ChargePeriodStart"].nunique() == DAYS
    assert first["ChargePeriodEnd"].notna().all()
    assert first["CommitmentDiscountId"].notna().any()
    assert first["Tags"].eq("{}").any()
    assert (first["ConsumedUnit"] == "Tokens").any()
    assert len(first[first["ChargeCategory"] == "Purchase"]) == len(SUBSCRIPTIONS)
    spike = first.loc[
        (first["SubAccountId"] == "demo-prod")
        & (first["ServiceName"] == "Azure OpenAI Service")
        & (first["ChargePeriodStart"] == f"{ANOMALY_DAY.isoformat()}T00:00:00Z")
    ]
    assert spike["EffectiveCost"].tolist() == [13, 900]


def test_cli_writes_csv_and_parquet(tmp_path, monkeypatch):
    from demo import generate

    monkeypatch.setattr("sys.argv", ["python -m demo.generate", "--output-dir", str(tmp_path)])
    generate.main()
    source = generate_focus_dataframe()
    pd.testing.assert_frame_equal(pd.read_parquet(tmp_path / "focus-1.2.parquet"), source)
    pd.testing.assert_frame_equal(load_demo_dataframe(tmp_path / "focus-1.2.parquet"), source)
    csv = load_demo_dataframe(tmp_path / "focus-1.2.csv")
    assert len(csv) == len(source)
    assert csv["EffectiveCost"].sum() == 35460
    assert csv["CommitmentDiscountId"].notna().sum() == 273


def test_default_path_matches_datasource_and_loads_without_regenerating(tmp_path, monkeypatch):
    from demo import generate
    from services.cost_data_source import DemoCostDataSource

    path = tmp_path / "data" / "focus-1.2.parquet"
    monkeypatch.setattr(generate, "DEFAULT_DATA_PATH", path)
    monkeypatch.setattr("sys.argv", ["python -m demo.generate"])
    with pytest.raises(FileNotFoundError, match="python -m demo.generate"):
        load_demo_dataframe()
    assert not path.parent.exists()

    generate.main()
    assert (path.parent / "focus-1.2.csv").is_file()
    pd.testing.assert_frame_equal(load_demo_dataframe(), DemoCostDataSource(path).load_focus_dataframe())
    pd.testing.assert_frame_equal(load_demo_dataframe(), generate_focus_dataframe())


def test_loader_does_not_generate_when_missing_or_unsupported(tmp_path, monkeypatch):
    from demo import generate

    def unexpected_generation():
        raise AssertionError("loader must not generate data")

    monkeypatch.setattr(generate, "generate_focus_dataframe", unexpected_generation)
    with pytest.raises(FileNotFoundError, match="Demo FOCUS dataset not found"):
        load_demo_dataframe(tmp_path / "missing.parquet")
    other = tmp_path / "data.txt"
    other.write_text("not parquet")
    with pytest.raises(ValueError, match="Unsupported demo data format"):
        load_demo_dataframe(other)


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["question"])
def test_golden_numeric_metric(case):
    frame = generate_focus_dataframe()
    for column, value in case["filters"].items():
        frame = frame.loc[frame[column] == value]
    assert not frame.empty, case["question"]
    result = compute_focus_metrics(frame)
    assert isinstance(result, dict)
    assert result["totals"][case["metric"]] == case["expected"]


def test_golden_fixture_covers_independent_metrics_and_anomaly():
    assert {case["metric"] for case in CASES} == {"BilledCost", "EffectiveCost", "ListCost", "ContractedCost"}
    assert any("2026-06-15" in str(case["filters"]) for case in CASES)
