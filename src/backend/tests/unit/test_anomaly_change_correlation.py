"""Unit tests for correlate_changes_with_anomalies / robust wrapper (Task-002 anomaly-intel)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from user_functions.anomaly_detection import (
    correlate_changes_with_anomalies,
    robust_correlate_changes_with_anomalies,
)


def _iso(ts: datetime) -> str:
    """Render a UTC datetime as ISO 8601 with trailing Z."""
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


WINDOW_START = datetime(2026, 4, 15, 10, 0, 0, tzinfo=timezone.utc)
WINDOW_END = datetime(2026, 4, 15, 22, 0, 0, tzinfo=timezone.utc)
WINDOW = {"start": _iso(WINDOW_START), "end": _iso(WINDOW_END)}


# ---------- (a) exact overlap ----------

def test_exact_overlap():
    change_ts = WINDOW_START + timedelta(hours=2)
    changes = [{
        "resourceId": "/sub/x/rg/y/res/a",
        "timestamp": _iso(change_ts),
        "changeType": "Update",
        "name": "res-a",
    }]
    result = correlate_changes_with_anomalies(changes, [WINDOW])
    assert len(result["windows"]) == 1
    win = result["windows"][0]
    assert win["matched_change_count"] == 1
    assert len(win["changes"]) == 1
    assert win["changes"][0]["lag_hours"] == 2.0
    assert win["changes"][0]["resourceId"] == "/sub/x/rg/y/res/a"
    assert result["total_changes_evaluated"] == 1


# ---------- (b) lookback boundary ----------

def test_lookback_boundary():
    # Change exactly at lookback boundary matches.
    on_boundary = WINDOW_START - timedelta(hours=24)
    off_boundary = WINDOW_START - timedelta(hours=25)
    changes = [
        {"resourceId": "r1", "timestamp": _iso(on_boundary)},
        {"resourceId": "r2", "timestamp": _iso(off_boundary)},
    ]
    result = correlate_changes_with_anomalies(
        changes, [WINDOW], lookback_hours=24, lookahead_hours=6,
    )
    win = result["windows"][0]
    assert win["matched_change_count"] == 1
    assert win["changes"][0]["resourceId"] == "r1"
    assert win["changes"][0]["lag_hours"] == -24.0


# ---------- (c) lookahead boundary ----------

def test_lookahead_boundary():
    on_boundary = WINDOW_END + timedelta(hours=6)
    off_boundary = WINDOW_END + timedelta(hours=7)
    changes = [
        {"resourceId": "r1", "timestamp": _iso(on_boundary)},
        {"resourceId": "r2", "timestamp": _iso(off_boundary)},
    ]
    result = correlate_changes_with_anomalies(
        changes, [WINDOW], lookback_hours=24, lookahead_hours=6,
    )
    win = result["windows"][0]
    assert win["matched_change_count"] == 1
    assert win["changes"][0]["resourceId"] == "r1"


# ---------- (d) no matches ----------

def test_no_matches_returns_empty_changes_per_window():
    far_before = WINDOW_START - timedelta(days=10)
    changes = [
        {"resourceId": "r1", "timestamp": _iso(far_before)},
        {"resourceId": "r2", "timestamp": _iso(far_before + timedelta(hours=1))},
    ]
    result = correlate_changes_with_anomalies(changes, [WINDOW])
    assert len(result["windows"]) == 1
    win = result["windows"][0]
    assert win["matched_change_count"] == 0
    assert win["changes"] == []
    assert result["total_changes_evaluated"] == 2


# ---------- (e) timestamp parsing variants ----------

def test_timestamp_parsing_variants():
    # All four representations point to the same instant inside the window.
    variants = [
        "2026-04-15T12:00:00Z",
        "2026-04-15T12:00:00.000Z",
        "2026-04-15T12:00:00+00:00",
        "2026-04-15T12:00:00",  # naive → assume UTC
    ]
    changes = [{"resourceId": f"r{i}", "timestamp": v} for i, v in enumerate(variants)]
    result = correlate_changes_with_anomalies(changes, [WINDOW])
    win = result["windows"][0]
    assert win["matched_change_count"] == 4
    # All have identical lag_hours (== 2.0)
    lags = {c["lag_hours"] for c in win["changes"]}
    assert lags == {2.0}


# ---------- (f) malformed input ----------

def test_malformed_input_returns_error():
    result = robust_correlate_changes_with_anomalies(
        "not json {", [WINDOW], lookback_hours=24, lookahead_hours=6,
    )
    assert "error" in result
    assert result["windows"] == []
    assert result["lookback_hours"] == 24
    assert result["lookahead_hours"] == 6
    assert result["total_changes_evaluated"] == 0


def test_malformed_anomaly_windows_returns_error():
    result = robust_correlate_changes_with_anomalies([], "not a list")
    assert "error" in result
    assert result["windows"] == []


# ---------- (g) multiple windows with different match counts ----------

def test_multiple_windows_different_match_counts():
    w1_start = datetime(2026, 4, 10, 0, 0, 0, tzinfo=timezone.utc)
    w1_end = datetime(2026, 4, 10, 12, 0, 0, tzinfo=timezone.utc)
    w2_start = datetime(2026, 4, 20, 0, 0, 0, tzinfo=timezone.utc)
    w2_end = datetime(2026, 4, 20, 6, 0, 0, tzinfo=timezone.utc)
    windows = [
        {"start": _iso(w1_start), "end": _iso(w1_end)},
        {"start": _iso(w2_start), "end": _iso(w2_end)},
    ]
    changes = [
        {"resourceId": "a", "timestamp": _iso(w1_start + timedelta(hours=1))},
        {"resourceId": "b", "timestamp": _iso(w1_start + timedelta(hours=3))},
        {"resourceId": "c", "timestamp": _iso(w1_start + timedelta(hours=5))},
        {"resourceId": "d", "timestamp": _iso(w2_start + timedelta(hours=1))},
        # outside both
        {"resourceId": "e", "timestamp": _iso(w2_start + timedelta(days=5))},
    ]
    result = correlate_changes_with_anomalies(changes, windows)
    assert len(result["windows"]) == 2
    assert result["windows"][0]["matched_change_count"] == 3
    assert result["windows"][1]["matched_change_count"] == 1
    assert result["total_changes_evaluated"] == 5
    assert {c["resourceId"] for c in result["windows"][0]["changes"]} == {"a", "b", "c"}
    assert result["windows"][1]["changes"][0]["resourceId"] == "d"


# ---------- (h) ARG nested payload ----------

def test_arg_nested_payload():
    """ARG resourcechanges rows nest the timestamp under properties.changeAttributes."""
    change_ts = WINDOW_START + timedelta(hours=4)
    arg_row = {
        "id": "ignored-arg-row-id",
        "name": "arg-change-1",
        "type": "microsoft.resources/changes",
        "properties": {
            "targetResourceId": "/subscriptions/x/resourceGroups/y/providers/microsoft.compute/virtualmachines/vm-1",
            "changeType": "Update",
            "changeAttributes": {
                "timestamp": _iso(change_ts),
                "correlationId": "abc-123",
            },
        },
    }
    result = correlate_changes_with_anomalies([arg_row], [WINDOW])
    win = result["windows"][0]
    assert win["matched_change_count"] == 1
    matched = win["changes"][0]
    assert matched["resourceId"].endswith("/vm-1")
    assert matched["changeType"] == "Update"
    assert matched["lag_hours"] == 4.0


# ---------- (i) sorted by lag ----------

def test_changes_sorted_by_lag():
    changes = [
        {"resourceId": "late",  "timestamp": _iso(WINDOW_START + timedelta(hours=5))},
        {"resourceId": "early", "timestamp": _iso(WINDOW_START - timedelta(hours=3))},
        {"resourceId": "mid",   "timestamp": _iso(WINDOW_START + timedelta(hours=1))},
    ]
    result = correlate_changes_with_anomalies(changes, [WINDOW])
    win = result["windows"][0]
    lags = [c["lag_hours"] for c in win["changes"]]
    assert lags == sorted(lags)
    assert [c["resourceId"] for c in win["changes"]] == ["early", "mid", "late"]
