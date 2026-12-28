from fastapi import Depends, HTTPException, Request

from auth.dependencies import get_current_user
from services.feature_policy import feature_enabled


def user_feature_enabled(feature: str, user) -> bool:
    user_id = user.get("user_id") if isinstance(user, dict) else user.user_id
    tenant_id = user.get("tenant_id") if isinstance(user, dict) else user.tenant_id
    return feature_enabled(feature, user_id, tenant_id)


def require_weekly_insights(user=Depends(get_current_user)):
    if not user_feature_enabled("weekly_insights", user):
        raise HTTPException(status_code=404, detail="Feature unavailable.")


def require_action_access(request: Request, user=Depends(get_current_user)):
    route_path = request.scope["route"].path
    if route_path == "/api/actions/ledger/resource-timeline":
        allowed = user_feature_enabled("action_center", user) or user_feature_enabled("savings_ledger", user)
    elif route_path.startswith("/api/actions/ledger"):
        allowed = user_feature_enabled("savings_ledger", user)
    else:
        allowed = user_feature_enabled("action_center", user)
    if not allowed:
        raise HTTPException(status_code=404, detail="Feature unavailable.")


def hide_action_center_summary_fields(summary: dict) -> dict:
    limit = summary.get("summary_record_limit_per_type")
    items = summary.get("items")
    measurements_complete = isinstance(items, list) and isinstance(limit, int) and len(items) < limit
    return {
        **summary,
        "estimated_monthly_savings_usd": 0,
        "proposal_count": 0,
        "excluded_estimate_count": 0,
        "estimate_proposals": [],
        "items": hide_action_center_ledger_records(items),
        "summary_complete": measurements_complete,
    }


def hide_action_center_ledger_records(entries):
    if not isinstance(entries, list):
        return entries
    references = {"action_id", "conflicting_action_ids", "source_action_id", "supersedes", "superseded_by"}
    redacted = []
    for entry in entries:
        if not isinstance(entry, dict):
            redacted.append(entry)
            continue
        record = {key: value for key, value in entry.items() if key not in references}
        details = record.get("details")
        if isinstance(details, dict):
            record["details"] = {key: value for key, value in details.items() if key not in references}
        redacted.append(record)
    return redacted


def hide_action_proposals_from_timeline(page):
    def filter_entries(entries):
        filtered = []
        for entry in entries:
            if entry.kind == "proposal":
                continue
            record = dict(entry.record)
            for key in ("action_id", "conflicting_action_ids", "source_action_id", "supersedes", "superseded_by"):
                record.pop(key, None)
            details = record.get("details")
            if isinstance(details, dict):
                record["details"] = {
                    key: value for key, value in details.items()
                    if key not in {"action_id", "conflicting_action_ids", "source_action_id", "supersedes", "superseded_by"}
                }
            filtered.append(entry.model_copy(update={
                "record": record,
                "linked_action_state": "not_applicable",
                "conflicts": [],
            }))
        return filtered

    resources = [group.model_copy(update={"entries": filter_entries(group.entries)}) for group in page.resources]
    invalid_resources = [
        item.model_copy(update={"entry": filter_entries([item.entry])[0]})
        for item in page.invalid_resources if item.entry.kind != "proposal"
    ]
    returned_count = sum(len(group.entries) for group in resources) + len(invalid_resources)
    return page.model_copy(update={
        "resources": resources,
        "invalid_resources": invalid_resources,
        "returned_count": returned_count,
    })