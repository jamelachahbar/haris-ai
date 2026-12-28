from __future__ import annotations

import os
import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Literal

from pydantic import BaseModel, Field

from services.actions.models import (
    ActionProposal, ActionStatus, ExecutedAs, InvalidResourceTimelineEntry,
    ResourceTimelineEntry, ResourceTimelineGroup, ResourceTimelinePage,
    TimelineConflictReference, model_dict, payload_issue,
)


class SavingsLedgerEntry(BaseModel):
    id: str
    owner_id: str
    action_id: str
    target_resource_id: str
    executed_as: ExecutedAs | None = None
    execution_identity: Literal["obo", "managed_identity"] | None = None
    estimated_monthly_savings_usd: float
    realized_monthly_savings_usd: float
    verification_method: str
    verification_window_days: int = Field(ge=1)
    before_start: datetime
    before_end: datetime
    after_start: datetime
    after_end: datetime
    verified_at: datetime
    details: dict[str, Any] = Field(default_factory=dict)


def _average(values: list[float], label: str) -> float:
    if not values:
        raise ValueError(f"No {label} cost observations were returned")
    return sum(values) / len(values)


def resource_key(value: str) -> str:
    return value.strip().rstrip('/').casefold()


_FULL_VM_ARM_ID = re.compile(
    r"/subscriptions/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"/resourceGroups/[a-z0-9_().-]{1,90}(?<!\.)"
    r"/providers/Microsoft\.Compute/virtualMachines/[a-z0-9][a-z0-9_.-]{0,63}(?<![.-])",
    re.IGNORECASE | re.ASCII,
)

_FULL_DISK_ARM_ID = re.compile(
    r"/subscriptions/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"/resourceGroups/[a-z0-9_().-]{1,90}(?<!\.)"
    r"/providers/Microsoft\.Compute/disks/[a-z0-9](?:[a-z0-9_-]{0,78}[a-z0-9_])?",
    re.IGNORECASE | re.ASCII,
)

_FULL_AZURE_RESOURCE_ARM_ID = re.compile(
    r"/subscriptions/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"/resourceGroups/[a-z0-9_().-]{1,90}(?<!\.)"
    r"/providers/[a-z0-9][a-z0-9.-]*"
    r"(?:/[a-z0-9][a-z0-9._-]*/[^/?#\s]+)+",
    re.IGNORECASE | re.ASCII,
)


def validated_vm_resource_key(value: Any) -> str | None:
    if not isinstance(value, str) or not _FULL_VM_ARM_ID.fullmatch(value):
        return None
    return value.casefold()


def validated_disk_resource_key(value: Any) -> str | None:
    if not isinstance(value, str) or not _FULL_DISK_ARM_ID.fullmatch(value):
        return None
    return value.casefold()


def validated_azure_resource_key(value: Any) -> str | None:
    if not isinstance(value, str) or not _FULL_AZURE_RESOURCE_ARM_ID.fullmatch(value):
        return None
    return value.casefold()


_SUBSCRIPTION_SCOPE = re.compile(
    r"/subscriptions/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE | re.ASCII,
)


def validated_subscription_scope_key(value: Any) -> str | None:
    if not isinstance(value, str) or not _SUBSCRIPTION_SCOPE.fullmatch(value):
        return None
    return value.casefold()


def _timeline_target(
    document: dict[str, Any], linked: dict[str, Any] | None = None,
) -> tuple[str | None, Literal["resource", "subscription"], str]:
    source = linked or document
    action_type = getattr(source.get("type"), "value", source.get("type"))
    if action_type == "buy_reservation":
        return (validated_subscription_scope_key(document.get("target_resource_id")),
                "subscription", "invalid_subscription_scope")
    if action_type == "delete_unattached_disk":
        return (validated_disk_resource_key(document.get("target_resource_id")),
                "resource", "invalid_full_disk_arm_id")
    if action_type == "set_tag":
        return (validated_azure_resource_key(document.get("target_resource_id")),
                "resource", "invalid_full_azure_resource_arm_id")
    return (validated_vm_resource_key(document.get("target_resource_id")),
            "resource", "invalid_full_vm_arm_id")


def _semantic_events(document: dict[str, Any]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    created, state = _timeline_timestamp(document.get("created_at"))
    if state == "known":
        events.append({
            "event_type": "proposal_created", "event_at": created,
            "actor_id": document.get("owner_id"), "actor_name": document.get("created_by"),
        })
    for approval in document.get("approvals") or []:
        stamp, state = _timeline_timestamp(approval.get("approved_at"))
        if state == "known":
            events.append({
                "event_type": "proposal_approved", "event_at": stamp,
                "actor_id": approval.get("user_id"), "actor_name": approval.get("username"),
            })
    for withdrawal in document.get("approval_withdrawals") or []:
        approved, approved_state = _timeline_timestamp(withdrawal.get("approved_at"))
        if approved_state == "known":
            events.append({
                "event_type": "proposal_approved", "event_at": approved,
                "actor_id": withdrawal.get("user_id"),
                "actor_name": withdrawal.get("username"),
                "data": {"subsequently_withdrawn": True},
            })
        stamp, state = _timeline_timestamp(withdrawal.get("withdrawn_at"))
        if state == "known":
            events.append({
                "event_type": "approval_withdrawn", "event_at": stamp,
                "actor_id": withdrawal.get("user_id"),
                "actor_name": withdrawal.get("username"),
                "data": {
                    "approval_count_after": withdrawal.get("approval_count_after"),
                    "approvals_required": withdrawal.get("approvals_required"),
                    "resulting_status": withdrawal.get("resulting_status"),
                },
            })
    handoff, state = _timeline_timestamp(document.get("reservation_handoff_completed_at"))
    if state == "known":
        events.append({
            "event_type": "reservation_handoff_completed", "event_at": handoff,
            "actor_id": document.get("reservation_handoff_completed_by"),
            "actor_name": document.get("reservation_handoff_completed_by_name"),
            "data": {"acknowledgement_only": True, "purchase_or_execution_recorded": False},
        })
    order = {
        "proposal_created": 0, "proposal_approved": 1, "approval_withdrawn": 2,
        "reservation_handoff_completed": 3,
    }
    events.sort(key=lambda item: (
        item["event_at"], order[item["event_type"]], item.get("actor_id") or "",
    ))
    return events


def _timeline_timestamp(value: Any) -> tuple[datetime | None, Literal["known", "missing", "invalid"]]:
    if value is None:
        return None, "missing"
    try:
        stamp = value if isinstance(value, datetime) else datetime.fromisoformat(
            str(value).replace("Z", "+00:00")
        )
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            return None, "invalid"
        return stamp.astimezone(timezone.utc), "known"
    except (ValueError, TypeError, OverflowError):
        return None, "invalid"


def _timeline_execution(document: dict[str, Any]) -> Literal["completed", "not_started", "rejected", "unknown", "not_applicable"]:
    if document.get("type") == "buy_reservation" or document.get("lifecycle_kind") == "external_recommendation":
        return "not_applicable"
    failure = document.get("execution_failure") or {}
    if failure.get("operation_outcome") in {"unknown", "rejected", "not_started"}:
        return failure["operation_outcome"]
    if document.get("status") in {"executed", "verified", "rolled_back"}:
        return "completed"
    if document.get("status") in {"proposed", "approved", "rejected"} and not any(
        document.get(field) for field in ("executed_at", "execution_attempt_id", "execution_result")
    ):
        return "not_started"
    return "unknown"


def resource_timeline(
    store, owner_id: str, tenant_id: str | None, *, page_size: int = 100,
    cursor: str | None = None,
) -> ResourceTimelinePage:
    page = store.list_history_page(owner_id, tenant_id, page_size=page_size, cursor=cursor)
    proposal_cache: dict[str, dict[str, Any] | None] = {}

    def scoped_proposal(action_id: Any) -> dict[str, Any] | None:
        if not isinstance(action_id, str) or not action_id or len(action_id) > 1024:
            return None
        if action_id not in proposal_cache:
            proposal = store.get_proposal(action_id, owner_id)
            proposal_cache[action_id] = proposal if proposal and (
                proposal.get("owner_id") == owner_id and proposal.get("tenant_id") == tenant_id
            ) else None
        return proposal_cache[action_id]

    visible = []
    excluded = 0
    for document in page["items"]:
        if document.get("owner_id") != owner_id:
            excluded += 1
            continue
        if document.get("tenant_id") != tenant_id:
            linked = scoped_proposal(document.get("action_id")) if (
                page["kind"] == "ledger" and document.get("tenant_id") is None
                and tenant_id is not None
            ) else None
            target, scope_kind, _ = _timeline_target(document, linked)
            linked_target, linked_scope_kind, _ = _timeline_target(linked) if linked else (None, scope_kind, "")
            if linked is None or target is None or (
                linked_target != target or linked_scope_kind != scope_kind
            ):
                excluded += 1
                continue
        if page["kind"] == "ledger":
            scoped_proposal(document.get("action_id"))
        visible.append(document)

    groups: dict[str, ResourceTimelineGroup] = {}
    invalid = []
    for document in visible:
        kind = page["kind"]
        linked = scoped_proposal(document.get("action_id")) if kind == "ledger" else None
        target, scope_kind, invalid_reason = _timeline_target(document, linked)
        event_field = (
            "reservation_handoff_completed_at"
            if kind == "proposal" and scope_kind == "subscription"
            else "executed_at" if kind == "proposal" else "verified_at"
        )
        stamp, stamp_state = _timeline_timestamp(document.get(event_field))
        linked_target, linked_scope_kind, _ = _timeline_target(linked) if linked else (None, scope_kind, "")
        linked_matches = linked is not None and target is not None and (
            linked_target == target and linked_scope_kind == scope_kind
        )
        entry = ResourceTimelineEntry(
            kind=kind, record=document, scope_kind=scope_kind,
            events=_semantic_events(document) if kind == "proposal" else [],
            event_at=stamp, timestamp_state=stamp_state,
            execution_state=_timeline_execution(document) if kind == "proposal" else "not_applicable",
            linked_action_state=("available" if linked_matches else "unresolved") if kind == "ledger" else "not_applicable",
        )
        details = document.get("details") or {}
        references = set()
        for source in (document, details):
            values = source.get("conflicting_action_ids", [])
            if isinstance(values, list):
                references.update(value for value in values if isinstance(value, str) and value)
        if kind == "ledger" and target:
            start, _ = _timeline_timestamp(document.get("before_start"))
            end, _ = _timeline_timestamp(document.get("after_end"))
            if start and end and start < end:
                for other in visible:
                    if other["id"] == document["id"] or _timeline_target(other, scoped_proposal(other.get("action_id")) if kind == "ledger" else None)[0] != target:
                        continue
                    other_start, _ = _timeline_timestamp(other.get("before_start"))
                    other_end, _ = _timeline_timestamp(other.get("after_end"))
                    if other_start and other_end and other_start < other_end and start < other_end and other_start < end:
                        if isinstance(other.get("action_id"), str):
                            references.add(other["action_id"])
        for action_id in sorted(references):
            reason = None
            if len(proposal_cache) >= page_size * 2 and action_id not in proposal_cache:
                reason = "lookup_budget_exhausted"
                referenced = None
            else:
                referenced = scoped_proposal(action_id)
            if not referenced:
                reason = reason or "missing_or_out_of_scope"
            elif not target or _timeline_target(referenced)[0] != target:
                reason = "resource_identity_mismatch"
            elif _timeline_execution(referenced) == "unknown" or _timeline_timestamp(referenced.get("executed_at"))[1] != "known":
                reason = "unknown_execution"
            entry.conflicts.append(TimelineConflictReference(
                action_id=action_id, resolution="unresolved" if reason else "available", reason=reason,
            ))
        if target is None:
            invalid.append(InvalidResourceTimelineEntry(reason=invalid_reason, entry=entry))
            continue
        if target not in groups:
            groups[target] = ResourceTimelineGroup(
                scope_kind=scope_kind, resource_key=target, display_resource_ids=[], entries=[],
            )
        group = groups[target]
        original = document["target_resource_id"]
        if original not in group.display_resource_ids:
            group.display_resource_ids.append(original)
        group.entries.append(entry)
    return ResourceTimelinePage(
        owner_id=owner_id, tenant_id=tenant_id, page_size=page_size,
        visibility_scope="owner_only" if tenant_id is None else "owner_and_tenant",
        scanned_count=len(page["items"]), returned_count=len(visible),
        excluded_unscoped_count=excluded, resources=list(groups.values()),
        invalid_resources=invalid, next_cursor=page["next_cursor"],
    )


def _timestamp(value: Any) -> datetime | None:
    try:
        stamp = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp.astimezone(timezone.utc)
    except (ValueError, TypeError):
        return None


def attributed_entries(store, owner_id: str, *, limit: int = 500) -> list[dict[str, Any]]:
    scan_limit = max(500, limit)
    entries = store.list_ledger(owner_id, limit=scan_limit)
    proposals = store.list_proposals(owner_id, limit=scan_limit)
    history_complete = len(entries) < scan_limit and len(proposals) < scan_limit
    result = []
    for entry in entries:
        target = resource_key(entry.get('target_resource_id', ''))
        start, end = _timestamp(entry.get('before_start')), _timestamp(entry.get('after_end'))
        conflicts = set()
        if target and start and end:
            for other in entries:
                if other.get('id') == entry.get('id') or resource_key(other.get('target_resource_id', '')) != target:
                    continue
                other_start, other_end = _timestamp(other.get('before_start')), _timestamp(other.get('after_end'))
                if not other_start or not other_end or (start < other_end and other_start < end):
                    conflicts.add(other.get('action_id', other['id']))
            for proposal in proposals:
                stamp = _timestamp(proposal.get('executed_at'))
                if proposal['id'] != entry.get('action_id') and resource_key(proposal.get('target_resource_id', '')) == target and stamp and start <= stamp < end:
                    conflicts.add(proposal['id'])
        details = entry.get('details') or {}
        status = 'conflict' if conflicts else 'simulated' if str(entry.get('verification_method', '')).startswith('demo') else 'attributed' if details.get('measurement_version') == 2 and (entry.get('verification_window_days') or 0) >= 7 else 'provisional'
        if not history_complete or not target or not start or not end or start >= end:
            status = 'provisional'
        result.append({**entry, 'attribution_status': status, 'conflicting_action_ids': sorted(conflicts),
                       'observed_monthly_cost_delta_usd': entry.get('realized_monthly_savings_usd', 0)})
    return result[:limit]


def _azure_daily_costs(
    resource_id: str, start: datetime, end: datetime
) -> list[float]:
    from azure.mgmt.costmanagement.models import (
        QueryAggregation,
        QueryComparisonExpression,
        QueryDataset,
        QueryDefinition,
        QueryFilter,
        QueryGrouping,
        QueryTimePeriod,
    )
    from utils.cached_clients import get_cost_management_client
    from services.actions.resource_graph import resource_scope

    scope = resource_scope(resource_id)
    if not scope:
        raise ValueError("Cannot query costs for an invalid resource id")
    subscription_id, _ = scope
    query_filter = QueryFilter(
        dimensions=QueryComparisonExpression(
            name="ResourceId", operator="In", values=[resource_id]
        )
    )
    definition = QueryDefinition(
        type="ActualCost",
        timeframe="Custom",
        time_period=QueryTimePeriod(from_property=start, to=end - timedelta(microseconds=1)),
        dataset=QueryDataset(
            granularity="Daily",
            aggregation={
                "totalCost": QueryAggregation(name="PreTaxCost", function="Sum")
            },
            grouping=[QueryGrouping(type="Dimension", name="ResourceId")],
            filter=query_filter,
        ),
    )
    response = get_cost_management_client().query.usage(
        f"/subscriptions/{subscription_id}", definition
    )
    data = response.as_dict()
    properties = data.get("properties", data)
    columns = {column.get("name"): index for index, column in enumerate(properties.get("columns", []))}
    rows = properties.get("rows", [])
    cost_index = columns.get("PreTaxCost")
    date_index = columns.get("UsageDate")
    currency_index = columns.get("Currency")
    resource_index = columns.get('ResourceId')
    if cost_index is None or date_index is None or currency_index is None:
        raise ValueError("Cost Management response is missing daily cost columns")
    costs: dict[str, float] = {}
    for row in rows:
        if resource_index is None or resource_key(str(row[resource_index])) != resource_key(resource_id):
            raise ValueError('Cost evidence resource identity does not match the action target')
        if str(row[currency_index]).upper() != 'USD':
            raise ValueError('Savings verification requires USD cost evidence; no conversion is configured')
        raw_date = row[date_index]
        date_text = str(int(raw_date)) if isinstance(raw_date, (int, float)) else str(raw_date)
        date_key = (
            f"{date_text[:4]}-{date_text[4:6]}-{date_text[6:8]}"
            if len(date_text) >= 8 and date_text[:8].isdigit()
            else date_text[:10]
        )
        costs[date_key] = costs.get(date_key, 0.0) + float(row[cost_index] or 0)
    cursor = start.date()
    end_date = end.date()
    values: list[float] = []
    while cursor < end_date:
        if cursor.isoformat() not in costs:
            raise ValueError('Incomplete daily cost evidence; missing days are not confirmed zero spend')
        values.append(costs[cursor.isoformat()])
        cursor += timedelta(days=1)
    return values


def verify_savings(
    proposal: ActionProposal,
    store,
    *,
    window_days: int = 7,
    now: datetime | None = None,
    cost_reader: Callable[[str, datetime, datetime], list[float]] | None = None,
    demo_mode: bool | None = None,
) -> SavingsLedgerEntry:
    if window_days < 1 or window_days > 90:
        raise ValueError("window_days must be between 1 and 90")
    if proposal.executed_at is None:
        raise ValueError("Action must have an execution timestamp before verification")
    existing = next((entry for entry in store.list_ledger(proposal.owner_id, limit=500) if entry.get('action_id') == proposal.id), None)
    if existing is not None:
        return SavingsLedgerEntry.model_validate(existing)

    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    executed_at = proposal.executed_at
    if executed_at.tzinfo is None:
        executed_at = executed_at.replace(tzinfo=timezone.utc)
    executed_day = executed_at.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    before_end = executed_day
    before_start = before_end - timedelta(days=window_days)
    after_start = executed_day + timedelta(days=1)
    after_end = after_start + timedelta(days=window_days)

    use_demo = (
        os.environ.get("HARIS_DEMO_MODE", "").strip().lower() in {"1", "true", "yes"}
        if demo_mode is None
        else demo_mode
    )
    if use_demo:
        baseline_daily = max(proposal.estimated_savings.monthly_usd / 30.0, 1.0)
        after_daily = max(
            0.0, baseline_daily - proposal.estimated_savings.monthly_usd * 0.8 / 30.0
        )
        before_costs = [baseline_daily] * window_days
        after_costs = [after_daily] * window_days
        method = "demo_synthetic_cost_comparison"
    else:
        if current < after_end + timedelta(hours=72):
            raise ValueError(
            f"Verification window has not elapsed or billing data is still settling; retry after {(after_end + timedelta(hours=72)).isoformat()}"
            )
        reader = cost_reader or _azure_daily_costs
        before_costs = reader(proposal.target_resource_id, before_start, before_end)
        after_costs = reader(proposal.target_resource_id, after_start, after_end)
        method = "azure_cost_management_resource_id"

    if len(before_costs) != window_days or len(after_costs) != window_days or not all(math.isfinite(value) and value >= 0 for value in before_costs + after_costs):
        raise ValueError('Verification requires complete finite non-negative daily cost observations')

    before_average = _average(before_costs, "before-window")
    after_average = _average(after_costs, "after-window")
    entry = SavingsLedgerEntry(
        id=f"ledger-{proposal.id}",
        owner_id=proposal.owner_id,
        action_id=proposal.id,
        target_resource_id=proposal.target_resource_id,
        executed_as=proposal.executed_as,
        execution_identity=proposal.execution_identity,
        estimated_monthly_savings_usd=proposal.estimated_savings.monthly_usd,
        realized_monthly_savings_usd=round((before_average - after_average) * 30, 2),
        verification_method=method,
        verification_window_days=window_days,
        before_start=before_start,
        before_end=before_end,
        after_start=after_start,
        after_end=after_end,
        verified_at=current,
        details={
            'measurement_version': 2,
            'cost_basis': 'ActualCost',
            'currency': 'USD',
            'billing_freshness_delay_hours': 72,
            'monthly_extrapolation_days': 30,
            "before_daily_average_usd": round(before_average, 4),
            "after_daily_average_usd": round(after_average, 4),
            "before_observation_days": len(before_costs),
            "after_observation_days": len(after_costs),
            "estimation_provenance": proposal.estimated_savings.provenance,
        },
    )
    store.save_ledger(model_dict(entry))
    return entry


def ledger_summary(store, owner_id: str, *, proposal_limit: int = 500) -> dict[str, Any]:
    proposals = store.list_proposals(owner_id, limit=proposal_limit)
    entries = attributed_entries(store, owner_id, limit=proposal_limit)
    estimate_statuses = {
        ActionStatus.PROPOSED.value,
        ActionStatus.APPROVED.value,
        ActionStatus.EXECUTED.value,
        ActionStatus.VERIFIED.value,
    }
    estimate_proposals = [
        item
        for item in proposals
        if item.get("status") in estimate_statuses
        and item.get("dismissed_at") is None
        and payload_issue(item.get("type"), item.get("proposed") or {}) is None
        and item["id"] not in {
            child.get("supersedes") for child in proposals if child.get("supersedes")
        }
    ]
    selected_estimates = {}
    excluded_estimate_count = len(estimate_proposals)
    for item in sorted(estimate_proposals, key=lambda proposal: (proposal.get('executed_at') or '', proposal.get('created_at') or '', proposal['id']), reverse=True):
        target = resource_key(item.get('target_resource_id', ''))
        key = target if target else ('unknown', item['id'])
        selected_estimates.setdefault(key, item)
    estimate_proposals = list(selected_estimates.values())
    excluded_estimate_count -= len(estimate_proposals)
    return {
        "estimated_monthly_savings_usd": round(
            sum(
                float(item.get("estimated_savings", {}).get("monthly_usd", 0))
                for item in estimate_proposals
            ),
            2,
        ),
        "realized_monthly_savings_usd": round(
            sum(float(item.get("realized_monthly_savings_usd", 0)) for item in entries if item['attribution_status'] == 'attributed'),
            2,
        ),
        "proposal_count": len(proposals),
        "verified_action_count": len(entries),
        'observed_monthly_cost_delta_usd': round(sum(float(item.get('realized_monthly_savings_usd', 0)) for item in entries), 2),
        'attribution_conflict_count': sum(item['attribution_status'] == 'conflict' for item in entries),
        'provisional_entry_count': sum(item['attribution_status'] == 'provisional' for item in entries),
        'excluded_estimate_count': excluded_estimate_count,
        'unique_measured_resource_count': len({resource_key(item.get('target_resource_id', '')) for item in entries if item.get('target_resource_id')}),
        'summary_complete': len(proposals) < proposal_limit and len(entries) < proposal_limit,
        'summary_record_limit_per_type': proposal_limit,
        'items': entries,
        'estimate_proposals': estimate_proposals,
    }
