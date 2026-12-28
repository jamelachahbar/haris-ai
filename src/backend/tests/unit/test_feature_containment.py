import asyncio
import itertools
import json
import queue
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from api.actions import router as actions_router, get_action_service
from api.auth_routes import router as auth_router
from api.proactive_routes import router as insights_router
from auth.dependencies import get_current_user
from services.actions.executor import DemoActionExecutor
from services.actions.models import ResourceTimelineEntry, ResourceTimelineGroup, ResourceTimelinePage
from services.actions.service import ActionService
from services.actions.store import InMemoryActionStore
from services.feature_policy import FeatureDisabled, require_job_access, notifications_enabled
from services.owner_context import current_identity_tenant_id, current_tenant_id, owner_context, resolve_tenant_id
from services.scheduler import runner
from services.scheduler.run_store import new_run


@pytest.fixture(autouse=True)
def disabled_features(monkeypatch):
    for name in ("ACTION_CENTER_MODE", "WEEKLY_INSIGHTS_MODE", "SAVINGS_LEDGER_MODE"):
        monkeypatch.setenv(name, "off")
    for name in ("WEEKLY_INSIGHTS_GENERATION_ENABLED", "WEEKLY_INSIGHTS_NOTIFICATIONS_ENABLED"):
        monkeypatch.setenv(name, "false")
    monkeypatch.setenv("FEATURE_PREVIEW_TENANTS", "[]")
    monkeypatch.setenv("FEATURE_PREVIEW_PRINCIPALS", "[]")


@pytest.fixture
def client(monkeypatch):
    from api import proactive_routes

    app = FastAPI()
    app.include_router(actions_router)
    app.include_router(insights_router)
    app.include_router(auth_router)
    user = SimpleNamespace(user_id="owner", username="owner", tenant_id="tenant")
    app.dependency_overrides[get_current_user] = lambda: user
    service = ActionService(store=InMemoryActionStore(), executor_factory=DemoActionExecutor)
    app.dependency_overrides[get_action_service] = lambda: service
    monkeypatch.setattr(proactive_routes, "_owner_for_user", lambda user: "scope")
    monkeypatch.setattr(proactive_routes, "_refresh_owner_for_user", lambda user: "owner")
    monkeypatch.setattr(proactive_routes, "get_insight_store", lambda: SimpleNamespace(list=lambda *args: []))
    with TestClient(app) as test_client:
        yield test_client


@pytest.mark.parametrize("action,weekly,ledger", list(itertools.product((False, True), repeat=3)))
def test_independent_routes_and_capabilities(client, monkeypatch, action, weekly, ledger):
    for name, enabled in (("ACTION_CENTER_MODE", action), ("WEEKLY_INSIGHTS_MODE", weekly), ("SAVINGS_LEDGER_MODE", ledger)):
        monkeypatch.setenv(name, "public" if enabled else "off")
    response = client.get("/api/auth/capabilities")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["features"] == {
        "action_center": action, "weekly_insights": weekly, "savings_ledger": ledger, "preflight": False,
    }
    assert client.get("/api/actions/proposals").status_code == (200 if action else 404)
    assert client.get("/api/actions/ledger").status_code == (200 if ledger else 404)
    assert client.get("/api/actions/ledger/summary").status_code == (200 if ledger else 404)
    assert client.get("/api/actions/ledger/resource-timeline").status_code == (200 if action or ledger else 404)
    assert client.get("/api/insights").status_code == (200 if weekly else 404)


def test_disabled_mutations_stop_before_services(client):
    client.app.dependency_overrides[get_action_service] = Mock(side_effect=AssertionError("service reached"))
    assert client.post("/api/actions/proposals", json={}).status_code == 404
    assert client.post("/api/actions/proposals/id/execute").status_code == 404
    assert client.post("/api/jobs/weekly-digest/run").status_code == 404
    assert client.post("/api/insights/id/refresh").status_code == 404


def test_public_still_requires_authentication(client, monkeypatch):
    monkeypatch.setenv("ACTION_CENTER_MODE", "public")

    def unauthenticated():
        raise HTTPException(401, "Not authenticated")

    client.app.dependency_overrides[get_current_user] = unauthenticated
    assert client.get("/api/auth/capabilities").status_code == 401
    assert client.get("/api/actions/proposals").status_code == 401


def test_preview_identity_is_authoritative(client, monkeypatch):
    monkeypatch.setenv("ACTION_CENTER_MODE", "preview")
    monkeypatch.setenv("FEATURE_PREVIEW_PRINCIPALS", json.dumps([{"user_id": "owner", "tenant_id": "other"}]))
    assert client.get("/api/actions/proposals?user_id=owner&tenant_id=other").status_code == 404
    monkeypatch.setenv("FEATURE_PREVIEW_PRINCIPALS", json.dumps([{"user_id": "owner", "tenant_id": "tenant"}]))
    assert client.get("/api/actions/proposals").status_code == 200


def test_password_preview_uses_null_identity_not_storage_tenant(client, monkeypatch):
    from api import proactive_routes

    client.app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        user_id="owner", username="owner", tenant_id=None,
    )
    monkeypatch.setattr(proactive_routes, "_owner_for_user", lambda user: "scope")
    monkeypatch.setattr(proactive_routes, "_refresh_owner_for_user", lambda user: "owner")
    monkeypatch.setenv("ACTION_CENTER_MODE", "preview")
    monkeypatch.setenv("WEEKLY_INSIGHTS_MODE", "preview")
    monkeypatch.setenv("FEATURE_PREVIEW_PRINCIPALS", json.dumps([{"user_id": "owner", "tenant_id": None}]))
    assert client.get("/api/auth/capabilities").json()["features"] == {
        "action_center": True, "weekly_insights": True, "savings_ledger": False, "preflight": False,
    }
    assert client.get("/api/actions/proposals").status_code == 200
    assert client.get("/api/insights").status_code == 200
    with owner_context("owner", None):
        assert current_identity_tenant_id() is None
        assert current_tenant_id() == resolve_tenant_id(None)


def test_savings_only_does_not_expose_action_center_estimates_or_proposals(client, monkeypatch):
    monkeypatch.setenv("SAVINGS_LEDGER_MODE", "public")
    monkeypatch.setenv("ACTION_CENTER_MODE", "off")
    service = client.app.dependency_overrides[get_action_service]()
    service.ledger_summary = Mock(return_value={
        "estimated_monthly_savings_usd": 250,
        "realized_monthly_savings_usd": 5,
        "proposal_count": 1,
        "estimate_proposals": [{"id": "private-proposal"}],
        "items": [{"id": "measurement", "action_id": "private-proposal",
                   "conflicting_action_ids": ["private-proposal"], "details": {"action_id": "private-proposal"}}],
        "summary_record_limit_per_type": 500,
    })
    summary = client.get("/api/actions/ledger/summary").json()
    assert summary["estimated_monthly_savings_usd"] == 0
    assert summary["proposal_count"] == 0
    assert summary["estimate_proposals"] == []
    assert summary["realized_monthly_savings_usd"] == 5
    assert summary["summary_complete"] is True
    assert "action_id" not in summary["items"][0]
    service.list_ledger = Mock(return_value=[{"id": "measurement", "action_id": "private-proposal"}])
    ledger = client.get("/api/actions/ledger").json()
    assert "action_id" not in ledger["entries"][0]

    proposal = ResourceTimelineEntry(
        kind="proposal", record={"id": "private-proposal"}, scope_kind="resource",
        timestamp_state="missing", execution_state="not_started", linked_action_state="not_applicable",
    )
    ledger = ResourceTimelineEntry(
        kind="ledger", record={"id": "measurement", "action_id": "private-proposal",
                                "conflicting_action_ids": ["private-proposal"]},
        scope_kind="resource", timestamp_state="missing", execution_state="not_applicable",
        linked_action_state="available",
    )
    page = ResourceTimelinePage(
        owner_id="owner", tenant_id="tenant", page_size=10, scanned_count=2, returned_count=2,
        excluded_unscoped_count=0,
        resources=[ResourceTimelineGroup(scope_kind="resource", resource_key="resource",
                                         display_resource_ids=["resource"], entries=[proposal, ledger])],
        invalid_resources=[],
    )
    service.resource_timeline = Mock(return_value=page)
    timeline = client.get("/api/actions/ledger/resource-timeline").json()
    assert [entry["kind"] for entry in timeline["resources"][0]["entries"]] == ["ledger"]
    assert "action_id" not in timeline["resources"][0]["entries"][0]["record"]
    assert timeline["resources"][0]["entries"][0]["linked_action_state"] == "not_applicable"


def test_generation_and_notification_switches_are_independent(monkeypatch):
    monkeypatch.setenv("WEEKLY_INSIGHTS_MODE", "public")
    with pytest.raises(FeatureDisabled):
        require_job_access("owner", "tenant")
    assert not notifications_enabled("owner", "tenant")
    monkeypatch.setenv("WEEKLY_INSIGHTS_GENERATION_ENABLED", "true")
    require_job_access("owner", "tenant")
    assert not notifications_enabled("owner", "tenant")
    monkeypatch.setenv("WEEKLY_INSIGHTS_NOTIFICATIONS_ENABLED", "true")
    assert notifications_enabled("owner", "tenant")
    monkeypatch.setenv("WEEKLY_INSIGHTS_MODE", "off")
    assert not notifications_enabled("owner", "tenant")


def test_job_switches_use_raw_null_preview_identity(monkeypatch):
    monkeypatch.setenv("WEEKLY_INSIGHTS_MODE", "preview")
    monkeypatch.setenv("FEATURE_PREVIEW_PRINCIPALS", json.dumps([{"user_id": "owner", "tenant_id": None}]))
    monkeypatch.setenv("WEEKLY_INSIGHTS_GENERATION_ENABLED", "true")
    monkeypatch.setenv("WEEKLY_INSIGHTS_NOTIFICATIONS_ENABLED", "true")
    require_job_access("owner", "default-storage-tenant", feature_tenant_id=None)
    assert notifications_enabled("owner", "default-storage-tenant", feature_tenant_id=None)
    with pytest.raises(FeatureDisabled):
        require_job_access("owner", "default-storage-tenant", feature_tenant_id="default-storage-tenant")


def test_password_preview_dispatch_persists_raw_identity_tenant(monkeypatch):
    monkeypatch.setenv("WEEKLY_INSIGHTS_MODE", "preview")
    monkeypatch.setenv("FEATURE_PREVIEW_PRINCIPALS", json.dumps([{"user_id": "owner", "tenant_id": None}]))
    monkeypatch.setenv("WEEKLY_INSIGHTS_GENERATION_ENABLED", "true")
    monkeypatch.setenv("HARIS_DIGEST_EXECUTOR", "demo")
    monkeypatch.setattr(runner, "authorize_tenant", lambda tenant: None)
    monkeypatch.setattr(runner, "configured_cost_scope", lambda: "/subscriptions/example")
    monkeypatch.setattr(runner, "scope_owner_id", lambda tenant, scope: "scope-owner")
    monkeypatch.setattr(runner, "current_period", lambda name: "2026-W44")
    monkeypatch.setattr(runner.independent, "enabled", lambda: False)
    store = Mock()
    store.enqueue.side_effect = lambda run, retry_failed=False: (run, True)
    run, _ = runner.dispatch_job(
        "weekly-digest", tenant_id="default-storage-tenant", requested_by="owner",
        feature_tenant_id=None, store=store,
    )
    assert "feature_tenant_id" in run
    assert run["feature_tenant_id"] is None


def test_disabled_dispatch_and_retry_never_touch_stores():
    store = Mock(side_effect=AssertionError("store reached"))
    with pytest.raises(FeatureDisabled):
        runner.dispatch_job("weekly-digest", requested_by="owner", tenant_id="tenant", store=store)
    with pytest.raises(FeatureDisabled):
        runner.dispatch_digest_refresh("saved", requested_by="owner", tenant_id="tenant", store=store)
    with pytest.raises(FeatureDisabled):
        runner.retry_run({"tenant_id": "tenant", "status": "failed"}, requested_by="owner", store=store)
    with owner_context("owner", "tenant"), pytest.raises(FeatureDisabled):
        asyncio.run(runner.run_job("weekly-digest", store=store))
    assert not store.mock_calls


def test_disabled_claimed_run_stops_before_upstream(monkeypatch):
    upstream = Mock(side_effect=AssertionError("Azure call reached"))
    monkeypatch.setattr(runner, "build_cost_evidence", upstream)
    run = new_run(tenant_id="tenant", owner_id="scope", requested_by="owner", name="weekly-digest",
                  scope="/subscriptions/00000000-0000-0000-0000-000000000001", period="2026-W44", executor="demo")
    run["attempt"] = 1
    store = Mock()
    asyncio.run(runner.execute_claimed_run(run, run_store=store))
    assert run["status"] == "failed"
    assert run["error"]["code"] == "feature_disabled"
    assert not upstream.called


def test_notifications_suppressed_without_losing_saved_result():
    run = {"requested_by": "owner", "tenant_id": "tenant", "result": {"insight_id": "saved"}}
    store = Mock()
    asyncio.run(runner._notify(run, [{"id": "saved"}], store))
    assert run["status"] == "completed"
    assert run["notification_status"] == "suppressed"
    assert run["result"] == {"insight_id": "saved"}


def test_agent_tools_cannot_use_disabled_features_or_default_identity(monkeypatch):
    from services import weekly_digest_access
    from user_functions.propose_action_tool import propose_action

    store = Mock(side_effect=AssertionError("store reached"))
    monkeypatch.setattr(weekly_digest_access, "get_insight_store", store)
    with owner_context("owner", "tenant"):
        assert "not found" in weekly_digest_access.get_latest_weekly_digest()
        assert "unavailable" in propose_action("set_tag", "resource", 0, 0, "source", "state")
    monkeypatch.setenv("WEEKLY_INSIGHTS_MODE", "public")
    with owner_context("", ""):
        assert "not found" in weekly_digest_access.get_latest_weekly_digest()
    assert not store.called


def test_weekly_agent_preview_accepts_password_identity(monkeypatch):
    from services import weekly_digest_access

    monkeypatch.setenv("WEEKLY_INSIGHTS_MODE", "preview")
    monkeypatch.setenv("FEATURE_PREVIEW_PRINCIPALS", json.dumps([{"user_id": "owner", "tenant_id": None}]))
    monkeypatch.setattr(weekly_digest_access, "authorized_report_owners", lambda tenant, user: ("owner", "owner"))
    monkeypatch.setattr(weekly_digest_access, "get_insight_store", lambda: SimpleNamespace(latest_weekly_digest=lambda owner: None))
    with owner_context("owner", None):
        assert weekly_digest_access.get_latest_weekly_digest() == '{"digest": null}'


def test_shared_token_mcp_has_no_preview_identity(monkeypatch):
    from mcp_server import server

    for mode in ("off", "preview"):
        monkeypatch.setenv("WEEKLY_INSIGHTS_MODE", mode)
        monkeypatch.setenv("ACTION_CENTER_MODE", mode)
        monkeypatch.setenv("FEATURE_PREVIEW_TENANTS", '["tenant"]')
        with owner_context("owner", "tenant"), pytest.raises(FeatureDisabled):
            asyncio.run(server.list_insights())
        with pytest.raises(FeatureDisabled):
            asyncio.run(server.propose_action("title", "description"))

@pytest.mark.parametrize(
    "mode,owner,tenant,principal_tenant,expected",
    [
        ("off", "owner", "tenant", "tenant", False),
        ("public", "owner", "tenant", "tenant", True),
        ("public", "", "tenant", "tenant", False),
        ("preview", "owner", "tenant", "tenant", True),
        ("preview", "owner", "other", "tenant", False),
        ("preview", "other", "tenant", "tenant", False),
        ("preview", "owner", None, "tenant", False),
        ("preview", "owner", None, None, True),
    ],
)
def test_weekly_report_tool_advertised_only_to_authorized_callers(
    monkeypatch, mode, owner, tenant, principal_tenant, expected,
):
    from services.harness import tool_registry
    from services.weekly_digest_access import get_latest_weekly_digest

    monkeypatch.setenv("WEEKLY_INSIGHTS_MODE", mode)
    monkeypatch.setenv("FEATURE_PREVIEW_PRINCIPALS", json.dumps([
        {"user_id": "owner", "tenant_id": principal_tenant},
    ]))
    monkeypatch.setenv("DEFAULT_TENANT_ID", "tenant")
    monkeypatch.setattr(tool_registry.core, "get_mcp_tool_functions_cached", lambda: ([], []))
    monkeypatch.setattr(tool_registry.config, "WIDGETS_ENABLED", False)
    monkeypatch.setattr(tool_registry, "_adx_configured", lambda: False)

    with owner_context(owner, tenant):
        tools = tool_registry._build_tools_list(queue.Queue(), {})
    assert (get_latest_weekly_digest in tools) is expected
    assert tool_registry.core.session_search in tools

    # Rebuilding after disablement must not reuse the previous caller's tool list.
    monkeypatch.setenv("WEEKLY_INSIGHTS_MODE", "off")
    with owner_context(owner, tenant):
        tools = tool_registry._build_tools_list(queue.Queue(), {})
    assert get_latest_weekly_digest not in tools
