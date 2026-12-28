"""Unit tests for rank_anomaly_drivers / robust_rank_anomaly_drivers (Task-001 anomaly-intel)."""
from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from user_functions.anomaly_detection import (
    rank_anomaly_drivers,
    robust_rank_anomaly_drivers,
)


def _mk_breakdown(group_cost_by_day: dict, group_col: str = "ResourceId"):
    """Build a flat list-of-dicts breakdown.

    group_cost_by_day: {group_name: {date_str: cost_value}}
    """
    rows = []
    for group, day_map in group_cost_by_day.items():
        for d, c in day_map.items():
            rows.append({"ChargePeriodStart": d, group_col: group, "Cost": float(c)})
    return rows


def _daily_constant(group, start: date, days: int, value: float):
    return {group: {(start + timedelta(days=i)).isoformat(): value for i in range(days)}}


# ---------- (a) basic two-group spike ----------

def test_basic_two_group_spike():
    start = date(2026, 4, 1)
    # 20 baseline days at 10/day each
    spiker = _daily_constant("res-a", start, 20, 10.0)
    quiet = _daily_constant("res-b", start, 20, 10.0)
    # Window day: res-a spikes to 100, res-b stays at 10
    window_day = (start + timedelta(days=20)).isoformat()
    spiker["res-a"][window_day] = 100.0
    quiet["res-b"][window_day] = 10.0
    breakdown = _mk_breakdown({**spiker, **quiet})

    result = rank_anomaly_drivers(
        breakdown,
        anomaly_windows=[{"start": window_day, "end": window_day}],
        group_by="ResourceId",
        top_n=5,
        baseline_days=14,
    )

    assert len(result["windows"]) == 1
    win = result["windows"][0]
    drivers = win["drivers"]
    assert drivers[0]["group"] == "res-a"
    # Spike share dominates
    shares = {d["group"]: d["share_of_window_delta"] for d in drivers}
    assert shares["res-a"] is not None and shares["res-a"] > 0.5


# ---------- (b) shares sum to ~1.0 ----------

def test_shares_sum_close_to_one():
    start = date(2026, 4, 1)
    groups = {}
    window_day = (start + timedelta(days=20)).isoformat()
    # 5 groups, each with a positive delta in the window
    for i, name in enumerate(["g1", "g2", "g3", "g4", "g5"]):
        groups.update(_daily_constant(name, start, 20, 10.0))
        groups[name][window_day] = 10.0 + (i + 1) * 5.0  # 15..35
    breakdown = _mk_breakdown(groups)

    result = rank_anomaly_drivers(
        breakdown,
        anomaly_windows=[{"start": window_day, "end": window_day}],
        group_by="ResourceId",
        top_n=10,  # large enough -> no rest
        baseline_days=14,
    )

    win = result["windows"][0]
    assert win["rest_count"] == 0
    total_share = sum(d["share_of_window_delta"] for d in win["drivers"])
    assert abs(total_share - 1.0) < 1e-6


# ---------- (c) insufficient baseline ----------

def test_insufficient_baseline_excluded():
    start = date(2026, 4, 1)
    window_day = (start + timedelta(days=20)).isoformat()

    # Group with full baseline
    full = _daily_constant("res-full", start, 20, 10.0)
    full["res-full"][window_day] = 50.0

    # Group with only 2 prior data points
    sparse = {
        "res-sparse": {
            (start + timedelta(days=18)).isoformat(): 5.0,
            (start + timedelta(days=19)).isoformat(): 5.0,
            window_day: 80.0,
        }
    }

    breakdown = _mk_breakdown({**full, **sparse})
    result = rank_anomaly_drivers(
        breakdown,
        anomaly_windows=[{"start": window_day, "end": window_day}],
    )
    win = result["windows"][0]
    driver_names = {d["group"] for d in win["drivers"]}
    excluded_names = {e["group"] for e in win["excluded_groups"]}
    assert "res-sparse" in excluded_names
    assert any(e["reason"] == "insufficient_baseline" for e in win["excluded_groups"])
    assert "res-sparse" not in driver_names


# ---------- (d) malformed input ----------

def test_malformed_input_returns_error():
    result = robust_rank_anomaly_drivers(
        "not json",
        anomaly_windows=[{"start": "2026-04-15", "end": "2026-04-15"}],
        group_by="ServiceName",
        top_n=7,
        baseline_days=21,
    )
    assert result["windows"] == []
    assert "error" in result
    assert result["group_by"] == "ServiceName"
    assert result["top_n"] == 7
    assert result["baseline_days"] == 21


# ---------- (e) top-N truncation produces rest ----------

def test_top_n_truncation_produces_rest():
    start = date(2026, 4, 1)
    window_day = (start + timedelta(days=20)).isoformat()
    groups = {}
    # 8 groups, all positive delta; magnitudes 10..80
    for i in range(8):
        name = f"g{i + 1}"
        groups.update(_daily_constant(name, start, 20, 10.0))
        groups[name][window_day] = 10.0 + (i + 1) * 10.0  # 20..90
    breakdown = _mk_breakdown(groups)

    result = rank_anomaly_drivers(
        breakdown,
        anomaly_windows=[{"start": window_day, "end": window_day}],
        top_n=3,
        baseline_days=14,
    )
    win = result["windows"][0]
    assert len(win["drivers"]) == 3
    assert win["rest_count"] == 5

    # Compute expected rest_delta_abs: sum of bottom-5 group deltas
    # baseline = 10 (mean of constant 10), deltas = group_value - 10
    expected_all_deltas = sorted(
        [(10.0 + (i + 1) * 10.0) - 10.0 for i in range(8)], reverse=True
    )
    expected_rest_sum = sum(expected_all_deltas[3:])
    assert abs(win["rest_delta_abs"] - expected_rest_sum) < 1e-6


# ---------- (f) ServiceName grouping ----------

def test_service_name_grouping():
    start = date(2026, 4, 1)
    window_day = (start + timedelta(days=20)).isoformat()
    groups = {}
    for name, base, spike in [("Storage", 5.0, 5.0), ("Compute", 10.0, 200.0)]:
        groups.update(_daily_constant(name, start, 20, base))
        groups[name][window_day] = spike
    breakdown = _mk_breakdown(groups, group_col="ServiceName")

    result = rank_anomaly_drivers(
        breakdown,
        anomaly_windows=[{"start": window_day, "end": window_day}],
        group_by="ServiceName",
    )
    win = result["windows"][0]
    assert result["group_by"] == "ServiceName"
    assert win["drivers"][0]["group"] == "Compute"


# ---------- (g) single-day window membership inclusive ----------

def test_window_membership_inclusive():
    start = date(2026, 4, 1)
    rows = []
    # 20 baseline days
    for i in range(20):
        rows.append({
            "ChargePeriodStart": (start + timedelta(days=i)).isoformat(),
            "ResourceId": "res-x",
            "Cost": 10.0,
        })
    # The single anomaly day
    rows.append({"ChargePeriodStart": "2026-04-15", "ResourceId": "res-x", "Cost": 75.0})

    # NOTE: 2026-04-15 falls within the baseline range above (day index 14).
    # We override that row by using only the anomaly-day row plus the prior baseline.
    # Build clean: 14 baseline days BEFORE 2026-04-15, then the anomaly day.
    rows = []
    anchor = date(2026, 4, 15)
    for i in range(1, 15):
        rows.append({
            "ChargePeriodStart": (anchor - timedelta(days=i)).isoformat(),
            "ResourceId": "res-x",
            "Cost": 10.0,
        })
    rows.append({"ChargePeriodStart": "2026-04-15", "ResourceId": "res-x", "Cost": 75.0})

    result = rank_anomaly_drivers(
        rows,
        anomaly_windows=[{"start": "2026-04-15", "end": "2026-04-15"}],
    )
    win = result["windows"][0]
    assert len(win["drivers"]) == 1
    drv = win["drivers"][0]
    assert drv["group"] == "res-x"
    assert drv["current"] == pytest.approx(75.0)
    assert drv["baseline"] == pytest.approx(10.0)
    assert drv["delta_abs"] == pytest.approx(65.0)


# ---------- (h) ADX-style input ----------

def test_adx_input_shape_accepted():
    start = date(2026, 4, 1)
    rows_list = []
    for i in range(20):
        rows_list.append([(start + timedelta(days=i)).isoformat(), "res-1", 10.0])
    window_day = (start + timedelta(days=20)).isoformat()
    rows_list.append([window_day, "res-1", 80.0])
    rows_list.append([window_day, "res-2", 5.0])
    # Baseline for res-2 also needed -> add 20 baseline days
    for i in range(20):
        rows_list.append([(start + timedelta(days=i)).isoformat(), "res-2", 2.0])

    adx_payload = {
        "tables": [
            {
                "columns": [
                    {"ColumnName": "ChargePeriodStart"},
                    {"ColumnName": "ResourceId"},
                    {"ColumnName": "Cost"},
                ],
                "rows": rows_list,
            }
        ]
    }

    result = robust_rank_anomaly_drivers(
        adx_payload,
        anomaly_windows=[{"start": window_day, "end": window_day}],
    )
    assert "error" not in result
    assert len(result["windows"]) == 1
    win = result["windows"][0]
    assert any(d["group"] == "res-1" for d in win["drivers"])

    # And via JSON string
    result2 = robust_rank_anomaly_drivers(
        json.dumps(adx_payload),
        anomaly_windows=[{"start": window_day, "end": window_day}],
    )
    assert "error" not in result2
    assert len(result2["windows"]) == 1
