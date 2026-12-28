from __future__ import annotations

import asyncio
import contextlib
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from services.scheduler import digest_sections as sections
from services.scheduler.digest_executor import DigestStageError
from services.scheduler.jobs import build_digest_insight

pytestmark = pytest.mark.usefixtures("enabled_finops_features")


RUN = {
    "ownerId": "tenant:scope", "scope": "/subscriptions/test",
    "action_owner_id": "fixture-user",
    "period": "2026-W40",
    "evidence_window": {"start": "2026-09-24T00:00:00+00:00",
                        "end": "2026-10-01T00:00:00+00:00", "days": 7},
}
EVIDENCE = {
    "insight_id": "weekly-digest-2026-W40", "job_name": "weekly-digest",
    "period": "week ending 2026-10-01", "days": 7, "total_cost": 840,
    "currency": "USD", "row_count": 42,
    "top_services": [{"service": "Compute", "cost": 840}],
}


class FixtureSources:
    def __init__(self, fail=()):
        self.fail = set(fail)
        self.calls = []

    def costs(self, scope, start, end, dimensions):
        self.calls.append(("costs", scope, start, end, dimensions))
        if "costs" in self.fail:
            raise ValueError("cost_denied")
        start_day = datetime(2026, 8, 17, tzinfo=timezone.utc)
        points = [{"date": (start_day + timedelta(days=index)).date().isoformat(),
                   "cost": 300 if index == 42 else 100} for index in range(45)]
        return {
            "currency": "USD", "total_cost": 700, "daily_costs": points,
            "raw_data": {
                "columns": [{"name": "UsageDate"}, {"name": "PreTaxCost"},
                            {"name": dimensions[0]}],
                "rows": [[int(point["date"].replace("-", "")), point["cost"], "vm-web"]
                         for point in points],
            },
        }

    def savings(self, owner):
        self.calls.append(("savings", owner))
        if "savings" in self.fail:
            raise RuntimeError("never persist this secret")
        return {
            "realized_monthly_savings_usd": 200,
            "estimated_monthly_savings_usd": 400,
            "proposal_count": 3, "verified_action_count": 1,
            "summary_complete": True,
        }, [{"id": "resize-web", "type": "vm_resize", "status": "proposed",
             "proposed": {"vm_size": "Standard_D4s_v5"},
             "estimated_savings": {"monthly_usd": 400},
             "target_resource_id": "/subscriptions/test/resourceGroups/web/providers/Microsoft.Compute/virtualMachines/vm-web"}]

    def rightsizing(self, scope):
        if "rightsizing" in self.fail:
            raise ValueError("advisor_denied")
        return [{
            "resource_id": "/subscriptions/test/resourceGroups/web/providers/Microsoft.Compute/virtualMachines/vm-web",
            "vm_name": "vm-web", "inventory_sku": "Standard_D8s_v5",
            "recommended_sku": "Standard_D4s_v5",
            "monthly_savings": 250, "currency": "USD",
            "cpu_p95": 12, "memory_p95": 36,
        }]

    def changes(self, scope, start, end):
        if "changes" in self.fail:
            raise ValueError("changes_denied")
        return [{"timestamp": "2026-09-28T23:00:00Z", "resource_id": "vm-web",
                 "change_type": "Update", "source": "Resource Graph"}]

    def activity(self, scope, start, end):
        self.calls.append(("activity", scope, start, end))
        if "activity" in self.fail:
            raise ValueError("activity_denied")
        return [{"timestamp": "2026-09-29T01:00:00Z", "resource_id": "vm-web",
                 "change_type": "Microsoft.Compute/virtualMachines/write",
                 "source": "Activity Log"}]


@pytest.fixture
def analysis_tools(monkeypatch):
    calls = []

    def analyze(points, **kwargs):
        calls.append(("analyze", points, kwargs))
        return {"anomaly_indices": [5, 42], "cost_impact": [
            {"start": "2026-09-28", "end": "2026-09-28",
             "excess_cost": 200, "baseline": 100}]}

    def rank(rows, windows, **kwargs):
        calls.append(("rank", rows, windows, kwargs))
        return {"windows": [{"start": windows[0]["start"],
                             "drivers": [{"group": "vm-web", "delta_abs": 200}]}]}

    def correlate(changes, windows):
        calls.append(("correlate", changes, windows))
        return {"windows": [{"start": windows[0]["start"], "changes": changes}]
                if windows else []}

    monkeypatch.setitem(sys.modules, "user_functions.anomaly_detection", SimpleNamespace(
        robust_analyze_timeseries_anomalies=analyze,
        robust_rank_anomaly_drivers=rank,
        robust_correlate_changes_with_anomalies=correlate,
    ))
    return calls


def test_fixture_renders_all_sections_with_real_tool_contracts(analysis_tools):
    sources = FixtureSources()
    result, rendered = sections.collect_weekly_sections(RUN, EVIDENCE, sources=sources)
    assert all(section["status"] == "available" for section in result.values())
    assert result["header"]["data"]["delta_percent"] == 20
    assert result["vm_rightsizing"]["data"]["total_monthly_savings"] == {"USD": 250}
    assert "Standard_D8s_v5 -> Standard_D4s_v5" in rendered
    assert "CPU p95 12.0%; memory p95 36.0%" in rendered
    assert "/actions?proposal=resize-web" in rendered
    assert "[Open existing action](/actions?proposal=resize-web)" in rendered
    assert "qualified observed run-rate delta 200.00 USD/month" in rendered
    assert "not invoice-reconciled savings or proof of causation" in rendered
    assert "WoW +140.00 (+20.0%)" in rendered
    assert "Past-week cost anomalies: 1" in rendered
    assert "Activity Log" in rendered
    assert "excess_cost" in rendered
    assert result["cost_anomalies"]["data"]["cost_impact"][0]["past_week_excess_cost"] == 200
    assert len([call for call in analysis_tools if call[0] == "rank"]) == 3
    assert analysis_tools[0][2] == {
        "method": "ensemble", "generate_chart": False, "max_retries": 1,
    }
    assert len(analysis_tools[0][1]) == 45
    assert next(call for call in analysis_tools if call[0] == "rank")[1][0]["UsageDate"] == "2026-08-17"
    assert next(call for call in analysis_tools if call[0] == "rank")[1][0]["Cost"] == 100


def test_real_robust_anomaly_contract_without_mocking_helpers():
    from user_functions import anomaly_detection

    if not anomaly_detection.ADTK_AVAILABLE:
        pytest.skip("Real ensemble detector requires existing adtk dependency")
    result, _ = sections.collect_weekly_sections(RUN, EVIDENCE, sources=FixtureSources())
    anomaly = result["cost_anomalies"]
    assert anomaly["status"] == "available"
    assert anomaly["data"]["anomalies"] == [{"start": "2026-09-28", "end": "2026-09-28"}]
    assert anomaly["data"]["cost_impact"][0]["past_week_excess_cost"] == 200
    for dimension in ("ServiceName", "ResourceGroupName", "ResourceId"):
        driver = anomaly["data"]["drivers"][dimension]["windows"][0]["drivers"][0]
        assert driver["group"] == "vm-web"
        assert driver["delta_abs"] == 200
    assert anomaly["data"]["changes"]["windows"][0]["matched_change_count"] == 2


def test_advisor_contract_monthly_and_explicit_annual_savings(analysis_tools):
    sources = FixtureSources()
    original = sources.rightsizing(RUN["scope"])[0]
    sources.rightsizing = lambda scope: [
        {**original, "monthly_savings": "240"},
        {**original, "resource_id": original["resource_id"] + "-annual",
         "monthly_savings": None, "annual_savings": "1200"},
    ]
    result, _ = sections.collect_weekly_sections(RUN, EVIDENCE, sources=sources)
    assert result["vm_rightsizing"]["data"]["total_monthly_savings"] == {"USD": 340}


def test_existing_action_link_encodes_id_and_matches_resource_case(analysis_tools):
    sources = FixtureSources()
    original = sources.savings

    def savings(owner):
        summary, proposals = original(owner)
        proposals[0]["id"] = "resize/web?x=1 &next)"
        proposals[0]["target_resource_id"] = proposals[0]["target_resource_id"].upper()
        return summary, proposals

    sources.savings = savings
    _, rendered = sections.collect_weekly_sections(RUN, EVIDENCE, sources=sources)
    assert "[Open existing action](/actions?proposal=resize%2Fweb%3Fx%3D1%20%26next%29)" in rendered


def test_advisor_inventory_join_normalizes_resource_id_case():
    sources = sections.WeeklySectionSources()
    captured = []
    sources.graph = lambda scope, query: captured.append(query) or []
    sources.rightsizing(RUN["scope"])
    assert "resource_id=tolower(tostring(properties.resourceMetadata.resourceId))" in captured[0]
    assert "resource_id=tolower(id)" in captured[0]


@pytest.mark.parametrize("failure,section", [
    ("costs", "header"), ("savings", "savings"), ("rightsizing", "vm_rightsizing"),
])
def test_section_failure_does_not_remove_other_evidence(analysis_tools, failure, section):
    result, rendered = sections.collect_weekly_sections(
        RUN, EVIDENCE, sources=FixtureSources([failure]),
    )
    assert result[section]["status"] == "unavailable"
    assert "unavailable:" in result[section]["rendered"]
    assert result["cost"]["status"] == "available"
    assert "never persist this secret" not in rendered


def test_missing_cost_still_preserves_successful_sections(analysis_tools):
    result, rendered = sections.collect_weekly_sections(
        RUN, None, sources=FixtureSources(),
        cost_error=DigestStageError("upstream", "cost_query_failed", "denied"),
    )
    assert result["cost"]["rendered"] == "unavailable:cost_query_failed"
    assert result["savings"]["status"] == "available"
    assert "840" not in rendered


def test_all_sections_fail_raises_durable_stage_error(analysis_tools):
    error = DigestStageError("upstream", "cost_query_failed", "denied",
                             retryable=True, retry_after_seconds=90)
    with pytest.raises(DigestStageError) as raised:
        sections.collect_weekly_sections(
            RUN, None, sources=FixtureSources(["costs", "savings", "rightsizing"]),
            cost_error=error,
        )
    assert raised.value.code == "all_sections_unavailable"
    assert raised.value.retryable
    assert raised.value.retry_after_seconds == 90


def test_changes_fail_soft_inside_anomaly_section(analysis_tools):
    result, rendered = sections.collect_weekly_sections(
        RUN, EVIDENCE, sources=FixtureSources(["changes", "activity"]),
    )
    assert result["cost_anomalies"]["status"] == "available"
    assert "Activity Log unavailable:change_query_failed" in rendered


def test_missing_memory_never_invents_measurement(analysis_tools):
    sources = FixtureSources()
    original = sources.rightsizing

    def missing(scope):
        rows = original(scope)
        rows[0]["memory_p95"] = None
        return rows

    sources.rightsizing = missing
    result, rendered = sections.collect_weekly_sections(RUN, EVIDENCE, sources=sources)
    assert result["vm_rightsizing"]["data"]["recommendations"][0]["confidence"] == "low"
    assert "memory p95 unavailable:no_memory_p95" in rendered


def test_top_n_keeps_total_for_all_deduplicated_candidates(analysis_tools):
    sources = FixtureSources()
    first = sources.rightsizing(RUN["scope"])[0]
    second = {**first, "resource_id": first["resource_id"] + "-batch",
              "vm_name": "vm-batch", "monthly_savings": 500}
    sources.rightsizing = lambda scope: [first, first, second]
    result, _ = sections.collect_weekly_sections(RUN, EVIDENCE, sources=sources, top_n=1)
    data = result["vm_rightsizing"]["data"]
    assert data["total_count"] == 2
    assert data["recommendations"][0]["name"] == "vm-batch"
    assert data["total_monthly_savings"] == {"USD": 750}


def test_monitor_adapter_calculates_p95_from_observations(monkeypatch):
    import httpx
    from utils import cached_clients

    calls = []
    monkeypatch.setattr(cached_clients, "get_azure_credential", lambda:
                        SimpleNamespace(get_token=lambda scope: SimpleNamespace(token="fixture-token")))

    class Client:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, url, params, headers):
            calls.append((url, params))
            name = params.get("metricnames")
            if name:
                values = [10, 20, 30] if name == "Percentage CPU" else [
                    4 * 1024 ** 2, 2 * 1024 ** 2, 1024 ** 2,
                ]
                payload = {"value": [{
                    "name": {"value": name},
                    "timeseries": [{"data": [{"average": value} for value in values]}],
                }]}
            else:
                payload = {"value": [{"name": "Standard_D8s_v5", "memoryInMB": 8}]}
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: payload)

    monkeypatch.setattr(httpx, "Client", Client)
    result = sections.WeeklySectionSources().utilization(
        "/subscriptions/test/resourceGroups/web/providers/Microsoft.Compute/virtualMachines/vm",
        "westeurope", "Standard_D8s_v5", RUN["evidence_window"]["start"],
        RUN["evidence_window"]["end"],
    )
    assert result["cpu_p95"] == pytest.approx(29)
    assert result["memory_p95"] == pytest.approx(86.25)
    assert result["cpu_samples"] == result["memory_samples"] == 3
    assert len(calls) == 3


def test_cost_adapter_requests_daily_raw_rows_without_export(monkeypatch):
    calls = []

    def query(**kwargs):
        calls.append(kwargs)
        return {"currency": "USD", "total_cost": 1}

    monkeypatch.setitem(sys.modules, "user_functions.azure_cost_management", SimpleNamespace(
        get_azure_cost_management_data=query,
        cost_retry_sleep_budget=lambda seconds: contextlib.nullcontext(),
    ))
    sections.WeeklySectionSources().costs(
        RUN["scope"], RUN["evidence_window"]["start"],
        RUN["evidence_window"]["end"], ["ResourceId"],
    )
    assert calls[0]["include_raw_data"] is True
    assert calls[0]["granularity"] == "Daily"
    assert calls[0]["group_by"] == ["ResourceId"]
    assert calls[0]["range_start"] == "2026-09-24"
    assert calls[0]["range_end"] == "2026-09-30"
    assert calls[0]["days_back"] == 7
    assert "export_file" not in calls[0]


def test_cost_adapter_accepts_offset_iso_and_supplies_strict_date_contract(monkeypatch):
    from datetime import datetime

    calls = []

    def strict_query(**kwargs):
        datetime.strptime(kwargs["range_start"], "%Y-%m-%d")
        datetime.strptime(kwargs["range_end"], "%Y-%m-%d")
        calls.append(kwargs)
        return {"currency": "USD", "total_cost": 1}

    monkeypatch.setitem(sys.modules, "user_functions.azure_cost_management", SimpleNamespace(
        get_azure_cost_management_data=strict_query,
        cost_retry_sleep_budget=lambda seconds: contextlib.nullcontext(),
    ))
    sections.WeeklySectionSources().costs(
        RUN["scope"], "2026-09-24T00:00:00+02:00",
        "2026-10-01T00:00:00+02:00", ["ServiceName"],
    )
    assert calls[0]["range_start"] == "2026-09-24"
    assert calls[0]["range_end"] == "2026-09-30"
    assert calls[0]["days_back"] == 7


def test_zero_baseline_and_currency_mismatch_are_explicit(analysis_tools):
    sources = FixtureSources()
    original = sources.costs

    def costs(*args):
        return {**original(*args), "total_cost": 0}

    sources.costs = costs
    result, rendered = sections.collect_weekly_sections(RUN, EVIDENCE, sources=sources)
    assert result["header"]["data"]["delta_percent"] is None
    assert "unavailable:zero_baseline" in rendered
    sources.costs = lambda *args: {**original(*args), "currency": "EUR"}
    result, _ = sections.collect_weekly_sections(RUN, EVIDENCE, sources=sources)
    assert result["header"]["rendered"] == "unavailable:currency_mismatch"


def test_existing_insight_shape_is_preserved(analysis_tools):
    result, rendered = sections.collect_weekly_sections(RUN, EVIDENCE, sources=FixtureSources())
    insight = build_digest_insight(
        evidence=EVIDENCE, title="Weekly FinOps digest", summary="Review evidence.",
        observations=[], evidence_refs=["total_cost"], executor="demo",
        owner_id=RUN["ownerId"], correlation_id="test",
        sections=result, rendered_sections=rendered,
    )
    assert insight["id"] == EVIDENCE["insight_id"]
    assert insight["ownerId"] == RUN["ownerId"]
    assert insight["details"]["total_cost"] == 840
    assert insight["details"]["sections"] == result
    assert rendered in insight["summary"]


def test_scope_partition_is_not_misrepresented_as_user_ledger(monkeypatch, analysis_tools):
    monkeypatch.delenv("HARIS_DIGEST_ACTION_OWNER_ID", raising=False)
    run = {key: value for key, value in RUN.items() if key != "action_owner_id"}
    result, _ = sections.collect_weekly_sections(run, EVIDENCE, sources=FixtureSources())
    assert result["savings"]["rendered"] == "unavailable:action_owner_not_configured"
    monkeypatch.setenv("HARIS_DIGEST_ACTION_OWNER_ID", "configured-user")
    result, _ = sections.collect_weekly_sections(run, EVIDENCE, sources=FixtureSources())
    assert result["savings"]["data"]["action_owner_id"] == "configured-user"


def test_public_failure_reason_never_persists_single_token_exception(analysis_tools):
    sources = FixtureSources()

    def denied(owner):
        raise ValueError("BearerSecretToken123")

    sources.savings = denied
    result, rendered = sections.collect_weekly_sections(RUN, EVIDENCE, sources=sources)
    assert result["savings"]["rendered"] == "unavailable:upstream_query_failed"
    assert "BearerSecretToken123" not in rendered


def test_optional_offline_model_failure_preserves_all_available_sections(
    monkeypatch, analysis_tools, enabled_finops_features,
):
    from services.scheduler import runner

    run = {**RUN, "job_name": "weekly-digest", "run_id": "model-fixture",
           "executor": "demo", "correlation_id": "fixture", "status": "running"}
    updates, artifacts = [], []
    store = SimpleNamespace(update=lambda item: updates.append(dict(item)))
    monkeypatch.setattr(runner, "build_cost_evidence", lambda *args, **kwargs: EVIDENCE)
    collect = sections.collect_weekly_sections
    monkeypatch.setattr(runner, "collect_weekly_sections", lambda *args, **kwargs:
                        collect(*args, sources=FixtureSources(), **kwargs))

    def failed_model(evidence):
        raise ValueError("BearerSecretToken123")

    monkeypatch.setattr(runner, "get_digest_executor", lambda mode:
                        SimpleNamespace(name="demo", analyze=failed_model))

    async def notify(item, created, run_store):
        item.update(status="completed")
        run_store.update(item)

    monkeypatch.setattr(runner, "_notify", notify)
    asyncio.run(runner.execute_claimed_run(
        run, run_store=store,
        insight_store=SimpleNamespace(create=lambda item: artifacts.append(item) or True),
    ))
    assert updates[-1]["status"] == "completed"
    artifact = artifacts[0]
    assert artifact["details"]["total_cost"] == 840
    assert artifact["details"]["analysis"]["executor"] == "deterministic_sections"
    assert artifact["details"]["sections"]["savings"]["status"] == "available"
    assert artifact["details"]["sections"]["model_narrative"]["requested_executor"] == "demo"
    assert "BearerSecretToken123" not in artifact["summary"]


def test_ledger_summary_excludes_failed_superseded_and_dismissed():
    from services.savings_ledger import ledger_summary

    def proposal(id, status="proposed", **kwargs):
        return {"id": id, "status": status, "type": "vm_resize",
                "proposed": {"vm_size": "Standard_D4s_v5"},
                "estimated_savings": {"monthly_usd": 100}, **kwargs}

    store = SimpleNamespace(
        list_proposals=lambda owner, limit: [
            proposal("eligible"), proposal("failed", "failed"),
            proposal("old"), proposal("new", supersedes="old"),
            proposal("dismissed", dismissed_at="2026-09-28"),
        ],
        list_ledger=lambda owner, limit: [{
            "id": "ledger-qualified", "action_id": "qualified",
            "target_resource_id": "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm",
            "before_start": "2026-01-01T00:00:00Z", "after_end": "2026-01-17T00:00:00Z",
            "verification_window_days": 7, "realized_monthly_savings_usd": 55,
            "details": {"measurement_version": 2},
        }],
    )
    result = ledger_summary(store, RUN["ownerId"])
    assert result["estimated_monthly_savings_usd"] == 200
    assert result["realized_monthly_savings_usd"] == 55
    assert result["summary_complete"] is True


def test_digest_pending_estimate_is_proposed_only_with_existing_exclusions(analysis_tools):
    sources = FixtureSources()

    def proposal(id, status="proposed", **kwargs):
        return {
            "id": id, "status": status, "type": "vm_resize",
            "proposed": {"vm_size": "Standard_D4s_v5"},
            "estimated_savings": {"monthly_usd": 100}, **kwargs,
        }

    sources.savings = lambda owner: (
        {"realized_monthly_savings_usd": 55, "estimated_monthly_savings_usd": 900,
         "summary_complete": True},
        [
            proposal("eligible"),
            proposal("approved", "approved"),
            proposal("verified", "verified"),
            proposal("failed", "failed"),
            proposal("old"),
            proposal("replacement", supersedes="old"),
            proposal("dismissed", dismissed_at="2026-09-28"),
            proposal("invalid", proposed={}),
        ],
    )
    result, rendered = sections.collect_weekly_sections(RUN, EVIDENCE, sources=sources)
    savings = result["savings"]["data"]
    assert savings["estimated_monthly_savings_usd"] == 200
    assert savings["eligible_proposed_count"] == 2
    assert savings["realized_monthly_savings_usd"] == 55
    assert "eligible Action Center estimates 200.00 USD/month" in rendered
    assert "not invoice-reconciled savings or proof of causation" in rendered


@pytest.mark.parametrize("completeness", [False, None])
def test_digest_savings_is_unavailable_when_summary_coverage_is_incomplete(analysis_tools, completeness):
    sources = FixtureSources()
    summary, actions = sources.savings(RUN["action_owner_id"])
    if completeness is not None:
        summary["summary_complete"] = completeness
    else:
        summary.pop("summary_complete", None)
    sources.savings = lambda owner: (summary, actions)

    result, _ = sections.collect_weekly_sections(RUN, EVIDENCE, sources=sources)

    assert result["savings"]["status"] == "unavailable"
    assert result["savings"]["reason"] == "savings_summary_incomplete"


@pytest.mark.parametrize("all_failed", [False, True])
def test_durable_run_with_missing_cost_persists_or_fails(
    monkeypatch, analysis_tools, all_failed, enabled_finops_features,
):
    from services.scheduler import runner

    run = {
        **RUN, "run_id": "fixture-run", "job_name": "weekly-digest",
        "executor": "demo", "status": "running", "stage": "upstream",
        "correlation_id": "fixture", "attempt": 1,
        "worker_id": "worker", "lease_token": "fence",
    }
    updates, insights = [], []
    store = SimpleNamespace(update=lambda item: updates.append(dict(item)))
    insight_store = SimpleNamespace(create=lambda item: insights.append(item) or True)

    def fail_cost(*args, **kwargs):
        raise DigestStageError("upstream", "cost_query_failed", "Denied.")

    fixture = FixtureSources(["costs", "savings", "rightsizing"] if all_failed else [])
    original_collect = sections.collect_weekly_sections
    monkeypatch.setattr(runner, "build_cost_evidence", fail_cost)
    monkeypatch.setattr(runner, "collect_weekly_sections", lambda *args, **kwargs:
                        original_collect(*args, sources=fixture, **kwargs))

    async def notify(item, created, run_store):
        item.update(status="completed", stage="completed")
        run_store.update(item)

    monkeypatch.setattr(runner, "_notify", notify)
    asyncio.run(runner.execute_claimed_run(run, run_store=store, insight_store=insight_store))
    assert updates[-1]["status"] == ("failed" if all_failed else "completed")
    if all_failed:
        assert insights == []
        assert updates[-1]["error"]["code"] == "all_sections_unavailable"
    else:
        assert len(insights) == 1
        assert insights[0]["details"]["sections"]["cost"]["status"] == "unavailable"
        assert insights[0]["details"]["sections"]["savings"]["status"] == "available"


def test_real_durable_all_section_failure_returns_nonzero_from_job(
    monkeypatch, analysis_tools, tmp_path, enabled_finops_features,
):
    from services.scheduler import runner, weekly_digest
    from services.scheduler.run_store import JsonJobRunStore

    monkeypatch.setenv("HARIS_COST_SCOPE", "/subscriptions/test")
    monkeypatch.setenv("HARIS_ALLOWED_COST_SCOPES", "/subscriptions/test")
    monkeypatch.setenv("HARIS_DIGEST_EXECUTOR", "demo")
    monkeypatch.setenv("DEFAULT_TENANT_ID", "tenant")
    monkeypatch.setenv("HARIS_JOB_MAX_ATTEMPTS", "1")
    monkeypatch.delenv("HARIS_DIGEST_ACTION_OWNER_ID", raising=False)
    store = JsonJobRunStore(tmp_path / "runs.json")

    def denied(*args, **kwargs):
        raise DigestStageError("upstream", "cost_denied", "Denied.")

    monkeypatch.setattr(runner, "build_cost_evidence", denied)
    collect = sections.collect_weekly_sections
    sources = FixtureSources(["costs", "savings", "rightsizing"])
    monkeypatch.setattr(runner, "collect_weekly_sections", lambda *args, **kwargs:
                        collect(*args, sources=sources, **kwargs))
    assert asyncio.run(weekly_digest.run_once(store=store)) == 1
    run, _ = runner.dispatch_job(
        "weekly-digest", tenant_id="tenant", requested_by="fixture", store=store,
    )
    persisted = store.get(run["run_id"], run["ownerId"])
    assert persisted["status"] == "failed"
    assert persisted["error"]["code"] == "all_sections_unavailable"
