from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator, validator


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


_MAX_TAGS = 50
_MAX_TAG_NAME = 512
_MAX_TAG_VALUE = 256
# Unfilled template values such as "<team>" or "<date>" must never reach Azure.
_PLACEHOLDER = re.compile(r"^\s*<[^<>]*>\s*$")


def validated_set_tag_tags(proposed: dict[str, Any]) -> dict[str, str]:
    tags = proposed.get("tags") if isinstance(proposed, dict) else None
    if not isinstance(tags, dict) or not tags:
        raise ValueError(
            "set_tag requires proposed.tags as a non-empty mapping of tag names to string values"
        )
    if len(tags) > _MAX_TAGS:
        raise ValueError(f"set_tag supports at most {_MAX_TAGS} tags")
    seen: set[str] = set()
    for key, value in tags.items():
        if not isinstance(key, str) or not key.strip() or len(key) > _MAX_TAG_NAME:
            raise ValueError("set_tag tag names must be non-empty strings up to 512 characters")
        if key.casefold() in seen:
            raise ValueError(
                f"set_tag tag name '{key}' is duplicated; Azure tag names are not case-sensitive"
            )
        seen.add(key.casefold())
        if not isinstance(value, str) or len(value) > _MAX_TAG_VALUE:
            raise ValueError("set_tag tag values must be strings up to 256 characters")
        if _PLACEHOLDER.match(value):
            raise ValueError(
                f"set_tag tag '{key}' still has the placeholder value {value!r}; "
                "enter the confirmed value"
            )
    return dict(tags)


def validated_vm_size(proposed: dict[str, Any]) -> str:
    profile = proposed.get("hardware_profile") if isinstance(proposed, dict) else None
    size = (profile.get("vm_size") if isinstance(profile, dict) else None) or (
        proposed.get("vm_size") if isinstance(proposed, dict) else None
    )
    if not isinstance(size, str) or not size.strip():
        raise ValueError("vm_resize requires proposed.vm_size")
    return size.strip()


def validate_executable_payload(action_type: str, proposed: dict[str, Any]) -> None:
    """Reject payloads the executor could never submit, before any state change."""
    if action_type == "set_tag":
        validated_set_tag_tags(proposed)
    elif action_type == "vm_resize":
        validated_vm_size(proposed)


def payload_issue(action_type: Any, proposed: dict[str, Any]) -> str | None:
    """Return why a stored payload can never execute, or None when it can."""
    try:
        validate_executable_payload(getattr(action_type, "value", action_type), proposed)
    except ValueError as exc:
        return str(exc)
    return None


def structured_replacement_payload(action_type: Any, proposed: dict[str, Any]) -> dict[str, Any]:
    """Keep only the structured keys the executor reads; never free-text intent."""
    kind = getattr(action_type, "value", action_type)
    if kind == "set_tag":
        return {"tags": validated_set_tag_tags(proposed)}
    if kind == "vm_resize":
        return {"vm_size": validated_vm_size(proposed)}
    raise ValueError(f"{kind} proposals do not support payload replacement")


class ActionType(str, Enum):
    VM_RESIZE = "vm_resize"
    VM_DEALLOCATE = "vm_deallocate"
    DELETE_UNATTACHED_DISK = "delete_unattached_disk"
    SET_TAG = "set_tag"
    BUY_RESERVATION = "buy_reservation"


class ActionStatus(str, Enum):
    PROPOSED = "proposed"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXECUTING = "executing"
    EXECUTED = "executed"
    VERIFIED = "verified"
    FAILED = "failed"
    RECONCILIATION_REQUIRED = "reconciliation_required"
    ROLLED_BACK = "rolled_back"
    ARCHIVED = "archived"
    HANDOFF_COMPLETED = "handoff_completed"


class RiskLevel(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class SavingsEstimate(BaseModel):
    monthly_usd: float = Field(ge=0)
    currency: str = "USD"
    provenance: dict[str, Any] = Field(
        ...,
        description="Estimator, source, observation window, and assumptions.",
    )

    @validator("provenance")
    def provenance_must_not_be_empty(cls, value: dict[str, Any]) -> dict[str, Any]:
        if not value:
            raise ValueError("Savings provenance must not be empty")
        return value


class DependentResource(BaseModel):
    resource_id: str
    name: str | None = None
    resource_type: str | None = None


class Approval(BaseModel):
    user_id: str
    username: str
    approved_at: datetime = Field(default_factory=utc_now)


class ApprovalWithdrawal(BaseModel):
    user_id: str
    username: str
    approved_at: datetime | None = None
    approval_count_after: int = Field(ge=0)
    approvals_required: int = Field(ge=1)
    resulting_status: Literal["proposed", "approved"]
    withdrawn_at: datetime = Field(default_factory=utc_now)


class ExecutedAs(BaseModel):
    oid: str | None = None
    upn: str | None = None


class UserAuthorization(BaseModel):
    status: Literal["yes", "no", "unknown"]
    action: str
    scope: str
    message: str


class ActionExecutionFailure(BaseModel):
    code: str
    message: str
    stage: str
    operation_outcome: Literal["not_started", "rejected", "unknown", "completed"]
    retry_safe: bool = False
    provider_status_code: int | None = None
    provider_error_code: str | None = None
    provider_request_id: str | None = None
    target_scope: str | None = None
    missing_action: str | None = None
    recorded_at: datetime = Field(default_factory=utc_now)


class ActionProposalCreate(BaseModel):
    model_config = ConfigDict(use_enum_values=False)

    type: ActionType
    target_resource_id: str = Field(min_length=1, max_length=2048)
    current: dict[str, Any] = Field(default_factory=dict)
    proposed: dict[str, Any] = Field(default_factory=dict)
    estimated_savings: SavingsEstimate
    monthly_impact_usd: float = Field(ge=0)
    environment: str = Field(default="development", min_length=1, max_length=64)
    risk_level: RiskLevel = RiskLevel.MEDIUM


class ActionProposal(ActionProposalCreate):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    owner_id: str
    tenant_id: str | None = None
    created_by: str
    status: ActionStatus = ActionStatus.PROPOSED
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    approvals: list[Approval] = Field(default_factory=list)
    approvals_required: int = 1
    approval_withdrawals: list[ApprovalWithdrawal] = Field(default_factory=list)
    lifecycle_kind: Literal["azure_execution", "external_recommendation"] | None = None
    reservation_handoff_completed_at: datetime | None = None
    reservation_handoff_completed_by: str | None = None
    reservation_handoff_completed_by_name: str | None = None
    policy_outcome: str = "require_approval"
    policy_reasons: list[str] = Field(default_factory=list)
    blast_radius: list[DependentResource] = Field(default_factory=list)
    blast_radius_source: str = "not_requested"
    idempotency_key: str = ""
    dry_run_result: dict[str, Any] | None = None
    execution_result: dict[str, Any] | None = None
    rollback_notes: str | None = None
    execution_error: str | None = None
    execution_failure: ActionExecutionFailure | None = None
    execution_attempt_id: str | None = None
    executed_as: ExecutedAs | None = None
    execution_identity: Literal["obo", "managed_identity"] | None = None
    executed_at: datetime | None = None
    verified_at: datetime | None = None
    rejection_reason: str | None = None
    # Immutable link to the source of a correction or fresh retry proposal.
    supersedes: str | None = None
    retry_of: str | None = None
    dismissed_at: datetime | None = None
    dismissed_by: str | None = None
    dismissal_reason: str | None = None
    # Derived on read (never trusted from storage): why the payload cannot
    # execute, and the caller-owned replacement proposal if one exists.
    payload_issue: str | None = None
    superseded_by: str | None = None
    retried_by: str | None = None
    reconciliation_required: bool = False

    @model_validator(mode="after")
    def lifecycle_matches_action_type(self):
        if self.type == ActionType.BUY_RESERVATION:
            self.lifecycle_kind = "external_recommendation"
        elif self.lifecycle_kind is None:
            self.lifecycle_kind = "azure_execution"
        return self

    def ensure_idempotency_key(self) -> str:
        if not self.idempotency_key:
            body = json.dumps(
                {
                    "owner_id": self.owner_id,
                    "id": self.id,
                    "type": self.type.value,
                    "target": self.target_resource_id.lower(),
                    "proposed": self.proposed,
                },
                sort_keys=True,
                default=str,
            )
            self.idempotency_key = hashlib.sha256(body.encode("utf-8")).hexdigest()
        return self.idempotency_key

    def transition(self, new_status: ActionStatus) -> None:
        allowed = {
            ActionStatus.PROPOSED: {ActionStatus.APPROVED, ActionStatus.REJECTED},
            ActionStatus.APPROVED: {
                ActionStatus.EXECUTING, ActionStatus.FAILED,
                ActionStatus.HANDOFF_COMPLETED,
            },
            ActionStatus.EXECUTING: {
                ActionStatus.EXECUTED,
                ActionStatus.FAILED,
                ActionStatus.RECONCILIATION_REQUIRED,
                ActionStatus.ROLLED_BACK,
            },
            ActionStatus.EXECUTED: {
                ActionStatus.VERIFIED,
                ActionStatus.FAILED,
                ActionStatus.ROLLED_BACK,
            },
            ActionStatus.VERIFIED: set(),
            ActionStatus.REJECTED: set(),
            ActionStatus.FAILED: set(),
            ActionStatus.RECONCILIATION_REQUIRED: set(),
            ActionStatus.ROLLED_BACK: set(),
            ActionStatus.ARCHIVED: set(),
            ActionStatus.HANDOFF_COMPLETED: set(),
        }
        if new_status not in allowed[self.status]:
            raise ValueError(
                f"Invalid action transition: {self.status.value} -> {new_status.value}"
            )
        self.status = new_status
        self.updated_at = utc_now()


class ActionAuditEvent(BaseModel):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    owner_id: str
    action_id: str
    event_type: str
    actor_id: str
    actor_name: str
    timestamp: datetime = Field(default_factory=utc_now)
    details: dict[str, Any] = Field(default_factory=dict)


class TimelineConflictReference(BaseModel):
    action_id: str
    resolution: Literal["available", "unresolved"]
    reason: str | None = None


class TimelineLifecycleEvent(BaseModel):
    event_type: Literal[
        "proposal_created", "proposal_approved", "approval_withdrawn",
        "reservation_handoff_completed",
    ]
    event_at: datetime
    actor_id: str | None = None
    actor_name: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)


class ResourceTimelineEntry(BaseModel):
    kind: Literal["proposal", "ledger"]
    record: dict[str, Any]
    scope_kind: Literal["resource", "subscription"]
    events: list[TimelineLifecycleEvent] = Field(default_factory=list)
    event_at: datetime | None = None
    timestamp_state: Literal["known", "missing", "invalid"]
    execution_state: Literal["completed", "not_started", "rejected", "unknown", "not_applicable"]
    linked_action_state: Literal["available", "unresolved", "not_applicable"]
    conflicts: list[TimelineConflictReference] = Field(default_factory=list)


class ResourceTimelineGroup(BaseModel):
    scope_kind: Literal["resource", "subscription"]
    resource_key: str
    display_resource_ids: list[str]
    incarnation: Literal["unknown"] = "unknown"
    partial: Literal[True] = True
    entries: list[ResourceTimelineEntry]


class InvalidResourceTimelineEntry(BaseModel):
    reason: Literal[
        "invalid_full_vm_arm_id",
        "invalid_full_disk_arm_id",
        "invalid_full_azure_resource_arm_id",
        "invalid_subscription_scope",
    ] = "invalid_full_vm_arm_id"
    entry: ResourceTimelineEntry


class ResourceTimelinePage(BaseModel):
    schema_version: Literal[2] = 2
    owner_id: str
    tenant_id: str | None
    visibility_scope: Literal["owner_only", "owner_and_tenant"] = "owner_and_tenant"
    completeness: Literal["page_only_not_resource_wide"] = "page_only_not_resource_wide"
    attribution: Literal["not_evaluated"] = "not_evaluated"
    order: Literal["record_type_then_id_not_chronology"] = "record_type_then_id_not_chronology"
    conflict_detection_scope: Literal["page_and_referenced_actions"] = "page_and_referenced_actions"
    page_size: int = Field(ge=1, le=200)
    scanned_count: int = Field(ge=0)
    returned_count: int = Field(ge=0)
    excluded_unscoped_count: int = Field(ge=0)
    resources: list[ResourceTimelineGroup]
    invalid_resources: list[InvalidResourceTimelineEntry]
    next_cursor: str | None = None


def model_dict(model: BaseModel) -> dict[str, Any]:
    data = model.model_dump(mode="json")
    if isinstance(model, ActionProposal):
        # Derived on every read; persisting them would let stale values linger.
        data.pop("payload_issue", None)
        data.pop("superseded_by", None)
        data.pop("retried_by", None)
        data.pop("reconciliation_required", None)
    return data


def proposal_from_dict(data: dict[str, Any]) -> ActionProposal:
    return ActionProposal.model_validate(data)
