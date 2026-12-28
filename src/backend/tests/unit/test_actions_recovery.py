from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND = Path(__file__).resolve().parents[2]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from api.actions import router
from auth.dependencies import get_current_user
from services.actions.models import (
    ActionExecutionFailure,
    ActionProposal,
    ActionProposalCreate,
    ActionStatus,
)
from services.actions.service import (
    ActionService,
    InvalidActionTransition,
    RetryExists,
    get_action_service,
    retry_id_for,
)
from services.actions.store import CosmosActionStore, InMemoryActionStore, JsonActionStore
from services.policy import Decision
from services.savings_ledger import ledger_summary

pytestmark = pytest.mark.usefixtures("enabled_finops_features")

OWNER = {"user_id": "owner-1", "username": "alex", "tenant_id": "tenant-1"}
OTHER = {"user_id": "owner-2", "username": "sam", "tenant_id": "tenant-1"}
TARGET = (
    "/subscriptions/sub-1/resourceGroups/rg/providers/"
    "Microsoft.Compute/virtualMachines/vm-1"
)


def proposal_input(**updates):
    data = {
        "type": "vm_resize",
        "target_resource_id": TARGET,
        "current": {"vm_size": "Standard_D4s_v5"},
        "proposed": {"vm_size": "Standard_B2s"},
        "estimated_savings": {
            "monthly_usd": 100,
            "provenance": {"source": "test"},
        },
        "monthly_impact_usd": 100,
        "environment": "development",
    }
    data.update(updates)
    return ActionProposalCreate.model_validate(data)


def policy(action, user):
    return Decision("require_approval", ["Re-evaluated for new proposal."], 2)


def test_estimate_summary_counts_only_actionable_and_realized_records():
    store = InMemoryActionStore()
    statuses = [
        ActionStatus.PROPOSED,
        ActionStatus.APPROVED,
        ActionStatus.VERIFIED,
        ActionStatus.EXECUTING,
        ActionStatus.EXECUTED,
        ActionStatus.FAILED,
        ActionStatus.REJECTED,
        ActionStatus.RECONCILIATION_REQUIRED,
        ActionStatus.ROLLED_BACK,
        ActionStatus.ARCHIVED,
    ]
    for status in statuses:
        source = proposal_input()
        record = ActionProposal(
            **source.model_dump(),
            id=status.value,
            owner_id=OWNER["user_id"],
            created_by=OWNER["username"],
            status=status,
        )
        store.save_proposal(record)
    invalid = ActionProposal(
        **proposal_input(proposed={"description": "invalid"}).model_dump(),
        id="invalid",
        owner_id=OWNER["user_id"],
        created_by=OWNER["username"],
        status=ActionStatus.PROPOSED,
    )
    store.save_proposal(invalid)
    dismissed = ActionProposal(
        **proposal_input().model_dump(),
        id="dismissed",
        owner_id=OWNER["user_id"],
        created_by=OWNER["username"],
        status=ActionStatus.APPROVED,
        dismissed_at="2026-10-02T00:00:00Z",
    )
    store.save_proposal(dismissed)

    summary = ledger_summary(store, OWNER["user_id"])

    assert summary["estimated_monthly_savings_usd"] == 100
    assert summary["proposal_count"] == len(statuses) + 2


def test_rejected_execution_can_be_dismissed_and_retried_without_mutating_evidence():
    store = InMemoryActionStore()
    policy_calls = []
    service = ActionService(
        store=store,
        policy_evaluator=lambda action, user: (
            policy_calls.append(action.id) or policy(action, user)
        ),
    )
    source = ActionProposal(
        **proposal_input().model_dump(),
        id="failed-source",
        owner_id=OWNER["user_id"],
        created_by=OWNER["username"],
        status=ActionStatus.FAILED,
        execution_attempt_id="attempt-42",
        dry_run_result={"mode": "live", "ok": True},
        execution_failure=ActionExecutionFailure(
            code="azure_authorization_failed",
            message="Azure rejected the request.",
            stage="submit",
            operation_outcome="rejected",
            retry_safe=False,
            provider_status_code=403,
            provider_error_code="AuthorizationFailed",
        ),
    )
    store.save_proposal(source)
    execution_evidence = {
        key: store.get_proposal(source.id, OWNER["user_id"])[key]
        for key in (
            "status",
            "execution_attempt_id",
            "dry_run_result",
            "execution_failure",
            "execution_result",
            "executed_at",
        )
    }

    dismissed = service.dismiss(source.id, OWNER, "Permission pending")
    assert dismissed.status == ActionStatus.FAILED
    assert dismissed.dismissal_reason == "Permission pending"
    assert {
        key: store.get_proposal(source.id, OWNER["user_id"])[key]
        for key in execution_evidence
    } == execution_evidence
    assert store.list_audit(OWNER["user_id"])[0]["event_type"] == "proposal_dismissed"

    retry = service.retry_proposal(source.id, OWNER)
    assert retry.id == retry_id_for(OWNER["user_id"], source.id)
    assert retry.id != source.id
    assert retry.status == ActionStatus.PROPOSED
    assert retry.approvals == []
    assert retry.approvals_required == 2
    assert retry.policy_reasons == ["Re-evaluated for new proposal."]
    assert retry.retry_of == source.id
    assert retry.supersedes == source.id
    assert retry.type == source.type
    assert retry.target_resource_id == source.target_resource_id
    assert retry.proposed == source.proposed
    assert retry.idempotency_key != source.idempotency_key
    assert policy_calls == [retry.id]
    assert store.get_proposal(source.id, OWNER["user_id"])["execution_failure"] == (
        execution_evidence["execution_failure"]
    )
    assert service.get_proposal(source.id, OWNER).retried_by == retry.id
    with pytest.raises(RetryExists):
        service.retry_proposal(source.id, OWNER)


def test_unknown_outcome_can_only_be_acknowledged_and_is_never_retryable():
    store = InMemoryActionStore()
    service = ActionService(store=store)
    source = ActionProposal(
        **proposal_input().model_dump(),
        id="uncertain",
        owner_id=OWNER["user_id"],
        created_by=OWNER["username"],
        status=ActionStatus.RECONCILIATION_REQUIRED,
        execution_attempt_id="attempt-unknown",
        execution_failure=ActionExecutionFailure(
            code="azure_operation_outcome_unknown",
            message="Outcome needs reconciliation.",
            stage="submit",
            operation_outcome="unknown",
        ),
    )
    store.save_proposal(source)

    with pytest.raises(InvalidActionTransition):
        service.retry_proposal(source.id, OWNER)

    acknowledged = service.dismiss(source.id, OWNER)
    assert acknowledged.status == ActionStatus.RECONCILIATION_REQUIRED
    assert acknowledged.execution_attempt_id == source.execution_attempt_id
    assert acknowledged.execution_failure == source.execution_failure
    assert acknowledged.dismissed_at is not None


def test_invalid_payload_can_be_dismissed_without_execution_evidence_only():
    store = InMemoryActionStore()
    service = ActionService(store=store)
    invalid = ActionProposal(
        **proposal_input(type="set_tag", proposed={"description": "legacy"}).model_dump(),
        id="invalid-source",
        owner_id=OWNER["user_id"],
        created_by=OWNER["username"],
        status=ActionStatus.APPROVED,
    )
    store.save_proposal(invalid)
    valid = service.create_proposal(proposal_input(), OWNER)

    dismissed = service.dismiss(invalid.id, OWNER)

    assert dismissed.status == ActionStatus.APPROVED
    assert dismissed.payload_issue
    assert dismissed.dismissed_at is not None
    with pytest.raises(InvalidActionTransition):
        service.dismiss(valid.id, OWNER)


def test_legacy_failed_outcome_can_be_acknowledged_without_replay():
    store = InMemoryActionStore()
    service = ActionService(store=store)
    source = ActionProposal(
        **proposal_input().model_dump(),
        id="legacy-unknown",
        owner_id=OWNER["user_id"],
        created_by=OWNER["username"],
        status=ActionStatus.FAILED,
        execution_error="Historical outcome unknown",
    )
    store.save_proposal(source)
    with pytest.raises(InvalidActionTransition):
        service.retry_proposal(source.id, OWNER)
    acknowledged = service.dismiss(source.id, OWNER)
    assert acknowledged.status == ActionStatus.FAILED
    assert acknowledged.reconciliation_required is True
    assert acknowledged.execution_failure is None
    assert acknowledged.execution_error == source.execution_error
    assert acknowledged.updated_at == source.updated_at


def test_dismiss_retry_repairs_failed_audit_write(monkeypatch):
    store = InMemoryActionStore()
    service = ActionService(store=store)
    source = service.create_proposal(proposal_input(), OWNER)
    service.reject(source.id, OWNER, "Not needed")
    append = store.append_audit
    def fail_once(*args, **kwargs):
        monkeypatch.setattr(store, "append_audit", append)
        raise RuntimeError("audit unavailable")
    monkeypatch.setattr(store, "append_audit", fail_once)
    with pytest.raises(RuntimeError, match="audit unavailable"):
        service.dismiss(source.id, OWNER, "Not needed")
    service.dismiss(source.id, OWNER)
    service.dismiss(source.id, OWNER)
    events = [event for event in store.list_audit(OWNER["user_id"])
              if event["event_type"] == "proposal_dismissed"]
    assert len(events) == 1
    assert events[0]["details"]["reason"] == "Not needed"


def test_json_store_persists_dismissal_metadata_and_audit(tmp_path):
    store = JsonActionStore(tmp_path / "actions.json")
    service = ActionService(store=store)
    rejected = ActionProposal(
        **proposal_input().model_dump(),
        id="json-rejected",
        owner_id=OWNER["user_id"],
        created_by=OWNER["username"],
        status=ActionStatus.REJECTED,
    )
    store.save_proposal(rejected)

    service.dismiss(rejected.id, OWNER, "Not needed")

    reloaded = JsonActionStore(tmp_path / "actions.json")
    saved = reloaded.get_proposal(rejected.id, OWNER["user_id"])
    assert saved["status"] == "rejected"
    assert saved["dismissal_reason"] == "Not needed"
    assert reloaded.list_audit(OWNER["user_id"])[0]["event_type"] == "proposal_dismissed"


def test_retry_route_is_owner_scoped_and_returns_deterministic_conflict(
    enabled_finops_features,
):
    store = InMemoryActionStore()
    service = ActionService(store=store, policy_evaluator=policy)
    source = ActionProposal(
        **proposal_input().model_dump(),
        id="route-failed",
        owner_id=OWNER["user_id"],
        tenant_id=OWNER["tenant_id"],
        created_by=OWNER["username"],
        status=ActionStatus.FAILED,
        execution_attempt_id="attempt-1",
        execution_failure=ActionExecutionFailure(
            code="provider_rejected",
            message="Request rejected.",
            stage="submit",
            operation_outcome="rejected",
        ),
    )
    store.save_proposal(source)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: OWNER
    app.dependency_overrides[get_action_service] = lambda: service

    with TestClient(app) as client:
        created = client.post(f"/api/actions/proposals/{source.id}/retry")
        assert created.status_code == 201
        assert created.json()["status"] == "proposed"
        assert created.json()["retry_of"] == source.id

        duplicate = client.post(f"/api/actions/proposals/{source.id}/retry")
        assert duplicate.status_code == 409
        assert duplicate.json()["detail"]["code"] == "retry_exists"

        app.dependency_overrides[get_current_user] = lambda: OTHER
        forbidden = client.post(f"/api/actions/proposals/{source.id}/retry")
        assert forbidden.status_code == 404


def test_dismiss_route_accepts_optional_reason_and_preserves_status(
    enabled_finops_features,
):
    store = InMemoryActionStore()
    service = ActionService(store=store)
    rejected = ActionProposal(
        **proposal_input().model_dump(),
        id="route-rejected",
        owner_id=OWNER["user_id"],
        created_by=OWNER["username"],
        status=ActionStatus.REJECTED,
        rejection_reason="Not needed",
    )
    store.save_proposal(rejected)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: OWNER
    app.dependency_overrides[get_action_service] = lambda: service

    with TestClient(app) as client:
        response = client.post(f"/api/actions/proposals/{rejected.id}/dismiss")
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "rejected"
        assert body["dismissed_at"]
        assert body["dismissal_reason"] is None
        assert store.list_audit(OWNER["user_id"])[0]["event_type"] == "proposal_dismissed"

        app.dependency_overrides[get_current_user] = lambda: OTHER
        hidden = client.post(f"/api/actions/proposals/{rejected.id}/dismiss")
        assert hidden.status_code == 404


class _CosmosDismissContainer:
    def __init__(self, document):
        self.document = document
        self.last_patch = None

    def patch_item(self, **kwargs):
        self.last_patch = kwargs
        if kwargs["item"] != self.document["id"] or kwargs["partition_key"] != self.document["ownerId"]:
            error = RuntimeError("Not found")
            error.status_code = 404
            raise error
        if (
            self.document["status"] != "failed"
            or self.document["execution_failure"]["operation_outcome"] != "rejected"
            or self.document.get("dismissed_at") is not None
        ):
            error = RuntimeError("Precondition failed")
            error.status_code = 412
            raise error
        for operation in kwargs["patch_operations"]:
            self.document[operation["path"].lstrip("/")] = operation["value"]


def test_cosmos_dismiss_is_owner_scoped_conditional_metadata_only_patch():
    source = ActionProposal(
        **proposal_input().model_dump(),
        id="cosmos-failed",
        owner_id=OWNER["user_id"],
        created_by=OWNER["username"],
        status=ActionStatus.FAILED,
        execution_attempt_id="attempt-9",
        execution_failure=ActionExecutionFailure(
            code="provider_rejected",
            message="Rejected",
            stage="submit",
            operation_outcome="rejected",
        ),
    )
    document = {
        **source.model_dump(mode="json"),
        "ownerId": OWNER["user_id"],
        "docType": "proposal",
    }
    ledger = _CosmosDismissContainer(document)
    store = CosmosActionStore(containers=(ledger, object()))
    before = {
        key: document[key]
        for key in ("status", "execution_attempt_id", "execution_failure")
    }

    assert store.dismiss_proposal(
        source.id,
        OWNER["user_id"],
        mode="definitive_rejection",
        dismissed_at="2026-10-02T00:00:00+00:00",
        dismissed_by=OWNER["user_id"],
        reason=None,
    )
    assert {
        key: document[key]
        for key in before
    } == before
    assert ledger.last_patch["partition_key"] == OWNER["user_id"]
    assert "operation_outcome = 'rejected'" in ledger.last_patch["filter_predicate"]
    assert {op["path"] for op in ledger.last_patch["patch_operations"]} == {
        "/dismissed_at",
        "/dismissed_by",
        "/dismissal_reason",
    }
