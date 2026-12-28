"""Preflight verification job: estimate vs billed after merge, Savings Ledger for fix PRs, with fakes."""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[2]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services.actions.store import InMemoryActionStore  # noqa: E402
from services.preflight_hub import verify  # noqa: E402
from services.preflight_hub.azure_http import AzureHttpError  # noqa: E402
from services.preflight_hub.store import InMemoryPreflightStore, doc_id  # noqa: E402
from services.savings_ledger import attributed_entries, ledger_summary  # noqa: E402

SUB = "11111111-1111-1111-1111-111111111111"
OUTSIDE_SUB = "99999999-9999-9999-9999-999999999999"
REPO = "jamelachahbar/haris-ai"
NOW = datetime(2026, 11, 13, 6, 0, tzinfo=UTC)
APP = f"/subscriptions/{SUB}/resourceGroups/rg-dev/providers/Microsoft.App/containerApps/containerAppAPI"
NEW_APP = f"/subscriptions/{SUB}/resourceGroups/rg-dev/providers/Microsoft.App/containerApps/worker"
OLD_DISK = f"/subscriptions/{SUB}/resourceGroups/rg-dev/providers/Microsoft.Compute/disks/olddisk"


def review(number, merged_days_ago, changes, fix_rule=None, currency="USD"):
    merged_at = (NOW - timedelta(days=merged_days_ago)).replace(hour=9).isoformat()
    return {"id": doc_id("review", REPO, number), "docType": "review", "repo": REPO, "number": number,
            "title": f"PR {number}", "url": f"https://github.com/{REPO}/pull/{number}", "currency": currency,
            "head_ref": f"preflight/fix-{fix_rule}" if fix_rule else "feature", "fix_rule": fix_rule,
            "changes": changes, "merged": True, "merged_at": merged_at, "received_at": merged_at}


def change(name, action, delta, rtype="microsoft.app/containerapps"):
    return {"environment": "dev", "address": f"mod.{name}", "name": name, "type": rtype, "action": action,
            "delta": delta}


class FakeAzure:
    """Resource Graph returns ``graph``; Cost Management returns ``daily[(resource_id, window)]`` per day."""

    def __init__(self, graph=None, daily=None, billed_ids=None, fail_cost=None):
        self.graph = graph or []
        self.daily = daily or {}
        self.billed_ids = billed_ids or []
        self.fail_cost = fail_cost
        self.calls = []

    def request(self, method, url, *, json=None, audience=None, timeout=10.0):
        self.calls.append((method, url, json))
        if "Microsoft.ResourceGraph" in url:
            return {"data": list(self.graph)}
        if "Microsoft.CostManagement/query" in url:
            if self.fail_cost:
                raise self.fail_cost
            dataset = json["dataset"]
            if dataset["filter"]["dimensions"]["name"] == "ResourceType":
                return {"properties": {"columns": [{"name": "Cost"}, {"name": "ResourceId"}, {"name": "Currency"}],
                                       "rows": [[1.0, rid, "USD"] for rid in self.billed_ids]}}
            start = datetime.fromisoformat(json["timePeriod"]["from"].replace("Z", "+00:00"))
            end = datetime.fromisoformat(json["timePeriod"]["to"].replace("Z", "+00:00"))
            rows = []
            for rid in dataset["filter"]["dimensions"]["values"]:
                day = start
                while day <= end:
                    for (key, _), value in self.daily.items():
                        if key.lower() == rid.lower():
                            rows.append([value(day) if callable(value) else value,
                                         int(day.strftime("%Y%m%d")), rid.lower(), "USD"])
                    day += timedelta(days=1)
            return {"properties": {"columns": [{"name": "Cost"}, {"name": "UsageDate"}, {"name": "ResourceId"},
                                               {"name": "Currency"}], "rows": rows}}
        raise AzureHttpError(404)

    def cost_calls(self):
        return [c for c in self.calls if "CostManagement" in c[1]]


def graph_row(resource_id, rtype, name):
    return {"id": resource_id, "name": name, "type": rtype, "location": "westeurope"}


def costs_by_window(merged_days_ago, before, after):
    """daily cost function: ``before`` per day before the merge day, ``after`` per day from it."""
    merge_day = (NOW - timedelta(days=merged_days_ago)).replace(hour=0, minute=0)

    def value(day):
        return before if day < merge_day else after

    return value


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("PREFLIGHT_SUBSCRIPTIONS", SUB)
    monkeypatch.delenv("PREFLIGHT_REPO_SCOPES", raising=False)
    monkeypatch.setenv("PREFLIGHT_LEDGER_OWNER_ID", "jamel-oid")
    for name in ("PREFLIGHT_VERIFY_AFTER_DAYS", "PREFLIGHT_VERIFY_UNRESOLVED_DAYS"):
        monkeypatch.delenv(name, raising=False)


def run(store, azure, ledger=None):
    return verify.Verifier(store=store, http=azure, ledger_store=ledger or InMemoryActionStore(),
                           now=lambda: NOW).run()


def test_windows_skip_the_rollout_week():
    w = verify.windows(datetime(2026, 10, 1, 15, tzinfo=UTC))
    assert w["before"] == (datetime(2026, 9, 17, tzinfo=UTC), datetime(2026, 10, 1, tzinfo=UTC))
    assert w["after"] == (datetime(2026, 10, 8, tzinfo=UTC), datetime(2026, 10, 22, tzinfo=UTC))


def test_added_resource_has_no_before_cost():
    store = InMemoryPreflightStore()
    store.upsert(review(30, 28, [change("worker", "added", 50.0)]))
    azure = FakeAzure(graph=[graph_row(NEW_APP, "microsoft.app/containerapps", "worker")],
                      daily={(NEW_APP, "all"): 1.5})
    summary = run(store, azure)
    assert summary["verified"] == 1
    doc = store.get(REPO, doc_id("verification", REPO, 30))
    assert doc["status"] == "verified" and doc["kind"] == "change"
    assert doc["billed_monthly_delta"] == round(1.5 * 30.4167, 2)
    assert doc["estimated_monthly_delta"] == 50.0
    assert doc["error_percent"] == round((1.5 * 30.4167 - 50) / 50 * 100, 1)
    assert doc["realized_monthly_saving"] is None
    assert doc["resources"][0]["resource_id"] == NEW_APP.lower() and doc["resources"][0]["before_daily"] == 0.0
    # Only the after window is queried for an added resource.
    assert len(azure.cost_calls()) == 1
    period = azure.cost_calls()[0][2]["timePeriod"]
    merge_day = (NOW - timedelta(days=28)).date()
    assert period["from"].startswith((merge_day + timedelta(days=7)).isoformat())
    assert period["to"].startswith((merge_day + timedelta(days=20)).isoformat())
    assert doc["window"]["after"] == [(merge_day + timedelta(days=7)).isoformat(),
                                      (merge_day + timedelta(days=20)).isoformat()]
    assert set(doc) >= {"id", "docType", "repo", "number", "kind", "status", "estimated_monthly_delta",
                        "billed_monthly_delta", "error_percent", "realized_monthly_saving", "window",
                        "resources", "received_at", "notes"}


def test_fix_pr_writes_a_savings_ledger_entry():
    store, ledger = InMemoryPreflightStore(), InMemoryActionStore()
    store.upsert(review(26, 30, [change("containerAppAPI", "changed", -216.81)], fix_rule="scale-to-zero-nonprod"))
    azure = FakeAzure(graph=[graph_row(APP, "microsoft.app/containerapps", "containerAppAPI")],
                      daily={(APP, "all"): costs_by_window(30, 7.0, 0.5)})
    summary = run(store, azure, ledger)
    assert summary == {**summary, "verified": 1, "ledger_entries": 1}
    doc = store.get(REPO, doc_id("verification", REPO, 26))
    billed = round((0.5 - 7.0) * 30.4167, 2)
    assert doc["kind"] == "fix" and doc["billed_monthly_delta"] == billed
    assert doc["realized_monthly_saving"] == -billed
    assert doc["error_percent"] == round((billed - -216.81) / 216.81 * 100, 1)
    assert doc["ledger_entry_id"] == "ledger-" + doc_id("preflight", REPO, 26)

    entries = ledger.list_ledger("jamel-oid")
    assert len(entries) == 1
    entry = entries[0]
    assert entry["action_id"] == doc_id("preflight", REPO, 26)
    assert entry["target_resource_id"] == APP.lower()
    assert entry["verification_method"] == "preflight-fix-billed-delta"
    assert entry["estimated_monthly_savings_usd"] == 216.81 and entry["realized_monthly_savings_usd"] == -billed
    assert entry["verification_window_days"] == 14
    merge_day = (NOW - timedelta(days=30)).replace(hour=0, minute=0, second=0, microsecond=0)
    assert verify._parse(entry["before_start"]) == merge_day - timedelta(days=14)
    assert verify._parse(entry["after_start"]) == merge_day + timedelta(days=7)
    assert verify._parse(entry["after_end"]) == merge_day + timedelta(days=21)
    # It shows in the Savings Ledger panel as an attributed saving.
    assert attributed_entries(ledger, "jamel-oid")[0]["attribution_status"] == "attributed"
    assert ledger_summary(ledger, "jamel-oid")["realized_monthly_savings_usd"] == -billed


def test_fix_pr_without_a_saving_writes_no_ledger_entry():
    store, ledger = InMemoryPreflightStore(), InMemoryActionStore()
    store.upsert(review(27, 30, [change("containerAppAPI", "changed", -100.0)], fix_rule="x"))
    azure = FakeAzure(graph=[graph_row(APP, "microsoft.app/containerapps", "containerAppAPI")],
                      daily={(APP, "all"): costs_by_window(30, 3.0, 3.5)})
    run(store, azure, ledger)
    doc = store.get(REPO, doc_id("verification", REPO, 27))
    assert doc["status"] == "verified" and doc["realized_monthly_saving"] == 0.0
    assert ledger.list_ledger("jamel-oid") == []


def test_removed_resource_resolves_through_billing():
    store = InMemoryPreflightStore()
    store.upsert(review(31, 30, [change("olddisk", "removed", -20.0, "microsoft.compute/disks")]))
    azure = FakeAzure(billed_ids=[OLD_DISK.lower(), OLD_DISK.lower().replace("olddisk", "otherdisk")],
                      daily={(OLD_DISK, "all"): costs_by_window(30, 0.6, 0.0)})
    run(store, azure)
    doc = store.get(REPO, doc_id("verification", REPO, 31))
    assert doc["status"] == "verified"
    assert doc["resources"][0]["resource_id"] == OLD_DISK.lower()
    assert doc["billed_monthly_delta"] == round(-0.6 * 30.4167, 2)


def test_merged_too_recently_is_skipped():
    store = InMemoryPreflightStore()
    store.upsert(review(40, 5, [change("containerAppAPI", "changed", -10.0)]))
    azure = FakeAzure()
    summary = run(store, azure)
    assert summary["skipped"] == 1 and summary["checked"] == 0
    assert store.query("verification") == [] and azure.calls == []


def test_pending_until_the_after_window_settles():
    store = InMemoryPreflightStore()
    store.upsert(review(41, 15, [change("containerAppAPI", "changed", -10.0)]))
    azure = FakeAzure()
    assert run(store, azure)["pending"] == 1
    doc = store.get(REPO, doc_id("verification", REPO, 41))
    assert doc["status"] == "pending" and "settle" in doc["notes"][0]
    assert azure.calls == []


def test_unresolved_after_45_days_and_pending_before():
    store = InMemoryPreflightStore()
    store.upsert(review(50, 50, [change("ghost", "changed", -10.0)]))
    store.upsert(review(51, 30, [change("ghost2", "changed", -10.0)]))
    azure = FakeAzure(graph=[])
    summary = run(store, azure)
    assert summary["unresolved"] == 1 and summary["pending"] == 1
    old = store.get(REPO, doc_id("verification", REPO, 50))
    assert old["status"] == "unresolved"
    assert "ghost: no deployed resource found" in old["notes"]
    assert any("no longer retried" in n for n in old["notes"])
    assert store.get(REPO, doc_id("verification", REPO, 51))["status"] == "pending"


def test_missing_cost_data_after_45_days_is_unresolved():
    store = InMemoryPreflightStore()
    store.upsert(review(52, 46, [change("containerAppAPI", "changed", -10.0)]))
    azure = FakeAzure(graph=[graph_row(APP, "microsoft.app/containerapps", "containerAppAPI")], daily={})
    run(store, azure)
    doc = store.get(REPO, doc_id("verification", REPO, 52))
    assert doc["status"] == "unresolved" and any("no billing records" in n for n in doc["notes"])

    store.upsert(review(53, 46, [change("containerAppAPI", "changed", -10.0)]))
    run(store, FakeAzure(graph=[graph_row(APP, "microsoft.app/containerapps", "containerAppAPI")],
                         fail_cost=AzureHttpError(403, "AuthorizationFailed")))
    doc = store.get(REPO, doc_id("verification", REPO, 53))
    assert doc["status"] == "unresolved" and "Cost Management: no access (403)" in doc["notes"]


def test_resources_outside_scope_are_never_costed():
    store = InMemoryPreflightStore()
    store.upsert(review(54, 30, [change("containerAppAPI", "changed", -10.0)]))
    leaked = APP.replace(SUB, OUTSIDE_SUB)
    azure = FakeAzure(graph=[graph_row(leaked, "microsoft.app/containerapps", "containerAppAPI")])
    run(store, azure)
    assert not any(OUTSIDE_SUB in str(c) for c in azure.cost_calls())
    assert store.get(REPO, doc_id("verification", REPO, 54))["status"] == "pending"


def test_second_run_does_not_duplicate():
    store, ledger = InMemoryPreflightStore(), InMemoryActionStore()
    store.upsert(review(26, 30, [change("containerAppAPI", "changed", -216.81)], fix_rule="scale-to-zero-nonprod"))
    azure = FakeAzure(graph=[graph_row(APP, "microsoft.app/containerapps", "containerAppAPI")],
                      daily={(APP, "all"): costs_by_window(30, 7.0, 0.5)})
    first = run(store, azure, ledger)
    calls = len(azure.calls)
    second = run(store, azure, ledger)
    assert first["verified"] == 1 and second["verified"] == 0 and second["skipped"] == 1
    assert len(azure.calls) == calls  # nothing is queried again
    assert len(store.query("verification")) == 1 and len(ledger.list_ledger("jamel-oid")) == 1

    # Even if the verification doc were lost, the ledger entry is not duplicated.
    store._docs.pop(doc_id("verification", REPO, 26))
    third = run(store, azure, ledger)
    assert third["verified"] == 1 and third["ledger_entries"] == 0
    assert len(ledger.list_ledger("jamel-oid")) == 1


def test_scheduler_registers_only_when_enabled(monkeypatch):
    from services.scheduler import runner

    monkeypatch.setenv("HARIS_SCHEDULER_ENABLED", "false")
    monkeypatch.delenv("PREFLIGHT_VERIFY_ENABLED", raising=False)
    assert runner.start_scheduler() == []

    async def started():
        monkeypatch.setenv("PREFLIGHT_VERIFY_ENABLED", "true")
        tasks = runner.start_scheduler()
        names = [t.get_name() for t in tasks]
        await runner.stop_scheduler(tasks)
        return names

    assert asyncio.run(started()) == ["haris-schedule-preflight-verify"]
    assert verify.next_run(datetime(2026, 11, 13, 2, tzinfo=UTC)) == datetime(2026, 11, 13, 3, tzinfo=UTC)
    assert verify.next_run(datetime(2026, 11, 13, 3, tzinfo=UTC)) == datetime(2026, 11, 14, 3, tzinfo=UTC)


def test_manual_run_is_for_admins(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api import preflight_routes
    from auth.dependencies import get_current_user

    app = FastAPI()
    app.include_router(preflight_routes.router)
    user = {"user_id": "u1", "username": "jamel"}
    app.dependency_overrides[get_current_user] = lambda: user
    client = TestClient(app)
    monkeypatch.setenv("PREFLIGHT_MODE", "public")
    monkeypatch.setenv("PREFLIGHT_VERIFY_ENABLED", "true")
    monkeypatch.setenv("PREFLIGHT_ADMINS", "someone-else")
    assert client.post("/api/preflight/verify/run").status_code == 403
    monkeypatch.setenv("PREFLIGHT_ADMINS", "jamel")
    monkeypatch.setattr(verify, "run_preflight_verification", lambda: {"checked": 0})
    assert client.post("/api/preflight/verify/run").json() == {"checked": 0}
    monkeypatch.setenv("PREFLIGHT_VERIFY_ENABLED", "false")
    assert client.post("/api/preflight/verify/run").status_code == 409
    monkeypatch.setenv("PREFLIGHT_MODE", "off")
    assert client.post("/api/preflight/verify/run").status_code == 404
