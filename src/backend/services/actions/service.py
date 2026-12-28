from __future__ import annotations

import hashlib
import os
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from services.actions.executor import (
    ActionExecutorError,
    AzureActionExecutor,
    execution_failure_from_exception,
    get_action_executor,
    get_action_preflight_executor,
)
from services.actions.models import (
    ActionAuditEvent,
    ActionExecutionFailure,
    ActionProposal,
    ActionProposalCreate,
    ActionStatus,
    Approval,
    ResourceTimelinePage,
    payload_issue,
    proposal_from_dict,
    structured_replacement_payload,
    validate_executable_payload,
)
from services.actions.resource_graph import discover_dependents
from services.actions.store import get_action_store
from services.policy import Decision, evaluate
from services.savings_ledger import verify_savings

logger = logging.getLogger(__name__)


class ActionServiceError(Exception):
    pass


class ActionNotFound(ActionServiceError):
    pass


class PolicyDenied(ActionServiceError):
    def __init__(self, reasons: list[str]):
        self.reasons = reasons
        super().__init__("Action denied by policy")


class InvalidActionTransition(ActionServiceError):
    pass


class ActionLifecycleConflict(ActionServiceError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


class ExecutionDisabled(ActionServiceError):
    pass


class ActionExecutionFailed(ActionServiceError):
    def __init__(
        self, failure: ActionExecutionFailure, execution_attempt_id: str | None = None
    ):
        self.failure = failure
        self.execution_attempt_id = execution_attempt_id
        super().__init__(failure.message)


class InvalidActionPayload(ActionServiceError):
    pass


class ReplacementExists(ActionServiceError):
    def __init__(self, replacement_id: str):
        self.replacement_id = replacement_id
        super().__init__(
            "A replacement proposal already exists for this action; review it instead"
        )


class RetryExists(ActionServiceError):
    def __init__(self, retry_id: str):
        self.retry_id = retry_id
        super().__init__("A retry proposal already exists for this action; review it instead")


_LIFECYCLE_CONFLICT_MESSAGES = {
    "actor_approval_not_found": "The signed-in actor has no approval to withdraw",
    "approval_withdrawal_not_pre_execution": "Approval can only be withdrawn before execution is claimed",
    "reservation_handoff_completed": "Approval cannot be withdrawn after reservation handoff completion",
    "reservation_handoff_requires_buy_reservation": "Reservation handoff is only valid for buy_reservation proposals",
    "reservation_handoff_already_completed": "Reservation handoff is already complete",
    "reservation_handoff_execution_state": "Reservation handoff cannot be completed after execution has been claimed",
    "reservation_handoff_requires_approved": "Reservation handoff requires an approved proposal",
    "concurrent_lifecycle_update": "The proposal changed concurrently; reload and retry",
}


# Statuses whose payload never reached an executor. Anything else (executing,
# executed, failed, reconciliation_required, ...) may carry submission evidence.
_REPLACEABLE_STATUSES = {ActionStatus.PROPOSED, ActionStatus.APPROVED}
_PREFLIGHT_STATUSES = {
    ActionStatus.APPROVED,
    ActionStatus.EXECUTED,
    ActionStatus.VERIFIED,
    ActionStatus.FAILED,
    ActionStatus.RECONCILIATION_REQUIRED,
    ActionStatus.ROLLED_BACK,
}


def replacement_id_for(owner_id: str, source_id: str) -> str:
    """Deterministic so concurrent or repeated requests map to one replacement."""
    return hashlib.sha256(
        f"replacement:{owner_id}:{source_id}".encode("utf-8")
    ).hexdigest()[:32]


def retry_id_for(owner_id: str, source_id: str) -> str:
    """Give each failed action one owner-scoped, idempotent retry proposal."""
    return hashlib.sha256(f"retry:{owner_id}:{source_id}".encode("utf-8")).hexdigest()[:32]


def _validate_payload(action_type: Any, proposed: dict[str, Any]) -> None:
    try:
        validate_executable_payload(getattr(action_type, "value", action_type), proposed)
    except ValueError as exc:
        raise InvalidActionPayload(str(exc)) from exc


def _user_id(user: Any) -> str:
    if isinstance(user, dict):
        return str(user.get("user_id") or user.get("username") or "unknown")
    return str(getattr(user, "user_id", None) or getattr(user, "username", "unknown"))


def _username(user: Any) -> str:
    if isinstance(user, dict):
        return str(user.get("username") or user.get("user_id") or "unknown")
    return str(getattr(user, "username", None) or getattr(user, "user_id", "unknown"))


def _tenant_id(user: Any) -> str | None:
    value = (
        user.get("tenant_id")
        if isinstance(user, dict)
        else getattr(user, "tenant_id", None)
    )
    return str(value) if value else None


class ActionService:
    def __init__(
        self,
        store=None,
        *,
        policy_evaluator: Callable[..., Decision] = evaluate,
        dependency_discoverer: Callable = discover_dependents,
        executor_factory: Callable | None = None,
        preflight_executor_factory: Callable | None = None,
        savings_verifier: Callable = verify_savings,
    ) -> None:
        self.store = store or get_action_store()
        self.policy_evaluator = policy_evaluator
        self.dependency_discoverer = dependency_discoverer
        self.executor_factory = executor_factory or get_action_executor
        self.preflight_executor_factory = preflight_executor_factory or (
            get_action_preflight_executor
            if executor_factory is None
            else executor_factory
        )
        self.savings_verifier = savings_verifier

    def _get(self, action_id: str, owner_id: str) -> ActionProposal:
        saved = self.store.get_proposal(action_id, owner_id)
        if saved is None:
            raise ActionNotFound(action_id)
        return proposal_from_dict(saved)

    def _audit(
        self,
        proposal: ActionProposal,
        user: Any,
        event_type: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.store.append_audit(
            ActionAuditEvent(
                owner_id=proposal.owner_id,
                action_id=proposal.id,
                event_type=event_type,
                actor_id=_user_id(user),
                actor_name=_username(user),
                details=details or {},
            )
        )

    def _present(self, proposal: ActionProposal) -> ActionProposal:
        proposal.payload_issue = payload_issue(proposal.type, proposal.proposed)
        proposal.superseded_by = None
        proposal.retried_by = None
        if proposal.payload_issue is not None:
            candidate = replacement_id_for(proposal.owner_id, proposal.id)
            if self.store.get_proposal(candidate, proposal.owner_id) is not None:
                proposal.superseded_by = candidate
        retry_candidate = retry_id_for(proposal.owner_id, proposal.id)
        if self.store.get_proposal(retry_candidate, proposal.owner_id) is not None:
            proposal.retried_by = retry_candidate
        proposal.reconciliation_required = (
            proposal.status == ActionStatus.RECONCILIATION_REQUIRED
            or (
                proposal.status == ActionStatus.FAILED
                and (
                    proposal.execution_failure is None
                    or proposal.execution_failure.operation_outcome == "unknown"
                )
            )
        )
        return proposal

    @staticmethod
    def _retryable(proposal: ActionProposal) -> bool:
        return (
            proposal.status == ActionStatus.FAILED
            and proposal.execution_failure is not None
            and proposal.execution_failure.operation_outcome == "rejected"
            and proposal.execution_result is None
            and proposal.executed_at is None
            and payload_issue(proposal.type, proposal.proposed) is None
        )

    def _assess_new_proposal(self, proposal: ActionProposal, user: Any) -> Decision:
        decision = self.policy_evaluator(proposal, user)
        proposal.policy_outcome = decision.outcome
        proposal.policy_reasons = decision.reasons
        proposal.approvals_required = decision.approvals_required
        if decision.outcome == "deny":
            self._audit(
                proposal,
                user,
                "proposal_denied",
                {"policy_reasons": decision.reasons},
            )
            raise PolicyDenied(decision.reasons)

        if os.environ.get("HARIS_ACTIONS_ARG_ENABLED", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }:
            proposal.blast_radius = self.dependency_discoverer(
                proposal.target_resource_id
            )
            proposal.blast_radius_source = "azure_resource_graph"
        elif os.environ.get("HARIS_DEMO_MODE", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }:
            proposal.blast_radius_source = "demo"
        return decision

    def create_proposal(
        self, request: ActionProposalCreate, user: Any
    ) -> ActionProposal:
        owner_id = _user_id(user)
        _validate_payload(request.type, request.proposed)
        proposal = ActionProposal(
            **request.model_dump(),
            owner_id=owner_id,
            tenant_id=_tenant_id(user),
            created_by=_username(user),
        )
        proposal.ensure_idempotency_key()
        decision = self._assess_new_proposal(proposal, user)

        self.store.save_proposal(proposal)
        self._audit(
            proposal,
            user,
            "proposal_created",
            {
                "policy_outcome": decision.outcome,
                "policy_reasons": decision.reasons,
                "approvals_required": decision.approvals_required,
            },
        )
        return proposal

    def create_replacement(
        self, action_id: str, user: Any, proposed: dict[str, Any]
    ) -> ActionProposal:
        """Create a NEW proposal with caller-supplied structured values.

        The source record is never modified: its stored payload can never pass
        execution validation, so it cannot race this request to an Azure
        submission. The replacement starts at ``proposed`` and needs fresh
        approval; type and target are copied unchanged.
        """
        owner_id = _user_id(user)
        source = self._get(action_id, owner_id)
        issue = payload_issue(source.type, source.proposed)
        if issue is None:
            raise InvalidActionTransition(
                "Only proposals whose stored payload cannot execute can be replaced"
            )
        if (
            source.status not in _REPLACEABLE_STATUSES
            or source.execution_attempt_id
            or source.execution_failure is not None
            or source.execution_result is not None
            or source.dry_run_result is not None
            or source.executed_at is not None
        ):
            raise InvalidActionTransition(
                "Replacement is only available for proposed or approved actions "
                "that were never submitted for execution"
            )
        try:
            structured = structured_replacement_payload(source.type, proposed)
        except ValueError as exc:
            raise InvalidActionPayload(str(exc)) from exc

        replacement_id = replacement_id_for(owner_id, source.id)
        if self.store.get_proposal(replacement_id, owner_id) is not None:
            raise ReplacementExists(replacement_id)

        replacement = ActionProposal(
            id=replacement_id,
            type=source.type,
            target_resource_id=source.target_resource_id,
            current=source.current,
            proposed=structured,
            estimated_savings=source.estimated_savings,
            monthly_impact_usd=source.monthly_impact_usd,
            environment=source.environment,
            risk_level=source.risk_level,
            owner_id=owner_id,
            tenant_id=_tenant_id(user),
            created_by=_username(user),
            supersedes=source.id,
        )
        replacement.ensure_idempotency_key()
        decision = self._assess_new_proposal(replacement, user)
        if not self.store.create_proposal_if_absent(replacement):
            raise ReplacementExists(replacement_id)
        self._audit(
            replacement,
            user,
            "proposal_created",
            {
                "policy_outcome": decision.outcome,
                "policy_reasons": decision.reasons,
                "approvals_required": decision.approvals_required,
                "supersedes": source.id,
            },
        )
        self._audit(
            source,
            user,
            "proposal_superseded",
            {"superseded_by": replacement_id, "payload_issue": issue},
        )
        return self._present(replacement)

    def retry_proposal(self, action_id: str, user: Any) -> ActionProposal:
        """Create one fresh proposal after a provider definitively rejected execution."""
        owner_id = _user_id(user)
        source = self._get(action_id, owner_id)
        if not self._retryable(source):
            raise InvalidActionTransition(
                "Only failed proposals with a definitive rejected outcome can be retried"
            )
        new_id = retry_id_for(owner_id, source.id)
        if self.store.get_proposal(new_id, owner_id) is not None:
            raise RetryExists(new_id)

        retry = ActionProposal(
            id=new_id,
            type=source.type,
            target_resource_id=source.target_resource_id,
            current=source.current,
            proposed=source.proposed,
            estimated_savings=source.estimated_savings,
            monthly_impact_usd=source.monthly_impact_usd,
            environment=source.environment,
            risk_level=source.risk_level,
            owner_id=owner_id,
            tenant_id=_tenant_id(user),
            created_by=_username(user),
            retry_of=source.id,
            supersedes=source.id,
        )
        retry.ensure_idempotency_key()
        decision = self._assess_new_proposal(retry, user)
        if not self.store.create_proposal_if_absent(retry):
            raise RetryExists(new_id)
        details = {
            "policy_outcome": decision.outcome,
            "policy_reasons": decision.reasons,
            "approvals_required": decision.approvals_required,
            "retry_of": source.id,
        }
        self._audit(retry, user, "proposal_created", details)
        self._audit(source, user, "proposal_retry_created", {"retry_id": new_id})
        return self._present(retry)

    def _audit_dismissal(self, proposal: ActionProposal) -> None:
        # Deterministic audit identity repairs a failed audit write on POST retry.
        self.store.append_audit(
            ActionAuditEvent(
                id=hashlib.sha256(
                    f"dismiss:{proposal.owner_id}:{proposal.id}:{proposal.dismissed_at}".encode()
                ).hexdigest()[:32],
                owner_id=proposal.owner_id,
                action_id=proposal.id,
                event_type="proposal_dismissed",
                actor_id=proposal.dismissed_by,
                actor_name=proposal.dismissed_by,
                timestamp=proposal.dismissed_at,
                details={
                    "reason": proposal.dismissal_reason,
                    "reconciliation_required": self._present(proposal).reconciliation_required,
                },
            ),
            if_absent=True,
        )

    def dismiss(
        self, action_id: str, user: Any, reason: str | None = None
    ) -> ActionProposal:
        owner_id = _user_id(user)
        proposal = self._get(action_id, owner_id)
        if proposal.dismissed_at is not None:
            self._audit_dismissal(proposal)
            return self._present(proposal)

        failure = proposal.execution_failure
        if (
            proposal.status in {ActionStatus.FAILED, ActionStatus.RECONCILIATION_REQUIRED}
            and (failure is None or failure.operation_outcome == "unknown")
        ):
            mode = "reconciliation_ack"
        elif self._retryable(proposal):
            mode = "definitive_rejection"
        elif (
            proposal.status == ActionStatus.REJECTED
            and not any(
                (
                    proposal.execution_attempt_id,
                    proposal.dry_run_result,
                    proposal.execution_result,
                    proposal.execution_failure,
                    proposal.executed_at,
                )
            )
        ):
            mode = "rejected_proposal"
        elif (
            payload_issue(proposal.type, proposal.proposed) is not None
            and proposal.status
            in {
                ActionStatus.PROPOSED,
                ActionStatus.APPROVED,
                ActionStatus.REJECTED,
                ActionStatus.FAILED,
            }
            and proposal.execution_attempt_id is None
            and proposal.dry_run_result is None
            and proposal.execution_result is None
            and proposal.executed_at is None
            and (
                failure is None or failure.operation_outcome == "not_started"
            )
        ):
            mode = "invalid_payload"
        else:
            raise InvalidActionTransition(
                "Only definitively rejected, invalid-payload, or reconciliation-required "
                "proposals can be dismissed"
            )

        dismissed_at = datetime.now(timezone.utc)
        if not self.store.dismiss_proposal(
            action_id,
            owner_id,
            mode=mode,
            dismissed_at=dismissed_at.isoformat(),
            dismissed_by=_user_id(user),
            reason=reason,
        ):
            raise InvalidActionTransition(
                "Proposal changed or is no longer eligible to be dismissed"
            )
        dismissed = self._get(action_id, owner_id)
        self._audit_dismissal(dismissed)
        return self._present(dismissed)

    def list_proposals(
        self, user: Any, *, limit: int = 100, status: str | None = None
    ) -> list[ActionProposal]:
        return [
            self._present(proposal_from_dict(item))
            for item in self.store.list_proposals(
                _user_id(user), limit=limit, status=status
            )
        ]

    def list_approval_proposals(
        self, user: Any, limit: int = 100
    ) -> list[ActionProposal]:
        tenant_id = _tenant_id(user)
        if tenant_id is None:
            return []

        actor_id = _user_id(user)
        proposals = []
        for item in self.store.list_proposals_for_approval(tenant_id, limit=limit):
            try:
                proposal = proposal_from_dict(item)
                if proposal.status != ActionStatus.PROPOSED:
                    continue
                if proposal.owner_id == actor_id:
                    continue
                _validate_payload(proposal.type, proposal.proposed)
            except (InvalidActionPayload, TypeError, ValueError):
                continue

            if any(approval.user_id == actor_id for approval in proposal.approvals):
                continue

            decision = self.policy_evaluator(proposal, user)
            if decision.outcome == "deny":
                continue
            if len(proposal.approvals) >= decision.approvals_required:
                continue

            proposal = proposal.model_copy(
                update={"approvals_required": decision.approvals_required}
            )
            proposals.append(self._present(proposal))
        return proposals

    def get_proposal(self, action_id: str, user: Any) -> ActionProposal:
        return self._present(self._get(action_id, _user_id(user)))

    def preflight(self, action_id: str, user: Any) -> dict[str, Any]:
        proposal = self._get(action_id, _user_id(user))
        if proposal.type.value != "vm_resize":
            raise InvalidActionTransition(
                "Read-only preflight currently supports vm_resize only"
            )
        if proposal.status not in _PREFLIGHT_STATUSES:
            raise InvalidActionTransition(
                "VM state preflight requires an approved proposal or a previously "
                "submitted action"
            )
        executor = self.preflight_executor_factory()
        result = executor.preflight(proposal)
        # PR8 live-state reads remain available to password callers. The additional
        # permissions GET uses only an OBO token, and never probes a write.
        if isinstance(executor, AzureActionExecutor):
            try:
                user_executor = executor.for_user(user)
                result["user_authorization"] = user_executor.user_authorization(proposal)
            except ActionExecutorError:
                result["user_authorization"] = executor.user_authorization(proposal)
        else:
            result["user_authorization"] = {
                "status": "unknown", "action": "Microsoft.Compute/virtualMachines/write",
                "scope": proposal.target_resource_id,
                "message": "User permissions were not read; this executor does not query ARM.",
            }
        # Keep PR8 authorization metadata while exposing the user assessment in
        # the existing UI-rendered authorization section as well as its typed field.
        result.setdefault("authorization", {})["user_authorization"] = result["user_authorization"]
        return result

    def _get_for_approval(self, action_id: str, user: Any) -> ActionProposal:
        owner_id = _user_id(user)
        proposal = self.store.get_proposal(action_id, owner_id)
        if proposal is None:
            tenant_id = _tenant_id(user)
            if tenant_id is None:
                raise ActionNotFound(action_id)
            proposal = self.store.find_proposal_for_approval(action_id, tenant_id)
        if proposal is None:
            raise ActionNotFound(action_id)
        return proposal_from_dict(proposal)

    def approve(self, action_id: str, user: Any) -> ActionProposal:
        proposal = self._get_for_approval(action_id, user)
        if proposal.status != ActionStatus.PROPOSED:
            raise InvalidActionTransition("Only proposed actions can be approved")
        # Never record an approval for a payload the executor could not submit.
        _validate_payload(proposal.type, proposal.proposed)
        decision = self.policy_evaluator(proposal, user)
        if decision.outcome == "deny":
            self._audit(
                proposal,
                user,
                "approval_denied",
                {"policy_reasons": decision.reasons},
            )
            raise PolicyDenied(decision.reasons)

        actor_id = _user_id(user)
        if actor_id == proposal.owner_id and decision.approvals_required > 1:
            reason = "The proposal creator cannot approve an action requiring multiple approvers"
            self._audit(
                proposal,
                user,
                "approval_denied",
                {"reason": reason},
            )
            raise InvalidActionTransition(reason)
        if any(item.user_id == actor_id for item in proposal.approvals):
            return proposal
        proposal.approvals.append(
            Approval(
                user_id=actor_id,
                username=_username(user),
                approved_at=datetime.now(timezone.utc),
            )
        )
        proposal.approvals_required = decision.approvals_required
        proposal.policy_outcome = decision.outcome
        proposal.policy_reasons = decision.reasons
        if len(proposal.approvals) >= decision.approvals_required:
            proposal.transition(ActionStatus.APPROVED)
        else:
            proposal.updated_at = datetime.now(timezone.utc)
        self.store.save_proposal(proposal)
        self._audit(
            proposal,
            user,
            "proposal_approved",
            {
                "approval_count": len(proposal.approvals),
                "approvals_required": decision.approvals_required,
            },
        )
        return proposal

    @staticmethod
    def _raise_lifecycle_result(code: str, action_id: str) -> None:
        if code == "not_found":
            raise ActionNotFound(action_id)
        raise ActionLifecycleConflict(
            code, _LIFECYCLE_CONFLICT_MESSAGES.get(code, "Action lifecycle conflict"),
        )

    def withdraw_approval(self, action_id: str, user: Any) -> ActionProposal:
        proposal = self._get_for_approval(action_id, user)
        actor_id = _user_id(user)
        actor_name = _username(user)
        withdrawn_at = datetime.now(timezone.utc)
        code, document = self.store.withdraw_approval(
            proposal, actor_id=actor_id, actor_name=actor_name,
            withdrawn_at=withdrawn_at.isoformat(),
        )
        if code != "ok" or document is None:
            self._raise_lifecycle_result(code, action_id)
        current = proposal_from_dict(document)
        self._audit(
            current, user, "approval_withdrawn",
            {
                "withdrawn_approval_user_id": actor_id,
                "approval_count": len(current.approvals),
                "approvals_required": current.approvals_required,
                "resulting_status": current.status.value,
            },
        )
        return self._present(current)

    def complete_reservation_handoff(self, action_id: str, user: Any) -> ActionProposal:
        proposal = self._get_for_approval(action_id, user)
        actor_id = _user_id(user)
        actor_name = _username(user)
        completed_at = datetime.now(timezone.utc)
        code, document = self.store.complete_reservation_handoff(
            proposal, actor_id=actor_id, actor_name=actor_name,
            completed_at=completed_at.isoformat(),
        )
        if code != "ok" or document is None:
            self._raise_lifecycle_result(code, action_id)
        current = proposal_from_dict(document)
        self._audit(
            current, user, "reservation_handoff_completed",
            {
                "lifecycle_kind": "external_recommendation",
                "acknowledgement_only": True,
                "purchase_or_execution_recorded": False,
            },
        )
        return self._present(current)


    def reject(self, action_id: str, user: Any, reason: str) -> ActionProposal:
        proposal = self._get(action_id, _user_id(user))
        if proposal.status != ActionStatus.PROPOSED:
            raise InvalidActionTransition("Only proposed actions can be rejected")
        decision = self.policy_evaluator(proposal, user)
        proposal.transition(ActionStatus.REJECTED)
        proposal.policy_outcome = decision.outcome
        proposal.policy_reasons = decision.reasons
        proposal.rejection_reason = reason
        self.store.save_proposal(proposal)
        self._audit(
            proposal,
            user,
            "proposal_rejected",
            {"reason": reason, "policy_outcome": decision.outcome},
        )
        return self._present(proposal)

    def execute(self, action_id: str, user: Any) -> ActionProposal:
        proposal = self._get(action_id, _user_id(user))
        if proposal.status != ActionStatus.APPROVED:
            raise InvalidActionTransition("Only approved actions can be executed")
        if proposal.type.value == "buy_reservation":
            raise ExecutionDisabled(
                "buy_reservation is recommendation-only and cannot be executed."
            )
        decision = self.policy_evaluator(proposal, user)
        if decision.outcome == "deny":
            self._audit(
                proposal,
                user,
                "execution_denied",
                {"policy_reasons": decision.reasons},
            )
            raise PolicyDenied(decision.reasons)
        executor = self.executor_factory()
        if not executor.enabled:
            raise ExecutionDisabled(
                "Azure execution is disabled; set HARIS_ACTIONS_EXECUTE=true "
                "or HARIS_DEMO_MODE=true."
            )
        if (
            not getattr(executor, "simulated", False)
            and not getattr(self.store, "supports_live_execution", True)
        ):
            raise ExecutionDisabled(
                "Live Azure execution requires the Cosmos actions backend; "
                "the local JSON store only supports simulated execution."
            )
        # Proposals saved before payload validation existed stay approved and
        # untouched; the caller gets an actionable error instead of a FAILED run.
        _validate_payload(proposal.type, proposal.proposed)

        if isinstance(executor, AzureActionExecutor):
            try:
                executor = executor.for_user(user)
            except ActionExecutorError as exc:
                # Preserve approval and leave the execution claim untouched.
                try:
                    self._audit(proposal, user, "execution_blocked", {
                        "code": exc.failure.code, "stage": exc.failure.stage,
                        "operation_outcome": exc.failure.operation_outcome,
                    })
                except Exception:
                    logger.warning("Could not audit blocked execution action_id=%s code=%s",
                                   proposal.id, exc.failure.code)
                raise ActionExecutionFailed(exc.failure) from None
            if getattr(executor, "execution_identity", None) == "obo":
                authorization_reader = getattr(executor, "user_authorization", None)
                if callable(authorization_reader):
                    authorization = authorization_reader(proposal)
                    if authorization.get("status") == "no":
                        failure = ActionExecutionFailure(
                            code="user_lacks_write_on_scope",
                            message=(
                                "Azure permissions for this signed-in user do not allow "
                                "the requested action on the target scope. Request access "
                                "or choose another execution identity."
                            ),
                            stage="authorize",
                            operation_outcome="not_started",
                            retry_safe=True,
                            target_scope=authorization.get("scope") or proposal.target_resource_id,
                            missing_action=authorization.get("action"),
                        )
                        try:
                            self._audit(proposal, user, "execution_blocked", {
                                "code": failure.code,
                                "stage": failure.stage,
                                "operation_outcome": failure.operation_outcome,
                                "target_scope": failure.target_scope,
                                "missing_action": failure.missing_action,
                            })
                        except Exception:
                            logger.warning(
                                "Could not audit blocked execution action_id=%s code=%s",
                                proposal.id,
                                failure.code,
                            )
                        raise ActionExecutionFailed(failure) from None

        proposal.execution_attempt_id = uuid.uuid4().hex
        proposal.transition(ActionStatus.EXECUTING)
        proposal.execution_error = None
        proposal.execution_failure = None
        if not self.store.claim_execution(proposal):
            raise InvalidActionTransition(
                "This action is already executing or is no longer approved"
            )
        self._audit(
            proposal,
            user,
            "execution_started",
            {"execution_attempt_id": proposal.execution_attempt_id},
        )
        try:
            proposal.dry_run_result = executor.dry_run(proposal)
            self.store.save_proposal(proposal)
        except Exception as exc:
            failure = execution_failure_from_exception(
                exc, stage="dry_run", operation_submitted=False,
                execution_identity=getattr(executor, "execution_identity", None) or "managed_identity"
            )
            self._record_execution_failure(proposal, user, executor, failure, exc)

        try:
            result = executor.execute(proposal, proposal.ensure_idempotency_key())
        except ActionExecutorError as exc:
            self._record_execution_failure(
                proposal, user, executor, exc.failure, exc
            )
        except Exception as exc:
            failure = execution_failure_from_exception(
                exc, stage="execute", operation_submitted=False,
                execution_identity=getattr(executor, "execution_identity", None) or "managed_identity"
            )
            self._record_execution_failure(proposal, user, executor, failure, exc)

        if isinstance(executor, AzureActionExecutor) and not result.get("simulated"):
            proposal.execution_identity = executor.execution_identity
            proposal.executed_as = executor.executed_as
        proposal.execution_result = result
        proposal.rollback_notes = executor.rollback_notes(proposal)
        proposal.executed_at = datetime.now(timezone.utc)
        proposal.transition(ActionStatus.EXECUTED)
        try:
            self.store.save_proposal(proposal)
        except Exception as exc:
            failure = ActionExecutionFailure(
                code="execution_result_persistence_failed",
                message=(
                    "Azure reported completion, but Haris could not persist the result. "
                    "Reconcile the target resource before any retry."
                ),
                stage="persist_result",
                operation_outcome="completed",
                retry_safe=False,
            )
            details = {
                "code": failure.code,
                "stage": failure.stage,
                "operation_outcome": failure.operation_outcome,
                "execution_attempt_id": proposal.execution_attempt_id,
            }
            try:
                self._audit(
                    proposal, user, "execution_reconciliation_required", details
                )
            except Exception:
                logger.exception(
                    "Failed to audit action reconciliation requirement action_id=%s "
                    "attempt_id=%s",
                    proposal.id,
                    proposal.execution_attempt_id,
                )
            logger.exception(
                "Azure action completed but result persistence failed action_id=%s "
                "attempt_id=%s",
                proposal.id,
                proposal.execution_attempt_id,
            )
            raise ActionExecutionFailed(
                failure, proposal.execution_attempt_id
            ) from exc
        self._audit(
            proposal,
            user,
            "execution_succeeded",
            {
                "idempotency_key": proposal.idempotency_key,
                "simulated": bool(result.get("simulated")),
                "rollback_notes": proposal.rollback_notes,
                "execution_identity": proposal.execution_identity,
                "executed_as": proposal.executed_as.model_dump() if proposal.executed_as else None,
            },
        )
        return proposal

    def _record_execution_failure(
        self,
        proposal: ActionProposal,
        user: Any,
        executor: Any,
        failure: ActionExecutionFailure,
        exc: Exception,
    ) -> None:
        status = (
            ActionStatus.RECONCILIATION_REQUIRED
            if failure.operation_outcome == "unknown"
            else ActionStatus.FAILED
        )
        if (isinstance(executor, AzureActionExecutor)
                and failure.stage in {"submit", "await_result"}):
            proposal.execution_identity = executor.execution_identity
            proposal.executed_as = executor.executed_as
        proposal.transition(status)
        proposal.execution_error = failure.message
        proposal.execution_failure = failure
        proposal.rollback_notes = executor.rollback_notes(proposal)
        self.store.save_proposal(proposal)
        details = {
            "code": failure.code,
            "stage": failure.stage,
            "operation_outcome": failure.operation_outcome,
            "provider_status_code": failure.provider_status_code,
            "provider_error_code": failure.provider_error_code,
            "provider_request_id": failure.provider_request_id,
            "execution_attempt_id": proposal.execution_attempt_id,
            "execution_identity": proposal.execution_identity,
            "executed_as": proposal.executed_as.model_dump() if proposal.executed_as else None,
            "target_scope": failure.target_scope,
            "missing_action": failure.missing_action,
        }
        self._audit(proposal, user, "execution_failed", details)
        logger.error(
            "Action execution failed action_id=%s attempt_id=%s stage=%s code=%s "
            "provider_status=%s provider_request_id=%s exception_class=%s",
            proposal.id,
            proposal.execution_attempt_id,
            failure.stage,
            failure.code,
            failure.provider_status_code,
            failure.provider_request_id,
            exc.__class__.__name__,
        )
        raise ActionExecutionFailed(
            failure, proposal.execution_attempt_id
        ) from exc

    def verify(
        self, action_id: str, user: Any, *, window_days: int = 7
    ) -> ActionProposal:
        proposal = self._get(action_id, _user_id(user))
        if proposal.status != ActionStatus.EXECUTED:
            raise InvalidActionTransition("Only executed actions can be verified")
        entry = self.savings_verifier(
            proposal,
            self.store,
            window_days=window_days,
        )
        proposal.transition(ActionStatus.VERIFIED)
        proposal.verified_at = entry.verified_at
        self.store.save_proposal(proposal)
        self._audit(
            proposal,
            user,
            "savings_verified",
            {
                "estimated_monthly_savings_usd": entry.estimated_monthly_savings_usd,
                "realized_monthly_savings_usd": entry.realized_monthly_savings_usd,
                "verification_method": entry.verification_method,
            },
        )
        return proposal

    def list_ledger(self, user: Any, *, limit: int = 100) -> list[dict[str, Any]]:
        from services.savings_ledger import attributed_entries

        return attributed_entries(self.store, _user_id(user), limit=limit)

    def ledger_summary(self, user: Any) -> dict[str, Any]:
        from services.savings_ledger import ledger_summary

        return ledger_summary(self.store, _user_id(user))

    def resource_timeline(
        self, user: Any, *, page_size: int = 100, cursor: str | None = None,
    ) -> ResourceTimelinePage:
        from services.savings_ledger import resource_timeline

        owner = user.get("user_id") if isinstance(user, dict) else getattr(user, "user_id", None)
        tenant = user.get("tenant_id") if isinstance(user, dict) else getattr(user, "tenant_id", None)
        if not isinstance(owner, str) or not owner.strip() or (
            tenant is not None and (not isinstance(tenant, str) or not tenant.strip())
        ):
            raise PolicyDenied(["Resource timeline requires authenticated user_id and valid tenant scope"])
        return resource_timeline(self.store, owner, tenant, page_size=page_size, cursor=cursor)


_service: ActionService | None = None


def get_action_service() -> ActionService:
    global _service
    if _service is None:
        _service = ActionService()
    return _service
