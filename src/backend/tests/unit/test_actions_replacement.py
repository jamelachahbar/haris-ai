"""Recovery for legacy stored proposals whose payload can never execute.

Mirrors the live record that reached ``approved`` before payload validation
existed: a set_tag proposal carrying only a free-text description.
"""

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
from services.actions.executor import DemoActionExecutor
from services.actions.models import (
    ActionProposal,
    ActionProposalCreate,
    ActionStatus,
    Approval,
    model_dict,
    payload_issue,
)
from services.actions.service import (
    ActionNotFound,
    ActionService,
    InvalidActionPayload,
    InvalidActionTransition,
    ReplacementExists,
    get_action_service,
    replacement_id_for,
)
from services.actions.store import CosmosActionStore, InMemoryActionStore, JsonActionStore
from services.policy import Decision

pytestmark = pytest.mark.usefixtures("enabled_finops_features")

TARGET = (
    "/subscriptions/12345678-1234-1234-1234-123456789012/resourceGroups/rg-apim/"
    "providers/Microsoft.ApiManagement/service/apim-validation"
)
OWNER = {"user_id": "owner-1", "username": "admin", "role": "analyst", "tenant_id": "t-1"}
OTHER = {"user_id": "owner-2", "username": "sam", "role": "analyst", "tenant_id": "t-1"}
LEGACY_DESCRIPTION = "Add governance tags such as owner=<team>, cost-center=<id>"


def single_approval(action, user):
    return Decision("require_approval", ["One approver required."], 1)


def make_service(store=None):
    return ActionService(
        store=store or InMemoryActionStore(),
        policy_evaluator=single_approval,
        executor_factory=DemoActionExecutor,
    )


def seed_legacy(store, *, status=ActionStatus.APPROVED, owner=OWNER, **fields):
    """Persist a pre-validation record directly, as the old code path did."""
    proposal = ActionProposal(
        type="set_tag",
        target_resource_id=TARGET,
        current={"description": "No governance tags"},
        proposed={"description": LEGACY_DESCRIPTION},
        estimated_savings={"monthly_usd": 0, "provenance": {"source": "governance"}},
        monthly_impact_usd=10,
        environment="development",
        owner_id=owner["user_id"],
        tenant_id=owner["tenant_id"],
        created_by=owner["username"],
        status=status,
        approvals=[Approval(user_id="owner-1", username="admin")]
        if status == ActionStatus.APPROVED
        else [],
        **fields,
    )
    store.save_proposal(proposal)
    return proposal


def test_payload_issue_flags_legacy_description_only_set_tag():
    assert "non-empty mapping" in payload_issue("set_tag", {"description": LEGACY_DESCRIPTION})
    assert payload_issue("set_tag", {"tags": {"owner": "finops"}}) is None
    assert "placeholder" in payload_issue("set_tag", {"tags": {"owner": "<team>"}})


def test_approve_rejects_invalid_payload_without_state_change():
    store = InMemoryActionStore()
    service = make_service(store)
    source = seed_legacy(store, status=ActionStatus.PROPOSED)
    with pytest.raises(InvalidActionPayload):
        service.approve(source.id, OWNER)
    stored = store.get_proposal(source.id, OWNER["user_id"])
    assert stored["status"] == "proposed"
    assert stored["approvals"] == []


def test_approved_invalid_source_is_flagged_and_never_claimed():
    store = InMemoryActionStore()
    service = make_service(store)
    source = seed_legacy(store)
    before = store.get_proposal(source.id, OWNER["user_id"])

    shown = service.get_proposal(source.id, OWNER)
    assert shown.payload_issue and shown.superseded_by is None
    with pytest.raises(InvalidActionPayload):
        service.execute(source.id, OWNER)
    assert store.get_proposal(source.id, OWNER["user_id"]) == before
    # Derived fields are never persisted.
    assert "payload_issue" not in before
    assert "payload_issue" not in model_dict(shown)


def test_replacement_is_new_proposal_needing_fresh_approval():
    store = InMemoryActionStore()
    service = make_service(store)
    source = seed_legacy(store)
    before = store.get_proposal(source.id, OWNER["user_id"])

    replacement = service.create_replacement(
        source.id, OWNER, {"tags": {"owner": "finops"}, "description": "ignored"}
    )

    assert replacement.id == replacement_id_for(OWNER["user_id"], source.id)
    assert replacement.id != source.id
    assert replacement.status == ActionStatus.PROPOSED
    assert replacement.approvals == []
    assert replacement.supersedes == source.id
    assert replacement.proposed == {"tags": {"owner": "finops"}}
    assert replacement.type == source.type
    assert replacement.target_resource_id == source.target_resource_id
    assert replacement.payload_issue is None
    assert replacement.idempotency_key and replacement.idempotency_key != source.idempotency_key

    # Source untouched; only the derived link appears on read.
    assert store.get_proposal(source.id, OWNER["user_id"]) == before
    shown = service.get_proposal(source.id, OWNER)
    assert shown.status == ActionStatus.APPROVED
    assert shown.superseded_by == replacement.id

    events = [event["event_type"] for event in store.list_audit(OWNER["user_id"])]
    assert "proposal_superseded" in events

    # Fresh approval works on the replacement and the source stays blocked.
    approved = service.approve(replacement.id, OWNER)
    assert approved.status == ActionStatus.APPROVED
    with pytest.raises(InvalidActionPayload):
        service.execute(source.id, OWNER)


def test_duplicate_replacement_returns_existing_id_and_creates_one_record():
    store = InMemoryActionStore()
    service = make_service(store)
    source = seed_legacy(store)
    first = service.create_replacement(source.id, OWNER, {"tags": {"owner": "finops"}})
    with pytest.raises(ReplacementExists) as exc:
        service.create_replacement(source.id, OWNER, {"tags": {"owner": "other"}})
    assert exc.value.replacement_id == first.id
    ids = [item["id"] for item in store.list_proposals(OWNER["user_id"])]
    assert sorted(ids) == sorted([source.id, first.id])
    assert service.get_proposal(first.id, OWNER).proposed == {"tags": {"owner": "finops"}}


def test_concurrent_create_race_reports_existing_replacement():
    store = InMemoryActionStore()
    service = make_service(store)
    source = seed_legacy(store)
    store.create_proposal_if_absent = lambda proposal: False
    with pytest.raises(ReplacementExists):
        service.create_replacement(source.id, OWNER, {"tags": {"owner": "finops"}})


@pytest.mark.parametrize(
    "status,fields",
    [
        (ActionStatus.EXECUTING, {}),
        (ActionStatus.FAILED, {"execution_failure": {"code": "invalid_action_payload", "message": "bad", "stage": "validation", "operation_outcome": "not_started"}}),
        (ActionStatus.RECONCILIATION_REQUIRED, {}),
        (ActionStatus.REJECTED, {}),
        (ActionStatus.EXECUTED, {}),
        (ActionStatus.APPROVED, {"execution_attempt_id": "attempt-1"}),
        (ActionStatus.APPROVED, {"dry_run_result": {"ok": True}}),
    ],
)
def test_ineligible_states_are_refused_without_creating(status, fields):
    store = InMemoryActionStore()
    service = make_service(store)
    source = seed_legacy(store, status=status, **fields)
    with pytest.raises(InvalidActionTransition):
        service.create_replacement(source.id, OWNER, {"tags": {"owner": "finops"}})
    assert len(store.list_proposals(OWNER["user_id"])) == 1


def test_valid_source_cannot_be_replaced():
    store = InMemoryActionStore()
    service = make_service(store)
    valid = service.create_proposal(
        ActionProposalCreate(
            type="set_tag",
            target_resource_id=TARGET,
            proposed={"tags": {"owner": "finops"}},
            estimated_savings={"monthly_usd": 0, "provenance": {"source": "governance"}},
            monthly_impact_usd=0,
        ),
        OWNER,
    )
    with pytest.raises(InvalidActionTransition):
        service.create_replacement(valid.id, OWNER, {"tags": {"owner": "x"}})


@pytest.mark.parametrize(
    "proposed",
    [
        {},
        {"tags": {}},
        {"tags": {"owner": "<team>"}},
        {"tags": {"owner": 5}},
        {"tags": ["owner"]},
        {"tags": {"Owner": "a", "owner": "b"}},
        {"description": LEGACY_DESCRIPTION},
    ],
)
def test_malformed_replacement_values_are_rejected(proposed):
    store = InMemoryActionStore()
    service = make_service(store)
    source = seed_legacy(store)
    with pytest.raises(InvalidActionPayload):
        service.create_replacement(source.id, OWNER, proposed)
    assert len(store.list_proposals(OWNER["user_id"])) == 1


def test_reserved_looking_tag_names_are_preserved():
    store = InMemoryActionStore()
    service = make_service(store)
    source = seed_legacy(store)
    tags = {"__proto__": "a", "constructor": "b"}
    replacement = service.create_replacement(source.id, OWNER, {"tags": tags})
    assert replacement.proposed == {"tags": tags}


def test_other_owner_cannot_see_or_replace():
    store = InMemoryActionStore()
    service = make_service(store)
    source = seed_legacy(store)
    with pytest.raises(ActionNotFound):
        service.create_replacement(source.id, OTHER, {"tags": {"owner": "finops"}})
    assert store.list_proposals(OTHER["user_id"]) == []


def test_json_store_create_if_absent_persists_once(tmp_path):
    path = tmp_path / "actions.json"
    store = JsonActionStore(path)
    service = make_service(store)
    source = seed_legacy(store)
    replacement = service.create_replacement(source.id, OWNER, {"tags": {"owner": "finops"}})
    reloaded = JsonActionStore(path)
    assert reloaded.get_proposal(replacement.id, OWNER["user_id"])["supersedes"] == source.id
    assert reloaded.create_proposal_if_absent(
        ActionProposal.model_validate(reloaded.get_proposal(replacement.id, OWNER["user_id"]))
    ) is False


class _Conflict(Exception):
    status_code = 409


class _Boom(Exception):
    status_code = 503


class _FakeContainer:
    def __init__(self, error=None):
        self.error = error
        self.created = []

    def create_item(self, body):
        if self.error:
            raise self.error
        self.created.append(body)


def _cosmos_store(container):
    store = CosmosActionStore.__new__(CosmosActionStore)
    store._ledger_container = container
    store._document = lambda document, kind: {**document, "kind": kind}
    return store


def test_cosmos_create_if_absent_maps_conflict_and_propagates_other_errors():
    proposal = ActionProposal(
        type="set_tag",
        target_resource_id=TARGET,
        proposed={"tags": {"owner": "finops"}},
        estimated_savings={"monthly_usd": 0, "provenance": {"source": "test"}},
        monthly_impact_usd=0,
        owner_id="owner-1",
        created_by="admin",
    )
    ok = _FakeContainer()
    assert _cosmos_store(ok).create_proposal_if_absent(proposal) is True
    assert "payload_issue" not in ok.created[0]
    assert _cosmos_store(_FakeContainer(_Conflict())).create_proposal_if_absent(proposal) is False
    with pytest.raises(_Boom):
        _cosmos_store(_FakeContainer(_Boom())).create_proposal_if_absent(proposal)


@pytest.fixture
def route_env(enabled_finops_features):
    store = InMemoryActionStore()
    service = make_service(store)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: OWNER
    app.dependency_overrides[get_action_service] = lambda: service
    with TestClient(app) as client:
        yield client, store, app


def test_routes_expose_issue_and_create_replacement(route_env):
    client, store, _ = route_env
    source = seed_legacy(store)

    listed = client.get("/api/actions/proposals").json()["proposals"]
    assert listed[0]["payload_issue"]
    assert listed[0]["superseded_by"] is None

    execute = client.post(f"/api/actions/proposals/{source.id}/execute")
    assert execute.status_code == 422
    assert execute.json()["detail"]["code"] == "invalid_action_payload"

    bad = client.post(
        f"/api/actions/proposals/{source.id}/replacement", json={"proposed": {"tags": {}}}
    )
    assert bad.status_code == 422
    assert bad.json()["detail"]["code"] == "invalid_action_payload"

    created = client.post(
        f"/api/actions/proposals/{source.id}/replacement",
        json={"proposed": {"tags": {"owner": "finops"}}},
    )
    assert created.status_code == 201
    body = created.json()
    assert body["status"] == "proposed"
    assert body["supersedes"] == source.id
    assert body["approvals"] == []

    again = client.post(
        f"/api/actions/proposals/{source.id}/replacement",
        json={"proposed": {"tags": {"owner": "finops"}}},
    )
    assert again.status_code == 409
    assert again.json()["detail"] == {
        "code": "replacement_exists",
        "message": again.json()["detail"]["message"],
        "replacement_id": body["id"],
    }

    shown = client.get(f"/api/actions/proposals/{source.id}").json()
    assert shown["status"] == "approved"
    assert shown["superseded_by"] == body["id"]


def test_route_hides_other_owner_records(route_env):
    client, store, app = route_env
    source = seed_legacy(store)
    app.dependency_overrides[get_current_user] = lambda: OTHER
    response = client.post(
        f"/api/actions/proposals/{source.id}/replacement",
        json={"proposed": {"tags": {"owner": "finops"}}},
    )
    assert response.status_code == 404
