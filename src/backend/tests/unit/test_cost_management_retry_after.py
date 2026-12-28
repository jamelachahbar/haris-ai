from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from azure.core.credentials import AccessToken
from azure.core.pipeline.transport import HttpResponse, HttpTransport
from azure.mgmt.costmanagement import CostManagementClient

BACKEND = Path(__file__).resolve().parents[2]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from user_functions import azure_cost_management as cost


@pytest.fixture(autouse=True)
def _reset_shared_throttle_state():
    def clear():
        cost._COST_SCOPE_BLOCKED_UNTIL.clear()
        cost._COST_INFLIGHT.clear()
        cost._COST_CACHE.clear()
        cost._COST_LAST_QUERY_TS.clear()
        cost._COST_LAST_RESULT.clear()
    clear()
    yield
    clear()


class Throttled(Exception):
    status_code = 429

    def __init__(self, headers: dict[str, str]):
        super().__init__("(429) Too many requests. Please retry.")
        self.response = SimpleNamespace(headers=headers)


def test_retry_after_reads_entity_header_case_insensitively():
    exc = Throttled({"X-MS-RateLimit-Microsoft.CostManagement-Entity-Retry-After": "50"})
    assert cost._cost_retry_after_seconds(exc) == 50.0


def test_retry_after_takes_largest_valid_header():
    exc = Throttled(
        {
            "x-ms-ratelimit-microsoft.costmanagement-qpu-retry-after": "12",
            "x-ms-ratelimit-microsoft.costmanagement-entity-retry-after": "50",
            "x-ms-ratelimit-microsoft.costmanagement-client-retry-after": "-3",
            "Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT",
        }
    )
    assert cost._cost_retry_after_seconds(exc) == 50.0


def test_retry_after_preserves_long_server_wait():
    exc = Throttled({"Retry-After": "7200"})
    assert cost._cost_retry_after_seconds(exc) == 7200.0


@pytest.mark.parametrize("value", ["nan", "inf", "-1", "soon"])
def test_retry_after_ignores_invalid_values(value):
    assert cost._cost_retry_after_seconds(Throttled({"retry-after": value})) is None


def _patch_client(monkeypatch, errors):
    calls = []

    class Query:
        def usage(self, scope, query, **kwargs):
            calls.append(scope)
            raise errors[min(len(calls), len(errors)) - 1]

    class Client:
        def __init__(self, credential):
            self.query = Query()

    monkeypatch.setattr(cost, "CostManagementClient", Client)
    monkeypatch.setattr(cost, "ManagedIdentityCredential", lambda **kwargs: object())
    monkeypatch.setattr(cost, "_cost_throttle_gate", lambda: None)
    monkeypatch.setattr(cost, "_cost_qpu_gate", lambda est: None)
    monkeypatch.setenv("AZURE_CLIENT_ID", "test-client")
    monkeypatch.setenv("AZURE_SUBSCRIPTION_ID", "00000000-0000-0000-0000-000000000001")
    return calls


class _TokenCredential:
    def get_token(self, *scopes, **kwargs):
        return AccessToken("offline-test-token", 4102444800)


class _Response(HttpResponse):
    def __init__(self, request, status, headers):
        super().__init__(request, None)
        self.status_code = status
        self.headers = {"Content-Type": "application/json", **headers}
        self.content_type = "application/json"
        self.reason = "OK" if status == 200 else "Transient failure"

    def body(self):
        payload = (
            {"properties": _success_payload().as_dict()}
            if self.status_code == 200
            else {"error": {"code": str(self.status_code), "message": self.reason}}
        )
        return json.dumps(payload).encode("utf-8")


class _Transport(HttpTransport):
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []
        self.sleeps = []

    def open(self):
        pass

    def close(self):
        pass

    def __exit__(self, *args):
        self.close()

    def send(self, request, **kwargs):
        self.requests.append(request)
        status, headers = next(self.responses)
        return _Response(request, status, headers)

    def sleep(self, duration):
        self.sleeps.append(duration)


def _patch_sdk_client(monkeypatch, responses):
    transport = _Transport(responses)
    monkeypatch.setattr(
        cost, "CostManagementClient",
        lambda credential: CostManagementClient(credential, transport=transport),
    )
    monkeypatch.setattr(cost, "ManagedIdentityCredential", lambda **kwargs: _TokenCredential())
    monkeypatch.setattr(cost, "_cost_throttle_gate", lambda: None)
    monkeypatch.setattr(cost, "_cost_qpu_gate", lambda est: None)
    monkeypatch.setenv("AZURE_CLIENT_ID", "sdk-test-client")
    monkeypatch.setenv("AZURE_SUBSCRIPTION_ID", "00000000-0000-0000-0000-000000000001")
    sleeps = []
    monkeypatch.setattr(cost.time, "sleep", sleeps.append)
    return transport, sleeps


def test_sdk_default_retries_429_inside_one_operation():
    transport = _Transport([(429, {"Retry-After": "50"}), (200, {})])
    with CostManagementClient(_TokenCredential(), transport=transport) as client:
        result = client.query.usage(
            "/subscriptions/00000000-0000-0000-0000-000000000001",
            {"type": "ActualCost", "timeframe": "MonthToDate", "dataset": {}},
        )

    assert result is not None
    assert len(transport.requests) == 2
    assert transport.sleeps == [50.0]


def test_sdk_long_retry_after_defers_and_blocks_different_query(monkeypatch):
    transport, sleeps = _patch_sdk_client(
        monkeypatch, [(429, {"Retry-After": "50"}), (200, {})],
    )
    sub = "/subscriptions/00000000-0000-0000-0000-000000000001"
    with cost.cost_retry_sleep_budget(10):
        first = cost.get_azure_cost_management_data(
            scope=sub, max_retries=3, range_start="2026-09-21", range_end="2026-09-28",
        )
        second = cost.get_azure_cost_management_data(
            scope=f"{sub}/resourceGroups/rg-other", max_retries=3,
            range_start="2026-09-01", range_end="2026-09-10",
        )

    assert len(transport.requests) == 1
    assert transport.sleeps == []
    assert sleeps == []
    assert first["error_code"] == "429" and first["retryable"] is True
    assert first["retry_after_seconds"] == 50.0
    assert second["error_code"] == "429" and second["throttled"] is True
    assert second["retryable"] is True and second["scope"] == sub
    assert 45 <= second["retry_after_seconds"] <= 50


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize("max_retries", [1, 2])
def test_sdk_outer_retries_remain_bounded_and_can_recover(monkeypatch, status, max_retries):
    transport, sleeps = _patch_sdk_client(
        monkeypatch, [(status, {"Retry-After": "1"}), (200, {})],
    )
    monkeypatch.setattr(cost.random, "uniform", lambda *args: 0.0)
    with cost.cost_retry_sleep_budget(10):
        result = cost.get_azure_cost_management_data(
            max_retries=max_retries, range_start="2026-09-21", range_end="2026-09-22",
        )

    assert len(transport.requests) == max_retries
    assert transport.sleeps == []
    if max_retries == 1:
        assert result["error_code"] == str(status) and result["retryable"] is True
        assert sleeps == []
    else:
        assert "error" not in result
        assert result["total_cost"] == 7.0
        assert sleeps == [1.0 if status == 429 else 5]


def test_budget_defers_long_server_wait_without_sleeping(monkeypatch):
    calls = _patch_client(
        monkeypatch,
        [Throttled({"x-ms-ratelimit-microsoft.costmanagement-entity-retry-after": "50"})],
    )
    sleeps = []
    monkeypatch.setattr(cost.time, "sleep", sleeps.append)

    with cost.cost_retry_sleep_budget(10):
        result = cost.get_azure_cost_management_data(
            scope="/subscriptions/00000000-0000-0000-0000-0000000000b1",
            days_back=7,
            max_retries=3,
            range_start="2026-09-21",
            range_end="2026-09-28",
        )

    assert len(calls) == 1
    assert sleeps == []
    assert result["retryable"] is True
    assert result["error_code"] == "429"
    assert result["retry_after_seconds"] == 50.0


def test_missing_header_on_later_attempt_keeps_earlier_retry_after(monkeypatch):
    calls = _patch_client(
        monkeypatch,
        [
            Throttled({"x-ms-ratelimit-microsoft.costmanagement-entity-retry-after": "5"}),
            Throttled({}),
        ],
    )
    sleeps = []
    monkeypatch.setattr(cost.time, "sleep", sleeps.append)

    result = cost.get_azure_cost_management_data(
        scope="/subscriptions/00000000-0000-0000-0000-0000000000b2",
        days_back=7,
        max_retries=2,
        range_start="2026-09-21",
        range_end="2026-09-28",
    )

    assert len(calls) == 2
    assert len(sleeps) == 1 and sleeps[0] >= 5
    assert result["retry_after_seconds"] == 5.0
    assert result["retryable"] is True


def test_custom_query_range_counts_both_inclusive_boundaries(monkeypatch):
    _patch_client(monkeypatch, [Throttled({})])
    estimated_days = []
    monkeypatch.setattr(cost, "_estimate_qpu", lambda days: days)
    monkeypatch.setattr(cost, "_cost_qpu_gate", estimated_days.append)

    cost.get_azure_cost_management_data(
        scope="/subscriptions/00000000-0000-0000-0000-0000000000b3",
        max_retries=1,
        range_start="2026-09-21",
        range_end="2026-09-27",
    )

    assert estimated_days == [7]


def test_success_cache_preserves_real_retrieval_timestamp_and_copy(monkeypatch):
    calls = []
    class Query:
        def usage(self, scope, query, **kwargs):
            calls.append(scope)
            return SimpleNamespace(as_dict=lambda: {
                "columns": [{"name": "PreTaxCost"}, {"name": "UsageDate"}, {"name": "Currency"}],
                "rows": [[12.0, 20260921, "USD"]],
            })
    monkeypatch.setattr(cost, "CostManagementClient", lambda credential: SimpleNamespace(query=Query()))
    monkeypatch.setattr(cost, "ManagedIdentityCredential", lambda **kwargs: object())
    monkeypatch.setattr(cost, "_cost_throttle_gate", lambda: None)
    monkeypatch.setattr(cost, "_cost_qpu_gate", lambda est: None)
    monkeypatch.setenv("AZURE_CLIENT_ID", "cache-test-client")
    monkeypatch.setenv("AZURE_SUBSCRIPTION_ID", "cache-test")
    kwargs = dict(scope="/subscriptions/cache-test", range_start="2026-09-21",
                  range_end="2026-09-22", include_raw_data=True)
    fresh = cost.get_azure_cost_management_data(**kwargs)
    cached = cost.get_azure_cost_management_data(**kwargs)
    assert fresh["cache_status"] == "miss" and cached["cache_status"] == "hit"
    assert cached["source_collected_at"] == fresh["source_collected_at"]
    cached["raw_data"]["rows"].clear()
    assert cost.get_azure_cost_management_data(**kwargs)["raw_data"]["rows"]
    assert len(calls) == 1
    monkeypatch.setenv("AZURE_CLIENT_ID", "different-credential")
    assert cost.get_azure_cost_management_data(**kwargs)["cache_status"] == "miss"
    assert len(calls) == 2


def _success_payload():
    return SimpleNamespace(as_dict=lambda: {
        "columns": [{"name": "PreTaxCost"}, {"name": "UsageDate"}, {"name": "Currency"}],
        "rows": [[7.0, 20260921, "USD"]],
    })


def test_hourly_qpu_fallback_divides_by_replica_count(monkeypatch):
    monkeypatch.setenv("COST_MGMT_QPU_3600S_LIMIT", "not-a-number")
    monkeypatch.setenv("COST_MGMT_REPLICA_COUNT", "4")
    assert cost._qpu_limit_3600s() == 150.0


def test_shared_cooldown_fails_fast_for_second_caller_after_429(monkeypatch):
    calls = _patch_client(
        monkeypatch,
        [Throttled({"x-ms-ratelimit-microsoft.costmanagement-entity-retry-after": "120"})],
    )
    sleeps = []
    monkeypatch.setattr(cost.time, "sleep", sleeps.append)
    sub = "/subscriptions/00000000-0000-0000-0000-0000000000c1"

    first = cost.get_azure_cost_management_data(
        scope=sub, max_retries=1, range_start="2026-09-21", range_end="2026-09-28",
    )
    # A different query against a resource group in the same subscription.
    second = cost.get_azure_cost_management_data(
        scope=f"{sub}/resourceGroups/rg-app", max_retries=3,
        range_start="2026-09-01", range_end="2026-09-10",
    )

    assert len(calls) == 1, "second caller must not hit the API during the shared cooldown"
    assert sleeps == []
    assert first["retry_after_seconds"] == 120.0 and first["throttled"] is True
    assert second["throttled"] is True and second["retryable"] is True
    assert second["error_code"] == "429"
    assert second["scope"] == sub
    assert 115 <= second["retry_after_seconds"] <= 120
    assert "throttling" in second["error"] and sub in second["error"]
    assert "Do not retry immediately" in second["error"]


def test_shared_cooldown_short_wait_blocks_then_proceeds(monkeypatch):
    calls = []

    class Query:
        def usage(self, scope, query, **kwargs):
            calls.append(scope)
            return _success_payload()

    monkeypatch.setattr(cost, "CostManagementClient", lambda credential: SimpleNamespace(query=Query()))
    monkeypatch.setattr(cost, "ManagedIdentityCredential", lambda **kwargs: object())
    monkeypatch.setattr(cost, "_cost_throttle_gate", lambda: None)
    monkeypatch.setattr(cost, "_cost_qpu_gate", lambda est: None)
    monkeypatch.setenv("AZURE_CLIENT_ID", "cooldown-client")
    monkeypatch.setenv("AZURE_SUBSCRIPTION_ID", "cooldown-sub")
    sleeps = []
    monkeypatch.setattr(cost.time, "sleep", sleeps.append)
    sub = "/subscriptions/00000000-0000-0000-0000-0000000000c2"
    cost._cost_record_throttle(sub, 4)

    result = cost.get_azure_cost_management_data(
        scope=sub, range_start="2026-09-21", range_end="2026-09-22",
    )

    assert "error" not in result
    assert len(calls) == 1
    assert len(sleeps) == 1 and 3.5 <= sleeps[0] <= 4.6


def test_cooldown_keeps_largest_retry_after():
    scope = "/subscriptions/00000000-0000-0000-0000-0000000000c3"
    cost._cost_record_throttle(scope, 90)
    cost._cost_record_throttle(f"{scope}/resourceGroups/rg", 10)
    assert 85 <= cost._cost_scope_remaining(scope) <= 90


def test_single_flight_shares_one_upstream_call(monkeypatch):
    import threading

    n = 5
    calls = []
    waiting = []
    waiting_lock = threading.Lock()

    class CountingEvent(threading.Event):
        def wait(self, timeout=None):
            with waiting_lock:
                waiting.append(1)
            return super().wait(timeout)

    class Flight(cost._CostFlight):
        def __init__(self):
            super().__init__()
            self.done = CountingEvent()

    class Query:
        def usage(self, scope, query, **kwargs):
            calls.append(scope)
            deadline = cost.time.monotonic() + 5
            while len(waiting) < n - 1 and cost.time.monotonic() < deadline:
                cost.time.sleep(0.01)
            return _success_payload()

    monkeypatch.setattr(cost, "_CostFlight", Flight)
    monkeypatch.setattr(cost, "CostManagementClient", lambda credential: SimpleNamespace(query=Query()))
    monkeypatch.setattr(cost, "ManagedIdentityCredential", lambda **kwargs: object())
    monkeypatch.setattr(cost, "_cost_throttle_gate", lambda: None)
    monkeypatch.setattr(cost, "_cost_qpu_gate", lambda est: None)
    monkeypatch.setenv("AZURE_CLIENT_ID", "single-flight-client")
    monkeypatch.setenv("AZURE_SUBSCRIPTION_ID", "single-flight-sub")
    kwargs = dict(scope="/subscriptions/single-flight", range_start="2026-09-21", range_end="2026-09-22")

    results = [None] * n

    def worker(i):
        results[i] = cost.get_azure_cost_management_data(**kwargs)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert len(calls) == 1
    assert len(waiting) == n - 1
    statuses = sorted(r["cache_status"] for r in results)
    assert statuses == ["miss"] + ["shared"] * (n - 1)
    assert {r["total_cost"] for r in results} == {7.0}
    assert not cost._COST_INFLIGHT

def _capture_usage(monkeypatch):
    calls = []
    class Query:
        def usage(self, scope, query, **kwargs):
            calls.append((scope, query))
            return _success_payload()
    monkeypatch.setattr(cost, "CostManagementClient", lambda credential: SimpleNamespace(query=Query()))
    monkeypatch.setattr(cost, "ManagedIdentityCredential", lambda **kwargs: object())
    monkeypatch.setattr(cost, "_cost_throttle_gate", lambda: None)
    monkeypatch.setattr(cost, "_cost_qpu_gate", lambda est: None)
    monkeypatch.setenv("AZURE_CLIENT_ID", "resource-filter-client")
    monkeypatch.setenv("AZURE_SUBSCRIPTION_ID", "sub-default")
    return calls


@pytest.mark.parametrize(("rid", "expected_scope"), [
    ("/subscriptions/sub-1/resourceGroups/My-RG/providers/Microsoft.ServiceBus/namespaces/sb1",
     "/subscriptions/sub-1/resourceGroups/My-RG"),
    # Subscription-level resources have no resource group; never use the resource as scope.
    ("/subscriptions/sub-1/providers/microsoft.visualstudio/organizations/myorg",
     "/subscriptions/sub-1"),
])
def test_resource_ids_filter_one_resource_at_enclosing_scope(monkeypatch, rid, expected_scope):
    calls = _capture_usage(monkeypatch)
    result = cost.get_azure_cost_management_data(resource_ids=[rid], days_back=7)
    assert "error" not in result
    scope, query = calls[0]
    assert scope == expected_scope
    dims = query.dataset.filter.dimensions
    assert dims.name == "ResourceId" and dims.values == [rid.lower()]


def test_query_costs_forwards_single_resource_id_string(monkeypatch):
    import json as _json
    from user_functions import arm_cost_tools
    calls = _capture_usage(monkeypatch)
    rid = "/subscriptions/sub-1/resourceGroups/rg/providers/Microsoft.Web/sites/app"
    result = _json.loads(arm_cost_tools.query_costs(resource_ids=rid, days_back=7))
    assert "error" not in result
    assert calls[0][1].dataset.filter.dimensions.values == [rid.lower()]


@pytest.mark.parametrize("bad", [["my-vm"], ["/subscriptions/sub-1"],
                                 ["/subscriptions/a/resourceGroups/r/providers/X/y/1",
                                  "/subscriptions/b/resourceGroups/r/providers/X/y/2"]])
def test_resource_ids_rejects_invalid_or_cross_subscription_without_api_call(monkeypatch, bad):
    calls = _capture_usage(monkeypatch)
    result = cost.get_azure_cost_management_data(resource_ids=bad)
    assert "resource" in result["error"].lower()
    assert calls == []


def test_unhinted_429_backs_off_past_the_entity_window(monkeypatch):
    from user_functions import arm_cost_tools

    responses = [SimpleNamespace(status_code=429, headers={}, text="", content=b""),
                 SimpleNamespace(status_code=200, headers={}, text="{}", content=b"{}", json=lambda: {"ok": True})]
    sleeps = []
    monkeypatch.setattr(arm_cost_tools, "_arm_bearer", lambda: "token")
    monkeypatch.setattr(arm_cost_tools.httpx, "request", lambda *a, **k: responses.pop(0))
    monkeypatch.setattr(arm_cost_tools.time, "sleep", sleeps.append)
    monkeypatch.setattr(cost, "_COST_SCOPE_BLOCKED_UNTIL", {})

    result = arm_cost_tools._arm_request("POST", "/subscriptions/s/providers/Microsoft.CostManagement/query", "2023-11-01")

    assert result == {"ok": True}
    assert max(sleeps) >= 5.0  # old schedule retried after ~1s, inside the entity window

