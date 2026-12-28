"""
Agent-callable tool for proposing cost-optimization actions.

This tool NEVER executes anything — it only creates an ``ActionProposal``
via ``services.actions.service.ActionService.create_proposal()``, which runs
policy evaluation (auto-approve / require-approval / deny) and persists the
proposal for human review in the Action Center UI. Execution is a separate,
explicitly human-approved step (`POST /api/actions/proposals/{id}/execute`).
"""

import logging

logger = logging.getLogger(__name__)


def propose_action(
    action_type: str,
    target_resource_id: str,
    monthly_impact_usd: float,
    estimated_savings_monthly_usd: float,
    savings_source: str,
    current_state: str = "",
    proposed_state: str = "",
    environment: str = "development",
    risk_level: str = "medium",
    proposed_tags: dict[str, str] | None = None,
    proposed_vm_size: str = "",
) -> str:
    """Propose a cost-optimization action for human review (never executes it).

    Use this when you've identified a concrete, actionable opportunity to cut
    cost (e.g. resize/deallocate an idle VM, delete an unattached disk, tag a
    resource, buy a reservation) and want to create a reviewable action-center
    proposal. The proposal is evaluated by policy and surfaced in the Action
    Center UI for a human to approve/reject; it is NEVER auto-executed by this
    tool.

    Args:
        action_type: One of: vm_resize, vm_deallocate, delete_unattached_disk,
            set_tag, buy_reservation.
        target_resource_id: Full Azure resource ID the action applies to.
        monthly_impact_usd: Estimated monthly cost of the resource today (>= 0).
        estimated_savings_monthly_usd: Estimated monthly savings if the action
            is executed (>= 0).
        savings_source: Short description of how the savings estimate was
            derived (e.g. "7-day avg CPU < 5% -> downsize Standard_D4s_v5 to
            Standard_D2s_v5, ARM retail price diff"). Required, cannot be empty.
        current_state: Short description of the resource's current config
            (e.g. "Standard_D4s_v5, running").
        proposed_state: Short description of the proposed config
            (e.g. "Standard_D2s_v5").
        environment: Deployment environment label (default "development").
        risk_level: One of: low, medium, high, critical (default "medium").
        proposed_tags: REQUIRED for set_tag. Tag names mapped to string values
            to merge onto the resource (e.g. {"cost-center": "finops"}).
            Existing unrelated tags are preserved. Use only values the user
            stated or confirmed; never placeholders such as "<team>". If a
            value is unknown, ask the user instead of proposing.
        proposed_vm_size: REQUIRED for vm_resize. Target VM size
            (e.g. "Standard_D2s_v5").

    Returns:
        A status message with the created proposal id and policy outcome
        (auto_approve / require_approval / deny), or an error message.
    """
    from services.feature_policy import feature_enabled
    from services.owner_context import current_identity_tenant_id, current_owner_id, has_current_owner_context

    if not has_current_owner_context() or not feature_enabled("action_center", current_owner_id(), current_identity_tenant_id()):
        return "Action Center is unavailable. No proposal was created."

    from services.actions.models import ActionProposalCreate, ActionType, RiskLevel, SavingsEstimate
    from services.actions.service import (
        ActionServiceError,
        InvalidActionPayload,
        PolicyDenied,
        get_action_service,
    )
    from services.owner_context import current_owner_id, current_tenant_id

    try:
        action_type_enum = ActionType(action_type)
    except ValueError:
        valid = ", ".join(t.value for t in ActionType)
        return f"Error: invalid action_type '{action_type}'. Must be one of: {valid}"

    try:
        risk_level_enum = RiskLevel(risk_level)
    except ValueError:
        valid = ", ".join(r.value for r in RiskLevel)
        return f"Error: invalid risk_level '{risk_level}'. Must be one of: {valid}"

    if not savings_source.strip():
        return "Error: savings_source must describe how the savings estimate was derived."

    proposed: dict = {"description": proposed_state} if proposed_state else {}
    if proposed_tags is not None:
        proposed["tags"] = proposed_tags
    if proposed_vm_size.strip():
        proposed["vm_size"] = proposed_vm_size.strip()

    request = ActionProposalCreate(
        type=action_type_enum,
        target_resource_id=target_resource_id,
        current={"description": current_state} if current_state else {},
        proposed=proposed,
        estimated_savings=SavingsEstimate(
            monthly_usd=max(0.0, estimated_savings_monthly_usd),
            provenance={"source": savings_source},
        ),
        monthly_impact_usd=max(0.0, monthly_impact_usd),
        environment=environment,
        risk_level=risk_level_enum,
    )

    user = {
        "user_id": current_owner_id(),
        "username": current_owner_id(),
        "tenant_id": current_tenant_id(),
    }

    try:
        proposal = get_action_service().create_proposal(request, user)
    except PolicyDenied as exc:
        return f"Proposal denied by policy: {'; '.join(exc.reasons)}"
    except InvalidActionPayload as exc:
        return f"Error: proposal payload is not executable: {exc}"
    except ActionServiceError as exc:
        logger.warning(f"propose_action failed: {exc}")
        return f"Error creating proposal: {exc}"

    return (
        f"Created action proposal {proposal.id} for {target_resource_id} "
        f"(type={action_type}, policy_outcome={proposal.policy_outcome}, "
        f"approvals_required={proposal.approvals_required}). "
        "It is pending human review in the Action Center — it has NOT been executed."
    )
