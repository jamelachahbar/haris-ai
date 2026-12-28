from __future__ import annotations

import asyncio
import copy
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
pytestmark = pytest.mark.usefixtures("enabled_finops_features")
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import proactive_routes
from auth.dependencies import get_current_user
from services.scheduler import runner, digest_sections
from services.scheduler.insights import CosmosInsightStore, JsonInsightStore, make_insight
from services.scheduler.run_store import (
    CosmosJobRunStore, JsonJobRunStore, current_period, scope_owner_id,
)


class Conflict(Exception):
    status_code = 409


class Missing(Exception):
    status_code = 404


class Container:
    def __init__(self):
        self.items = {}
        self.reads = []
        self.lock = threading.Lock()

    def create_item(self, body):
        with self.lock:
            key = (body["ownerId"], body["id"])
            if key in self.items:
                raise Conflict()
            self.items[key] = copy.deepcopy(body)
            return copy.deepcopy(body)

    def read_item(self, item, partition_key):
        self.reads.append(partition_key)
        key = (partition_key, item)
        if key not in self.items:
            raise Missing()
        return copy.deepcopy(self.items[key])


@pytest.fixture
def configured(monkeypatch, tmp_path):
    monkeypatch.setenv("HARIS_COST_SCOPE", "/subscriptions/test")
    monkeypatch.setenv("HARIS_DIGEST_EXECUTOR", "demo")
    monkeypatch.setenv("HARIS_DIGEST_ALLOWED_TENANTS", "tenant")
    monkeypatch.delenv("HARIS_ALLOWED_COST_SCOPES", raising=False)
    runs = JsonJobRunStore(tmp_path / "runs.json")
    insights = JsonInsightStore(tmp_path / "insights.json")
    monkeypatch.setattr(runner, "get_job_run_store", lambda: runs)
    monkeypatch.setattr(runner, "get_insight_store", lambda: insights)
    monkeypatch.setattr(proactive_routes, "get_job_run_store", lambda: runs)
    monkeypatch.setattr(proactive_routes, "get_insight_store", lambda: insights)
    return runs, insights


def original(insights, period=None):
    period = period or current_period("weekly-digest")
    item = make_insight(
        insight_id=f"weekly-digest-{period}", job_name="weekly-digest",
        title="Original", summary="Legacy report",
        owner_id=scope_owner_id("tenant", "/subscriptions/test"),
    )
    insights.create(item)
    return item


def refresh(item, runs, insights, user="user"):
    return runner.dispatch_digest_refresh(
        item["id"], tenant_id="tenant", requested_by=user,
        store=runs, insight_store=insights,
    )


@pytest.mark.parametrize("backend", ["file", "cosmos"])
def test_parent_allocates_one_durable_successor_concurrently(configured, backend):
    runs, insights = configured
    if backend == "cosmos":
        container = Container()
        runs, insights = CosmosJobRunStore(container), CosmosInsightStore(container)
    source = original(insights)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: refresh(source, runs, insights), range(8)))
    assert sum(created for _, created in results) == 1
    assert len({run["run_id"] for run, _ in results}) == 1
    run = results[0][0]
    assert run["report_version"] == 2
    assert run["action_owner_id"] == "user"
    assert run["period"] == current_period("weekly-digest")
    assert run["suppress_notifications"] is True
    assert insights.get(source["id"], source["ownerId"]) == source
    if backend == "cosmos":
        assert set(container.reads) <= {source["ownerId"], run["ownerId"]}
    else:
        restarted = JsonJobRunStore(runs.path)
        assert refresh(source, restarted, insights)[0]["run_id"] == run["run_id"]


def test_cron_and_history_remain_unchanged(configured):
    runs, insights = configured
    source = original(insights)
    cron, _ = runner.dispatch_job("weekly-digest", tenant_id="tenant", requested_by="scheduler")
    cron.update(status="completed", stage="completed")
    runs.update(cron)
    snapshot = copy.deepcopy(cron)
    fresh, _ = refresh(source, runs, insights)
    assert fresh["id"] != cron["id"]
    assert fresh["insight_id"] != source["id"]
    repeated, created = runner.dispatch_job("weekly-digest", tenant_id="tenant", requested_by="scheduler")
    assert not created
    assert repeated == snapshot
    assert insights.get(source["id"], source["ownerId"]) == source


def test_owner_tenant_scope_isolation_and_old_week_rejection(configured, monkeypatch):
    runs, insights = configured
    source = original(insights)
    a, _ = refresh(source, runs, insights, "alice")
    b, _ = refresh(source, runs, insights, "bob")
    assert a["ownerId"] != b["ownerId"]
    assert a["insight_id"] != b["insight_id"]
    private = {**source, "id": a["insight_id"], "ownerId": a["ownerId"],
               "details": {"report_version": 2, "report_period": a["period"]}}
    insights.create(private)
    with pytest.raises(LookupError):
        refresh(private, runs, insights, "bob")
    with pytest.raises(PermissionError):
        runner.dispatch_digest_refresh(source["id"], tenant_id="other", requested_by="alice")
    monkeypatch.setenv("HARIS_COST_SCOPE", "/subscriptions/other")
    with pytest.raises(LookupError):
        refresh(source, runs, insights)
    monkeypatch.setenv("HARIS_COST_SCOPE", "/subscriptions/test")
    with pytest.raises(ValueError, match="current ISO"):
        refresh(original(insights, "2000-W01"), runs, insights)
    with pytest.raises(PermissionError):
        runner.retry_run(a, requested_by="bob", store=runs)


def test_versions_bounded_without_modifying_completed_parents(configured):
    runs, insights = configured
    source = original(insights)
    for revision in range(2, runner.MAX_REPORT_VERSION + 1):
        run, _ = refresh(source, runs, insights)
        assert run["report_version"] == revision
        source = {
            **source, "id": run["insight_id"], "ownerId": run["ownerId"],
            "details": {"report_version": revision, "report_period": run["period"]},
        }
        insights.create(source)
    with pytest.raises(ValueError, match="weekly limit"):
        refresh(source, runs, insights)


def test_fresh_generation_keeps_partial_sections_and_suppresses_notifications(configured, monkeypatch):
    runs, insights = configured
    source = original(insights)
    run, _ = refresh(source, runs, insights)
    claimed = runs.claim_next("worker")
    observed = []

    def unavailable(*args, **kwargs):
        raise ValueError("advisor_denied")

    def savings(self, owner):
        observed.append(owner)
        return {
            "realized_monthly_savings_usd": 0,
            "estimated_monthly_savings_usd": 0,
            "summary_complete": True,
        }, []

    monkeypatch.setattr(digest_sections.WeeklySectionSources, "savings", savings)
    for name in ("costs", "rightsizing", "changes", "activity"):
        monkeypatch.setattr(digest_sections.WeeklySectionSources, name, unavailable)
    monkeypatch.setattr(runner, "build_cost_evidence", lambda *args, **kwargs: None)
    async def forbidden(*args, **kwargs):
        pytest.fail("Explicit refresh must not send notifications")
    monkeypatch.setattr(runner, "_notify", forbidden)
    asyncio.run(runner.execute_claimed_run(claimed, run_store=runs, insight_store=insights))
    completed = runs.get(run["run_id"], run["ownerId"])
    assert completed["status"] == "completed"
    assert completed["notification_status"] == "suppressed"
    updated = insights.get(completed["result"]["insight_id"], run["ownerId"])
    sections = updated["details"]["sections"]
    assert sections["savings"]["status"] == "available"
    for name in ("cost", "vm_rightsizing", "cost_anomalies"):
        assert sections[name]["status"] == "unavailable"
        assert sections[name]["reason"]
        assert "data" not in sections[name]
    assert updated["details"]["report_version"] == 2
    assert updated["details"]["evidence_window"] == run["evidence_window"]
    assert observed == ["user"]
    assert insights.get(source["id"], source["ownerId"]) == source


def test_all_sections_unavailable_is_failed_not_empty_success(configured, monkeypatch):
    runs, insights = configured
    source = original(insights)
    run, _ = refresh(source, runs, insights)
    def unavailable(*args, **kwargs):
        raise ValueError("upstream_query_failed")
    for name in ("costs", "savings", "rightsizing"):
        monkeypatch.setattr(digest_sections.WeeklySectionSources, name, unavailable)
    monkeypatch.setattr(runner, "build_cost_evidence", lambda *args, **kwargs: None)
    asyncio.run(runner.execute_claimed_run(
        runs.claim_next("worker"), run_store=runs, insight_store=insights,
    ))
    assert runs.get(run["run_id"], run["ownerId"])["status"] == "failed"
    assert insights.list(owner_id=run["ownerId"]) == []
    assert not refresh(source, runs, insights)[1]


def test_authenticated_routes_history_and_private_status(configured):
    runs, insights = configured
    source = original(insights)
    app = FastAPI()
    app.include_router(proactive_routes.router)
    client = TestClient(app)
    assert client.post(f"/api/insights/{source['id']}/refresh").status_code == 401
    user = SimpleNamespace(user_id="alice", tenant_id="tenant")
    app.dependency_overrides[get_current_user] = lambda: user
    first = client.post(f"/api/insights/{source['id']}/refresh")
    assert first.status_code == 202
    duplicate = client.post(f"/api/insights/{source['id']}/refresh")
    assert duplicate.json()["deduplicated"] is True
    assert first.json()["run_id"] == duplicate.json()["run_id"]
    status = client.get(first.headers["location"])
    assert status.json()["action_owner_id"] == "alice"
    assert status.json()["report_version"] == 2
    run, _ = refresh(source, runs, insights, "alice")
    insights.create({**source, "id": run["insight_id"], "ownerId": run["ownerId"]})
    assert len(client.get("/api/insights").json()["insights"]) == 2
    user.user_id = "bob"
    assert client.get(first.headers["location"]).status_code == 404
    assert client.post(f"/api/insights/{run['insight_id']}/refresh").status_code == 404
    assert client.get("/api/insights").json()["insights"] == [source]
    assert client.post(f"/api/insights/{original(insights, '2000-W01')['id']}/refresh").status_code == 409
