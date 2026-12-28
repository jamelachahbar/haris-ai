from __future__ import annotations

import fnmatch
from dataclasses import dataclass
from datetime import datetime, time, timezone
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo

import yaml


DEFAULT_POLICY_PATH = (
    Path(__file__).resolve().parents[2] / "config" / "policies" / "default.yaml"
)
_ACTIONS = {
    "vm_resize",
    "vm_deallocate",
    "delete_unattached_disk",
    "set_tag",
    "buy_reservation",
}


@dataclass(frozen=True)
class Decision:
    outcome: str
    reasons: list[str]
    approvals_required: int = 0

    @property
    def allow(self) -> bool:
        return self.outcome == "allow"


def load_policy(path: str | Path | None = None) -> dict[str, Any]:
    policy_path = Path(path) if path else DEFAULT_POLICY_PATH
    with policy_path.open("r", encoding="utf-8") as policy_file:
        policy = yaml.safe_load(policy_file)
    if not isinstance(policy, dict):
        raise ValueError(f"Policy file must contain a mapping: {policy_path}")
    return policy


def _value(action: Any, key: str, default: Any = None) -> Any:
    if isinstance(action, Mapping):
        return action.get(key, default)
    return getattr(action, key, default)


def _user_value(user: Any, key: str, default: Any = None) -> Any:
    if isinstance(user, Mapping):
        return user.get(key, default)
    return getattr(user, key, default)


def _environments(action: Any) -> list[str]:
    environments: list[str] = []
    explicit = _value(action, "environment")
    if explicit:
        environments.append(str(explicit).strip().lower())
    for state_name in ("current", "proposed"):
        state = _value(action, state_name, {}) or {}
        tags = state.get("tags", {}) if isinstance(state, Mapping) else {}
        if isinstance(tags, Mapping):
            environments.extend(
                str(value).strip().lower()
                for name, value in tags.items()
                if str(name).lower() == "environment" and str(value).strip()
            )
    return environments or ["development"]


def _policy_environment(environments: list[str]) -> str:
    for production_name in ("prod", "production"):
        if production_name in environments:
            return production_name
    return environments[0]


def _resource_scope(resource_id: str) -> tuple[str, str] | None:
    segments = [segment for segment in resource_id.strip("/").split("/") if segment]
    lowered = [segment.lower() for segment in segments]
    if len(segments) < 2 or lowered[0] != "subscriptions":
        return None
    subscription = segments[1]
    if not subscription:
        return None
    resource_group = ""
    if len(segments) > 2:
        if len(segments) < 4 or lowered[2] != "resourcegroups" or not segments[3]:
            return None
        resource_group = segments[3]
    return subscription, resource_group


def _has_required_tags(action: Any, required: list[str]) -> list[str]:
    current = _value(action, "current", {}) or {}
    proposed = _value(action, "proposed", {}) or {}
    proposed_tags = proposed.get("tags") if isinstance(proposed, Mapping) else None
    current_tags = current.get("tags", {}) if isinstance(current, Mapping) else {}
    source = proposed_tags if isinstance(proposed_tags, Mapping) else current_tags
    tags = (
        {str(key).lower(): str(value) for key, value in source.items()}
        if isinstance(source, Mapping)
        else {}
    )
    return [tag for tag in required if not tags.get(tag.lower(), "").strip()]


def _inside_window(action: Any, window: Mapping[str, Any]) -> bool:
    requested_at = _value(action, "requested_at")
    if isinstance(requested_at, str):
        requested_at = datetime.fromisoformat(requested_at.replace("Z", "+00:00"))
    if not isinstance(requested_at, datetime):
        requested_at = datetime.now(timezone.utc)
    if requested_at.tzinfo is None:
        requested_at = requested_at.replace(tzinfo=timezone.utc)
    local_time = requested_at.astimezone(ZoneInfo(str(window["timezone"])))
    weekdays = window.get("weekdays", [])
    start = time.fromisoformat(str(window["start"]))
    end = time.fromisoformat(str(window["end"]))
    return local_time.isoweekday() in weekdays and start <= local_time.time() < end


def evaluate(
    action: Any,
    user: Any,
    policy: Mapping[str, Any] | None = None,
) -> Decision:
    """Evaluate an action against policy-as-code; never performs the action."""
    rules = dict(policy) if policy is not None else load_policy()
    reasons: list[str] = []
    outcome = "allow"

    raw_action_type = _value(action, "type", "")
    action_type = str(getattr(raw_action_type, "value", raw_action_type)).lower()
    allowed_types = {str(value).lower() for value in rules.get("allowed_action_types", [])}
    if action_type not in _ACTIONS or action_type not in allowed_types:
        reasons.append(f"Action type '{action_type or 'unknown'}' is not allowed.")
        outcome = "deny"

    resource_id = str(_value(action, "target_resource_id", ""))
    scope = _resource_scope(resource_id)
    if scope is None:
        reasons.append("Target resource id must include a subscription and resource group.")
        outcome = "deny"
    else:
        subscription, resource_group = scope
        scope_rules = rules.get("scopes", {})
        subscription_patterns = scope_rules.get("subscriptions", ["*"])
        group_patterns = scope_rules.get("resource_groups", ["*"])
        if not any(fnmatch.fnmatchcase(subscription.lower(), str(pattern).lower())
                   for pattern in subscription_patterns):
            reasons.append(f"Subscription '{subscription}' is outside allowed scopes.")
            outcome = "deny"
        if resource_group and not any(
            fnmatch.fnmatchcase(resource_group.lower(), str(pattern).lower())
            for pattern in group_patterns
        ):
            reasons.append(f"Resource group '{resource_group}' is outside allowed scopes.")
            outcome = "deny"
        if not resource_group and action_type != "buy_reservation":
            reasons.append("A resource group is required for this action type.")
            outcome = "deny"

    environments = _environments(action)
    environment = _policy_environment(environments)
    excluded = {str(item).lower() for item in rules.get("excluded_environments", [])}
    excluded_targets = sorted(set(environments) & excluded)
    if excluded_targets:
        reasons.append(
            f"Environment(s) {', '.join(excluded_targets)} are excluded by policy."
        )
        outcome = "deny"

    required_tags = rules.get("required_tags_by_environment", {}).get(environment, [])
    missing_tags = _has_required_tags(action, required_tags)
    if missing_tags:
        reasons.append(f"Required tags are missing: {', '.join(missing_tags)}.")
        outcome = "deny"

    role = str(
        _user_value(user, "approver_role")
        or _user_value(user, "role")
        or "analyst"
    ).lower()
    limits = rules.get("max_monthly_impact_usd_by_approver_role", {})
    limit = float(limits.get(role, limits.get("default", 0)))
    raw_impact = _value(action, "monthly_impact_usd")
    if raw_impact is None:
        reasons.append("Monthly impact is required for the approver-role limit check.")
        outcome = "deny"
    else:
        impact = float(raw_impact)
        if impact < 0:
            reasons.append("Monthly impact cannot be negative.")
            outcome = "deny"
        elif impact > limit:
            reasons.append(
                f"Monthly impact ${impact:.2f} exceeds the {role} limit of ${limit:.2f}."
            )
            outcome = "deny"

    approvals = rules.get("approvals_required", {})
    approvals_required = int(approvals.get(environment, approvals.get("default", 1)))
    if outcome != "deny":
        window = rules.get("change_windows", {}).get(environment)
        if window and not _inside_window(action, window):
            effect = str(window.get("outside_window", "require_approval")).lower()
            reasons.append(f"Action is outside the {environment} change window.")
            if effect == "deny":
                outcome = "deny"
            elif effect == "require_approval":
                outcome = "require_approval"
                approvals_required = max(approvals_required, 1)
        if outcome == "allow":
            reasons.append(f"{approvals_required} approval(s) required before execution.")
            outcome = "require_approval"

    return Decision(
        outcome=outcome,
        reasons=reasons,
        approvals_required=approvals_required if outcome != "deny" else 0,
    )
