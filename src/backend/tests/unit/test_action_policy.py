from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services.policy import evaluate, load_policy


RESOURCE_ID = (
    "/subscriptions/12345678-1234-1234-1234-123456789012/"
    "resourceGroups/rg-finops/providers/Microsoft.Compute/virtualMachines/vm1"
)
USER = {"user_id": "u1", "role": "analyst"}


def action(**updates):
    value = {
        "type": "vm_resize",
        "target_resource_id": RESOURCE_ID,
        "current": {"tags": {}},
        "proposed": {"hardware_profile": {"vm_size": "Standard_B2s"}},
        "environment": "development",
        "monthly_impact_usd": 200,
    }
    value.update(updates)
    return value


def test_default_policy_requires_approval_for_allowed_action():
    decision = evaluate(action(), USER)
    assert decision.outcome == "require_approval"
    assert decision.approvals_required == 1


def test_policy_denies_disallowed_scope_and_environment():
    rules = load_policy()
    rules["scopes"]["resource_groups"] = ["approved-*"]
    decision = evaluate(
        action(environment="sandbox"),
        USER,
        policy=rules,
    )
    assert decision.outcome == "deny"
    assert any("outside allowed scopes" in reason for reason in decision.reasons)
    assert any("excluded" in reason for reason in decision.reasons)


def test_policy_requires_two_prod_approvers_and_required_tags():
    decision = evaluate(
        action(
            environment="prod",
            current={"tags": {"Owner": "FinOps"}},
            requested_at=datetime(2026, 10, 5, 10, tzinfo=timezone.utc).isoformat(),
        ),
        USER,
    )
    assert decision.outcome == "deny"
    assert decision.approvals_required == 0
    assert any("CostCenter" in reason for reason in decision.reasons)

    decision = evaluate(
        action(
            environment="prod",
            current={"tags": {"Owner": "FinOps", "CostCenter": "123"}},
            requested_at=datetime(2026, 10, 5, 10, tzinfo=timezone.utc).isoformat(),
        ),
        USER,
    )
    assert decision.outcome == "require_approval"
    assert decision.approvals_required == 2


def test_policy_denies_prod_changes_outside_change_window():
    decision = evaluate(
        action(
            environment="prod",
            current={"tags": {"Owner": "FinOps", "CostCenter": "123"}},
            requested_at=datetime(2026, 10, 4, 10, tzinfo=timezone.utc).isoformat(),
        ),
        USER,
    )
    assert decision.outcome == "deny"
    assert any("outside the prod change window" in reason for reason in decision.reasons)


def test_policy_checks_resulting_tags_for_tag_updates():
    decision = evaluate(
        action(
            type="set_tag",
            environment="prod",
            current={"tags": {"Owner": "FinOps", "CostCenter": "123"}},
            proposed={"tags": {"Owner": "FinOps"}},
            requested_at=datetime(2026, 10, 5, 10, tzinfo=timezone.utc).isoformat(),
        ),
        USER,
    )
    assert decision.outcome == "deny"
    assert any("CostCenter" in reason for reason in decision.reasons)


def test_policy_enforces_approver_role_monthly_impact_cap():
    decision = evaluate(action(monthly_impact_usd=5001), USER)
    assert decision.outcome == "deny"
    assert any("exceeds the analyst limit" in reason for reason in decision.reasons)
