import asyncio
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest

from services.scheduler import runner, weekly_digest
from services.scheduler.run_store import CosmosJobRunStore, JsonJobRunStore, current_period

pytestmark = pytest.mark.usefixtures("enabled_finops_features")


@pytest.fixture
def configured(monkeypatch, tmp_path, enabled_finops_features):
    monkeypatch.setenv("HARIS_COST_SCOPE", "/subscriptions/test")
    monkeypatch.setenv("HARIS_ALLOWED_COST_SCOPES", "/subscriptions/test")
    monkeypatch.setenv("HARIS_DIGEST_EXECUTOR", "demo")
    monkeypatch.setenv("DEFAULT_TENANT_ID", "tenant")
    monkeypatch.setenv("HARIS_JOB_MAX_ATTEMPTS", "1")
    return JsonJobRunStore(tmp_path / "runs.json")


def test_cli_generates_once_and_skips_completed_week(configured, monkeypatch):
    calls = []

    async def execute(run, *, run_store):
        calls.append(run["run_id"])
        run.update(status="completed", lease_expires_at=None, worker_id=None)
        run_store.update(run)

    monkeypatch.setattr(runner, "execute_claimed_run", execute)
    assert asyncio.run(weekly_digest.run_once(store=configured)) == 0
    assert asyncio.run(weekly_digest.run_once(store=configured)) == 0
    assert len(calls) == 1


def test_cli_failure_returns_nonzero_and_next_invocation_retries(configured, monkeypatch):
    calls = []

    async def execute(run, *, run_store):
        calls.append(run["run_id"])
        run.update(status="failed", error={"message": "all sections unavailable"})
        run_store.update(run)

    monkeypatch.setattr(runner, "execute_claimed_run", execute)
    assert asyncio.run(weekly_digest.run_once(store=configured)) == 1
    assert asyncio.run(weekly_digest.run_once(store=configured)) == 1
    assert len(calls) == 2
    assert calls[0] == calls[1]


def test_cli_does_not_claim_unrelated_queued_runs(configured, monkeypatch):
    unrelated, _ = runner.dispatch_job(
        "daily-anomaly-scan", tenant_id="tenant", requested_by="user", store=configured
    )

    async def execute(run, *, run_store):
        assert run["job_name"] == "weekly-digest"
        run.update(status="completed")
        run_store.update(run)

    monkeypatch.setattr(runner, "execute_claimed_run", execute)
    assert asyncio.run(weekly_digest.run_once(store=configured)) == 0
    assert configured.get(unrelated["run_id"], unrelated["ownerId"])["status"] == "queued"


def test_cli_forces_read_only_configuration(configured, monkeypatch):
    monkeypatch.setenv("HARIS_ACTIONS_EXECUTE", "true")
    monkeypatch.setenv("HARIS_SCHEDULER_ENABLED", "true")

    async def execute(run, *, run_store):
        import os

        assert os.environ["HARIS_ACTIONS_EXECUTE"] == "false"
        assert os.environ["HARIS_SCHEDULER_ENABLED"] == "false"
        run.update(status="completed")
        run_store.update(run)

    monkeypatch.setattr(runner, "execute_claimed_run", execute)
    assert asyncio.run(weekly_digest.run_once(store=configured)) == 0


def test_main_returns_nonzero_on_configuration_failure(monkeypatch):
    async def fail():
        raise ValueError("scope not authorized")

    monkeypatch.setattr(weekly_digest, "run_once", fail)
    assert weekly_digest.main() == 1


def test_iso_week_uses_week_year_at_year_boundary():
    assert current_period("weekly-digest", datetime(2027, 1, 1, tzinfo=timezone.utc)) == "2026-W53"


def test_cli_waits_for_existing_lease_without_duplicate_generation(configured, monkeypatch):
    run, _ = runner.dispatch_job(
        "weekly-digest", tenant_id="tenant", requested_by="api", store=configured
    )
    claimed = configured.claim_next("api-worker")
    calls = []

    async def wait(_):
        calls.append("wait")
        claimed.update(status="completed")
        configured.update(claimed)

    monkeypatch.setattr(weekly_digest.asyncio, "sleep", wait)
    assert asyncio.run(weekly_digest.run_once(store=configured)) == 0
    assert calls == ["wait"]
    assert configured.get(run["run_id"], run["ownerId"])["attempt"] == 1


def test_targeted_claim_recovers_expired_lease(configured):
    run, _ = runner.dispatch_job(
        "weekly-digest", tenant_id="tenant", requested_by="api", store=configured
    )
    claimed = configured.claim_next("old-worker")
    claimed["max_attempts"] = 2
    claimed["lease_expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    configured.update(claimed)
    recovered = configured.claim_next("job", run_id=run["run_id"], owner_id=run["ownerId"])
    assert recovered["worker_id"] == "job"
    assert recovered["attempt"] == 2


def test_cosmos_targeted_claim_stays_in_owner_partition():
    queries = []

    class Container:
        def query_items(self, **kwargs):
            queries.append(kwargs)
            return []

    store = object.__new__(CosmosJobRunStore)
    store._container = Container()
    assert store.claim_next("job", run_id="run", owner_id="owner") is None
    assert queries[0]["partition_key"] == "owner"
    assert "enable_cross_partition_query" not in queries[0]
    assert "c.run_id = @run" in queries[0]["query"]
    assert {"name": "@run", "value": "run"} in queries[0]["parameters"]


def test_targeted_claim_does_not_recover_unrelated_expired_runs(configured):
    unrelated, _ = runner.dispatch_job(
        "daily-anomaly-scan", tenant_id="tenant", requested_by="api", store=configured
    )
    claimed = configured.claim_next("api")
    claimed["lease_expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    configured.update(claimed)
    weekly, _ = runner.dispatch_job(
        "weekly-digest", tenant_id="tenant", requested_by="job", store=configured
    )
    assert configured.claim_next(
        "job", run_id=weekly["run_id"], owner_id=weekly["ownerId"]
    )["run_id"] == weekly["run_id"]
    assert configured.get(unrelated["run_id"], unrelated["ownerId"])["status"] == "running"


def test_module_process_exits_nonzero_on_unauthorized_scope(tmp_path):
    env = {
        **os.environ,
        "HARIS_COST_SCOPE": "/subscriptions/forbidden",
        "HARIS_ALLOWED_COST_SCOPES": "/subscriptions/test",
        "HARIS_JOB_RUNS_BACKEND": "file",
        "HARIS_JOB_RUNS_FILE": str(tmp_path / "runs.json"),
    }
    result = subprocess.run(
        [sys.executable, "-m", "services.scheduler.weekly_digest"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 1
    assert "outside HARIS_ALLOWED_COST_SCOPES" in result.stderr
