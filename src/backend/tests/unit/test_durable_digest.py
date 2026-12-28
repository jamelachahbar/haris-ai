from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
pytestmark = pytest.mark.usefixtures("enabled_finops_features")
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.proactive_routes import router as proactive_router
from auth.dependencies import get_current_user
from services.scheduler import runner
from services.scheduler import digest_sections
from services.scheduler.digest_executor import (
    DigestNarrative,
    DigestStageError,
    FoundryDigestExecutor,
    OfflineDemoDigestExecutor,
)
from services.scheduler.jobs import build_cost_evidence
from services.scheduler.insights import JsonInsightStore, make_insight
from services.scheduler.run_store import (
    CosmosJobRunStore,
    JsonJobRunStore,
    StaleRunLeaseError,
)


@pytest.fixture(autouse=True)
def unavailable_optional_section_sources(monkeypatch):
    """Durable lifecycle tests never contact newly integrated Azure sources."""
    def unavailable(*args, **kwargs):
        raise ValueError("fixture_source_unavailable")

    for name in ("costs", "savings", "rightsizing", "changes", "activity"):
        monkeypatch.setattr(digest_sections.WeeklySectionSources, name, unavailable)


def _configure(monkeypatch, tmp_path):
    monkeypatch.setenv("HARIS_COST_SCOPE", "/subscriptions/test")
    monkeypatch.setenv("HARIS_ALLOWED_COST_SCOPES", "/subscriptions/test")
    monkeypatch.setenv("HARIS_DIGEST_EXECUTOR", "demo")
    monkeypatch.setenv("HARIS_JOB_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("HARIS_JOB_RUNS_BACKEND", "file")
    monkeypatch.setenv("HARIS_JOB_RUNS_FILE", str(tmp_path / "runs.json"))
    monkeypatch.setenv("HARIS_INSIGHTS_BACKEND", "file")
    monkeypatch.setenv("HARIS_INSIGHTS_FILE", str(tmp_path / "insights.json"))


def _evidence():
    return {
        "insight_id": "weekly-digest-2026-W40",
        "job_name": "weekly-digest",
        "period": "week ending 2026-10-01",
        "days": 7,
        "total_cost": 7497.0,
        "currency": "USD",
        "row_count": 420,
        "top_services": [{"service": "Compute", "cost": 3000.0}],
    }


def _dispatch(store):
    run, created = runner.dispatch_job(
        "weekly-digest",
        tenant_id="tenant",
        requested_by="user",
        store=store,
    )
    assert created
    claimed = store.claim_next("worker")
    assert claimed
    return run, claimed


def test_duplicate_dispatch_returns_existing_run(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    store = JsonJobRunStore(tmp_path / "runs.json")

    first, first_created = runner.dispatch_job(
        "weekly-digest", tenant_id="tenant", requested_by="user", store=store
    )
    second, second_created = runner.dispatch_job(
        "weekly-digest", tenant_id="tenant", requested_by="other", store=store
    )

    assert first_created is True
    assert second_created is False
    assert second["run_id"] == first["run_id"]


def test_run_persists_across_store_restart(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    path = tmp_path / "runs.json"
    first_store = JsonJobRunStore(path)
    run, _ = runner.dispatch_job(
        "weekly-digest", tenant_id="tenant", requested_by="user", store=first_store
    )

    restarted = JsonJobRunStore(path)
    assert restarted.get(run["run_id"], run["ownerId"])["status"] == "queued"


def test_manual_retry_resets_attempt_and_correlation(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    store = JsonJobRunStore(tmp_path / "runs.json")
    run, _ = runner.dispatch_job(
        "weekly-digest", tenant_id="tenant", requested_by="user", store=store
    )
    run.update(status="failed", stage="model", attempt=3)
    store.update(run)

    retried, created = runner.dispatch_job(
        "weekly-digest",
        tenant_id="tenant",
        requested_by="user",
        retry_failed=True,
        store=store,
    )

    assert created is True
    assert retried["attempt"] == 0
    assert retried["status"] == "queued"
    assert retried["correlation_id"] != run["correlation_id"]


def test_retry_preserves_original_period_window_and_executor(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    store = JsonJobRunStore(tmp_path / "runs.json")
    run, _ = runner.dispatch_job(
        "weekly-digest", tenant_id="tenant", requested_by="user", store=store
    )
    original = {
        "period": run["period"],
        "evidence_window": dict(run["evidence_window"]),
        "executor": run["executor"],
    }
    run.update(status="failed", stage="model")
    store.update(run)
    monkeypatch.setattr(runner, "current_period", lambda name: "2099-W52")
    monkeypatch.setenv("HARIS_DIGEST_EXECUTOR", "foundry")

    retried, created = runner.retry_run(run, requested_by="retry-user", store=store)

    assert created is True
    assert retried["period"] == original["period"]
    assert retried["evidence_window"] == original["evidence_window"]
    assert retried["executor"] == original["executor"]


def test_two_json_store_instances_claim_once(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    path = tmp_path / "runs.json"
    first = JsonJobRunStore(path)
    second = JsonJobRunStore(path)
    runner.dispatch_job(
        "weekly-digest", tenant_id="tenant", requested_by="user", store=first
    )

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(lambda store: store.claim_next("worker"), [first, second]))

    assert sum(claim is not None for claim in claims) == 1


def test_expired_json_lease_fences_stale_worker(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    store = JsonJobRunStore(tmp_path / "runs.json")
    runner.dispatch_job(
        "weekly-digest", tenant_id="tenant", requested_by="user", store=store
    )
    stale = store.claim_next("stale-worker")
    assert stale is not None
    stale["lease_expires_at"] = (
        datetime.now(timezone.utc) - timedelta(seconds=1)
    ).isoformat()
    store.update(stale)

    fresh = store.claim_next("fresh-worker")
    assert fresh is not None
    assert fresh["lease_token"] != stale["lease_token"]
    stale.update(status="completed", stage="completed")
    with pytest.raises(StaleRunLeaseError):
        store.update(stale)


def test_json_lease_renewal_prevents_reclaim(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    store = JsonJobRunStore(tmp_path / "runs.json")
    runner.dispatch_job(
        "weekly-digest", tenant_id="tenant", requested_by="user", store=store
    )
    claimed = store.claim_next("worker")
    assert claimed is not None
    claimed["lease_expires_at"] = (
        datetime.now(timezone.utc) - timedelta(seconds=1)
    ).isoformat()
    store.update(claimed)

    store.renew(claimed)

    assert datetime.fromisoformat(claimed["lease_expires_at"]) > datetime.now(
        timezone.utc
    )
    assert store.claim_next("other-worker") is None


def test_cosmos_updates_refresh_optimistic_concurrency_etag():
    class Container:
        def __init__(self):
            self.etag = "one"

        def replace_item(self, **kwargs):
            assert kwargs["etag"] == self.etag
            self.etag = "two" if self.etag == "one" else "three"
            return {**kwargs["body"], "_etag": self.etag}

    store = CosmosJobRunStore(Container())
    run = {"id": "run", "run_id": "run-id", "_etag": "one"}

    store.update(run)
    store.update(run)

    assert run["_etag"] == "three"


def test_cost_evidence_uses_structured_cost_response(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "user_functions.azure_cost_management",
        SimpleNamespace(
            cost_retry_sleep_budget=lambda seconds: contextlib.nullcontext(),
            get_azure_cost_management_data=lambda **kwargs: {
            "summary": "Total: 1234.07 EUR",
            "total_cost": 1234.07,
            "currency": "EUR",
            "period": {"start": "2026-09-24", "end": "2026-10-01", "days": 7},
            "record_count": 127,
            "breakdown": {"ServiceName": {"Compute": 900.0, "Storage": 334.07}},
            "daily_costs": [],
            }
        ),
    )

    evidence = build_cost_evidence("weekly-digest", 7, scope="/subscriptions/test")

    assert evidence is not None
    assert evidence["total_cost"] == 1234.07
    assert evidence["currency"] == "EUR"
    assert evidence["row_count"] == 127
    assert evidence["top_services"][0] == {"service": "Compute", "cost": 900.0}
    assert evidence["source_period"]["start"] == "2026-09-24"


def test_cost_evidence_uses_frozen_period_for_artifact_identity(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "user_functions.azure_cost_management",
        SimpleNamespace(
            cost_retry_sleep_budget=lambda seconds: contextlib.nullcontext(),
            get_azure_cost_management_data=lambda **kwargs: {
                "total_cost": 10.0,
                "currency": "USD",
                "period": {"start": "2026-09-21", "end": "2026-09-28", "days": 7},
                "record_count": 1,
                "breakdown": {"ServiceName": {"Compute": 10.0}},
            }
        ),
    )

    evidence = build_cost_evidence(
        "weekly-digest",
        7,
        range_start="2026-09-21",
        range_end="2026-09-28",
        frozen_period="2026-W39",
    )

    assert evidence is not None
    assert evidence["insight_id"] == "weekly-digest-2026-W39"
    assert evidence["period"] == "week ending 2026-09-28"


def test_json_insights_deduplicate_within_owner_partition(tmp_path):
    store = JsonInsightStore(tmp_path / "insights.json")
    first = make_insight(
        insight_id="weekly-digest-2026-W40",
        job_name="weekly-digest",
        title="One",
        summary="One",
        owner_id="tenant-one",
    )
    second = {**first, "ownerId": "tenant-two", "title": "Two"}

    assert store.create(first) is True
    assert store.create(second) is True
    assert store.create(dict(first)) is False
    assert store.list(owner_id="tenant-two")[0]["title"] == "Two"


def test_upstream_failure_is_persisted_with_stage(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    store = JsonJobRunStore(tmp_path / "runs.json")
    run, claimed = _dispatch(store)

    def fail(*args, **kwargs):
        raise DigestStageError(
            "upstream",
            "cost_denied",
            "Azure Cost Management data could not be read.",
        )

    monkeypatch.setattr(runner, "build_cost_evidence", fail)
    asyncio.run(runner.execute_claimed_run(claimed, run_store=store))

    failed = store.get(run["run_id"], run["ownerId"])
    assert failed["status"] == "failed"
    assert failed["stage"] == "upstream"
    assert failed["error"]["code"] == "all_sections_unavailable"
    assert "correlation_id" in failed


def test_model_failure_preserves_cost_only_digest(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    store = JsonJobRunStore(tmp_path / "runs.json")
    run, claimed = _dispatch(store)
    monkeypatch.setattr(runner, "build_cost_evidence", lambda *args, **kwargs: _evidence())

    class FailingExecutor:
        name = "foundry"

        def analyze(self, evidence):
            raise DigestStageError("model", "model_failed", "Foundry could not analyze evidence.")

    monkeypatch.setattr(runner, "get_digest_executor", lambda mode: FailingExecutor())
    insight_store = JsonInsightStore(tmp_path / "model-failure-insights.json")
    from services.notify import notifier as notifier_module

    class NoOpNotifier:
        async def notify(self, insights):
            return []

    monkeypatch.setattr(notifier_module, "get_notifier", lambda: NoOpNotifier())
    asyncio.run(runner.execute_claimed_run(
        claimed, run_store=store, insight_store=insight_store,
    ))

    completed = store.get(run["run_id"], run["ownerId"])
    assert completed["status"] == "completed"
    insight = JsonInsightStore(tmp_path / "model-failure-insights.json").list(
        owner_id=run["ownerId"],
    )[0]
    assert insight["details"]["total_cost"] == 7497
    assert insight["details"]["currency"] == "USD"
    assert insight["details"]["analysis"]["executor"] == "deterministic_sections"
    assert insight["details"]["sections"]["cost"]["status"] == "available"
    assert insight["details"]["sections"]["model_narrative"]["status"] == "unavailable"
    assert "unavailable:model_analysis_failed" in insight["summary"]


def test_storage_failure_is_persisted(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    store = JsonJobRunStore(tmp_path / "runs.json")
    run, claimed = _dispatch(store)
    monkeypatch.setattr(runner, "build_cost_evidence", lambda *args, **kwargs: _evidence())
    monkeypatch.setattr(
        runner,
        "get_digest_executor",
        lambda mode: OfflineDemoDigestExecutor(),
    )

    class BrokenInsightStore:
        def create(self, insight):
            raise OSError("disk unavailable")

    asyncio.run(
        runner.execute_claimed_run(
            claimed,
            run_store=store,
            insight_store=BrokenInsightStore(),
        )
    )
    failed = store.get(run["run_id"], run["ownerId"])
    assert failed["status"] == "failed"
    assert failed["stage"] == "storage"
    assert failed["error"]["message"] == "The digest could not be persisted."


def test_notification_failure_does_not_fail_persisted_digest(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    store = JsonJobRunStore(tmp_path / "runs.json")
    run, claimed = _dispatch(store)
    monkeypatch.setattr(runner, "build_cost_evidence", lambda *args, **kwargs: _evidence())
    monkeypatch.setattr(
        runner,
        "get_digest_executor",
        lambda mode: OfflineDemoDigestExecutor(),
    )

    class InsightStore:
        def create(self, insight):
            return True

    class BrokenNotifier:
        async def notify(self, insights):
            raise OSError("webhook unavailable")

    from services.notify import notifier as notifier_module

    monkeypatch.setattr(notifier_module, "get_notifier", lambda: BrokenNotifier())
    asyncio.run(
        runner.execute_claimed_run(
            claimed,
            run_store=store,
            insight_store=InsightStore(),
        )
    )
    completed = store.get(run["run_id"], run["ownerId"])
    assert completed["status"] == "completed"
    assert completed["result"]["created_count"] == 1
    assert completed["notification_status"] == "failed"


def test_notification_retry_does_not_repeat_analysis_or_artifact(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    store = JsonJobRunStore(tmp_path / "runs.json")
    run, claimed = _dispatch(store)
    monkeypatch.setattr(runner, "build_cost_evidence", lambda *args, **kwargs: _evidence())
    monkeypatch.setattr(
        runner,
        "get_digest_executor",
        lambda mode: OfflineDemoDigestExecutor(),
    )

    class InsightStore:
        def __init__(self):
            self.create_count = 0

        def create(self, insight):
            self.create_count += 1
            return True

    class FailingNotifier:
        async def notify(self, insights):
            raise OSError("webhook unavailable")

    class SuccessNotifier:
        async def notify(self, insights):
            return [{"status": "sent"}]

    from services.notify import notifier as notifier_module

    insights = InsightStore()
    monkeypatch.setattr(notifier_module, "get_notifier", lambda: FailingNotifier())
    asyncio.run(
        runner.execute_claimed_run(claimed, run_store=store, insight_store=insights)
    )
    failed_notification = store.get(run["run_id"], run["ownerId"])
    retried, _ = runner.retry_run(
        failed_notification,
        requested_by="retry-user",
        store=store,
    )
    claimed_retry = store.claim_next("notification-worker")
    assert claimed_retry is not None
    monkeypatch.setattr(
        runner,
        "build_cost_evidence",
        lambda *args, **kwargs: pytest.fail("analysis must not repeat"),
    )
    monkeypatch.setattr(notifier_module, "get_notifier", lambda: SuccessNotifier())

    asyncio.run(
        runner.execute_claimed_run(
            claimed_retry,
            run_store=store,
            insight_store=insights,
        )
    )

    completed = store.get(retried["run_id"], retried["ownerId"])
    assert completed["status"] == "completed"
    assert completed["notification_status"] == "completed"
    assert insights.create_count == 1


def test_notification_retry_targets_only_failed_channels(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    store = JsonJobRunStore(tmp_path / "runs.json")
    run, claimed = _dispatch(store)
    claimed.update(
        status="running",
        stage="notification",
        notification_status="pending",
        notification_channels=["teams"],
        notification_payload=[make_insight(
            insight_id="weekly-digest-2026-W40",
            job_name="weekly-digest",
            title="Digest",
            summary="Summary",
            owner_id=claimed["ownerId"],
        )],
    )
    store.update(claimed)
    calls = []

    class Notifier:
        async def notify_channels(self, insights, channel_names):
            calls.append(list(channel_names))
            return [{"channel": "teams", "status": "sent"}]

    from services.notify import notifier as notifier_module

    monkeypatch.setattr(notifier_module, "get_notifier", lambda: Notifier())
    asyncio.run(runner.execute_claimed_run(claimed, run_store=store))

    assert calls == [["teams"]]


def test_worker_uses_frozen_window_and_executor(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    store = JsonJobRunStore(tmp_path / "runs.json")
    run, claimed = _dispatch(store)
    captured = {}

    def evidence(*args, **kwargs):
        captured.update(kwargs)
        return _evidence()

    def executor(mode):
        captured["executor"] = mode
        return OfflineDemoDigestExecutor()

    class InsightStore:
        def create(self, insight):
            return False

    monkeypatch.setattr(runner, "build_cost_evidence", evidence)
    monkeypatch.setattr(runner, "get_digest_executor", executor)
    monkeypatch.setenv("HARIS_DIGEST_EXECUTOR", "foundry")

    asyncio.run(
        runner.execute_claimed_run(
            claimed,
            run_store=store,
            insight_store=InsightStore(),
        )
    )

    assert captured["range_start"] == run["evidence_window"]["start"]
    assert captured["range_end"] == run["evidence_window"]["end"]
    assert captured["executor"] == "demo"


def test_empty_billing_period_fails_when_all_other_sections_unavailable(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    store = JsonJobRunStore(tmp_path / "runs.json")
    run, claimed = _dispatch(store)
    monkeypatch.setattr(runner, "build_cost_evidence", lambda *args, **kwargs: None)

    asyncio.run(runner.execute_claimed_run(claimed, run_store=store))

    failed = store.get(run["run_id"], run["ownerId"])
    assert failed["status"] == "failed"
    assert failed["error"]["code"] == "all_sections_unavailable"
    assert failed["lease_token"] is None


def test_stale_no_data_worker_cannot_overwrite_reclaimed_run(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    store = JsonJobRunStore(tmp_path / "runs.json")
    runner.dispatch_job(
        "weekly-digest", tenant_id="tenant", requested_by="user", store=store
    )
    stale = store.claim_next("stale-worker")
    assert stale is not None
    stale["lease_expires_at"] = (
        datetime.now(timezone.utc) - timedelta(seconds=1)
    ).isoformat()
    store.update(stale)
    fresh = store.claim_next("fresh-worker")
    assert fresh is not None
    monkeypatch.setattr(runner, "build_cost_evidence", lambda *args, **kwargs: None)

    with pytest.raises(StaleRunLeaseError):
        asyncio.run(runner.execute_claimed_run(stale, run_store=store))

    persisted = store.get(fresh["run_id"], fresh["ownerId"])
    assert persisted["status"] == "running"
    assert persisted["lease_token"] == fresh["lease_token"]


def test_stale_worker_rejected_after_successor_finishes_and_clears_token(
    monkeypatch, tmp_path
):
    _configure(monkeypatch, tmp_path)
    store = JsonJobRunStore(tmp_path / "runs.json")
    runner.dispatch_job(
        "weekly-digest", tenant_id="tenant", requested_by="user", store=store
    )
    stale = store.claim_next("worker-a")
    assert stale is not None
    stale["lease_expires_at"] = (
        datetime.now(timezone.utc) - timedelta(seconds=1)
    ).isoformat()
    store.update(stale)
    successor = store.claim_next("worker-b")
    assert successor is not None

    successor.update(
        status="completed",
        stage="completed",
        lease_expires_at=None,
        worker_id=None,
    )
    store.update(successor)
    assert successor["lease_token"] is None

    stale.update(status="completed", stage="completed", lease_expires_at=None)
    with pytest.raises(StaleRunLeaseError):
        store.update(stale)

    persisted = store.get(successor["run_id"], successor["ownerId"])
    assert persisted["status"] == "completed"
    assert persisted["lease_token"] is None
    assert persisted["lease_fence"] == successor["lease_fence"]


def test_lease_wait_cancels_wrapped_task_when_renewal_fails(monkeypatch):
    monkeypatch.setattr(runner, "LEASE_RENEW_SECONDS", 0)
    cancelled = asyncio.Event()

    async def operation():
        try:
            await asyncio.sleep(60)
        finally:
            cancelled.set()

    class StaleStore:
        def renew(self, run):
            raise StaleRunLeaseError("stale")

    async def exercise():
        with pytest.raises(StaleRunLeaseError):
            await runner._await_with_lease(
                {"run_id": "run"},
                StaleStore(),
                operation(),
            )
        assert cancelled.is_set()

    asyncio.run(exercise())


def test_worker_persists_frozen_period_artifact_across_week_boundary(
    monkeypatch, tmp_path
):
    _configure(monkeypatch, tmp_path)
    store = JsonJobRunStore(tmp_path / "runs.json")
    run, claimed = _dispatch(store)
    claimed["period"] = "2026-W39"
    claimed["evidence_window"] = {
        "start": "2026-09-21",
        "end": "2026-09-28",
        "days": 7,
    }
    store.update(claimed)

    import services.scheduler.jobs as scheduler_jobs

    monkeypatch.setattr(
        scheduler_jobs,
        "_cost_data",
        lambda *args, **kwargs: {
            "total_cost": 10.0,
            "currency": "USD",
            "period": {"start": "2026-09-21", "end": "2026-09-28", "days": 7},
            "record_count": 1,
            "breakdown": {"ServiceName": {"Compute": 10.0}},
        },
    )
    monkeypatch.setattr(
        runner, "get_digest_executor", lambda mode: OfflineDemoDigestExecutor()
    )

    class ExistingInsightStore:
        def create(self, insight):
            assert insight["id"] == "weekly-digest-2026-W39"
            assert "week ending 2026-09-28" in insight["title"]
            return False

    asyncio.run(
        runner.execute_claimed_run(
            claimed,
            run_store=store,
            insight_store=ExistingInsightStore(),
        )
    )

    completed = store.get(run["run_id"], run["ownerId"])
    assert completed["result"]["insight_id"] == "weekly-digest-2026-W39"


@pytest.mark.parametrize(
    "unsafe_summary",
    [
        "Total cost was 7 USD.",
        "Total cost was -1,234.07 EUR.",
        "Total cost was 1234.07 GBP.",
    ],
)
def test_foundry_output_rejects_freeform_financial_claims(monkeypatch, unsafe_summary):
    monkeypatch.setenv("AZURE_AI_PROJECT_ENDPOINT", "https://example.services.ai.azure.com/api/projects/p")
    monkeypatch.setenv("AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME", "model")

    class Responses:
        def create(self, **kwargs):
            return SimpleNamespace(
                output_text=json.dumps(
                    {
                        "title": "Weekly FinOps digest",
                        "executive_summary": unsafe_summary,
                        "observations": [],
                        "evidence_refs": [
                            "period",
                            "days",
                            "total_cost",
                            "currency",
                            "row_count",
                        ],
                    }
                )
            )

    client = SimpleNamespace(responses=Responses())
    with pytest.raises(DigestStageError, match="executive summary"):
        FoundryDigestExecutor(client_factory=lambda: client).analyze(_evidence())


def test_foundry_request_declares_explicit_message_items_and_required_refs(monkeypatch):
    monkeypatch.setenv("AZURE_AI_PROJECT_ENDPOINT", "https://example.services.ai.azure.com/api/projects/p")
    monkeypatch.setenv("AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME", "model")
    captured = {}

    class Responses:
        def create(self, **kwargs):
            captured.update(kwargs)
            raise RuntimeError("offline")

    with pytest.raises(DigestStageError):
        FoundryDigestExecutor(
            client_factory=lambda: SimpleNamespace(responses=Responses())
        ).analyze(_evidence())
    assert [item["type"] for item in captured["input"]] == ["message", "message"]
    assert [item["role"] for item in captured["input"]] == ["system", "user"]
    prompt = captured["input"][1]["content"]
    for ref in ("period", "days", "total_cost", "currency", "row_count", "top_services"):
        assert f'"{ref}"' in prompt.split("EVIDENCE:")[0]


def test_live_foundry_failure_never_falls_back_to_demo(monkeypatch):
    monkeypatch.setenv("AZURE_AI_PROJECT_ENDPOINT", "https://example.services.ai.azure.com/api/projects/p")
    monkeypatch.setenv("AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME", "model")

    class Responses:
        def create(self, **kwargs):
            raise RuntimeError("offline")

    with pytest.raises(DigestStageError) as raised:
        FoundryDigestExecutor(
            client_factory=lambda: SimpleNamespace(responses=Responses())
        ).analyze(_evidence())
    assert raised.value.code == "foundry_request_failed"


def test_scope_authorization_rejects_misconfigured_scope(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    monkeypatch.setenv("HARIS_ALLOWED_COST_SCOPES", "/subscriptions/allowed")
    with pytest.raises(PermissionError, match="outside"):
        runner.dispatch_job(
            "weekly-digest",
            tenant_id="tenant",
            requested_by="user",
            store=JsonJobRunStore(tmp_path / "runs.json"),
        )


def test_http_dispatch_returns_202_and_status_location(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    from services.scheduler.run_store import get_job_run_store

    get_job_run_store.cache_clear()
    app = FastAPI()
    app.include_router(proactive_router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        user_id="user",
        username="test",
        tenant_id="tenant",
    )
    client = TestClient(app)

    response = client.post("/api/jobs/weekly-digest/run")

    assert response.status_code == 202
    assert response.headers["location"].startswith("/api/jobs/runs/")
    assert response.headers["retry-after"] == "2"
    status_response = client.get(response.headers["location"])
    assert status_response.status_code == 200
    assert status_response.json()["status"] == "queued"
    get_job_run_store.cache_clear()


def test_http_demo_run_completes_and_survives_store_restart(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    from services.scheduler.insights import get_insight_store
    from services.scheduler.run_store import get_job_run_store

    get_job_run_store.cache_clear()
    get_insight_store.cache_clear()
    monkeypatch.setattr(runner, "build_cost_evidence", lambda *args, **kwargs: _evidence())

    class Notifier:
        async def notify(self, insights):
            return [{"status": "sent"}]

    from services.notify import notifier as notifier_module

    monkeypatch.setattr(notifier_module, "get_notifier", lambda: Notifier())
    app = FastAPI()
    app.include_router(proactive_router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        user_id="user",
        username="test",
        tenant_id="tenant",
    )
    client = TestClient(app)

    dispatch = client.post("/api/jobs/weekly-digest/run")
    assert dispatch.status_code == 202
    status_url = dispatch.headers["location"]
    store = get_job_run_store()
    claimed = store.claim_next("test-worker")
    assert claimed is not None
    asyncio.run(runner.execute_claimed_run(claimed, run_store=store))

    completed = client.get(status_url)
    assert completed.status_code == 200
    assert completed.json()["status"] == "completed"
    assert completed.json()["result"]["created_count"] == 1
    restarted = JsonJobRunStore(tmp_path / "runs.json")
    persisted = restarted.get(claimed["run_id"], claimed["ownerId"])
    assert persisted is not None
    assert persisted["status"] == "completed"

    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        user_id="other",
        username="other",
        tenant_id="other-tenant",
    )
    assert client.get(status_url).status_code == 404
    get_job_run_store.cache_clear()
    get_insight_store.cache_clear()


@pytest.mark.parametrize("server_wait", [50, 7200])
def test_throttled_upstream_failure_defers_retry_until_server_retry_after(
    monkeypatch, tmp_path, server_wait
):
    _configure(monkeypatch, tmp_path)
    store = JsonJobRunStore(tmp_path / "runs.json")
    run, claimed = _dispatch(store)

    def throttled(*args, **kwargs):
        raise DigestStageError(
            "upstream",
            "cost_query_failed",
            "Azure Cost Management data could not be read.",
            retryable=True,
            retry_after_seconds=server_wait,
        )

    monkeypatch.setattr(runner, "build_cost_evidence", throttled)
    before = datetime.now(timezone.utc)
    asyncio.run(runner.execute_claimed_run(claimed, run_store=store))

    waiting = store.get(run["run_id"], run["ownerId"])
    assert waiting["status"] == "queued"
    assert waiting["attempt"] == 1
    available_at = datetime.fromisoformat(waiting["available_at"])
    assert available_at >= before + timedelta(seconds=server_wait)
    assert store.claim_next("worker-early") is None


def test_throttled_upstream_failure_without_header_uses_throttle_floor(
    monkeypatch, tmp_path
):
    _configure(monkeypatch, tmp_path)
    store = JsonJobRunStore(tmp_path / "runs.json")
    run, claimed = _dispatch(store)

    def throttled(*args, **kwargs):
        raise DigestStageError(
            "upstream",
            "cost_query_failed",
            "Azure Cost Management data could not be read.",
            retryable=True,
        )

    monkeypatch.setattr(runner, "build_cost_evidence", throttled)
    before = datetime.now(timezone.utc)
    asyncio.run(runner.execute_claimed_run(claimed, run_store=store))

    waiting = store.get(run["run_id"], run["ownerId"])
    assert datetime.fromisoformat(waiting["available_at"]) >= before + timedelta(seconds=30)
    assert store.claim_next("worker-early") is None


def test_cost_failure_propagates_retry_after_to_stage_error(monkeypatch):
    budgets = []

    class Budget:
        def __init__(self, seconds):
            budgets.append(seconds)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setitem(
        sys.modules,
        "user_functions.azure_cost_management",
        SimpleNamespace(
            cost_retry_sleep_budget=Budget,
            get_azure_cost_management_data=lambda **kwargs: {
                "error": "Failed to retrieve cost data after 1 attempt(s): 429",
                "error_code": "429",
                "retryable": True,
                "retry_after_seconds": 50.0,
            },
        ),
    )

    with pytest.raises(DigestStageError) as raised:
        build_cost_evidence("weekly-digest", 7, scope="/subscriptions/test")

    assert raised.value.retryable is True
    assert raised.value.retry_after_seconds == 50.0
    assert budgets and budgets[0] > 0


def test_unschedulable_retry_after_fails_clearly(monkeypatch, tmp_path):
    _configure(monkeypatch, tmp_path)
    store = JsonJobRunStore(tmp_path / "runs.json")
    run, claimed = _dispatch(store)

    def throttled(*args, **kwargs):
        raise DigestStageError(
            "upstream",
            "cost_query_failed",
            "Azure Cost Management data could not be read.",
            retryable=True,
            retry_after_seconds=1e18,
        )

    monkeypatch.setattr(runner, "build_cost_evidence", throttled)
    asyncio.run(runner.execute_claimed_run(claimed, run_store=store))

    failed = store.get(run["run_id"], run["ownerId"])
    assert failed["status"] == "failed"
    assert failed["error"]["code"] == "retry_after_unschedulable"


def test_worker_loop_backs_off_while_idle_and_resets_after_claim(monkeypatch):
    claims = iter([None, None, None, None, None, None, {"run_id": "r1"}, None])
    store = SimpleNamespace(claim_next=lambda worker_id: next(claims))
    delays = []
    executed = []

    async def fake_sleep(seconds):
        delays.append(seconds)
        if len(delays) == 7:
            raise asyncio.CancelledError

    async def fake_execute(run, run_store):
        executed.append(run["run_id"])

    async def fake_to_thread(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setenv("HARIS_WORKER_IDLE_MAX_SECONDS", "8")
    monkeypatch.setattr(runner, "get_job_run_store", lambda: store)
    monkeypatch.setattr(runner, "execute_claimed_run", fake_execute)
    monkeypatch.setattr(runner.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(runner.asyncio, "to_thread", fake_to_thread)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(runner._worker_loop())

    assert delays == [1.0, 2.0, 4.0, 8.0, 8.0, 8.0, 1.0]
    assert executed == ["r1"]
