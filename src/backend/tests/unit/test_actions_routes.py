from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

import pytest
pytestmark = pytest.mark.usefixtures("enabled_finops_features")
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND = Path(__file__).resolve().parents[2]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from api.actions import router
from auth.dependencies import get_current_user
from services.actions.executor import (
    ActionExecutorError,
    DemoActionExecutor,
    execution_failure_from_exception,
)
from services.actions.models import ActionProposalCreate
from services.actions.service import ActionService, get_action_service
from services.actions.store import InMemoryActionStore
from services.policy import Decision
from services.savings_ledger import verify_savings


USER = {"user_id": "route-user", "username": "alex", "role": "analyst"}
OTHER_USER = {"user_id": "other-user", "username": "sam", "role": "analyst"}
RESOURCE_ID = (
    "/subscriptions/12345678-1234-1234-1234-123456789012/"
    "resourceGroups/rg-finops/providers/Microsoft.Compute/virtualMachines/vm1"
)


@pytest.fixture
def client():
    service = ActionService(
        store=InMemoryActionStore(),
        executor_factory=DemoActionExecutor,
        savings_verifier=lambda proposal, store, **kwargs: verify_savings(
            proposal,
            store,
            demo_mode=True,
            now=proposal.executed_at + timedelta(days=7),
            **kwargs,
        ),
    )
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: USER
    app.dependency_overrides[get_action_service] = lambda: service
    with TestClient(app) as test_client:
        yield test_client


def proposal_payload():
    return {
        "type": "vm_resize",
        "target_resource_id": RESOURCE_ID,
        "current": {"vm_size": "Standard_D4s_v5", "tags": {}},
        "proposed": {"vm_size": "Standard_B2s"},
        "estimated_savings": {
            "monthly_usd": 125,
            "provenance": {"method": "price_diff", "source": "test cost data"},
        },
        "monthly_impact_usd": 125,
        "environment": "development",
    }


def test_action_routes_create_approve_execute_verify_and_summarize(client):
    response = client.post("/api/actions/proposals", json=proposal_payload())
    assert response.status_code == 201
    proposal = response.json()
    action_id = proposal["id"]
    assert proposal["status"] == "proposed"
    assert proposal["idempotency_key"]

    assert client.post(f"/api/actions/proposals/{action_id}/approve").json()["status"] == (
        "approved"
    )
    executed = client.post(f"/api/actions/proposals/{action_id}/execute")
    assert executed.status_code == 200
    assert executed.json()["execution_result"]["simulated"] is True

    verified = client.post(
        f"/api/actions/proposals/{action_id}/verify",
        json={"window_days": 7},
    )
    assert verified.status_code == 200
    assert verified.json()["status"] == "verified"

    summary = client.get("/api/actions/ledger/summary")
    assert summary.status_code == 200
    assert summary.json()["estimated_monthly_savings_usd"] == 125
    assert summary.json()["realized_monthly_savings_usd"] == 0
    assert summary.json()['items'][0]['attribution_status'] == 'simulated'
    assert summary.json()['items'][0]['observed_monthly_cost_delta_usd'] == 100

    listing = client.get("/api/actions/proposals?status=verified")
    assert listing.status_code == 200
    assert listing.json()["count"] == 1
    assert listing.json()["proposals"][0]["id"] == action_id


def test_vm_resize_preflight_is_read_only_and_discloses_unverified_checks(client):
    created = client.post("/api/actions/proposals", json=proposal_payload()).json()
    action_id = created["id"]

    unapproved = client.get(
        f"/api/actions/proposals/{action_id}/preflight"
    )
    assert unapproved.status_code == 409

    assert client.post(f"/api/actions/proposals/{action_id}/approve").status_code == 200

    response = client.get(
        f"/api/actions/proposals/{action_id}/preflight"
    )

    assert response.status_code == 200
    preflight = response.json()
    assert preflight["mode"] == "demo"
    assert preflight["simulated"] is True
    assert preflight["authorization"]["status"] == "not_verified"
    assert preflight["quota"]["status"] == "not_checked"
    assert preflight["capacity"]["status"] == "not_checked"
    assert preflight["operation_simulation"]["status"] == "not_performed"
    assert client.get(f"/api/actions/proposals/{action_id}").json()["status"] == (
        "approved"
    )


def test_action_routes_reject_invalid_and_cross_owner_reads(client):
    assert client.post("/api/actions/proposals", json={}).status_code == 422
    created = client.post("/api/actions/proposals", json=proposal_payload()).json()
    app = client.app
    app.dependency_overrides[get_current_user] = lambda: OTHER_USER
    missing = client.get(f"/api/actions/proposals/{created['id']}")
    assert missing.status_code == 404
    assert client.get(
        f"/api/actions/proposals/{created['id']}/preflight"
    ).status_code == 404


def test_resource_timeline_route_contract_and_errors(client):
    app = client.app
    app.dependency_overrides[get_current_user] = lambda: {**USER, "tenant_id": "tenant-1"}
    created = client.post("/api/actions/proposals", json=proposal_payload()).json()
    legacy_ledger = client.get("/api/actions/ledger").json()
    legacy_summary = client.get("/api/actions/ledger/summary").json()
    response = client.get("/api/actions/ledger/resource-timeline?page_size=1")
    assert response.status_code == 200
    page = response.json()
    assert page["resources"][0]["entries"][0]["record"]["id"] == created["id"]
    assert page["resources"][0]["partial"] is True
    assert page["completeness"] == "page_only_not_resource_wide"
    assert page["attribution"] == "not_evaluated"
    assert page["next_cursor"]
    assert client.get("/api/actions/ledger").json() == legacy_ledger
    assert client.get("/api/actions/ledger/summary").json() == legacy_summary
    assert client.get("/api/actions/ledger/resource-timeline?cursor=bad").status_code == 400
    for query in ("page_size=0", "page_size=201", "cursor=", "page_size=oops"):
        assert client.get(f"/api/actions/ledger/resource-timeline?{query}").status_code == 422
    app.dependency_overrides[get_current_user] = lambda: {**USER, "tenant_id": "tenant-2"}
    assert client.get("/api/actions/ledger/resource-timeline").json()["returned_count"] == 0
    assert client.get("/api/actions/ledger/resource-timeline", params={"cursor": page["next_cursor"]}).status_code == 400
    app.dependency_overrides[get_current_user] = lambda: USER
    password_page = client.get("/api/actions/ledger/resource-timeline").json()
    assert password_page["tenant_id"] is None
    assert password_page["visibility_scope"] == "owner_only"
    assert password_page["returned_count"] == 0
    app.dependency_overrides[get_current_user] = lambda: {"username": "alex"}
    assert client.get("/api/actions/ledger/resource-timeline").status_code == 403


def test_resource_timeline_requires_authentication(client):
    from fastapi import HTTPException

    def unauthenticated():
        raise HTTPException(status_code=401, detail="Not authenticated")

    client.app.dependency_overrides[get_current_user] = unauthenticated
    assert client.get("/api/actions/ledger/resource-timeline").status_code == 401


def test_resource_timeline_real_password_session_identity_and_null_tenant_scope(client, monkeypatch):
    from datetime import datetime, timezone
    from auth import dependencies
    from auth.models import UserSession
    from core import config
    from services.actions.models import ActionProposal
    from services.actions.store import _history_cursor

    session = UserSession(
        user_id="password-stable-id", username="shared-name", tenant_id=None,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )

    class SessionStore:
        async def get_session(self, session_id):
            return session if session_id == "password-session" else None

    monkeypatch.setattr(config, "AUTH_DISABLED", False)
    monkeypatch.setattr(config, "PASSWORD_AUTH_ENABLED", True)
    monkeypatch.setattr(config, "ENTRA_AUTH_ENABLED", False)
    monkeypatch.setattr(dependencies, "_session_store", SessionStore())
    client.app.dependency_overrides.pop(get_current_user)
    client.cookies.set("session_id", "password-session")
    service = client.app.dependency_overrides[get_action_service]()
    for action_id, owner_id, tenant_id in (
        ("password-action", session.user_id, None), ("entra-action", session.user_id, "tenant-1"),
        ("username-action", session.username, None), ("other-action", "other-id", None),
    ):
        service.store.save_proposal(ActionProposal(
            id=action_id, owner_id=owner_id, tenant_id=tenant_id, created_by=session.username,
            **proposal_payload(),
        ))
        service.store.save_ledger({
            "id": "ledger-" + action_id, "owner_id": owner_id, "tenant_id": tenant_id,
            "action_id": action_id, "target_resource_id": RESOURCE_ID,
        })
    service.store.save_ledger({
        "id": "ledger-tenantless", "owner_id": session.user_id,
        "action_id": "entra-action", "target_resource_id": RESOURCE_ID,
    })
    response = client.get("/api/actions/ledger/resource-timeline")
    assert response.status_code == 200
    page = response.json()
    assert page["owner_id"] == session.user_id
    assert page["tenant_id"] is None and page["visibility_scope"] == "owner_only"
    assert [entry["record"]["id"] for group in page["resources"] for entry in group["entries"]] == ["password-action"]
    response = client.get("/api/actions/ledger/resource-timeline", params={"cursor": page["next_cursor"]})
    assert response.status_code == 200
    entries = [entry for group in response.json()["resources"] for entry in group["entries"]]
    assert {entry["record"]["id"] for entry in entries} == {"ledger-password-action", "ledger-tenantless"}
    assert next(entry for entry in entries if entry["record"]["id"] == "ledger-tenantless")["linked_action_state"] == "unresolved"
    assert client.get("/api/actions/ledger/resource-timeline", params={
        "cursor": _history_cursor(session.user_id, "tenant-1", "ledger", ""),
    }).status_code == 400


def test_resource_timeline_route_legacy_resource_identity_admission(client):
    from services.actions.models import ActionProposal

    user = {**USER, "tenant_id": "tenant-1"}
    client.app.dependency_overrides[get_current_user] = lambda: user
    service = client.app.dependency_overrides[get_action_service]()
    for action_id, target in (("valid", RESOURCE_ID), ("invalid", "vm1")):
        service.store.save_proposal(ActionProposal(
            **{**proposal_payload(), "target_resource_id": target}, id=action_id,
            owner_id=USER["user_id"], tenant_id=user["tenant_id"], created_by=USER["username"],
        ))
    for record_id, action_id, target, tenant in (
        ("legacy-valid", "valid", RESOURCE_ID.upper(), None),
        ("legacy-mismatch", "valid", RESOURCE_ID + "2", None),
        ("legacy-invalid", "valid", "vm1", None),
        ("legacy-both-invalid", "invalid", "vm1", None),
        ("explicit-invalid", "valid", "vm1", user["tenant_id"]),
        ("explicit-mismatch", "valid", RESOURCE_ID + "2", user["tenant_id"]),
    ):
        service.store.save_ledger({
            "id": record_id, "owner_id": USER["user_id"], "tenant_id": tenant,
            "action_id": action_id, "target_resource_id": target,
            "details": {"marker": "hidden-legacy-evidence" if record_id in {
                "legacy-mismatch", "legacy-invalid", "legacy-both-invalid",
            } else "visible-evidence"},
        })
    cursor = client.get("/api/actions/ledger/resource-timeline").json()["next_cursor"]
    response = client.get("/api/actions/ledger/resource-timeline", params={"cursor": cursor})
    assert response.status_code == 200
    page = response.json()
    assert page["tenant_id"] == "tenant-1" and page["visibility_scope"] == "owner_and_tenant"
    assert page["excluded_unscoped_count"] == 3
    assert page["returned_count"] == 3
    assert "hidden-legacy-evidence" not in response.text
    assert [item["entry"]["record"]["id"] for item in page["invalid_resources"]] == ["explicit-invalid"]
    entries = {entry["record"]["id"]: entry for group in page["resources"] for entry in group["entries"]}
    assert set(entries) == {"legacy-valid", "explicit-mismatch"}
    assert entries["legacy-valid"]["linked_action_state"] == "available"
    assert entries["explicit-mismatch"]["linked_action_state"] == "unresolved"


def test_approval_queue_is_authenticated_and_tenant_scoped():
    store = InMemoryActionStore()
    service = ActionService(
        store=store,
        policy_evaluator=lambda proposal, user: Decision(
            "require_approval", ["Two approvers required."], 2
        ),
    )
    owner = {
        "user_id": "requester",
        "username": "alex",
        "role": "analyst",
        "tenant_id": "tenant-1",
    }
    created = service.create_proposal(
        ActionProposalCreate.model_validate(proposal_payload()),
        owner,
    )
    app = FastAPI()
    app.include_router(router)
    current_user = {
        "user_id": "approver",
        "username": "sam",
        "role": "analyst",
        "tenant_id": "tenant-1",
    }
    app.dependency_overrides[get_current_user] = lambda: current_user
    app.dependency_overrides[get_action_service] = lambda: service

    with TestClient(app) as test_client:
        response = test_client.get("/api/actions/approval-queue")
        assert response.status_code == 200
        assert response.json()["count"] == 1
        assert response.json()["proposals"][0]["id"] == created.id

        app.dependency_overrides[get_current_user] = lambda: {
            **current_user,
            "tenant_id": "tenant-2",
        }
        other_tenant = test_client.get("/api/actions/approval-queue")
        assert other_tenant.status_code == 200
        assert other_tenant.json() == {"count": 0, "proposals": []}


def test_policy_denied_proposal_returns_reasons(client):
    payload = proposal_payload()
    payload["environment"] = "sandbox"
    response = client.post("/api/actions/proposals", json=payload)
    assert response.status_code == 403
    assert "excluded" in response.json()["detail"]["reasons"][0]


def test_provider_error_returns_safe_structured_detail_and_persists_failure():
    class ProviderError(Exception):
        status_code = 403
        error = type("ErrorBody", (), {"code": "AuthorizationFailed"})()
        response = type(
            "Response",
            (),
            {"headers": {"x-ms-request-id": "request-42"}},
        )()

    class FailingExecutor(DemoActionExecutor):
        def execute(self, proposal, idempotency_key):
            raise ActionExecutorError(
                execution_failure_from_exception(
                    ProviderError("secret response body"),
                    stage="submit",
                    operation_submitted=True,
                    definite_rejection=True,
                )
            )

    service = ActionService(
        store=InMemoryActionStore(),
        executor_factory=FailingExecutor,
    )
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: USER
    app.dependency_overrides[get_action_service] = lambda: service

    with TestClient(app) as test_client:
        created = test_client.post(
            "/api/actions/proposals", json=proposal_payload()
        ).json()
        action_id = created["id"]
        assert test_client.post(
            f"/api/actions/proposals/{action_id}/approve"
        ).status_code == 200

        response = test_client.post(
            f"/api/actions/proposals/{action_id}/execute"
        )
        assert response.status_code == 502
        detail = response.json()["detail"]
        assert detail["code"] == "azure_authorization_failed"
        assert detail["stage"] == "submit"
        assert detail["operation_outcome"] == "rejected"
        assert detail["provider_status_code"] == 403
        assert detail["provider_error_code"] == "AuthorizationFailed"
        assert detail["provider_request_id"] == "request-42"
        assert detail["execution_attempt_id"]
        assert "secret response body" not in response.text

        saved = test_client.get(
            f"/api/actions/proposals/{action_id}"
        ).json()
        assert saved["status"] == "failed"
        assert saved["execution_failure"]["code"] == "azure_authorization_failed"


def test_malformed_set_tag_proposal_is_rejected_with_actionable_422(client):
    payload = proposal_payload()
    payload["type"] = "set_tag"
    payload["proposed"] = {"description": "Add cost-center tag"}
    response = client.post("/api/actions/proposals", json=payload)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_action_payload"
    assert "proposed.tags" in response.json()["detail"]["message"]
    assert client.get("/api/actions/proposals").json()["count"] == 0


def test_well_formed_set_tag_proposal_is_created_and_previewable(client):
    payload = proposal_payload()
    payload["type"] = "set_tag"
    payload["proposed"] = {"tags": {"cost-center": "finops"}}
    response = client.post("/api/actions/proposals", json=payload)
    assert response.status_code == 201
    assert response.json()["proposed"]["tags"] == {"cost-center": "finops"}


def test_existing_malformed_approved_proposal_fails_before_claim():
    from services.actions.models import ActionProposal, ActionStatus

    class NoExecutor:
        enabled = True
        simulated = True

        def dry_run(self, proposal):
            raise AssertionError("dry run must not start")

        def execute(self, proposal, key):
            raise AssertionError("execution must not start")

    store = InMemoryActionStore()
    service = ActionService(store=store, executor_factory=NoExecutor)
    legacy = ActionProposal(
        type="set_tag",
        target_resource_id=RESOURCE_ID,
        proposed={"description": "Add cost-center tag"},
        estimated_savings={"monthly_usd": 0, "provenance": {"source": "test"}},
        monthly_impact_usd=0,
        environment="development",
        owner_id=USER["user_id"],
        created_by=USER["username"],
        status=ActionStatus.APPROVED,
    )
    store.save_proposal(legacy)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: USER
    app.dependency_overrides[get_action_service] = lambda: service
    with TestClient(app) as test_client:
        response = test_client.post(f"/api/actions/proposals/{legacy.id}/execute")
        assert response.status_code == 422
        assert response.json()["detail"]["code"] == "invalid_action_payload"
        saved = test_client.get(f"/api/actions/proposals/{legacy.id}").json()
    assert saved["status"] == "approved"
    assert saved["execution_attempt_id"] is None
    assert saved["execution_failure"] is None


def reservation_payload(target="/subscriptions/12345678-1234-1234-1234-123456789012"):
    return {
        **proposal_payload(),
        "type": "buy_reservation",
        "target_resource_id": target,
        "current": {},
        "proposed": {"sku": "Standard_D4s_v5", "term": "P1Y"},
    }


def test_withdraw_own_approval_route_recomputes_status_and_has_precise_conflicts(client):
    created = client.post("/api/actions/proposals", json=proposal_payload()).json()
    action_id = created["id"]
    assert client.post(f"/api/actions/proposals/{action_id}/approve").json()["status"] == "approved"

    response = client.delete(f"/api/actions/proposals/{action_id}/approvals/me")
    assert response.status_code == 200
    withdrawn = response.json()
    assert withdrawn["status"] == "proposed"
    assert withdrawn["approvals"] == []
    assert withdrawn["approval_withdrawals"][0]["user_id"] == USER["user_id"]

    repeated = client.delete(f"/api/actions/proposals/{action_id}/approvals/me")
    assert repeated.status_code == 409
    assert repeated.json()["detail"]["code"] == "actor_approval_not_found"
    service = client.app.dependency_overrides[get_action_service]()
    assert "approval_withdrawn" in {
        event["event_type"] for event in service.store.list_audit(USER["user_id"])
    }
    page = client.get("/api/actions/ledger/resource-timeline").json()
    entry = next(
        item for group in page["resources"] for item in group["entries"]
        if item["record"]["id"] == action_id
    )
    assert [event["event_type"] for event in entry["events"]] == [
        "proposal_created", "proposal_approved", "approval_withdrawn",
    ]


def test_reservation_handoff_route_is_terminal_explicit_and_never_execution(client):
    created = client.post("/api/actions/proposals", json=reservation_payload()).json()
    action_id = created["id"]
    assert created["lifecycle_kind"] == "external_recommendation"
    assert client.post(f"/api/actions/proposals/{action_id}/approve").status_code == 200

    execution = client.post(f"/api/actions/proposals/{action_id}/execute")
    assert execution.status_code == 409
    assert "recommendation-only" in execution.json()["detail"]

    response = client.post(f"/api/actions/proposals/{action_id}/reservation-handoff/complete")
    assert response.status_code == 200
    completed = response.json()
    assert completed["status"] == "handoff_completed"
    assert completed["reservation_handoff_completed_by"] == USER["user_id"]
    assert completed["reservation_handoff_completed_at"]
    assert completed["executed_at"] is None
    assert completed["execution_result"] is None

    repeated = client.post(f"/api/actions/proposals/{action_id}/reservation-handoff/complete")
    assert repeated.status_code == 409
    assert repeated.json()["detail"]["code"] == "reservation_handoff_already_completed"

    page = client.get("/api/actions/ledger/resource-timeline").json()
    assert page["schema_version"] == 2
    group = next(group for group in page["resources"] if group["scope_kind"] == "subscription")
    entry = next(item for item in group["entries"] if item["record"]["id"] == action_id)
    assert entry["execution_state"] == "not_applicable"
    assert [event["event_type"] for event in entry["events"]] == [
        "proposal_created", "proposal_approved", "reservation_handoff_completed",
    ]
    assert entry["events"][-1]["data"]["purchase_or_execution_recorded"] is False


def test_reservation_handoff_rejects_non_ri_and_unapproved_with_codes(client):
    vm = client.post("/api/actions/proposals", json=proposal_payload()).json()
    assert client.post(f"/api/actions/proposals/{vm['id']}/approve").status_code == 200
    non_ri = client.post(f"/api/actions/proposals/{vm['id']}/reservation-handoff/complete")
    assert non_ri.status_code == 409
    assert non_ri.json()["detail"]["code"] == "reservation_handoff_requires_buy_reservation"

    reservation = client.post("/api/actions/proposals", json=reservation_payload()).json()
    unapproved = client.post(
        f"/api/actions/proposals/{reservation['id']}/reservation-handoff/complete"
    )
    assert unapproved.status_code == 409
    assert unapproved.json()["detail"]["code"] == "reservation_handoff_requires_approved"


def test_timeline_rejects_malformed_subscription_scope_without_weakening_vm_rules(client):
    service = client.app.dependency_overrides[get_action_service]()
    from services.actions.models import ActionProposal

    service.store.save_proposal(ActionProposal(
        id="bad-ri-scope", owner_id=USER["user_id"], created_by=USER["username"],
        **reservation_payload("/subscriptions/not-a-guid"),
    ))
    page = client.get("/api/actions/ledger/resource-timeline").json()
    invalid = {item["entry"]["record"]["id"]: item for item in page["invalid_resources"]}
    assert invalid["bad-ri-scope"]["reason"] == "invalid_subscription_scope"
    assert invalid["bad-ri-scope"]["entry"]["scope_kind"] == "subscription"