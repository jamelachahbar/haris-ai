from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[2]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services.actions.executor import (
    ActionExecutor,
    ActionExecutorError,
    AzureActionExecutor,
    DemoActionExecutor,
    execution_failure_from_exception,
)
from services.actions.models import (
    ActionExecutionFailure,
    ActionProposal,
    ActionProposalCreate,
    ActionStatus,
    ActionType,
)
from services.actions.service import (
    ActionExecutionFailed,
    ActionNotFound,
    ActionService,
    ExecutionDisabled,
    InvalidActionTransition,
    PolicyDenied,
)
from services.actions.store import InMemoryActionStore, JsonActionStore
from services.policy import Decision, evaluate
from services.savings_ledger import SavingsLedgerEntry, verify_savings


RESOURCE_ID = (
    "/subscriptions/12345678-1234-1234-1234-123456789012/"
    "resourceGroups/rg-finops/providers/Microsoft.Compute/virtualMachines/vm1"
)
USER = {
    "user_id": "user-1",
    "username": "alex",
    "role": "analyst",
    "tenant_id": "tenant-1",
}


def proposal_input(**updates):
    data = {
        "type": "vm_resize",
        "target_resource_id": RESOURCE_ID,
        "current": {"vm_size": "Standard_D4s_v5", "tags": {}},
        "proposed": {"vm_size": "Standard_B2s"},
        "estimated_savings": {
            "monthly_usd": 100,
            "provenance": {"method": "price_diff", "source": "cost data"},
        },
        "monthly_impact_usd": 100,
        "environment": "development",
    }
    data.update(updates)
    return ActionProposalCreate.model_validate(data)


def two_approval_policy(action, user):
    return Decision("require_approval", ["Two approvers required."], 2)


def test_execution_disabled_by_default(monkeypatch):
    monkeypatch.delenv("HARIS_ACTIONS_ARG_ENABLED", raising=False)
    monkeypatch.delenv("HARIS_DEMO_MODE", raising=False)
    monkeypatch.delenv("HARIS_ACTIONS_EXECUTE", raising=False)
    store = InMemoryActionStore()
    service = ActionService(store=store, executor_factory=ActionExecutor)
    created = service.create_proposal(proposal_input(), USER)
    assert created.status == ActionStatus.PROPOSED
    assert created.idempotency_key
    approved = service.approve(created.id, USER)
    assert approved.status == ActionStatus.APPROVED
    with pytest.raises(ExecutionDisabled):
        service.execute(created.id, USER)
    assert service.get_proposal(created.id, USER).status == ActionStatus.APPROVED


def test_action_lifecycle_uses_policy_approval_quorum():
    service = ActionService(
        store=InMemoryActionStore(),
        policy_evaluator=two_approval_policy,
        executor_factory=DemoActionExecutor,
        savings_verifier=lambda proposal, store, **kwargs: verify_savings(
            proposal, store, demo_mode=True, now=proposal.executed_at + timedelta(days=7), **kwargs
        ),
    )
    created = service.create_proposal(proposal_input(), USER)
    with pytest.raises(InvalidActionTransition, match="proposal creator"):
        service.approve(created.id, USER)
    first_approver = {
        "user_id": "user-2",
        "username": "sam",
        "role": "analyst",
        "tenant_id": "tenant-1",
    }
    assert service.approve(created.id, first_approver).status == ActionStatus.PROPOSED
    approved = service.approve(
        created.id,
        {
            "user_id": "user-3",
            "username": "jamie",
            "role": "analyst",
            "tenant_id": "tenant-1",
        },
    )
    assert approved.status == ActionStatus.APPROVED

    executed = service.execute(created.id, USER)
    assert executed.status == ActionStatus.EXECUTED
    assert executed.execution_result["simulated"] is True
    assert "Demo execution" in executed.rollback_notes

    assert service.ledger_summary(USER)["estimated_monthly_savings_usd"] == 100.0
    assert service.ledger_summary(USER)["realized_monthly_savings_usd"] == 0.0

    verified = service.verify(created.id, USER, window_days=7)
    assert verified.status == ActionStatus.VERIFIED
    ledger = service.list_ledger(USER)
    assert len(ledger) == 1
    assert ledger[0]["realized_monthly_savings_usd"] == 80
    summary = service.ledger_summary(USER)
    assert {key: summary[key] for key in ('estimated_monthly_savings_usd', 'realized_monthly_savings_usd', 'proposal_count', 'verified_action_count')} == {
        "estimated_monthly_savings_usd": 100.0,
        "realized_monthly_savings_usd": 0.0,
        "proposal_count": 1,
        "verified_action_count": 1,
    }


class FakeHttpResponseError(Exception):
    def __init__(self, status_code, code, request_id):
        super().__init__("sensitive provider response")
        self.status_code = status_code
        self.error = type("ProviderError", (), {"code": code})()
        self.response = type(
            "ProviderResponse",
            (),
            {"headers": {"x-ms-request-id": request_id}},
        )()


class RejectedExecutor(DemoActionExecutor):
    calls = 0

    def execute(self, proposal, idempotency_key):
        type(self).calls += 1
        exc = FakeHttpResponseError(403, "AuthorizationFailed", "provider-request-1")
        raise ActionExecutorError(
            execution_failure_from_exception(
                exc,
                stage="submit",
                operation_submitted=True,
                definite_rejection=True,
            )
        )


class UnknownOutcomeExecutor(DemoActionExecutor):
    calls = 0

    def execute(self, proposal, idempotency_key):
        type(self).calls += 1
        exc = TimeoutError("provider polling timed out")
        raise ActionExecutorError(
            execution_failure_from_exception(
                exc, stage="await_result", operation_submitted=True
            )
        )


class LiveLikeExecutor(ActionExecutor):
    enabled = True
    calls = 0

    def execute(self, proposal, idempotency_key):
        type(self).calls += 1
        return {"resource_id": proposal.target_resource_id}


def test_provider_rejection_records_actionable_failure_without_sensitive_message():
    RejectedExecutor.calls = 0
    store = InMemoryActionStore()
    service = ActionService(store=store, executor_factory=RejectedExecutor)
    created = service.create_proposal(proposal_input(), USER)
    service.approve(created.id, USER)

    with pytest.raises(ActionExecutionFailed) as caught:
        service.execute(created.id, USER)

    failure = caught.value.failure
    saved = service.get_proposal(created.id, USER)
    assert failure.code == "azure_authorization_failed"
    assert failure.provider_status_code == 403
    assert failure.provider_error_code == "AuthorizationFailed"
    assert failure.provider_request_id == "provider-request-1"
    assert "sensitive provider response" not in failure.message
    assert saved.status == ActionStatus.FAILED
    assert saved.execution_failure == failure
    assert saved.dry_run_result["mode"] == "demo"
    assert RejectedExecutor.calls == 1


def test_obo_authorization_no_blocks_before_execution_claim():
    class DeniedUserAuthorizationExecutor(AzureActionExecutor):
        def for_user(self, user):
            self.execution_identity = "obo"
            return self

        def user_authorization(self, proposal):
            return {
                "status": "no",
                "action": "Microsoft.Resources/tags/write",
                "scope": proposal.target_resource_id,
                "message": "Returned permissions do not allow this action.",
            }

        def execute(self, proposal, idempotency_key):
            pytest.fail("Execution must not start when user authorization is denied")

    store = InMemoryActionStore()
    service = ActionService(store=store, executor_factory=DeniedUserAuthorizationExecutor)
    created = service.create_proposal(
        proposal_input(type="set_tag", proposed={"tags": {"owner": "finops"}}),
        USER,
    )
    service.approve(created.id, USER)

    with pytest.raises(ActionExecutionFailed) as caught:
        service.execute(created.id, USER)

    saved = service.get_proposal(created.id, USER)
    assert saved.status == ActionStatus.APPROVED
    assert saved.execution_attempt_id is None
    assert caught.value.failure.code == "user_lacks_write_on_scope"
    assert caught.value.failure.stage == "authorize"
    assert caught.value.failure.operation_outcome == "not_started"
    assert caught.value.failure.missing_action == "Microsoft.Resources/tags/write"
    assert "execution_blocked" in [
        item["event_type"] for item in store.list_audit(USER["user_id"])
    ]


def test_preflight_does_not_change_failed_proposal_or_execution_failure():
    class ReadOnlyExecutor(ActionExecutor):
        def preflight(self, proposal):
            return {"mode": "read_only_preflight", "action_id": proposal.id}

    store = InMemoryActionStore()
    failed = ActionProposal(
        type="vm_resize",
        target_resource_id=RESOURCE_ID,
        current={"vm_size": "Standard_D2s_v5"},
        proposed={"vm_size": "Standard_B2s_v2"},
        estimated_savings={"monthly_usd": 0, "provenance": {"source": "test"}},
        monthly_impact_usd=0,
        owner_id=USER["user_id"],
        created_by=USER["username"],
        status=ActionStatus.FAILED,
        execution_failure=ActionExecutionFailure(
            code="azure_authorization_failed",
            message="Azure denied the backend managed identity.",
            stage="submit",
            operation_outcome="rejected",
            retry_safe=False,
            provider_status_code=403,
            provider_error_code="AuthorizationFailed",
        ),
    )
    store.save_proposal(failed)
    service = ActionService(store=store, executor_factory=ReadOnlyExecutor)

    result = service.preflight(failed.id, USER)

    saved = service.get_proposal(failed.id, USER)
    assert result["mode"] == "read_only_preflight"
    assert result["action_id"] == failed.id
    assert result["user_authorization"]["status"] == "unknown"
    assert saved.status == ActionStatus.FAILED
    assert saved.execution_failure == failed.execution_failure
    assert saved.execution_attempt_id is None


def test_unknown_provider_outcome_requires_reconciliation_and_blocks_retry():
    UnknownOutcomeExecutor.calls = 0
    service = ActionService(
        store=InMemoryActionStore(), executor_factory=UnknownOutcomeExecutor
    )
    created = service.create_proposal(proposal_input(), USER)
    service.approve(created.id, USER)

    with pytest.raises(ActionExecutionFailed) as caught:
        service.execute(created.id, USER)
    assert caught.value.failure.operation_outcome == "unknown"
    saved = service.get_proposal(created.id, USER)
    assert saved.status == ActionStatus.RECONCILIATION_REQUIRED

    with pytest.raises(InvalidActionTransition):
        service.execute(created.id, USER)
    assert UnknownOutcomeExecutor.calls == 1


def test_completed_cloud_operation_with_save_failure_stays_non_retryable():
    class ResultPersistenceFailureStore(InMemoryActionStore):
        def save_proposal(self, proposal):
            if proposal.status == ActionStatus.EXECUTED:
                raise RuntimeError("database unavailable")
            super().save_proposal(proposal)

    store = ResultPersistenceFailureStore()
    service = ActionService(store=store, executor_factory=DemoActionExecutor)
    created = service.create_proposal(proposal_input(), USER)
    service.approve(created.id, USER)

    with pytest.raises(ActionExecutionFailed) as caught:
        service.execute(created.id, USER)

    failure = caught.value.failure
    assert failure.code == "execution_result_persistence_failed"
    assert failure.operation_outcome == "completed"
    assert failure.retry_safe is False
    assert service.get_proposal(created.id, USER).status == ActionStatus.EXECUTING
    assert "reconcile" in failure.message.lower()
    assert "execution_reconciliation_required" in [
        item["event_type"] for item in store.list_audit(USER["user_id"])
    ]

    with pytest.raises(InvalidActionTransition):
        service.execute(created.id, USER)


def test_json_store_refuses_live_execution_but_allows_approved_state(tmp_path):
    LiveLikeExecutor.calls = 0
    service = ActionService(
        store=JsonActionStore(tmp_path / "actions.json"),
        executor_factory=LiveLikeExecutor,
    )
    created = service.create_proposal(proposal_input(), USER)
    service.approve(created.id, USER)

    with pytest.raises(ExecutionDisabled, match="Cosmos actions backend"):
        service.execute(created.id, USER)

    assert service.get_proposal(created.id, USER).status == ActionStatus.APPROVED
    assert LiveLikeExecutor.calls == 0


def test_cross_tenant_approver_cannot_access_proposal():
    service = ActionService(
        store=InMemoryActionStore(),
        policy_evaluator=two_approval_policy,
    )
    created = service.create_proposal(proposal_input(), USER)
    with pytest.raises(ActionNotFound):
        service.approve(
            created.id,
            {
                "user_id": "user-2",
                "username": "sam",
                "role": "analyst",
                "tenant_id": "tenant-2",
            },
        )


def test_approval_queue_filters_by_tenant_policy_quorum_and_actor():
    from services.actions.models import Approval

    store = InMemoryActionStore()

    def queue_policy(action, user):
        if action.current.get("deny"):
            return Decision("deny", ["Blocked by current policy."], 2)
        return Decision("require_approval", ["Two approvers required."], 2)

    service = ActionService(store=store, policy_evaluator=queue_policy)
    current_user = {
        "user_id": "approver-1",
        "username": "sam",
        "role": "analyst",
        "tenant_id": "tenant-1",
    }

    def save_proposal(owner_id, tenant_id="tenant-1", **updates):
        data = {
            **proposal_input().model_dump(),
            "owner_id": owner_id,
            "tenant_id": tenant_id,
            "created_by": owner_id,
        }
        data.update(updates)
        proposal = ActionProposal.model_validate(data)
        store.save_proposal(proposal)
        return proposal

    owner_proposal = save_proposal(current_user["user_id"])
    eligible = save_proposal("requester-1")
    other_tenant = save_proposal("requester-2", tenant_id="tenant-2")
    already_approved = save_proposal("requester-3")
    already_approved.approvals = [
        Approval(user_id=current_user["user_id"], username=current_user["username"])
    ]
    store.save_proposal(already_approved)
    creator = save_proposal("requester-4")
    denied = save_proposal("requester-5", current={"deny": True})

    items = service.list_approval_proposals(current_user)

    assert len(items) == 2
    assert {item.id for item in items} == {eligible.id, creator.id}
    assert owner_proposal.id not in {item.id for item in items}
    assert other_tenant.id not in {item.id for item in items}
    assert already_approved.id not in {item.id for item in items}
    assert denied.id not in {item.id for item in items}
    assert all(item.approvals_required == 2 for item in items)
    assert store.list_audit("requester-1") == []
    assert store.get_proposal(eligible.id, eligible.owner_id)["approvals"] == []
    assert store.get_proposal(eligible.id, eligible.owner_id)["approvals_required"] == 1


def test_approval_queue_without_tenant_or_with_invalid_payload_returns_empty():
    store = InMemoryActionStore()
    service = ActionService(store=store, policy_evaluator=two_approval_policy)
    proposal = ActionProposal(
        **proposal_input(type="set_tag", proposed={"description": "invalid"}).model_dump(),
        owner_id="requester",
        tenant_id="tenant-1",
        created_by="alex",
    )
    store.save_proposal(proposal)

    assert service.list_approval_proposals({"user_id": "approver"}) == []
    assert service.list_approval_proposals(
        {"user_id": "approver", "tenant_id": "tenant-1"}
    ) == []


def test_policy_denial_is_audited_without_persisting_proposal():
    store = InMemoryActionStore()
    service = ActionService(store=store)
    blocked = proposal_input(environment="sandbox")
    with pytest.raises(PolicyDenied):
        service.create_proposal(blocked, USER)
    assert store.list_proposals(USER["user_id"]) == []
    events = store.list_audit(USER["user_id"])
    assert [event["event_type"] for event in events] == ["proposal_denied"]


def test_realized_savings_compares_before_and_after_periods():
    store = InMemoryActionStore()
    created_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    from services.actions.models import ActionProposal

    proposal = ActionProposal(
        **proposal_input().model_dump(),
        owner_id=USER["user_id"],
        created_by=USER["username"],
        executed_at=created_at,
    )
    calls = []

    def cost_reader(resource_id, start, end):
        calls.append((resource_id, start, end))
        return [100, 100] if start < created_at else [90, 90]

    entry = verify_savings(
        proposal,
        store,
        window_days=2,
        now=created_at + timedelta(days=6),
        cost_reader=cost_reader,
    )
    assert isinstance(entry, SavingsLedgerEntry)
    assert entry.realized_monthly_savings_usd == 300
    assert len(calls) == 2
    assert entry.before_end == created_at
    assert entry.after_start == created_at + timedelta(days=1)
    assert entry.after_end == created_at + timedelta(days=3)
    assert store.list_ledger(USER["user_id"])[0]["verification_method"] == (
        "azure_cost_management_resource_id"
    )


def test_same_resource_overlapping_resizes_are_not_attributed():
    from services.savings_ledger import attributed_entries, ledger_summary

    store = InMemoryActionStore()
    target = proposal_input().target_resource_id
    for action_id, resource, start, end in [
        ('first', target.upper(), '2026-01-01T00:00:00Z', '2026-01-16T00:00:00Z'),
        ('second', target.lower(), '2026-01-04T00:00:00Z', '2026-01-19T00:00:00Z'),
    ]:
        store.save_ledger({'id': f'ledger-{action_id}', 'owner_id': USER['user_id'], 'action_id': action_id,
            'target_resource_id': resource, 'before_start': start, 'after_end': end, 'verified_at': end,
            'verification_window_days': 7, 'realized_monthly_savings_usd': -28,
            'details': {'measurement_version': 2}})
    entries = attributed_entries(store, USER['user_id'])
    assert all(entry['attribution_status'] == 'conflict' for entry in entries)
    assert ledger_summary(store, USER['user_id'])['realized_monthly_savings_usd'] == 0
    assert len(store.list_ledger(USER['user_id'])) == 2
    assert attributed_entries(store, 'another-owner') == []


def test_nonoverlapping_measurements_remain_separate_and_legacy_is_provisional():
    from services.savings_ledger import attributed_entries

    store = InMemoryActionStore()
    target = proposal_input().target_resource_id
    for action_id, start, end, version in [('first', '2026-01-01', '2026-01-16', 2), ('second', '2026-02-01', '2026-02-16', 1)]:
        store.save_ledger({'id': action_id, 'owner_id': USER['user_id'], 'action_id': action_id,
            'target_resource_id': target, 'before_start': start, 'after_end': end, 'verified_at': end,
            'verification_window_days': 7, 'realized_monthly_savings_usd': 10, 'details': {'measurement_version': version}})
    assert {entry['attribution_status'] for entry in attributed_entries(store, USER['user_id'])} == {'attributed', 'provisional'}


def test_real_verification_waits_for_complete_after_window():
    from services.actions.models import ActionProposal

    executed_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    proposal = ActionProposal(
        **proposal_input().model_dump(),
        owner_id=USER["user_id"],
        created_by=USER["username"],
        executed_at=executed_at,
    )
    with pytest.raises(ValueError, match="has not elapsed"):
        verify_savings(
            proposal,
            InMemoryActionStore(),
            window_days=7,
            now=executed_at + timedelta(days=6),
            cost_reader=lambda *_: [1],
        )


def test_second_resize_inside_evidence_window_creates_attribution_conflict():
    from services.actions.models import ActionProposal
    from services.savings_ledger import attributed_entries

    store = InMemoryActionStore()
    first = ActionProposal(**proposal_input().model_dump(), id='first', owner_id=USER['user_id'],
        created_by=USER['username'], executed_at=datetime(2026, 1, 10, 12, tzinfo=timezone.utc))
    second = first.model_copy(update={'id': 'second', 'executed_at': datetime(2026, 1, 12, tzinfo=timezone.utc)})
    store.save_proposal(first)
    store.save_proposal(second)
    verify_savings(first, store, now=datetime(2026, 2, 1, tzinfo=timezone.utc), cost_reader=lambda *_: [10.0] * 7, demo_mode=False)
    entry = attributed_entries(store, USER['user_id'])[0]
    assert entry['attribution_status'] == 'conflict'
    assert entry['conflicting_action_ids'] == ['second']


@pytest.mark.parametrize('costs', [[], [10], [float('nan')] * 7, [-1.0] * 7])
def test_incomplete_or_invalid_observations_do_not_create_ledger_entries(costs):
    from services.actions.models import ActionProposal

    store = InMemoryActionStore()
    proposal = ActionProposal(**proposal_input().model_dump(), owner_id=USER['user_id'], created_by=USER['username'],
        executed_at=datetime(2026, 1, 1, 12, tzinfo=timezone.utc))
    with pytest.raises(ValueError, match='complete finite'):
        verify_savings(proposal, store, now=datetime(2026, 2, 1, tzinfo=timezone.utc), cost_reader=lambda *_: costs, demo_mode=False)
    assert store.list_ledger(USER['user_id']) == []


def test_same_name_in_distinct_subscription_is_not_a_conflict():
    from services.savings_ledger import attributed_entries

    store = InMemoryActionStore()
    for action_id, subscription in [('first', 'one'), ('second', 'two')]:
        store.save_ledger({'id': action_id, 'owner_id': USER['user_id'], 'action_id': action_id,
            'target_resource_id': f'/subscriptions/{subscription}/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm',
            'before_start': '2026-01-01', 'after_end': '2026-01-16', 'verified_at': '2026-02-01',
            'verification_window_days': 7, 'realized_monthly_savings_usd': 10, 'details': {'measurement_version': 2}})
    assert all(entry['attribution_status'] == 'attributed' for entry in attributed_entries(store, USER['user_id']))


def test_verification_is_idempotent_without_requerying_costs():
    from services.actions.models import ActionProposal

    store = InMemoryActionStore()
    proposal = ActionProposal(**proposal_input().model_dump(), owner_id=USER['user_id'], created_by=USER['username'],
        executed_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
    first = verify_savings(proposal, store, now=datetime(2026, 2, 1, tzinfo=timezone.utc), cost_reader=lambda *_: [10.0] * 7, demo_mode=False)
    def unexpected_read(*args):
        pytest.fail('Repeated verification must not overwrite evidence')
    second = verify_savings(proposal, store, now=datetime(2026, 3, 1, tzinfo=timezone.utc), cost_reader=unexpected_read, demo_mode=False)
    assert first == second
    assert len(store.list_ledger(USER['user_id'])) == 1


def test_resource_timeline_preserves_raw_evidence_and_unresolved_third_action():
    from copy import deepcopy

    store = InMemoryActionStore()
    service = ActionService(store=store)
    proposal = ActionProposal(
        **proposal_input().model_dump(), id="first", owner_id=USER["user_id"],
        tenant_id=USER["tenant_id"], created_by=USER["username"], status="verified",
        executed_at=datetime(2026, 1, 10, tzinfo=timezone.utc),
    )
    store.save_proposal(proposal)
    for action_id, target, amount in (("first", RESOURCE_ID.upper(), -9), ("second", RESOURCE_ID.lower(), -28)):
        store.save_ledger({
            "id": f"ledger-{action_id}", "owner_id": USER["user_id"], "action_id": action_id,
            "tenant_id": USER["tenant_id"], "target_resource_id": target,
            "verified_at": "invalid", "before_start": "2026-01-01T00:00:00Z",
            "after_end": "2026-01-20T00:00:00Z", "realized_monthly_savings_usd": amount,
            "conflicting_action_ids": ["b237f6d8fd9947a4916cc839f5a8c0cc"],
            "attribution_status": "conflict", "details": {"legacy": True},
        })
    before = deepcopy((store._proposals, store._ledger, store._audit))
    actions = service.resource_timeline(USER)
    page = service.resource_timeline(USER, cursor=actions.next_cursor)
    assert page.attribution == "not_evaluated"
    assert page.completeness == "page_only_not_resource_wide"
    group = page.resources[0]
    assert group.resource_key == RESOURCE_ID.lower()
    assert group.partial is True and group.incarnation == "unknown"
    assert group.display_resource_ids == [RESOURCE_ID.upper(), RESOURCE_ID.lower()]
    assert [entry.record["realized_monthly_savings_usd"] for entry in group.entries] == [-9, -28]
    assert all(entry.timestamp_state == "invalid" and entry.event_at is None for entry in group.entries)
    third = group.entries[0].conflicts[0]
    assert third.action_id == "b237f6d8fd9947a4916cc839f5a8c0cc"
    assert third.resolution == "unresolved" and third.reason == "missing_or_out_of_scope"
    assert before == (store._proposals, store._ledger, store._audit)


def test_resource_timeline_separates_invalid_ids_scopes_and_unknown_execution():
    store = InMemoryActionStore()
    service = ActionService(store=store)
    first = ActionProposal(
        **proposal_input().model_dump(), id="first", owner_id=USER["user_id"],
        tenant_id=USER["tenant_id"], created_by=USER["username"], status="failed",
    )
    for action_id, target in (
        ("first", RESOURCE_ID), ("case", RESOURCE_ID.upper()),
        ("subscription", RESOURCE_ID.replace("123456789012", "123456789013")),
        ("group", RESOURCE_ID.replace("rg-finops", "rg-other")),
        ("bad", "vm1"), ("bad-full", RESOURCE_ID.replace("12345678-1234-1234-1234-123456789012", "bad")),
    ):
        store.save_proposal(first.model_copy(update={"id": action_id, "target_resource_id": target}))
    store.save_proposal(first.model_copy(update={"id": "other-tenant", "tenant_id": "tenant-2"}))
    store.save_proposal(first.model_copy(update={"id": "other-owner", "owner_id": "other"}))
    page = service.resource_timeline(USER)
    assert len(page.resources) == 3
    assert len(page.invalid_resources) == 2
    assert page.returned_count == 6
    assert all(entry.execution_state == "unknown" and entry.event_at is None
               for group in page.resources for entry in group.entries)
    assert service.resource_timeline({**USER, "tenant_id": None}).returned_count == 0
    for user in ({"username": "alex", "tenant_id": "tenant-1"}, {**USER, "tenant_id": ""},
                 {**USER, "user_id": None}, {**USER, "user_id": " "},
                 {**USER, "user_id": 123}, {**USER, "tenant_id": 123}):
        with pytest.raises(PolicyDenied):
            service.resource_timeline(user)


def test_resource_timeline_validates_targets_by_action_type():
    store = InMemoryActionStore()
    base = ActionProposal(
        **proposal_input().model_dump(), id="base", owner_id=USER["user_id"],
        tenant_id=USER["tenant_id"], created_by=USER["username"],
    )
    subscription = "/subscriptions/12345678-1234-1234-1234-123456789012"
    resource_group = f"{subscription}/resourceGroups/rg-finops/providers"
    valid_tag_targets = [
        f"{resource_group}/Microsoft.ApiManagement/service/apim-prod",
        f"{resource_group}/Microsoft.App/containerApps/orders-api",
        f"{resource_group}/Microsoft.Cdn/profiles/edge-profile",
        f"{resource_group}/Microsoft.Compute/disks/data-disk-01",
        f"{resource_group}/Microsoft.RedHatOpenShift/openShiftClusters/aro-prod",
        f"{resource_group}/Microsoft.Network/virtualNetworks/vnet/subnets/backend",
    ]
    valid_disk_names = ["a", f"a{'-' * 78}_"]
    invalid_disk_names = {
        "disk-invalid-star": "data*disk",
        "disk-leading-hyphen": "-data-disk",
        "disk-trailing-hyphen": "data-disk-",
        "disk-too-long": "a" * 81,
    }
    proposals = [
        *(
            base.model_copy(update={
                "id": f"tag-{index}", "type": ActionType.SET_TAG,
                "target_resource_id": target,
            })
            for index, target in enumerate(valid_tag_targets)
        ),
        base.model_copy(update={
            "id": "disk-valid", "type": ActionType.DELETE_UNATTACHED_DISK,
            "target_resource_id": f"{resource_group}/Microsoft.Compute/disks/data-disk-01",
        }),
        *(
            base.model_copy(update={
                "id": f"disk-valid-boundary-{index}",
                "type": ActionType.DELETE_UNATTACHED_DISK,
                "target_resource_id":
                    f"{resource_group}/Microsoft.Compute/disks/{name}",
            })
            for index, name in enumerate(valid_disk_names)
        ),
        *(
            base.model_copy(update={
                "id": proposal_id, "type": ActionType.DELETE_UNATTACHED_DISK,
                "target_resource_id":
                    f"{resource_group}/Microsoft.Compute/disks/{name}",
            })
            for proposal_id, name in invalid_disk_names.items()
        ),
        base.model_copy(update={
            "id": "vm-deallocate-valid", "type": ActionType.VM_DEALLOCATE,
        }),
        base.model_copy(update={
            "id": "ri-valid", "type": ActionType.BUY_RESERVATION,
            "target_resource_id": subscription,
        }),
        base.model_copy(update={
            "id": "tag-bare", "type": ActionType.SET_TAG,
            "target_resource_id": "apim-prod",
        }),
        base.model_copy(update={
            "id": "tag-malformed", "type": ActionType.SET_TAG,
            "target_resource_id": f"{resource_group}/Microsoft.App/containerApps",
        }),
        base.model_copy(update={
            "id": "disk-vm", "type": ActionType.DELETE_UNATTACHED_DISK,
        }),
        base.model_copy(update={
            "id": "vm-resize-disk", "target_resource_id":
                f"{resource_group}/Microsoft.Compute/disks/data-disk-01",
        }),
        base.model_copy(update={
            "id": "vm-deallocate-disk", "type": ActionType.VM_DEALLOCATE,
            "target_resource_id": f"{resource_group}/Microsoft.Compute/disks/data-disk-01",
        }),
        base.model_copy(update={
            "id": "ri-vm", "type": ActionType.BUY_RESERVATION,
        }),
    ]
    for proposal in proposals:
        store.save_proposal(proposal)

    page = ActionService(store=store).resource_timeline(USER)
    grouped_ids = {
        entry.record["id"] for group in page.resources for entry in group.entries
    }
    assert grouped_ids == {
        *(f"tag-{index}" for index in range(len(valid_tag_targets))),
        *(f"disk-valid-boundary-{index}"
          for index in range(len(valid_disk_names))),
        "disk-valid", "vm-deallocate-valid", "ri-valid",
    }
    invalid = {
        item.entry.record["id"]: item.reason for item in page.invalid_resources
    }
    assert invalid == {
        "tag-bare": "invalid_full_azure_resource_arm_id",
        "tag-malformed": "invalid_full_azure_resource_arm_id",
        "disk-vm": "invalid_full_disk_arm_id",
        **{proposal_id: "invalid_full_disk_arm_id"
           for proposal_id in invalid_disk_names},
        "vm-resize-disk": "invalid_full_vm_arm_id",
        "vm-deallocate-disk": "invalid_full_vm_arm_id",
        "ri-vm": "invalid_subscription_scope",
    }


@pytest.mark.parametrize("value,state", [(None, "missing"), ("nonsense", "invalid"),
    ("2026-01-01", "invalid"), ("2026-01-01T12:00:00", "invalid"),
    ("2026-01-01T12:00:00+02:00", "known")])
def test_resource_timeline_never_invents_execution_timestamps(value, state):
    store = InMemoryActionStore()
    proposal = ActionProposal(**proposal_input().model_dump(), id="unknown",
        owner_id=USER["user_id"], tenant_id=USER["tenant_id"], created_by="alex", status="executing")
    store.save_proposal(proposal)
    store._proposals[(USER["user_id"], proposal.id)]["executed_at"] = value
    entry = ActionService(store=store).resource_timeline(USER).resources[0].entries[0]
    assert entry.timestamp_state == state
    assert entry.execution_state == "unknown"
    assert entry.record["executed_at"] == value
    if state != "known":
        assert entry.event_at is None
    else:
        assert entry.event_at == datetime(2026, 1, 1, 10, tzinfo=timezone.utc)


def test_resource_timeline_reference_resolution_is_not_attribution_resolution():
    store = InMemoryActionStore()
    first = ActionProposal(**proposal_input().model_dump(), id="available",
        owner_id=USER["user_id"], tenant_id=USER["tenant_id"], created_by="alex",
        status="executed", executed_at=datetime(2026, 1, 10, tzinfo=timezone.utc))
    for proposal in (
        first,
        first.model_copy(update={"id": "unknown", "status": ActionStatus.RECONCILIATION_REQUIRED, "executed_at": None}),
        first.model_copy(update={"id": "elsewhere", "target_resource_id": RESOURCE_ID + "2"}),
        first.model_copy(update={"id": "foreign", "tenant_id": "other-tenant", "current": {"secret": "hidden"}}),
        first.model_copy(update={"id": "other-owner", "owner_id": "other", "current": {"secret": "hidden"}}),
    ):
        store.save_proposal(proposal)
    store.save_ledger({"id": "ledger-one", "owner_id": USER["user_id"], "tenant_id": USER["tenant_id"],
        "target_resource_id": RESOURCE_ID, "action_id": "available", "verified_at": None,
        "conflicting_action_ids": ["available", "unknown", "elsewhere", "foreign", "other-owner", "missing"]})
    service = ActionService(store=store)
    page = service.resource_timeline(USER, cursor=service.resource_timeline(USER).next_cursor)
    entry = page.resources[0].entries[0]
    refs = {ref.action_id: (ref.resolution, ref.reason) for ref in entry.conflicts}
    assert refs == {"available": ("available", None), "unknown": ("unresolved", "unknown_execution"),
        "elsewhere": ("unresolved", "resource_identity_mismatch"),
        "foreign": ("unresolved", "missing_or_out_of_scope"),
        "other-owner": ("unresolved", "missing_or_out_of_scope"),
        "missing": ("unresolved", "missing_or_out_of_scope")}
    assert "hidden" not in page.model_dump_json()
    assert page.attribution == "not_evaluated"


def test_resource_timeline_pages_all_501_actions_and_legacy_measurements():
    store = InMemoryActionStore()
    proposal = ActionProposal(**proposal_input().model_dump(), owner_id=USER["user_id"],
        tenant_id=USER["tenant_id"], created_by="alex", status="executed")
    for index in range(501):
        action_id = f"action-{index:04}"
        store.save_proposal(proposal.model_copy(update={"id": action_id}))
        store.save_ledger({"id": f"ledger-{index:04}", "owner_id": USER["user_id"],
            "action_id": action_id, "target_resource_id": RESOURCE_ID, "verified_at": "unknown",
            "realized_monthly_savings_usd": -index})
    service = ActionService(store=store)
    legacy_entries = service.list_ledger(USER)
    legacy_summary = service.ledger_summary(USER)
    assert legacy_summary['summary_complete'] is False
    assert legacy_summary['summary_record_limit_per_type'] == 500
    assert legacy_summary['proposal_count'] == 500
    assert legacy_summary['verified_action_count'] == 500
    seen = set()
    cursor = None
    while True:
        page = service.resource_timeline(USER, page_size=97, cursor=cursor)
        assert page.scanned_count <= 97
        assert all(group.partial and group.incarnation == "unknown" for group in page.resources)
        for group in page.resources:
            for entry in group.entries:
                identity = (entry.kind, entry.record["id"])
                assert identity not in seen
                seen.add(identity)
        cursor = page.next_cursor
        if cursor is None:
            break
    assert len(seen) == 1002
    assert len([kind for kind, _ in seen if kind == "ledger"]) == 501
    assert service.list_ledger(USER) == legacy_entries
    assert service.ledger_summary(USER) == legacy_summary


def test_ledger_summary_marks_exact_record_limit_incomplete():
    from types import SimpleNamespace
    from services.savings_ledger import ledger_summary

    proposals = [
        {
            "id": f"action-{index:03}", "status": "proposed", "type": "vm_resize",
            "target_resource_id": f"resource-{index:03}",
            "proposed": {"vm_size": "Standard_D4s_v5"},
            "estimated_savings": {"monthly_usd": 10},
        }
        for index in range(500)
    ]
    store = SimpleNamespace(
        list_proposals=lambda owner_id, limit: proposals[:limit],
        list_ledger=lambda owner_id, limit: [],
    )

    summary = ledger_summary(store, USER["user_id"])

    assert summary["summary_complete"] is False
    assert summary["summary_record_limit_per_type"] == 500


@pytest.mark.parametrize('currency, resource_suffix, dates, message', [
    ('EUR', '', [20260101, 20260102], 'USD'),
    ('USD', '-other', [20260101, 20260102], 'identity'),
    ('USD', '', [20260101], 'Incomplete'),
])
def test_cost_adapter_rejects_currency_identity_and_completeness_gaps(monkeypatch, currency, resource_suffix, dates, message):
    import sys
    from types import ModuleType, SimpleNamespace
    from services.savings_ledger import _azure_daily_costs

    models = ModuleType('azure.mgmt.costmanagement.models')
    for name in ['QueryAggregation', 'QueryComparisonExpression', 'QueryDataset', 'QueryDefinition', 'QueryFilter', 'QueryGrouping', 'QueryTimePeriod']:
        setattr(models, name, lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setitem(sys.modules, 'azure.mgmt.costmanagement.models', models)
    target = proposal_input().target_resource_id
    response = {'columns': [{'name': name} for name in ['PreTaxCost', 'UsageDate', 'Currency', 'ResourceId']],
        'rows': [[10, date, currency, target + resource_suffix] for date in dates]}
    def query(scope, definition):
        assert definition.time_period.to == datetime(2026, 1, 3, tzinfo=timezone.utc) - timedelta(microseconds=1)
        return SimpleNamespace(as_dict=lambda: response)
    clients = ModuleType('utils.cached_clients')
    clients.get_cost_management_client = lambda: SimpleNamespace(query=SimpleNamespace(usage=query))
    monkeypatch.setitem(sys.modules, 'utils.cached_clients', clients)
    with pytest.raises(ValueError, match=message):
        _azure_daily_costs(target, datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 1, 3, tzinfo=timezone.utc))


def test_json_store_persists_proposal_ledger_and_append_only_audit(tmp_path):
    from services.actions.models import ActionAuditEvent

    store = JsonActionStore(tmp_path / "actions.json")
    service = ActionService(store=store)
    proposal = service.create_proposal(proposal_input(), USER)
    store.append_audit(
        ActionAuditEvent(
            owner_id=USER["user_id"],
            action_id=proposal.id,
            event_type="test_event",
            actor_id=USER["user_id"],
            actor_name=USER["username"],
        )
    )
    reloaded = JsonActionStore(tmp_path / "actions.json")
    assert reloaded.get_proposal(proposal.id, USER["user_id"])["id"] == proposal.id
    assert [item["event_type"] for item in reloaded.list_audit(USER["user_id"])] == [
        "test_event",
        "proposal_created",
    ]


def test_policy_accepts_subscription_scoped_reservation_recommendation():
    decision = evaluate(
        {
            "type": "buy_reservation",
            "target_resource_id": "/subscriptions/12345678-1234-1234-1234-123456789012",
            "monthly_impact_usd": 100,
            "environment": "development",
        },
        USER,
    )
    assert decision.outcome == "require_approval"


def test_approval_withdrawal_recomputes_quorum_and_audits_actor():
    store = InMemoryActionStore()
    service = ActionService(store=store, policy_evaluator=two_approval_policy)
    created = service.create_proposal(proposal_input(), USER)
    first = {"user_id": "approver-1", "username": "one", "tenant_id": "tenant-1"}
    second = {"user_id": "approver-2", "username": "two", "tenant_id": "tenant-1"}
    service.approve(created.id, first)
    assert service.approve(created.id, second).status == ActionStatus.APPROVED

    withdrawn = service.withdraw_approval(created.id, second)
    assert withdrawn.status == ActionStatus.PROPOSED
    assert [item.user_id for item in withdrawn.approvals] == ["approver-1"]
    assert withdrawn.approval_withdrawals[-1].user_id == "approver-2"
    event = next(item for item in store.list_audit(USER["user_id"])
                 if item["event_type"] == "approval_withdrawn")
    assert event["actor_id"] == "approver-2"
    assert event["details"]["resulting_status"] == "proposed"


def test_existing_approved_reservation_without_lifecycle_field_can_complete_handoff():
    store = InMemoryActionStore()
    service = ActionService(store=store)
    proposal = ActionProposal(
        **proposal_input(
            type="buy_reservation",
            target_resource_id="/subscriptions/12345678-1234-1234-1234-123456789012",
            current={}, proposed={"sku": "Standard_D4s_v5"},
        ).model_dump(),
        owner_id=USER["user_id"], tenant_id=USER["tenant_id"],
        created_by=USER["username"], status=ActionStatus.APPROVED,
    )
    store.save_proposal(proposal)
    store._proposals[(proposal.owner_id, proposal.id)].pop("lifecycle_kind")

    completed = service.complete_reservation_handoff(proposal.id, USER)
    assert completed.status == ActionStatus.HANDOFF_COMPLETED
    assert completed.lifecycle_kind == "external_recommendation"
    assert completed.executed_at is None
    assert store.list_audit(USER["user_id"])[0]["event_type"] == "reservation_handoff_completed"