from __future__ import annotations

import asyncio
import copy
import contextlib
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor

import pytest
pytestmark = pytest.mark.usefixtures("enabled_finops_features")

from services.scheduler import independent, runner, daily_cost_collection, daily_anomaly_scan, vm_rightsizing
from services.scheduler.digest_executor import DigestStageError
from services.scheduler.evidence_store import SqliteEvidenceStore, CosmosEvidenceStore, get_evidence_store
from services.scheduler.insights import CosmosInsightStore, JsonInsightStore, make_insight
from services.scheduler.run_store import (
    CosmosJobRunStore, JsonJobRunStore, StaleRunLeaseError,
    configured_cost_scope, current_period, new_run, scope_owner_id,
)


class Sources:
    def __init__(self):
        self.cost_calls = []
        self.advisor_calls = []
        self.ledger_owners = []

    def costs(self, scope, start, end, dimensions):
        self.cost_calls.append((scope, start, end, dimensions))
        day = datetime.fromisoformat(start).date()
        rows = []
        while day < datetime.fromisoformat(end).date():
            rows.append([100.0, int(day.strftime("%Y%m%d")), "Compute",
                         scope + "/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm", "USD"])
            day += timedelta(days=1)
        return {"record_count": len(rows), "currency": "USD",
                "source_collected_at": datetime.now(timezone.utc).isoformat(), "cache_status": "miss",
                "raw_data": {"properties": {"columns": [{"name": name} for name in
                    ["PreTaxCost", "UsageDate", "ServiceName", "ResourceId", "Currency"]], "rows": rows}}}

    def rightsizing(self, scope):
        self.advisor_calls.append(scope)
        return [{"resource_id": scope + "/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm",
                 "current_sku": "Standard_D4s_v5", "recommended_sku": "Standard_D2s_v5",
                 "monthly_savings": "75", "currency": "USD", "vm_name": "vm"}]

    def savings(self, owner):
        self.ledger_owners.append(owner)
        return {"realized_monthly_savings_usd": 0, "verified_action_count": 0,
            "summary_complete": True}, []

    def utilization(self, *args):
        pytest.fail("Independent rightsizing must be Advisor-only")


@pytest.fixture
def setup(monkeypatch, tmp_path):
    monkeypatch.setenv("HARIS_INDEPENDENT_FINOPS_ENABLED", "true")
    monkeypatch.setenv("HARIS_COST_SCOPE", "/subscriptions/test")
    monkeypatch.setenv("HARIS_ALLOWED_COST_SCOPES", "/subscriptions/test")
    monkeypatch.setenv("HARIS_DIGEST_ALLOWED_TENANTS", "tenant,other")
    monkeypatch.setenv("HARIS_DIGEST_EXECUTOR", "demo")
    monkeypatch.setenv("HARIS_JOB_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("HARIS_DIGEST_ACTION_OWNER_ID", "scheduled-owner")
    store = JsonJobRunStore(tmp_path / "runs.json")
    inbox = JsonInsightStore(tmp_path / "inbox.json")
    sources = Sources()
    collect = independent.collect_cost_dataset
    advisor = independent.advisor_findings
    monkeypatch.setattr(independent, "collect_cost_dataset", lambda run, supplied=None: collect(run, supplied or sources))
    monkeypatch.setattr(independent, "advisor_findings", lambda run, supplied=None: advisor(run, supplied or sources))
    monkeypatch.setattr(independent.WeeklySectionSources, "savings", lambda self, owner: sources.savings(owner))
    return SimpleNamespace(store=store, inbox=inbox, sources=sources, collect=collect)


def dispatch(setup, name, tenant="tenant"):
    return runner.dispatch_job(name, tenant_id=tenant, requested_by="user", store=setup.store)[0]


def execute(setup, run):
    claimed = setup.store.claim_next("test", run_id=run["run_id"], owner_id=run["ownerId"])
    assert claimed
    asyncio.run(runner.execute_claimed_run(claimed, run_store=setup.store, insight_store=setup.inbox))
    return setup.store.get(run["run_id"], run["ownerId"])


def test_one_dataset_reused_by_real_anomaly_and_digest_no_extra_cost_queries(setup):
    cost = execute(setup, dispatch(setup, "daily-cost-collection"))
    anomaly = execute(setup, dispatch(setup, "daily-anomaly-scan"))
    vm = execute(setup, dispatch(setup, "weekly-vm-rightsizing"))
    digest = execute(setup, dispatch(setup, "weekly-digest"))
    assert all(run["status"] == "completed" for run in (cost, anomaly, vm, digest))
    assert len(setup.sources.cost_calls) == 1
    assert setup.sources.cost_calls[0][3] == ["ServiceName", "ResourceId"]
    inbox = setup.inbox.list(owner_id=digest["ownerId"])
    assert len(inbox) == 1
    sections = inbox[0]["details"]["sections"]
    assert sections["cost"]["data"]["total_cost"] == 700
    assert sections["header"]["data"]["previous_spend"] == 700
    assert sections["cost_anomalies"]["status"] == "available"
    assert sections["cost_anomalies"]["data"]["daily_points"] == 45
    assert sections["cost_anomalies"]["data"]["cost_run_id"] == cost["run_id"]
    assert sections["vm_rightsizing"]["data"]["recommendations"][0]["cpu_p95"] is None
    assert setup.sources.ledger_owners == ["scheduled-owner"]
    assert "CURRENT completed" in inbox[0]["summary"]


def test_anomaly_missing_input_does_not_query_cost_management(setup):
    anomaly = execute(setup, dispatch(setup, "daily-anomaly-scan"))
    assert anomaly["status"] == "queued"
    assert anomaly["error"]["code"] == "input_unavailable"
    assert setup.sources.cost_calls == []
    assert setup.inbox.list(owner_id=anomaly["ownerId"]) == []


@pytest.mark.parametrize("attempt", [1, 3])
def test_real_collector_structured_429_preserves_backoff_without_consumer_queries(setup, monkeypatch, attempt):
    calls = []
    budgets = []

    def exhausted_query(**kwargs):
        calls.append(kwargs)
        return {"error": "Cost query exhausted: private upstream body", "code": "429",
                "retryable": True, "retry_after_seconds": 420}

    def budget(seconds):
        budgets.append(seconds)
        return contextlib.nullcontext()

    def forbidden_query(*args, **kwargs):
        pytest.fail("Persisted consumers must not query Cost Management or anomaly enrichment without valid costs")

    monkeypatch.setitem(sys.modules, "user_functions.azure_cost_management", SimpleNamespace(
        get_azure_cost_management_data=exhausted_query, cost_retry_sleep_budget=budget,
    ))
    monkeypatch.setattr(independent, "collect_cost_dataset", setup.collect)
    monkeypatch.setattr(independent.WeeklySectionSources, "costs", forbidden_query)
    monkeypatch.setattr(independent.WeeklySectionSources, "activity", forbidden_query)
    run = dispatch(setup, "daily-cost-collection")
    run["attempt"] = attempt - 1
    setup.store.update(run)
    start = datetime.now(timezone.utc)
    cost = execute(setup, run)
    assert cost["attempt"] == attempt
    assert cost["status"] == ("queued" if attempt < 3 else "failed")
    assert cost["error"]["code"] == "cost_query_failed" and cost["error"]["retryable"]
    assert "private upstream body" not in str(cost)
    assert datetime.fromisoformat(cost["available_at"]) >= start + timedelta(seconds=421)
    assert cost["scope_backoff_until"] == cost["available_at"]
    assert setup.store.claim_next("early", run_id=cost["run_id"], owner_id=cost["ownerId"]) is None
    assert cost.get("result") is None
    assert setup.inbox.list(owner_id=cost["ownerId"]) == []

    anomaly = execute(setup, dispatch(setup, "daily-anomaly-scan"))
    assert anomaly["status"] == ("queued" if attempt < 3 else "failed")
    assert anomaly.get("result") is None
    if attempt == 3:
        assert anomaly["error"]["code"] == "input_unavailable"
    digest = execute(setup, dispatch(setup, "weekly-digest"))
    report = setup.inbox.get(digest["result"]["insight_id"], digest["ownerId"])
    section = report["details"]["sections"]["cost"]
    assert section["status"] == "unavailable" and section["data"] is None
    assert section["provenance"]["current_status"] == cost["status"]
    assert section["provenance"]["current_failure"]["code"] == "cost_query_failed"
    assert report["details"]["sections"]["cost_anomalies"]["status"] == "unavailable"
    assert f"CURRENT {cost['status']}" in report["summary"]
    assert len(calls) == 1 and len(budgets) == 1
    assert calls[0]["max_retries"] == 3 and calls[0]["days_back"] == 45
    assert calls[0]["group_by"] == ["ServiceName", "ResourceId"]
    assert setup.sources.cost_calls == [] and setup.sources.advisor_calls == []


def test_new_day_refresh_generation_cannot_bypass_durable_scope_retry_after(setup, monkeypatch):
    calls = []
    def throttled(run, sources=None):
        calls.append(run["run_id"])
        raise DigestStageError("upstream", "cost_query_failed", "throttled", retryable=True, retry_after_seconds=420)
    monkeypatch.setattr(independent, "collect_cost_dataset", throttled)
    old = execute(setup, dispatch(setup, "daily-cost-collection"))
    old["evidence_window"]["end"] = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()
    setup.store.update(old)
    parent = dispatch(setup, "weekly-digest")
    children = independent.dispatch_refresh_inputs(parent, setup.store)
    fresh = setup.store.get(children["daily-cost-collection"], parent["ownerId"])
    assert fresh["run_id"] != old["run_id"]
    assert setup.store.claim_next("early", run_id=fresh["run_id"], owner_id=fresh["ownerId"]) is None
    deferred = setup.store.get(fresh["run_id"], fresh["ownerId"])
    assert deferred["status"] == "queued" and deferred["attempt"] == 0

    assert deferred["available_at"] >= old["available_at"]
    assert deferred["error"]["code"] == "cost_query_failed"
    assert calls == [old["run_id"]]


def test_manual_retry_of_exhausted_cost_run_cannot_shorten_server_wait(setup, monkeypatch):
    monkeypatch.setenv("HARIS_JOB_MAX_ATTEMPTS", "1")
    calls = []
    def throttled(run, sources=None):
        calls.append(run["run_id"])
        raise DigestStageError("upstream", "cost_query_failed", "throttled", retryable=True, retry_after_seconds=420)
    monkeypatch.setattr(independent, "collect_cost_dataset", throttled)
    failed = execute(setup, dispatch(setup, "daily-cost-collection"))
    assert failed["status"] == "failed"
    retried, _ = runner.retry_run(failed, requested_by="user", store=setup.store)
    assert setup.store.claim_next("early", run_id=retried["run_id"], owner_id=retried["ownerId"]) is None
    deferred = setup.store.get(retried["run_id"], retried["ownerId"])
    assert deferred["status"] == "queued" and deferred["attempt"] == 0
    assert deferred["available_at"] >= failed["scope_backoff_until"]
    assert calls == [failed["run_id"]]


def test_scope_collection_lease_does_not_block_other_independent_jobs(setup):
    old = dispatch(setup, "daily-cost-collection")
    claimed = setup.store.claim_next("older-worker", run_id=old["run_id"], owner_id=old["ownerId"])
    assert setup.store.collection_lease(claimed, "acquire")
    candidate = new_run(tenant_id="tenant", owner_id=old["ownerId"], requested_by="user",
                        name="daily-cost-collection", scope=old["scope"], period=old["period"],
                        executor="deterministic", version="concurrent-generation")
    candidate["independent_finops"] = True
    newer, _ = setup.store.enqueue(candidate)
    deferred = execute(setup, newer)
    assert deferred["status"] == "queued" and deferred["attempt"] == 0
    assert setup.sources.cost_calls == []
    assert execute(setup, dispatch(setup, "weekly-vm-rightsizing"))["status"] == "completed"
    setup.store.collection_lease(claimed, "release")
    asyncio.run(runner.execute_claimed_run(claimed, run_store=setup.store, insight_store=setup.inbox))
    assert len(setup.sources.cost_calls) == 1


def test_independent_cost_retry_after_does_not_block_advisor(setup, monkeypatch):
    def denied(run, sources=None):
        raise DigestStageError("upstream", "cost_query_failed", "temporarily unavailable",
                               retryable=True, retry_after_seconds=420)
    monkeypatch.setattr(independent, "collect_cost_dataset", denied)
    start = datetime.now(timezone.utc)
    cost = execute(setup, dispatch(setup, "daily-cost-collection"))
    assert cost["status"] == "queued"
    assert datetime.fromisoformat(cost["available_at"]) >= start + timedelta(seconds=421)
    assert setup.store.claim_next("early", run_id=cost["run_id"], owner_id=cost["ownerId"]) is None
    vm = execute(setup, dispatch(setup, "weekly-vm-rightsizing"))
    assert vm["status"] == "completed"
    digest = execute(setup, dispatch(setup, "weekly-digest"))
    sections = setup.inbox.get(digest["result"]["insight_id"], digest["ownerId"])["details"]["sections"]
    assert sections["cost"]["status"] == "unavailable"
    assert sections["cost"]["provenance"]["current_failure"]["code"] == "cost_query_failed"
    assert sections["vm_rightsizing"]["status"] == "available"


def test_stale_and_current_failure_never_present_prior_success_as_fresh(setup):
    cost = execute(setup, dispatch(setup, "daily-cost-collection"))
    consumer = dispatch(setup, "weekly-digest")
    persisted = setup.store.get(cost["run_id"], cost["ownerId"])
    persisted["result"]["collected_at"] = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
    setup.store.update(persisted)
    stale = independent.input_section(consumer, "daily-cost-collection", setup.store)
    assert stale["status"] == "stale"
    assert stale["provenance"]["age_seconds"] > 36 * 3600
    assert "age" in stale["rendered"] and persisted["result"]["collected_at"] in stale["rendered"]
    candidate = new_run(tenant_id="tenant", owner_id=cost["ownerId"], requested_by="user",
                        name="daily-cost-collection", scope=cost["scope"], period=current_period("daily-cost-collection"),
                        executor="deterministic", version="new-failed-generation")
    candidate.update(status="failed", error={"code": "cost_denied", "message": "Denied", "retryable": False})
    setup.store.enqueue(candidate)
    unavailable = independent.input_section(consumer, "daily-cost-collection", setup.store)
    assert unavailable["status"] == "unavailable" and unavailable["data"] is None
    assert unavailable["provenance"]["current_status"] == "failed"
    assert unavailable["provenance"]["current_failure"]["code"] == "cost_denied"
    assert unavailable["provenance"]["prior_success_at"] == persisted["result"]["collected_at"]
    assert "CURRENT failed" in unavailable["rendered"]


def test_dataset_and_runs_are_tenant_and_normalized_scope_isolated(setup, monkeypatch):
    cost = execute(setup, dispatch(setup, "daily-cost-collection"))
    same = dispatch(setup, "daily-cost-collection")
    monkeypatch.setenv("HARIS_COST_SCOPE", "/SUBSCRIPTIONS/TEST/")
    assert configured_cost_scope() == cost["scope"]
    assert dispatch(setup, "daily-cost-collection")["run_id"] == same["run_id"]
    other = dispatch(setup, "weekly-digest", tenant="other")
    assert independent.input_section(other, "daily-cost-collection", setup.store)["status"] == "unavailable"
    evidence = get_evidence_store(setup.store)
    assert evidence.get(cost["result"]["evidence_id"], other["ownerId"]) is None
    monkeypatch.setenv("HARIS_COST_SCOPE", "/subscriptions/second")
    monkeypatch.setenv("HARIS_ALLOWED_COST_SCOPES", "/subscriptions/second")
    second = dispatch(setup, "weekly-digest")
    assert independent.input_section(second, "daily-cost-collection", setup.store)["status"] == "unavailable"
    with pytest.raises(PermissionError):
        dispatch(setup, "daily-cost-collection", tenant="not-authorized")


def test_anomaly_rejects_latest_cost_failure_even_with_previous_findings(setup):
    cost = execute(setup, dispatch(setup, "daily-cost-collection"))
    execute(setup, dispatch(setup, "daily-anomaly-scan"))
    consumer = dispatch(setup, "weekly-digest")
    candidate = new_run(tenant_id="tenant", owner_id=cost["ownerId"], requested_by="user",
                        name="daily-cost-collection", scope=cost["scope"], period=current_period("daily-cost-collection"),
                        executor="deterministic", version="failed-next")
    candidate.update(status="failed", error={"code": "cost_denied"})
    setup.store.enqueue(candidate)
    result = independent.input_section(consumer, "daily-anomaly-scan", setup.store)
    assert result["status"] == "unavailable"
    assert result["provenance"]["cost_input"]["current_status"] == "failed"


def test_manual_refresh_dispatches_waits_children_preserves_original_and_owner_ledger(setup):
    period = current_period("weekly-digest")
    owner = scope_owner_id("tenant", configured_cost_scope())
    original = make_insight(insight_id=f"weekly-digest-{period}", job_name="weekly-digest",
                            title="Original", summary="immutable", owner_id=owner,
                            details={"report_period": period})
    setup.inbox.create(original)
    frozen = copy.deepcopy(setup.inbox.get(original["id"], owner))
    refresh, created = runner.dispatch_digest_refresh(original["id"], tenant_id="tenant", requested_by="alice",
                                                     store=setup.store, insight_store=setup.inbox)
    duplicate, again = runner.dispatch_digest_refresh(original["id"], tenant_id="tenant", requested_by="alice",
                                                     store=setup.store, insight_store=setup.inbox)
    assert created and not again and duplicate["run_id"] == refresh["run_id"]
    parent = execute(setup, refresh)
    assert parent["status"] == "queued" and parent["stage"] == "waiting_for_inputs"
    assert parent["attempt"] == 0
    assert len(parent["input_runs"]) == 3
    assert setup.sources.cost_calls == []
    for name in independent.PRODUCERS:
        child = setup.store.get(parent["input_runs"][name], owner)
        assert execute(setup, child)["status"] == "completed"
    parent["available_at"] = datetime.now(timezone.utc).isoformat()
    setup.store.update(parent)
    parent = execute(setup, parent)
    assert parent["status"] == "completed" and parent["notification_status"] == "suppressed"
    assert setup.inbox.get(original["id"], owner) == frozen
    updated = setup.inbox.get(parent["result"]["insight_id"], parent["ownerId"])
    assert updated["details"]["action_owner_id"] == "alice"
    assert updated["details"]["report_version"] == 2
    assert updated["details"]["source_insight_id"] == original["id"]
    assert setup.sources.ledger_owners == ["alice"]
    assert len(setup.sources.cost_calls) == 1
    assert setup.inbox.get(updated["id"], owner) is None
    with pytest.raises(LookupError):
        runner.dispatch_digest_refresh(updated["id"], tenant_id="tenant", requested_by="bob",
                                       store=setup.store, insight_store=setup.inbox)
    with pytest.raises(PermissionError):
        runner.retry_run(parent, requested_by="bob", store=setup.store)


def test_parallel_owner_refreshes_coordinate_same_collection(setup):
    base = dispatch(setup, "weekly-digest")
    first = independent.dispatch_refresh_inputs(base, setup.store)
    second = independent.dispatch_refresh_inputs({**base, "requested_by": "different-owner"}, setup.store)
    assert first == second
    assert len(setup.store.history(base["ownerId"], "daily-cost-collection")) == 1


def test_expired_dependency_wait_composes_visible_partial_not_inline_fallback(setup):
    base = dispatch(setup, "weekly-digest")
    base.update(suppress_notifications=True,
                dependency_deadline=(datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat())
    setup.store.update(base)
    done = execute(setup, base)
    assert done["status"] == "completed"
    assert setup.sources.cost_calls == []
    digest = setup.inbox.get(done["result"]["insight_id"], done["ownerId"])
    assert digest["details"]["sections"]["refresh"]["reason"] == "refresh_timeout"
    assert "CURRENT queued" in digest["summary"]


@pytest.mark.parametrize("module,name", [(daily_cost_collection, "daily-cost-collection"),
                                         (daily_anomaly_scan, "daily-anomaly-scan"),
                                         (vm_rightsizing, "weekly-vm-rightsizing")])
def test_distinct_cli_config_and_idempotency(setup, monkeypatch, module, name):
    monkeypatch.setenv("DEFAULT_TENANT_ID", "tenant")
    monkeypatch.setenv("HARIS_ACTIONS_EXECUTE", "true")
    monkeypatch.setenv("HARIS_SCHEDULER_ENABLED", "true")
    calls = []
    async def execute_cli(run, *, run_store):
        import os
        assert run["job_name"] == name and run["independent_finops"]
        assert os.getenv("HARIS_ACTIONS_EXECUTE") == "false"
        assert os.getenv("HARIS_SCHEDULER_ENABLED") == "false"
        calls.append(run["run_id"])
        run.update(status="completed")
        run_store.update(run)
    monkeypatch.setattr(runner, "execute_claimed_run", execute_cli)
    assert asyncio.run(module.run_once(store=setup.store)) == 0
    assert asyncio.run(module.run_once(store=setup.store)) == 0
    assert len(calls) == 1


def test_producer_timeout_is_durable_failure_no_inbox(setup, monkeypatch):
    monkeypatch.setenv("HARIS_FINOPS_JOB_TIMEOUT_SECONDS", "1")
    import time
    original = independent.advisor_findings
    def hang(*args, **kwargs):
        time.sleep(1.1)
        return original(*args, **kwargs)
    monkeypatch.setattr(independent, "advisor_findings", hang)
    run = execute(setup, dispatch(setup, "weekly-vm-rightsizing"))
    assert run["status"] == "failed" and run["error"]["code"] == "job_timeout"
    assert setup.inbox.list(owner_id=run["ownerId"]) == []


def test_missing_artifact_is_visibly_unavailable(setup):
    execute(setup, dispatch(setup, "daily-cost-collection"))
    class BrokenEvidence:
        def get(self, *args):
            raise RuntimeError("never reveal secret")
    with pytest.raises(DigestStageError) as error:
        independent.input_section(dispatch(setup, "weekly-digest"), "daily-cost-collection", setup.store, BrokenEvidence())
    assert error.value.code == "evidence_storage_read_failed"
    assert "secret" not in error.value.public_message


class Container:
    def __init__(self):
        self.items = {}
        self.reads = []
        self.queries = []

    def create_item(self, body):
        key = (body["ownerId"], body["id"])
        if key in self.items:
            error = RuntimeError("conflict")
            error.status_code = 409
            raise error
        self.items[key] = copy.deepcopy(body)
        return copy.deepcopy(body)

    def read_item(self, item, partition_key):
        self.reads.append((item, partition_key))
        if (partition_key, item) not in self.items:
            error = RuntimeError("missing")
            error.status_code = 404
            raise error
        return copy.deepcopy(self.items[(partition_key, item)])

    def query_items(self, **kwargs):
        self.queries.append(kwargs)
        return []


@pytest.mark.parametrize("cosmos", [False, True])
def test_evidence_backend_parity_immutable_partitioned_and_chunked(tmp_path, cosmos):
    container = Container()
    store = CosmosEvidenceStore(container) if cosmos else SqliteEvidenceStore(tmp_path / "evidence.db")
    document = {"id": "evidence", "ownerId": "tenant:scope", "docType": "finops_evidence", "data": {"payload": "x" * 500_000}}
    assert store.create(document)
    assert not store.create(document)
    with pytest.raises(ValueError, match="evidence_content_conflict"):
        store.create({**document, "data": {"changed": True}})
    assert store.get("evidence", "tenant:scope") == document
    assert store.get("evidence", "other") is None
    if cosmos:
        assert all(owner == "tenant:scope" for item, owner in container.reads if item != "evidence" or owner != "other")
        assert all(len(str(item)) < 250_000 for item in container.items.values())
        assert container.queries == []


def test_cosmos_history_query_is_single_partition_and_parameterized():
    container = Container()
    store = CosmosJobRunStore(container)
    assert store.history("tenant:scope", "daily-cost-collection") == []
    query = container.queries[0]
    assert query["partition_key"] == "tenant:scope"
    assert "enable_cross_partition_query" not in query
    assert "@name" in query["query"] and "ORDER BY c.created_at DESC" in query["query"]


def test_feature_gate_leaves_existing_weekly_path_default(setup, monkeypatch):
    monkeypatch.delenv("HARIS_INDEPENDENT_FINOPS_ENABLED")
    assert not independent.enabled()
    assert not dispatch(setup, "weekly-digest").get("independent_finops")


def test_advisor_authorized_scope_filter_and_no_metrics_or_action_reads(setup):
    run = dispatch(setup, "weekly-vm-rightsizing")
    sources = Sources()
    original = sources.rightsizing
    sources.rightsizing = lambda scope: original(scope) + original("/subscriptions/unauthorized")
    data = independent.advisor_findings(run, sources)
    assert data["total_count"] == 1
    assert data["source"] == "read-only Azure Advisor recommendations"
    assert sources.ledger_owners == [] and sources.cost_calls == []


def test_retry_exhaustion_history_and_manual_recovery_are_independent(setup, monkeypatch):
    original = independent.collect_cost_dataset
    def transient(run, sources=None):
        raise DigestStageError("upstream", "cost_query_failed", "temporary", retryable=True)
    monkeypatch.setattr(independent, "collect_cost_dataset", transient)
    run = dispatch(setup, "daily-cost-collection")
    for attempt in range(1, 4):
        run = execute(setup, run)
        assert run["attempt"] == attempt
        assert run["status"] == ("queued" if attempt < 3 else "failed")
        run["available_at"] = datetime.now(timezone.utc).isoformat()
        run["scope_backoff_until"] = run["available_at"]
        setup.store.update(run)
        # Advance the durable scope cooldown as well as the run's retry clock.
        import json
        lease_path = setup.store.path.with_suffix(".cost-leases.json")
        leases = json.loads(lease_path.read_text())
        leases[run["ownerId"]]["backoff_until"] = run["available_at"]
        lease_path.write_text(json.dumps(leases))
    assert [event["outcome"] for event in run["attempt_history"]] == ["retry_scheduled", "retry_scheduled", "failed"]
    assert execute(setup, dispatch(setup, "weekly-vm-rightsizing"))["status"] == "completed"
    monkeypatch.setattr(independent, "collect_cost_dataset", original)
    retried, enqueued = runner.retry_run(run, requested_by="user", store=setup.store)
    assert enqueued and retried["run_id"] == run["run_id"]
    completed = execute(setup, retried)
    assert completed["status"] == "completed" and completed["error"] is None
    assert len(completed["attempt_history"]) == 4
    assert completed["attempt_history"][-1]["outcome"] == "completed"


def test_concurrent_refresh_and_scheduled_collection_share_generation(setup):
    original_cost = execute(setup, dispatch(setup, "daily-cost-collection"))
    base = dispatch(setup, "weekly-digest")
    with ThreadPoolExecutor(max_workers=4) as executor:
        children = list(executor.map(lambda user: independent.dispatch_refresh_inputs(
            {**base, "requested_by": user}, setup.store), ["alice", "bob", "charlie", "dana"]))
    assert all(child == children[0] for child in children)
    assert children[0]["daily-cost-collection"] != original_cost["run_id"]
    scheduled = dispatch(setup, "daily-cost-collection")
    assert scheduled["run_id"] == children[0]["daily-cost-collection"]
    execute(setup, scheduled)
    assert len(setup.sources.cost_calls) == 2
    assert dispatch(setup, "daily-cost-collection")["run_id"] == scheduled["run_id"]
    anomaly = dispatch(setup, "daily-anomaly-scan")
    assert anomaly["run_id"] == children[0]["daily-anomaly-scan"]


def test_monthly_consumer_cannot_multiply_cost_queries_when_enabled(setup):
    execute(setup, dispatch(setup, "daily-cost-collection"))
    monthly = execute(setup, dispatch(setup, "monthly-close-pack"))
    assert monthly["status"] == "completed"
    assert len(setup.sources.cost_calls) == 1
    assert setup.inbox.get(monthly["result"]["insight_id"], monthly["ownerId"])["details"]["total_cost"] == 3000


def test_bad_freshness_configuration_rejected_before_enqueue(setup, monkeypatch):
    monkeypatch.setenv("HARIS_FINOPS_INPUT_MAX_AGE_HOURS", "nan")
    with pytest.raises(ValueError, match="HARIS_FINOPS_INPUT_MAX_AGE_HOURS"):
        dispatch(setup, "daily-cost-collection")
    assert setup.store.history(scope_owner_id("tenant", configured_cost_scope()), "daily-cost-collection") == []


def test_advisor_failure_and_retry_do_not_recollect_or_fail_cost_consumers(setup, monkeypatch):
    cost = execute(setup, dispatch(setup, "daily-cost-collection"))
    execute(setup, dispatch(setup, "daily-anomaly-scan"))
    advisor = independent.advisor_findings
    def temporarily_unavailable(run, sources=None):
        error = RuntimeError("private upstream body must not be disclosed")
        error.response = SimpleNamespace(status_code=503, headers={"Retry-After": "20"})
        raise error
    monkeypatch.setattr(independent, "advisor_findings", temporarily_unavailable)
    vm = execute(setup, dispatch(setup, "weekly-vm-rightsizing"))
    assert vm["status"] == "queued" and vm["error"]["retryable"]
    digest = execute(setup, dispatch(setup, "weekly-digest"))
    item = setup.inbox.get(digest["result"]["insight_id"], digest["ownerId"])
    assert item["details"]["sections"]["cost"]["status"] == "available"
    assert item["details"]["sections"]["cost_anomalies"]["status"] == "available"
    assert item["details"]["sections"]["vm_rightsizing"]["status"] == "unavailable"
    assert "private upstream" not in item["summary"]
    monkeypatch.setattr(independent, "advisor_findings", advisor)
    vm["available_at"] = datetime.now(timezone.utc).isoformat()
    setup.store.update(vm)
    assert execute(setup, vm)["status"] == "completed"
    assert setup.store.get(cost["run_id"], cost["ownerId"])["status"] == "completed"
    assert len(setup.sources.cost_calls) == 1


def test_fenced_worker_cannot_publish_evidence_or_overwrite_successor(setup):
    run = dispatch(setup, "daily-cost-collection")
    stale = setup.store.claim_next("old", run_id=run["run_id"], owner_id=run["ownerId"])
    stale["lease_expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    setup.store.update(stale)
    fresh = setup.store.claim_next("new", run_id=run["run_id"], owner_id=run["ownerId"])
    with pytest.raises(StaleRunLeaseError):
        asyncio.run(runner.execute_claimed_run(stale, run_store=setup.store, insight_store=setup.inbox))
    assert setup.store.get(run["run_id"], run["ownerId"])["worker_id"] == fresh["worker_id"]
    assert setup.sources.cost_calls == []


def test_future_timestamp_and_missing_success_timestamp_are_not_fresh(setup):
    cost = execute(setup, dispatch(setup, "daily-cost-collection"))
    consumer = dispatch(setup, "weekly-digest")
    for stamp in [None, "invalid", (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()]:
        cost["result"]["collected_at"] = stamp
        setup.store.update(cost)
        section = independent.input_section(consumer, "daily-cost-collection", setup.store)
        assert section["status"] == "stale" and section["data"] is None


def test_empty_successful_query_does_not_fabricate_45_day_zero_baseline(setup):
    run = dispatch(setup, "daily-cost-collection")
    sources = Sources()
    sources.costs = lambda *args: {"record_count": 0, "currency": "USD"}
    with pytest.raises(DigestStageError, match="no billable daily evidence"):
        independent.collect_cost_dataset(run, sources)


def test_cost_collection_queries_exclusive_window_end_as_inclusive_previous_day(setup, monkeypatch):
    run = dispatch(setup, "daily-cost-collection")
    captured = {}
    start = run["evidence_window"]["start"]

    def query(**kwargs):
        captured.update(kwargs)
        return {
            "record_count": 1,
            "currency": "USD",
            "source_collected_at": datetime.now(timezone.utc).isoformat(),
            "raw_data": {
                "properties": {
                    "columns": [
                        {"name": name}
                        for name in ("PreTaxCost", "UsageDate", "ServiceName", "ResourceId", "Currency")
                    ],
                    "rows": [[
                        100.0,
                        int(datetime.fromisoformat(start).strftime("%Y%m%d")),
                        "Compute",
                        run["scope"] + "/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm",
                        "USD",
                    ]],
                }
            },
        }

    monkeypatch.setitem(sys.modules, "user_functions.azure_cost_management", SimpleNamespace(
        get_azure_cost_management_data=query,
        cost_retry_sleep_budget=lambda seconds: contextlib.nullcontext(),
    ))

    data = setup.collect(run)

    expected_end = (
        datetime.fromisoformat(run["evidence_window"]["end"]) - timedelta(days=1)
    ).date().isoformat()
    assert captured["range_start"] == run["evidence_window"]["start"]
    assert captured["range_end"] == expected_end
    assert captured["days_back"] == run["evidence_window"]["days"]
    assert data["window"]["end"] == run["evidence_window"]["end"]


def test_refresh_freezes_child_windows_even_when_worker_claims_on_another_day(setup):
    parent = dispatch(setup, "weekly-digest")
    end = datetime.fromisoformat(parent["evidence_window"]["end"]) - timedelta(days=1)
    parent["evidence_window"] = {"start": (end - timedelta(days=7)).date().isoformat(),
                                 "end": end.date().isoformat(), "days": 7}
    refs = independent.dispatch_refresh_inputs(parent, setup.store)
    cost = setup.store.get(refs["daily-cost-collection"], parent["ownerId"])
    assert cost["evidence_window"]["end"] == parent["evidence_window"]["end"]
    assert cost["period"] == parent["evidence_window"]["end"]
    for name in ("daily-anomaly-scan", "weekly-vm-rightsizing"):
        child = setup.store.get(refs[name], parent["ownerId"])
        assert child["evidence_window"] == parent["evidence_window"]


class WorkflowContainer(Container):
    """Minimal SDK test double, not a second copy of scheduler business logic."""
    def create_item(self, body):
        super().create_item(body)
        self.items[(body["ownerId"], body["id"])]["_etag"] = "1"
        return self.read_item(body["id"], body["ownerId"])

    def replace_item(self, item, body, etag=None, **kwargs):
        key = (body["ownerId"], item)
        if etag is not None and etag != self.items[key]["_etag"]:
            error = RuntimeError("conflict")
            error.status_code = 412
            raise error
        body = copy.deepcopy(body)
        body["_etag"] = str(int(self.items[key]["_etag"]) + 1)
        self.items[key] = body
        return copy.deepcopy(body)

    def query_items(self, **kwargs):
        self.queries.append(kwargs)
        parameters = {item["name"]: item["value"] for item in kwargs.get("parameters", [])}
        rows = [copy.deepcopy(row) for (owner, _), row in self.items.items()
                if owner == kwargs.get("partition_key")]
        for name, field in (("@owner", "ownerId"), ("@type", "docType"), ("@run", "run_id"), ("@name", "job_name")):
            if name in parameters:
                rows = [row for row in rows if row.get(field) == parameters[name]]
        if "@queued" in parameters:
            rows = [row for row in rows if row.get("status") in {parameters["@queued"], parameters["@running"]}]
        if "ORDER BY c.created_at DESC" in kwargs["query"]:
            rows.sort(key=lambda row: row["created_at"], reverse=True)
        return rows


def test_full_cosmos_producer_and_consumer_path_uses_same_container_partition(setup):
    container = WorkflowContainer()
    setup.store = CosmosJobRunStore(container)
    setup.inbox = CosmosInsightStore(container)
    cost = execute(setup, dispatch(setup, "daily-cost-collection"))
    execute(setup, dispatch(setup, "daily-anomaly-scan"))
    execute(setup, dispatch(setup, "weekly-vm-rightsizing"))
    digest = execute(setup, dispatch(setup, "weekly-digest"))
    insight = setup.inbox.get(digest["result"]["insight_id"], digest["ownerId"])
    assert insight["details"]["sections"]["cost"]["data"]["total_cost"] == 700
    assert insight["details"]["sections"]["cost_anomalies"]["status"] == "available"
    assert cost["status"] == "completed" and len(setup.sources.cost_calls) == 1
    assert len([item for item in container.items.values() if item.get("type") == "insight"]) == 1
    assert all(query["partition_key"] == digest["ownerId"] for query in container.queries)


def test_enabled_api_keeps_run_status_and_one_inbox_with_personal_refresh(setup, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api import proactive_routes
    from auth.dependencies import get_current_user

    monkeypatch.setattr(runner, "get_job_run_store", lambda: setup.store)
    monkeypatch.setattr(runner, "get_insight_store", lambda: setup.inbox)
    monkeypatch.setattr(proactive_routes, "get_job_run_store", lambda: setup.store)
    monkeypatch.setattr(proactive_routes, "get_insight_store", lambda: setup.inbox)
    app = FastAPI()
    app.include_router(proactive_routes.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(tenant_id="tenant", user_id="alice")
    client = TestClient(app)
    for name in independent.PRODUCERS:
        response = client.post(f"/api/jobs/{name}/run")
        assert response.status_code == 202
        owner = scope_owner_id("tenant", configured_cost_scope())
        run = setup.store.get(response.json()["run_id"], owner)
        execute(setup, run)
    response = client.post("/api/jobs/weekly-digest/run")
    assert response.status_code == 202 and response.headers["Retry-After"] == "2"
    run = setup.store.get(response.json()["run_id"], owner)
    done = execute(setup, run)
    assert client.get(response.headers["Location"]).json()["status"] == "completed"
    inbox = client.get("/api/insights").json()
    assert inbox["count"] == 1 and inbox["insights"][0]["job_name"] == "weekly-digest"
    original = copy.deepcopy(inbox["insights"][0])
    original_run = copy.deepcopy(setup.store.get(done["run_id"], owner))
    refreshed = client.post(f"/api/insights/{original['id']}/refresh")
    assert refreshed.status_code == 202
    assert client.post(f"/api/insights/{original['id']}/refresh").json()["deduplicated"]

    from services.scheduler.run_store import refresh_owner_id
    personal_owner = refresh_owner_id("tenant", configured_cost_scope(), "alice")
    parent = setup.store.get(refreshed.json()["run_id"], personal_owner)
    parent = execute(setup, parent)
    for name in independent.PRODUCERS:
        execute(setup, setup.store.get(parent["input_runs"][name], owner))
    parent["available_at"] = datetime.now(timezone.utc).isoformat()
    setup.store.update(parent)
    execute(setup, parent)
    inbox = client.get("/api/insights").json()
    assert inbox["count"] == 2
    assert next(item for item in inbox["insights"] if item["id"] == original["id"]) == original
    assert setup.store.get(done["run_id"], owner) == original_run
    assert setup.sources.ledger_owners == ["scheduled-owner", "alice"]
    assert len(setup.sources.cost_calls) == 2


def test_malformed_artifact_cannot_poison_other_digest_sections(setup):
    cost = execute(setup, dispatch(setup, "daily-cost-collection"))
    consumer = dispatch(setup, "weekly-digest")
    class MalformedEvidence:
        def get(self, evidence_id, owner_id):
            document = get_evidence_store(setup.store).get(evidence_id, owner_id)
            document["data"] = {"malformed": True}
            return document
    section = independent.input_section(consumer, "daily-cost-collection", setup.store, MalformedEvidence())
    assert section["status"] == "unavailable" and section["reason"] == "evidence_unavailable"
    assert section["provenance"]["collected_at"] == cost["result"]["collected_at"]


@pytest.mark.parametrize("change", ["tenant", "scope"])
def test_worker_rechecks_authorization_before_reading_queued_sources(setup, monkeypatch, change):
    run = dispatch(setup, "daily-cost-collection")
    if change == "tenant":
        monkeypatch.setenv("HARIS_DIGEST_ALLOWED_TENANTS", "other")
    else:
        monkeypatch.setenv("HARIS_COST_SCOPE", "/subscriptions/second")
        monkeypatch.setenv("HARIS_ALLOWED_COST_SCOPES", "/subscriptions/second")
    failed = execute(setup, run)
    assert failed["status"] == "failed" and failed["error"]["code"] == "job_scope_not_authorized"
    assert setup.sources.cost_calls == []


def test_cli_wait_timeout_preserves_server_backoff_and_lease(setup, monkeypatch):
    monkeypatch.setenv("DEFAULT_TENANT_ID", "tenant")
    monkeypatch.setenv("HARIS_FINOPS_JOB_TIMEOUT_SECONDS", "1")
    run = dispatch(setup, "daily-cost-collection")
    run["available_at"] = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    setup.store.update(run)
    assert asyncio.run(daily_cost_collection.run_once(store=setup.store, poll_seconds=.01)) == 1
    persisted = setup.store.get(run["run_id"], run["ownerId"])
    assert persisted["status"] == "queued" and persisted["attempt"] == 0
    assert persisted["available_at"] == run["available_at"]


def test_source_http_throttle_classification_keeps_retry_after_without_secrets():
    error = RuntimeError("a secret-bearing response body")
    error.response = SimpleNamespace(status_code=429, headers={"Retry-After": "120"})
    public = independent.public_failure(error)
    assert public.retryable and public.retry_after_seconds == 120
    assert "secret" not in public.public_message


def test_explicit_old_input_cannot_hide_new_current_collection_failure(setup):
    previous = execute(setup, dispatch(setup, "daily-cost-collection"))
    consumer = dispatch(setup, "weekly-digest")
    candidate = new_run(tenant_id="tenant", owner_id=previous["ownerId"], requested_by="user",
                        name="daily-cost-collection", scope=previous["scope"], period=current_period("daily-cost-collection"),
                        executor="deterministic", version="failed-after-selected-input")
    candidate.update(status="failed", error={"code": "cost_query_failed", "message": "CURRENT failure"})
    setup.store.enqueue(candidate)
    section = independent.input_section(consumer, "daily-cost-collection", setup.store, reference=previous["run_id"])
    assert section["status"] == "unavailable" and section["data"] is None
    assert section["provenance"]["selected_input_run_id"] == previous["run_id"]
    assert section["provenance"]["current_run_id"] == candidate["run_id"]
    assert section["provenance"]["current_status"] == "failed"
    assert section["provenance"]["prior_success_at"] == previous["result"]["collected_at"]


def test_producers_do_not_require_inbox_or_notifier_availability(setup, monkeypatch):
    def broken_inbox():
        raise RuntimeError("Inbox is unavailable")
    monkeypatch.setattr(runner, "get_insight_store", broken_inbox)
    run = dispatch(setup, "daily-cost-collection")
    claimed = setup.store.claim_next("test", run_id=run["run_id"], owner_id=run["ownerId"])
    asyncio.run(runner.execute_claimed_run(claimed, run_store=setup.store))
    assert setup.store.get(run["run_id"], run["ownerId"])["status"] == "completed"
    assert setup.inbox.list(owner_id=run["ownerId"]) == []


def test_cosmos_etag_rejection_is_fenced_not_recorded_as_new_source_failure():
    class FencedContainer:
        def replace_item(self, **kwargs):
            error = RuntimeError("Precondition failed")
            error.status_code = 412
            raise error
    store = CosmosJobRunStore(FencedContainer())
    run = new_run(tenant_id="tenant", owner_id="owner", requested_by="user", name="daily-cost-collection",
                  scope="/subscriptions/test", period="2026-10-04", executor="deterministic")
    run.update(status="running", lease_token="old", _etag="old")
    with pytest.raises(StaleRunLeaseError):
        store.update(run)


def test_cost_rows_cannot_widen_authorized_subscription_scope(setup):
    run = dispatch(setup, "daily-cost-collection")
    sources = Sources()
    costs = sources.costs
    sources.costs = lambda scope, start, end, dimensions: costs("/subscriptions/unauthorized", start, end, dimensions)
    with pytest.raises(DigestStageError, match="outside the authorized scope"):
        independent.collect_cost_dataset(run, sources)


def test_atomic_scope_lease_newer_first_and_concurrent_acquisition(setup):
    older = dispatch(setup, "daily-cost-collection")
    newer = {**older, "run_id": "newer-generation"}
    assert setup.store.collection_lease(newer, "acquire")
    assert not setup.store.collection_lease(older, "acquire")
    setup.store.collection_lease(newer, "release")
    candidates = [{**older, "run_id": str(index)} for index in range(8)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        acquired = list(pool.map(lambda run: setup.store.collection_lease(run, "acquire"), candidates))
    assert acquired.count(True) == 1
    winner = candidates[acquired.index(True)]
    with pytest.raises(StaleRunLeaseError):
        setup.store.collection_lease({**winner, "collection_token": "stale"}, "release")
    winner["scope_backoff_until"] = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    setup.store.collection_lease(winner, "release")
    assert not setup.store.collection_lease(older, "acquire")


def test_timed_out_cost_thread_retains_scope_lease_until_drained(setup, monkeypatch):
    import threading
    import time
    monkeypatch.setenv("HARIS_FINOPS_JOB_TIMEOUT_SECONDS", "1")
    entered = threading.Event()
    original = independent.collect_cost_dataset
    def slow(run, sources=None):
        entered.set()
        time.sleep(1.3)
        return original(run, sources)
    monkeypatch.setattr(independent, "collect_cost_dataset", slow)
    run = dispatch(setup, "daily-cost-collection")
    claimed = setup.store.claim_next("test", run_id=run["run_id"], owner_id=run["ownerId"])
    async def exercise():
        task = asyncio.create_task(runner.execute_claimed_run(claimed, run_store=setup.store))
        await asyncio.to_thread(entered.wait, 5)
        await asyncio.sleep(1.05)
        assert not task.done()
        assert not setup.store.collection_lease({**run, "run_id": "competing"}, "acquire")
        await task
    asyncio.run(exercise())
    saved = setup.store.get(run["run_id"], run["ownerId"])
    assert saved["error"]["code"] == "job_timeout" and saved["result"] is None
    assert get_evidence_store(setup.store).get("unused", run["ownerId"]) is None


def test_backend_generated_ui_contract_fixture(setup):
    """Fixture output comes from actual dispatch, evidence, synthesis and inbox."""
    import json
    import os
    from pathlib import Path
    for name in independent.PRODUCERS:
        assert execute(setup, dispatch(setup, name))["status"] == "completed"
    run = execute(setup, dispatch(setup, "weekly-digest"))
    report = setup.inbox.get(run["result"]["insight_id"], run["ownerId"])
    details = report["details"]
    assert details["agent_response"]["content"] == details["synthesis"]["final_response"]
    assert set(details["sections"]) >= {"header", "cost", "savings", "vm_rightsizing", "cost_anomalies"}
    for key in ("header", "cost", "vm_rightsizing", "cost_anomalies"):
        assert set(details["sections"][key]["provenance"]) >= {
            "collected_at", "source_window", "current_status", "current_failure",
            "current_updated_at", "prior_success_at",
        }
    destination = os.getenv("HARIS_UI_CONTRACT_FIXTURE_PATH")
    if destination:
        Path(destination).write_text(json.dumps(report, indent=2), encoding="utf-8")


def test_cosmos_scope_lease_cas_conflict_cannot_start_second_collector():
    container = WorkflowContainer()
    store = CosmosJobRunStore(container)
    run = new_run(tenant_id="tenant", owner_id="owner", requested_by="user",
                  name="daily-cost-collection", scope="/subscriptions/test",
                  period="today", executor="deterministic")
    original = container.read_item
    container.read_item = lambda item, partition_key: original(item, partition_key)
    assert store.collection_lease(run, "acquire")
    assert not store.collection_lease({**run, "run_id": "other"}, "acquire")
    store.collection_lease(run, "release")
    # Two workers read the same expired ETag. Only the first replace wins.
    expired = original("finops-cost-lease", "owner")
    container.read_item = lambda item, partition_key: copy.deepcopy(expired)
    first, second = {**run}, {**run}
    assert store.collection_lease(first, "acquire")
    assert not store.collection_lease(second, "acquire")
