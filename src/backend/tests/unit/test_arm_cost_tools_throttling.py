from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest

BACKEND = Path(__file__).resolve().parents[2]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from user_functions import arm_cost_tools as arm
from user_functions import azure_cost_management as cost

SUB = "/subscriptions/00000000-0000-0000-0000-0000000000d1"
PATH = f"{SUB}/providers/Microsoft.Consumption/budgets"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    cost._COST_SCOPE_BLOCKED_UNTIL.clear()
    monkeypatch.delenv("HARIS_DEMO_MODE", raising=False)
    monkeypatch.setattr(arm, "_arm_bearer", lambda: "test-token")
    monkeypatch.setattr(arm, "_cost_throttle_gate", lambda max_wait=None: None)
    yield
    cost._COST_SCOPE_BLOCKED_UNTIL.clear()


def _fake_http(monkeypatch, responses):
    calls = []

    def request(method, url, **kwargs):
        calls.append(kwargs["timeout"])
        status, headers = responses[min(len(calls), len(responses)) - 1]
        req = httpx.Request(method, url)
        if status == 200:
            return httpx.Response(200, json={"value": ["ok"]}, request=req)
        return httpx.Response(status, headers=headers, text="Too many requests", request=req)

    monkeypatch.setattr(arm.httpx, "request", request)
    sleeps = []
    monkeypatch.setattr(arm.time, "sleep", sleeps.append)
    return calls, sleeps


def test_arm_request_retries_429_honoring_retry_after_then_succeeds(monkeypatch):
    calls, sleeps = _fake_http(monkeypatch, [(429, {"Retry-After": "3"}), (200, {})])

    result = arm._arm_request("GET", PATH, "2023-05-01")

    assert result == {"value": ["ok"]}
    assert len(calls) == 2
    assert len(sleeps) == 1 and 3.0 <= sleeps[0] <= 4.0
    assert all(t <= 60.0 for t in calls)


def test_arm_request_stops_after_max_retries_with_actionable_error(monkeypatch):
    calls, sleeps = _fake_http(
        monkeypatch,
        [(429, {"x-ms-ratelimit-microsoft.costmanagement-entity-retry-after": "2"})] * 5,
    )

    result = arm._arm_request("GET", PATH, "2023-05-01")

    assert len(calls) == 1 + arm._ARM_MAX_RETRIES == 3
    assert len(sleeps) == 2
    assert result["throttled"] is True and result["error_code"] == "429"
    assert result["scope"] == SUB and result["retry_after_seconds"] == 2.0
    assert "Do not retry immediately" in result["error"]


def test_arm_request_does_not_sleep_past_timeout_budget(monkeypatch):
    calls, sleeps = _fake_http(monkeypatch, [(429, {"Retry-After": "120"})])

    result = arm._arm_request("GET", PATH, "2023-05-01", timeout=60.0)

    assert len(calls) == 1 and sleeps == []
    assert result["retry_after_seconds"] == 120.0


def test_arm_request_respects_shared_cooldown_without_calling(monkeypatch):
    calls, sleeps = _fake_http(monkeypatch, [(200, {})])
    cost._cost_record_throttle(f"{SUB}/resourceGroups/rg", 300)

    result = arm._arm_request("GET", f"{SUB}/providers/Microsoft.CostManagement/alerts", "2023-08-01")

    assert calls == [] and sleeps == []
    assert result["throttled"] is True and 295 <= result["retry_after_seconds"] <= 300


def test_arm_request_does_not_exceed_timeout_waiting_for_pacing(monkeypatch):
    calls, sleeps = _fake_http(monkeypatch, [(200, {})])
    monkeypatch.setattr(cost, "_cost_min_interval", lambda: 10.0)
    monkeypatch.setattr(cost, "_cost_last_call", cost.time.monotonic())
    monkeypatch.setattr(arm, "_cost_throttle_gate", cost._cost_throttle_gate)

    result = arm._arm_request("GET", PATH, "2023-05-01", timeout=1.0)

    assert calls == [] and sleeps == []
    assert result["retryable"] is True
    assert "timed out waiting" in result["error"]


def test_arm_request_skips_network_when_remaining_timeout_is_too_short(monkeypatch):
    calls, sleeps = _fake_http(monkeypatch, [(200, {})])

    result = arm._arm_request("GET", PATH, "2023-05-01", timeout=1.0)

    assert calls == [] and sleeps == []
    assert result["retryable"] is True
    assert "timed out before it could be sent" in result["error"]
