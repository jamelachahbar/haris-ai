"""Preflight Tier 2 context from Azure: resolution, readers, budget, scope and notes, with a fake HTTP layer."""

from __future__ import annotations

import json
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[2]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services.preflight_hub import azure_http  # noqa: E402
from services.preflight_hub.azure_context import GB, READERS, AzureContextProvider  # noqa: E402
from services.preflight_hub.azure_http import AzureHttpError, scope_for_repo  # noqa: E402
from services.preflight_hub.oidc import WorkflowIdentity  # noqa: E402

SUB = "11111111-1111-1111-1111-111111111111"
OTHER_SUB = "22222222-2222-2222-2222-222222222222"
OUTSIDE_SUB = "99999999-9999-9999-9999-999999999999"
NOW = datetime(2026, 11, 13, 21, 30, tzinfo=UTC)


def rid(sub, rg, provider, name):
    return f"/subscriptions/{sub}/resourceGroups/{rg}/providers/{provider}/{name}"


LAW = rid(SUB, "rg-dev", "Microsoft.OperationalInsights/workspaces", "logAnalytics")
APP = rid(SUB, "rg-dev", "Microsoft.App/containerApps", "containerAppAPI")
JOB = rid(SUB, "rg-dev", "Microsoft.App/jobs", "nightly")
AOAI = rid(SUB, "rg-dev", "Microsoft.CognitiveServices/accounts", "aoai-dev")
KV = rid(SUB, "rg-dev", "Microsoft.KeyVault/vaults", "kv-dev")
ST = rid(SUB, "rg-dev", "Microsoft.Storage/storageAccounts", "stdev")
FW = rid(SUB, "rg-hub", "Microsoft.Network/azureFirewalls", "fw-hub")
NAT = rid(SUB, "rg-hub", "Microsoft.Network/natGateways", "nat-hub")
AFD = rid(SUB, "rg-hub", "Microsoft.Cdn/profiles", "afd")
OUTSIDE = rid(OUTSIDE_SUB, "rg-x", "Microsoft.KeyVault/vaults", "kv-outside")


def graph_row(resource_id, rtype, name, **extra):
    return {"id": resource_id, "name": name, "type": rtype, "location": "westeurope",
            "subscriptionId": resource_id.split("/")[2], "resourceGroup": resource_id.split("/")[4], **extra}


GRAPH = [
    graph_row(LAW, "microsoft.operationalinsights/workspaces", "logAnalytics", customerId="cust-1"),
    graph_row(APP, "microsoft.app/containerapps", "containerAppAPI"),
    graph_row(JOB, "microsoft.app/jobs", "nightly"),
    graph_row(AOAI, "microsoft.cognitiveservices/accounts", "aoai-dev"),
    graph_row(KV, "microsoft.keyvault/vaults", "kv-dev"),
    graph_row(ST, "microsoft.storage/storageaccounts", "stdev"),
    graph_row(FW, "microsoft.network/azurefirewalls", "fw-hub"),
    graph_row(NAT, "microsoft.network/natgateways", "nat-hub"),
    graph_row(AFD, "microsoft.cdn/profiles", "afd"),
]


def series(values, field="total"):
    return {"value": [{"timeseries": [{"data": [
        ({"timeStamp": f"2026-10-{i + 1:02d}T00:00:00Z", field: v} if v is not None
         else {"timeStamp": f"2026-10-{i + 1:02d}T00:00:00Z"}) for i, v in enumerate(values)]}]}]}


class FakeHttp:
    """Routes by URL substring; records every call. A handler may return a dict or raise."""

    def __init__(self, routes=None, graph=None):
        self.calls = []
        self.lock = threading.Lock()
        self.graph = GRAPH if graph is None else graph
        self.routes = dict(routes or {})

    def request(self, method, url, *, json=None, audience=azure_http.ARM, timeout=10.0):
        with self.lock:
            self.calls.append({"method": method, "url": url, "json": json, "audience": audience})
        if "Microsoft.ResourceGraph" in url:
            return {"data": list(self.graph)}
        for needle, handler in self.routes.items():
            if needle in url:
                result = handler(url, json) if callable(handler) else handler
                if isinstance(result, Exception):
                    raise result
                return result
        raise AzureHttpError(404, "NotFound")

    def urls(self):
        return [c["url"] for c in self.calls]


def default_routes():
    replicas = [1.0] * 300 + [0.0] * 420  # 300 of 720 hours with a replica
    return {
        "/v1/workspaces/cust-1/query": {"tables": [{"rows": [[54.0]]}]},
        "containerApps/containerAppAPI/providers/Microsoft.Insights/metrics": series(replicas, "maximum"),
        "jobs/nightly/executions": {"value": [
            {"properties": {"startTime": "2026-11-01T01:00:00Z", "endTime": "2026-11-01T01:10:00Z"}},
            {"properties": {"startTime": "2026-11-02T01:00:00Z", "endTime": "2026-11-02T01:20:00Z"}},
            {"properties": {"startTime": "2026-09-01T01:00:00Z", "endTime": "2026-09-01T01:20:00Z"}},  # too old
        ]},
        "metricnames=ProcessedPromptTokens": series([3_000_000.0] * 30),
        "metricnames=GeneratedTokens": series([600_000.0] * 30),
        "metricnames=ServiceApiHit": series([1000.0] * 30),
        "metricnames=UsedCapacity": series([100 * GB, 120 * GB, None], "average"),
        "metricnames=DataProcessed": series([10 * GB] * 30),
        "metricnames=ByteCount": series([GB] * 30),
        "metricnames=RequestCount": series([1000.0] * 30),
        "metricnames=ResponseSize": series([2 * GB] * 30),
        "Microsoft.Consumption/budgets/HarisDemoBudget": {"properties": {
            "amount": 3750, "timeGrain": "Monthly", "currentSpend": {"amount": 900.25, "unit": "USD"},
            "forecastSpend": {"amount": 1800.5, "unit": "USD"}}},
    }


REQUEST = {"resources": [
    {"address": "logAnalytics", "type": "microsoft.operationalinsights/workspaces", "name": "logAnalytics", "module": "monitoring"},
    {"address": "containerApp", "type": "microsoft.app/containerapps", "name": "containerAppAPI", "module": "containerApp"},
    {"address": "job", "type": "microsoft.app/jobs", "name": "nightly", "module": "jobs"},
    {"address": "dep", "type": "microsoft.cognitiveservices/accounts/deployments", "name": "aoai-dev/gpt-4o", "module": "ai"},
    {"address": "kv", "type": "microsoft.keyvault/vaults", "name": "kv-dev", "module": "secrets"},
    {"address": "kv2", "type": "microsoft.keyvault/vaults", "name": "", "module": "vaultModule"},
    {"address": "st", "type": "microsoft.storage/storageaccounts", "name": "stdev", "module": "storage"},
    {"address": "fw", "type": "microsoft.network/azurefirewalls", "name": "fw-hub", "module": "hub"},
    {"address": "nat", "type": "microsoft.network/natgateways", "name": "nat-hub", "module": "hub"},
    {"address": "afd", "type": "microsoft.cdn/profiles", "name": "afd", "module": "edge"},
    {"address": "rg", "type": "microsoft.resources/resourcegroups", "name": "rg-dev", "module": "rg"},
], "environments": ["dev"], "budget": {"name": "HarisDemoBudget", "scope": "", "currency": "USD"}}

IDENTITY = WorkflowIdentity(repository="jamelachahbar/haris-ai", repository_owner="jamelachahbar", ref="",
                            sha="", workflow="", run_id="", event_name="pull_request", actor="")


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("PREFLIGHT_SUBSCRIPTIONS", f"{SUB},{OTHER_SUB}")
    monkeypatch.delenv("PREFLIGHT_REPO_SCOPES", raising=False)


def provider(http, **kw):
    return AzureContextProvider(http, now=lambda: NOW, **kw)


def test_every_reader_returns_the_pricer_fields():
    http = FakeHttp(default_routes())
    result = provider(http).build(IDENTITY, REQUEST)
    obs = result["observed"]
    assert obs["logAnalytics"] == {"ingestion_gb_per_day": 1.8}
    assert obs["containerAppAPI"] == {"active_ratio": round(300 / 720, 3)}
    assert obs["nightly"] == {"runs_per_month": 2.0, "duration_minutes": 15.0}
    assert obs["aoai-dev/gpt-4o"] == {"input_tokens_per_day": 3_000_000, "output_tokens_per_day": 600_000}
    assert obs["kv-dev"] == {"operations_per_month": 30_000}
    assert obs["stdev"] == {"capacity_gb": 120.0}  # latest non-empty point
    assert obs["fw-hub"] == {"data_processed_gb": 300.0}
    assert obs["nat-hub"] == {"data_processed_gb": 30.0}
    assert obs["afd"] == {"requests_per_month": 30_000, "egress_gb": 60.0}
    assert "rg-dev" not in obs  # types without a reader are not looked up
    assert result["budget"] == {"name": "HarisDemoBudget", "scope": f"/subscriptions/{SUB}", "amount": 3750.0,
                                "currency": "USD", "actual_monthly": 900.25, "forecast_monthly": 1800.5,
                                "time_grain": "Monthly", "as_of": "2026-11-13"}
    # No name: the note is keyed by the module, and nothing is guessed from it.
    assert result["notes"] == ["vaultModule: name is not resolved in the template, so it can't be looked up"]
    assert set(READERS) >= {"microsoft.operationalinsights/workspaces", "microsoft.app/containerapps",
                            "microsoft.cognitiveservices/accounts/deployments", "microsoft.keyvault/vaults",
                            "microsoft.storage/storageaccounts", "microsoft.network/azurefirewalls",
                            "microsoft.network/natgateways", "microsoft.cdn/profiles", "microsoft.app/jobs"}


def test_calls_are_read_only_and_well_formed():
    http = FakeHttp(default_routes())
    provider(http).build(IDENTITY, REQUEST)
    graph = [c for c in http.calls if "ResourceGraph" in c["url"]]
    assert len(graph) == 1  # one resolution query for everything
    body = graph[0]["json"]
    assert sorted(body["subscriptions"]) == [SUB, OTHER_SUB]
    assert "tolower(name) in ('aoai-dev'" in body["query"] or "'aoai-dev'" in body["query"]
    assert "microsoft.cognitiveservices/accounts'" in body["query"]  # deployments resolve through the account
    la = next(c for c in http.calls if "/v1/workspaces/" in c["url"])
    assert la["audience"] == azure_http.LOG_ANALYTICS and "IsBillable == true" in la["json"]["query"]
    tokens = next(c for c in http.calls if "ProcessedPromptTokens" in c["url"])
    assert "ModelDeploymentName%20eq%20%27gpt-4o%27" in tokens["url"] and tokens["url"].startswith(
        f"https://management.azure.com{AOAI}/providers/Microsoft.Insights/metrics")
    assert "timespan=2026-10-14T21:00:00Z/2026-11-13T21:00:00Z" in tokens["url"]
    # Only POSTs are the Resource Graph and Log Analytics queries; nothing writes.
    assert {c["method"] for c in http.calls} <= {"GET", "POST"}
    assert all("ResourceGraph" in c["url"] or "/query" in c["url"] for c in http.calls if c["method"] == "POST")


def test_unresolved_and_ambiguous_names_are_notes_not_guesses():
    dup = graph_row(rid(OTHER_SUB, "rg-b", "Microsoft.KeyVault/vaults", "kv-dev"), "microsoft.keyvault/vaults", "kv-dev")
    dup["location"] = "westeurope"
    http = FakeHttp(default_routes(), graph=[GRAPH[4], dup])
    result = provider(http).build(IDENTITY, {"resources": [
        {"type": "microsoft.keyvault/vaults", "name": "kv-dev"},
        {"type": "microsoft.app/containerapps", "name": "missing-app"},
        {"type": "microsoft.app/containerapps", "name": "[format('ca-{0}', parameters('env'))]"},
        {"type": "microsoft.cognitiveservices/accounts/deployments", "name": "gpt-4o"},
    ], "budget": None})
    assert result["observed"] == {}
    notes = "\n".join(result["notes"])
    assert "kv-dev: 2 deployed resources share this name" in notes
    assert "missing-app: no deployed resource found" in notes
    assert "name is not resolved in the template" in notes
    assert "gpt-4o: the deployment name has no account" in notes
    assert not any("metrics" in u for u in http.urls())


def test_location_disambiguates_same_names():
    other = graph_row(rid(OTHER_SUB, "rg-b", "Microsoft.KeyVault/vaults", "kv-dev"), "microsoft.keyvault/vaults", "kv-dev")
    other["location"] = "northeurope"
    http = FakeHttp(default_routes(), graph=[GRAPH[4], other])
    result = provider(http).build(IDENTITY, {"resources": [
        {"type": "microsoft.keyvault/vaults", "name": "kv-dev", "location": "westeurope"}], "budget": None})
    assert result["observed"] == {"kv-dev": {"operations_per_month": 30_000}}


def test_resource_outside_allowed_subscriptions_is_never_queried():
    # Even if Resource Graph returned it, a resource outside the scope is dropped before any reader runs.
    leaked = graph_row(OUTSIDE, "microsoft.keyvault/vaults", "kv-outside")
    http = FakeHttp(default_routes(), graph=[leaked])
    result = provider(http).build(IDENTITY, {"resources": [
        {"type": "microsoft.keyvault/vaults", "name": "kv-outside"}],
        "budget": {"name": "HarisDemoBudget", "scope": f"/subscriptions/{OUTSIDE_SUB}"}})
    assert result["observed"] == {}
    assert not any(OUTSIDE_SUB in u for u in http.urls())
    graph = next(c for c in http.calls if "ResourceGraph" in c["url"])
    assert OUTSIDE_SUB not in graph["json"]["subscriptions"]
    assert any("kv-outside: no deployed resource found" in n for n in result["notes"])
    assert any("outside what Haris may read" in n for n in result["notes"])


def test_repo_scopes_narrow_to_resource_groups(monkeypatch):
    monkeypatch.setenv("PREFLIGHT_REPO_SCOPES",
                       json.dumps({"jamelachahbar/*": [f"/subscriptions/{SUB}/resourceGroups/rg-hub", OUTSIDE_SUB]}))
    scope = scope_for_repo("JamelAchahbar/Haris-AI-Next")
    assert scope.subscriptions == frozenset() and scope.resource_groups == {(SUB, "rg-hub")}  # outside sub dropped
    assert scope.contains(FW) and not scope.contains(APP) and not scope.contains(OUTSIDE)
    http = FakeHttp(default_routes())
    result = provider(http).build(IDENTITY, REQUEST)
    assert set(result["observed"]) == {"fw-hub", "nat-hub", "afd"}
    graph = next(c for c in http.calls if "ResourceGraph" in c["url"])
    assert graph["json"]["subscriptions"] == [SUB] and "resourceGroup =~ 'rg-hub'" in graph["json"]["query"]
    assert not any("containerAppAPI/providers" in u for u in http.urls())
    # Another repository is not covered by the map: it gets no scope at all (fail closed).
    other = scope_for_repo("contoso/web")
    assert other.empty and "matches no PREFLIGHT_REPO_SCOPES entry" in other.note


def test_repo_scopes_plain_text(monkeypatch):
    monkeypatch.setenv("PREFLIGHT_REPO_SCOPES",
                       f"jamelachahbar/*=/subscriptions/{SUB}/resourceGroups/rg-hub,{OUTSIDE_SUB}")
    scope = scope_for_repo("jamelachahbar/haris-ai")
    assert scope.subscriptions == frozenset() and scope.resource_groups == {(SUB, "rg-hub")}
    monkeypatch.setenv("PREFLIGHT_REPO_SCOPES", "no equals sign")
    assert scope_for_repo("jamelachahbar/haris-ai").empty  # malformed fails closed


def test_no_scope_means_no_azure_calls(monkeypatch):
    monkeypatch.setenv("PREFLIGHT_SUBSCRIPTIONS", "")
    http = FakeHttp(default_routes())
    result = provider(http).build(IDENTITY, REQUEST)
    assert http.calls == [] and result["observed"] == {} and "no Azure scope" in result["notes"][0]


def test_failures_become_notes_and_the_rest_is_returned():
    routes = default_routes()
    routes["/v1/workspaces/cust-1/query"] = AzureHttpError(403, "InsufficientAccessError")
    routes["containerApps/containerAppAPI/providers/Microsoft.Insights/metrics"] = {"value": [{"timeseries": []}]}
    routes["metricnames=ServiceApiHit"] = AzureHttpError(429, "TooManyRequests")
    routes["metricnames=UsedCapacity"] = RuntimeError("boom")
    routes["Microsoft.Consumption/budgets/HarisDemoBudget"] = AzureHttpError(404, "NotFound")
    result = provider(FakeHttp(routes)).build(IDENTITY, REQUEST)
    notes = result["notes"]
    assert "logAnalytics: workspace query failed: no access (403)" in notes
    assert "containerAppAPI: no Replicas data" in notes
    assert "kv-dev: ServiceApiHit metric failed: throttled (429)" in notes
    assert "stdev: UsedCapacity metric failed: RuntimeError" in notes
    assert "budget: HarisDemoBudget not found in the scopes Haris may read" in notes
    assert result["budget"] is None
    assert result["observed"]["fw-hub"] == {"data_processed_gb": 300.0}  # unaffected readers still answer


def test_resource_graph_failure_is_a_note():
    class GraphDown(FakeHttp):
        def request(self, method, url, **kw):
            if "ResourceGraph" in url:
                raise AzureHttpError(403, "AuthorizationFailed")
            return super().request(method, url, **kw)

    result = provider(GraphDown(default_routes())).build(IDENTITY, REQUEST)
    assert result["observed"] == {}
    assert any(n.startswith("Resource Graph: no access (403)") for n in result["notes"])
    assert result["budget"]["amount"] == 3750.0  # the budget is independent of resolution


def test_deadline_and_resource_cap(monkeypatch):
    def slow(url, body):
        time.sleep(2)
        return series([1.0] * 30)

    routes = default_routes()
    routes["metricnames=ServiceApiHit"] = slow
    started = time.monotonic()
    result = provider(FakeHttp(routes), deadline_seconds=0.5).build(IDENTITY, REQUEST)
    assert time.monotonic() - started < 1.5
    assert "kv-dev: ServiceApiHit metric failed: timed out" in result["notes"]

    many = {"resources": [{"type": "microsoft.keyvault/vaults", "name": f"kv{i}"} for i in range(150)], "budget": None}
    http = FakeHttp(default_routes(), graph=[])
    result = provider(http).build(IDENTITY, many)
    assert "only the first 100" in result["notes"][0]
    graph = next(c for c in http.calls if "ResourceGraph" in c["url"])
    assert "'kv99'" in graph["json"]["query"] and "'kv100'" not in graph["json"]["query"]


def test_budget_scope_given_and_currency():
    routes = default_routes()
    seen = []

    def budget(url, body):
        seen.append(url)
        return {"properties": {"amount": 1000, "currentSpend": {"amount": 10, "unit": "EUR"},
                               "forecastSpend": {"amount": 20, "unit": "EUR"}}}

    routes["Microsoft.Consumption/budgets/team"] = budget
    result = provider(FakeHttp(routes)).build(IDENTITY, {"resources": [], "budget": {
        "name": "team", "scope": f"subscriptions/{OTHER_SUB}/resourceGroups/rg-b"}})
    assert seen == [f"https://management.azure.com/subscriptions/{OTHER_SUB}/resourceGroups/rg-b"
                    "/providers/Microsoft.Consumption/budgets/team?api-version=2023-05-01"]
    assert result["budget"]["currency"] == "EUR" and result["budget"]["forecast_monthly"] == 20.0


def test_get_context_provider_selects_azure(monkeypatch):
    from services.preflight_hub import context as ctx

    monkeypatch.setenv("PREFLIGHT_CONTEXT_PROVIDER", "azure")
    ctx.set_context_provider(None)
    try:
        assert isinstance(ctx.get_context_provider(), AzureContextProvider)
    finally:
        ctx.set_context_provider(None)


@pytest.mark.parametrize("requested", [
    f"/subscriptions/{SUB}/../{OUTSIDE_SUB}",
    f"/subscriptions/{SUB}/resourceGroups/rg-dev/../../../subscriptions/{OUTSIDE_SUB}",
    f"/subscriptions/{SUB}/resourceGroups/..",
    f"/subscriptions/{SUB}/resourceGroups/.",
    f"/subscriptions/{SUB}//resourceGroups/rg-dev",
    f"/subscriptions/{SUB}/resourceGroups/rg-dev/",
    f"/subscriptions/{SUB}/resourceGroups/rg-dev?x=1",
    f"/subscriptions/{SUB}%2F..%2F{OUTSIDE_SUB}",
    f"/subscriptions/{SUB}\n/resourceGroups/rg-dev",
    f"/subscriptions/{SUB}/providers/Microsoft.Consumption",
])
def test_budget_scope_traversal_is_refused_without_any_call(requested):
    http = FakeHttp(default_routes())
    result = provider(http).build(IDENTITY, {"resources": [], "budget": {"name": "HarisDemoBudget", "scope": requested}})
    assert http.calls == [] and result["budget"] is None
    assert any(n.startswith("budget: scope") for n in result["notes"])


@pytest.mark.parametrize("resource_id", [
    f"/subscriptions/{SUB}/../{OUTSIDE_SUB}/resourceGroups/rg-x/providers/Microsoft.KeyVault/vaults/kv",
    f"/subscriptions/{SUB}/resourceGroups/rg-dev/../../../subscriptions/{OUTSIDE_SUB}/resourceGroups/x",
    f"/subscriptions/{SUB}//resourceGroups/rg-dev",
    f"/subscriptions/{SUB}/resourceGroups/rg-dev/providers/./x",
    f"/subscriptions/{SUB}/resourceGroups/rg-dev/providers/a?b",
    "/subscriptions/not-a-guid/resourceGroups/rg-dev",
])
def test_scope_contains_refuses_malformed_ids(resource_id):
    scope = scope_for_repo("jamelachahbar/haris-ai")
    assert not scope.contains(resource_id)
    assert scope.contains(f"/subscriptions/{SUB}/resourceGroups/rg-dev/providers/Microsoft.KeyVault/vaults/kv")


def test_budget_scope_url_is_rebuilt_from_parsed_parts():
    routes = default_routes()
    seen = []
    routes["Microsoft.Consumption/budgets/team"] = lambda url, body: seen.append(url) or {"properties": {}}
    provider(FakeHttp(routes)).build(IDENTITY, {"resources": [], "budget": {
        "name": "team", "scope": f"  /SUBSCRIPTIONS/{SUB.upper()}/resourcegroups/rg-b  "}})
    assert seen == [f"https://management.azure.com/subscriptions/{SUB}/resourceGroups/rg-b"
                    "/providers/Microsoft.Consumption/budgets/team?api-version=2023-05-01"]


def test_repo_outside_the_scope_map_gets_no_azure_calls(monkeypatch):
    monkeypatch.setenv("PREFLIGHT_REPO_SCOPES", json.dumps({"contoso/*": [SUB]}))
    http = FakeHttp(default_routes())
    result = provider(http).build(IDENTITY, REQUEST)
    assert http.calls == [] and result["observed"] == {} and result["budget"] is None
    assert "matches no PREFLIGHT_REPO_SCOPES entry" in result["notes"][0]
