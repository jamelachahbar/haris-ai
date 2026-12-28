"""Unit tests for Task-013: ensemble + cost_impact + detection_confidence.

These tests use only synthetic data and avoid network/matplotlib display.
ADTK-dependent tests skip gracefully when ADTK is not installed.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import List, Dict, Any

import numpy as np
import pandas as pd
import pytest
import json

from user_functions.anomaly_detection import (
    ADTK_AVAILABLE,
    robust_analyze_timeseries_anomalies,
    _compute_cost_impact,
    _run_adtk_ensemble,
)


# ---------- Helpers ----------
def _series(values: List[float], start: str = "2024-01-01") -> List[Dict[str, Any]]:
    base = datetime.fromisoformat(start)
    return [
        {"date": (base + timedelta(days=i)).strftime("%Y-%m-%d"), "cost": float(v)}
        for i, v in enumerate(values)
    ]


def _assert_detected_or_impact_meta(result: Dict[str, Any]) -> None:
    """Resilient assertion: either detector found an anomaly, or the impact
    block clearly explains why no cost impact was computable."""
    assert "anomaly_count" in result
    assert "cost_impact_summary" in result
    cis = result["cost_impact_summary"]
    if result["anomaly_count"] > 0:
        # Either we computed a window or we explained why we skipped
        assert isinstance(cis, dict)
        assert "available" in cis
        if cis["available"]:
            assert "total_delta_abs" in cis
            assert "max_window_delta_abs" in cis
            assert "max_window_range" in cis
            assert cis.get("windows_evaluated", 0) >= 1
        else:
            assert "reason" in cis
    else:
        # No anomalies — impact summary must still be present with available=False + reason
        assert cis.get("available") is False
        assert "reason" in cis


# ---------- Backward compatibility ----------
def test_level_shift_keeps_existing_keys() -> None:
    """method='level_shift' must keep the existing output surface."""
    data = _series([100.0 + (i % 5) * 2 for i in range(30)])
    data[15]["cost"] = 500.0  # obvious spike

    result = robust_analyze_timeseries_anomalies(data, method="level_shift")
    assert "error" not in result, result.get("error")
    for key in ("anomaly_indices", "anomaly_count", "method_used", "chart_included"):
        assert key in result, f"missing key {key}"
    # New fields must also be present (Task-013)
    assert "cost_impact" in result
    assert "cost_impact_summary" in result
    assert "detection_confidence" in result


def test_signature_default_unchanged() -> None:
    """Default method must remain 'level_shift' in the function signature."""
    import inspect

    sig = inspect.signature(robust_analyze_timeseries_anomalies)
    assert sig.parameters["method"].default == "level_shift"


@pytest.mark.parametrize("envelope", ["records", "arm", "structured", "mcp_text", "json"])
def test_arm_mcp_daily_rows_feed_detector_without_local_cost_query(monkeypatch, envelope):
    from user_functions import anomaly_detection

    records = [
        {"UsageDate": 20261201, "ResourceCount": 2, "PreTaxCost": 10.0, "ServiceName": "Compute", "Currency": "USD"},
        {"UsageDate": 20261201, "ResourceCount": 1, "PreTaxCost": 20.0, "ServiceName": "Storage", "Currency": "USD"},
        {"UsageDate": 20261202, "ResourceCount": 2, "PreTaxCost": 40.0, "ServiceName": "Compute", "Currency": "USD"},
    ]
    arm = {"properties": {"columns": [{"name": name} for name in records[0]], "rows": [list(row.values()) for row in records]}}
    payloads = {
        "records": records,
        "arm": arm,
        "structured": {"structuredContent": arm},
        "mcp_text": {"content": [{"type": "text", "text": json.dumps(arm)}]},
        "json": json.dumps(arm),
    }
    captured = []

    def detect(data, **options):
        captured.extend(data)
        return {"anomaly_indices": [], "summary": "No anomalies", "method_used": options["method"]}

    monkeypatch.setattr(anomaly_detection, "analyze_timeseries_anomalies", detect)
    result = robust_analyze_timeseries_anomalies(payloads[envelope], method="isolation_forest")
    assert "error" not in result
    assert captured == [{"date": "2026-12-01", "cost": 30.0}, {"date": "2026-12-02", "cost": 40.0}]
    assert result["total_points"] == 2
    assert result["method_used"] == "isolation_forest"


def test_arm_mcp_anomaly_input_rejects_mixed_currency():
    result = robust_analyze_timeseries_anomalies([
        {"UsageDate": 20261201, "PreTaxCost": 10, "Currency": "USD"},
        {"UsageDate": 20261202, "PreTaxCost": 10, "Currency": "EUR"},
    ])
    assert "Mixed-currency" in result["error"]


def test_arm_mcp_error_envelope_is_not_an_anomaly_series(monkeypatch):
    from user_functions import anomaly_detection

    monkeypatch.setattr(anomaly_detection, "analyze_timeseries_anomalies", lambda *arguments, **options: pytest.fail("must not analyze failed query"))
    result = robust_analyze_timeseries_anomalies({
        "isError": True,
        "structuredContent": {"data": _series([10, 20, 30])},
    })
    assert "Cost query failed" in result["error"]


# ---------- Cost impact unit ----------
def test_compute_cost_impact_skips_when_too_few_priors() -> None:
    series = _series([100.0] * 5)
    impact_list, summary = _compute_cost_impact(
        clean_timeseries=series,
        anomaly_indices=[1],  # only 1 prior point < 3
        events=[],
        ensemble=False,
    )
    assert summary["available"] is False
    assert "reason" in summary
    # The window entry itself is recorded as skipped
    assert impact_list and impact_list[0].get("skipped") is True


def test_compute_cost_impact_basic_spike() -> None:
    values = [100.0] * 20
    values[18] = 500.0
    series = _series(values)
    impact_list, summary = _compute_cost_impact(
        clean_timeseries=series,
        anomaly_indices=[18],
        events=[],
        ensemble=False,
    )
    assert summary["available"] is True
    assert summary["windows_evaluated"] == 1
    assert summary["currency_hint"] == "unknown"
    entry = next(e for e in impact_list if not e.get("skipped"))
    assert entry["delta_abs"] > 0
    assert entry["baseline"] == pytest.approx(100.0)
    assert entry["current"] == pytest.approx(500.0)
    assert entry["detection_confidence"] in ("low", "medium", "high", "unknown")


# ---------- Ensemble path ----------
@pytest.mark.skipif(not ADTK_AVAILABLE, reason="ADTK not installed")
def test_ensemble_runs_three_detectors() -> None:
    rng = np.random.default_rng(42)
    values = list(100.0 + rng.normal(0, 1.5, size=40))
    # Sustained spike (PersistAD style) days 25-30
    for i in range(25, 31):
        values[i] = 300.0
    series_index = pd.date_range("2024-01-01", periods=len(values), freq="D")
    univ = pd.Series(values, index=series_index)

    ens = _run_adtk_ensemble(univ, period=7)
    assert ens["available"] is True
    assert set(ens["per_detector"].keys()) == {"LevelShiftAD", "PersistAD", "SeasonalAD"}
    # Combined indices should be a superset of any single detector's indices
    combined = set(ens["anomaly_indices"])
    for det_idx in ens["per_detector"].values():
        assert set(det_idx).issubset(combined)


@pytest.mark.skipif(not ADTK_AVAILABLE, reason="ADTK not installed")
def test_robust_ensemble_method_explicit() -> None:
    rng = np.random.default_rng(0)
    values = list(100.0 + rng.normal(0, 2.0, size=30))
    values[20] = 600.0  # single-day spike
    series = _series(values)
    result = robust_analyze_timeseries_anomalies(series, method="ensemble")
    assert "error" not in result, result.get("error")
    assert "ADTK[ensemble]" in str(result.get("method_used", ""))
    assert result["detection_confidence"] in ("high", "medium", "low")
    _assert_detected_or_impact_meta(result)


@pytest.mark.skipif(not ADTK_AVAILABLE, reason="ADTK not installed")
def test_robust_auto_method_promotes_to_ensemble_when_long() -> None:
    rng = np.random.default_rng(7)
    values = list(100.0 + rng.normal(0, 1.0, size=20))
    for i in range(15, 19):
        values[i] = 400.0  # sustained spike
    series = _series(values)
    result = robust_analyze_timeseries_anomalies(series, method="auto")
    assert "ADTK[ensemble]" in str(result.get("method_used", ""))
    _assert_detected_or_impact_meta(result)


def test_robust_auto_method_falls_back_when_short() -> None:
    values = [100.0, 102.0, 99.0, 101.0, 103.0, 500.0, 100.0]  # 7 points only
    series = _series(values)
    result = robust_analyze_timeseries_anomalies(series, method="auto")
    # Either ensemble was skipped (short series) or ADTK unavailable → level_shift
    assert "ensemble" not in str(result.get("method_used", "")).lower()


@pytest.mark.skipif(not ADTK_AVAILABLE, reason="ADTK not installed")
def test_seasonal_weekly_dip_graceful() -> None:
    # 5 weeks of weekly dip pattern (Sunday low)
    base = [100.0, 105.0, 110.0, 108.0, 102.0, 95.0, 80.0]
    values = base * 5
    # Make week 4's Sunday dip more extreme
    values[6 + 7 * 3] = 30.0
    series = _series(values)
    result = robust_analyze_timeseries_anomalies(series, method="ensemble")
    assert "error" not in result, result.get("error")
    _assert_detected_or_impact_meta(result)
    assert result.get("detection_confidence") in ("high", "medium", "low", "unknown")


def test_no_anomalies_returns_unavailable_impact_with_reason() -> None:
    values = [100.0 + 0.1 * (i % 3) for i in range(40)]  # very flat
    series = _series(values)
    result = robust_analyze_timeseries_anomalies(series, method="level_shift")
    assert "error" not in result, result.get("error")
    if result["anomaly_count"] == 0:
        cis = result["cost_impact_summary"]
        assert cis["available"] is False
        assert "reason" in cis


# ---------- Chart SSE fields preserved ----------
def test_chart_fields_preserved_when_chart_generated() -> None:
    values = [100.0 + (i % 5) for i in range(30)]
    values[20] = 500.0
    series = _series(values)
    result = robust_analyze_timeseries_anomalies(
        series, method="level_shift", generate_chart=True
    )
    # chart_included field must exist (True or False is acceptable depending on
    # matplotlib availability); when True, the SSE keys must be present.
    assert "chart_included" in result
    if result["chart_included"]:
        for k in ("chart_data", "chart_url", "chart_format", "chart_type"):
            assert k in result
        assert result["chart_format"] == "png"
        assert result["chart_type"] == "time_series_anomaly"
