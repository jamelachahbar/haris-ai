"""Server-owned availability policy for unreleased FinOps features."""

from __future__ import annotations

import json
import os
from typing import cast


FEATURES = {
    "action_center": "ACTION_CENTER_MODE",
    "weekly_insights": "WEEKLY_INSIGHTS_MODE",
    "savings_ledger": "SAVINGS_LEDGER_MODE",
    "preflight": "PREFLIGHT_MODE",
}
IDENTITY_TENANT_UNSET = object()


class FeatureDisabled(PermissionError):
    def __init__(self, feature: str):
        super().__init__(f"Feature unavailable: {feature}")
        self.feature = feature


def _configured_list(name: str) -> list:
    try:
        value = json.loads(os.getenv(name, "[]"))
    except (ValueError, TypeError):
        return []
    return value if isinstance(value, list) else []


def _preview_principals() -> list:
    """JSON ``[{user_id, tenant_id}]``, or the documented comma-separated Entra object ids."""
    raw = os.getenv("FEATURE_PREVIEW_PRINCIPALS", "").strip()
    if raw.startswith("["):
        return _configured_list("FEATURE_PREVIEW_PRINCIPALS")
    tenant = os.getenv("ENTRA_TENANT_ID", "").strip()
    if not raw or not tenant:
        return []
    # Bare object ids only match Entra users of this deployment's tenant.
    return [{"user_id": oid, "tenant_id": tenant} for oid in (part.strip() for part in raw.split(",")) if oid]


def feature_enabled(feature: str, user_id: str | None = None, tenant_id: str | None = None) -> bool:
    setting = FEATURES.get(feature)
    if not setting:
        return False
    mode = os.getenv(setting, "off").strip().lower()
    if mode == "public":
        return True
    if mode != "preview" or not user_id:
        return False
    if tenant_id and tenant_id in _configured_list("FEATURE_PREVIEW_TENANTS"):
        return True
    return any(
        isinstance(principal, dict)
        and principal.get("user_id") == user_id
        and "tenant_id" in principal
        and principal["tenant_id"] == tenant_id
        for principal in _preview_principals()
    )


def require_feature(feature: str, user_id: str | None = None, tenant_id: str | None = None) -> None:
    if not feature_enabled(feature, user_id, tenant_id):
        raise FeatureDisabled(feature)


def capabilities(user_id: str, tenant_id: str | None) -> dict[str, bool]:
    return {feature: feature_enabled(feature, user_id, tenant_id) for feature in FEATURES}


def switch_enabled(name: str) -> bool:
    return os.getenv(name, "false").strip().lower() == "true"


def require_job_access(
    user_id: str | None,
    tenant_id: str | None,
    *,
    feature_tenant_id: str | None | object = IDENTITY_TENANT_UNSET,
) -> None:
    policy_tenant_id = tenant_id if feature_tenant_id is IDENTITY_TENANT_UNSET else cast(str | None, feature_tenant_id)
    require_feature("weekly_insights", user_id, policy_tenant_id)
    if not switch_enabled("WEEKLY_INSIGHTS_GENERATION_ENABLED"):
        raise FeatureDisabled("weekly_insights_generation")


def notifications_enabled(
    user_id: str | None,
    tenant_id: str | None,
    *,
    feature_tenant_id: str | None | object = IDENTITY_TENANT_UNSET,
) -> bool:
    policy_tenant_id = tenant_id if feature_tenant_id is IDENTITY_TENANT_UNSET else cast(str | None, feature_tenant_id)
    return feature_enabled("weekly_insights", user_id, policy_tenant_id) and switch_enabled("WEEKLY_INSIGHTS_NOTIFICATIONS_ENABLED")