"""Tests for the `anomaly_summary` SSE emission helper.

Covers the Task-003 backend wiring: ensures that anomaly tool results carrying
a populated `cost_impact_summary` produce a dedicated SSE event, and that no
event is emitted when the summary is missing, unavailable, or malformed.
"""

import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from services.agent_runner import _extract_and_emit_chart_data, _maybe_emit_anomaly_summary  # noqa: E402


class _ListQueue:
    """Minimal queue stand-in capturing put() payloads as a list."""

    def __init__(self) -> None:
        self.items: list = []

    def put(self, item) -> None:
        self.items.append(item)


def _parse_event(raw: str) -> dict:
    assert raw.startswith("data: ")
    assert raw.endswith("\n\n")
    body = raw[len("data: ") : -2]
    return json.loads(body)


def test_emits_when_summary_available():
    q = _ListQueue()
    result = {
        "cost_impact_summary": {
            "available": True,
            "total_delta_abs": 1234.5,
            "max_window_delta_abs": 800.0,
            "max_window_range": {"start": "2026-04-01", "end": "2026-04-03"},
            "windows_evaluated": 2,
            "currency_hint": "USD",
        },
        "detection_confidence": "high",
    }

    emitted = _maybe_emit_anomaly_summary(q, "robust_analyze_timeseries_anomalies", result)

    assert emitted is True
    assert len(q.items) == 1

    event = _parse_event(q.items[0])
    assert event["role"] == "anomaly_summary"
    assert event["streaming"] is False
    payload = json.loads(event["content"])
    assert payload["type"] == "anomaly_summary"
    assert payload["detection_confidence"] == "high"
    assert payload["tool_name"] == "robust_analyze_timeseries_anomalies"
    assert payload["summary"]["available"] is True
    assert payload["summary"]["total_delta_abs"] == 1234.5


def test_no_emit_when_available_false():
    q = _ListQueue()
    result = {
        "cost_impact_summary": {"available": False, "reason": "no_windows"},
        "detection_confidence": "low",
    }

    emitted = _maybe_emit_anomaly_summary(q, "robust_analyze_timeseries_anomalies", result)

    assert emitted is False
    assert q.items == []


def test_nested_chart_is_emitted_without_another_model_turn():
    event_queue = _ListQueue()
    request_state = {"had_chart": False}
    result = {
        "chart_included": True,
        "chart": {"image_base64": "aW1hZ2U=", "file_url": "/charts/anomaly.png"},
        "summary": "Two anomalies found",
    }

    cleaned = _extract_and_emit_chart_data(
        result, "analyze_multivariate_anomalies", event_queue, request_state
    )

    assert len(event_queue.items) == 1
    event = _parse_event(event_queue.items[0])
    assert event["chart_data"] == "aW1hZ2U="
    assert request_state["had_chart"] is True
    assert cleaned == {
        "chart_included": True,
        "summary": "Two anomalies found",
        "chart_rendered_inline": True,
    }


def test_no_emit_when_summary_missing():
    q = _ListQueue()
    result = {"detection_confidence": "unknown", "windows": []}

    emitted = _maybe_emit_anomaly_summary(q, "robust_analyze_timeseries_anomalies", result)

    assert emitted is False
    assert q.items == []


def test_no_emit_for_non_dict_result():
    q = _ListQueue()

    emitted = _maybe_emit_anomaly_summary(q, "robust_analyze_timeseries_anomalies", "string-result")

    assert emitted is False
    assert q.items == []


def test_no_emit_when_summary_not_a_dict():
    q = _ListQueue()
    result = {"cost_impact_summary": "not-a-dict", "detection_confidence": "high"}

    emitted = _maybe_emit_anomaly_summary(q, "robust_analyze_timeseries_anomalies", result)

    assert emitted is False
    assert q.items == []


def test_defaults_confidence_to_unknown_when_missing():
    q = _ListQueue()
    result = {
        "cost_impact_summary": {
            "available": True,
            "total_delta_abs": 10.0,
            "windows_evaluated": 1,
        }
    }

    emitted = _maybe_emit_anomaly_summary(q, "robust_analyze_timeseries_anomalies", result)

    assert emitted is True
    event = _parse_event(q.items[0])
    payload = json.loads(event["content"])
    assert payload["detection_confidence"] == "unknown"


def test_emission_failure_is_swallowed():
    class _ExplodingQueue:
        def put(self, item):
            raise RuntimeError("boom")

    result = {
        "cost_impact_summary": {"available": True, "total_delta_abs": 1.0},
        "detection_confidence": "medium",
    }

    # Must not raise even though queue.put fails.
    emitted = _maybe_emit_anomaly_summary(
        _ExplodingQueue(), "robust_analyze_timeseries_anomalies", result
    )
    assert emitted is False
