from __future__ import annotations

import copy
import fnmatch
import hashlib
import json
import os
import re
import threading
from dataclasses import dataclass
from typing import Any

from services.actions.models import (
    ActionExecutionFailure,
    ActionProposal,
    ExecutedAs,
    UserAuthorization,
    validated_set_tag_tags,
    validated_vm_size,
)

_RESOURCE_PARTS = re.compile(
    r"^/subscriptions/([^/]+)/resourceGroups/([^/]+)/providers/"
    r"([^/]+)/(.+)$",
    re.IGNORECASE,
)
_SUBSCRIPTION_ID = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]{0,127}$")
_CLIENTS: dict[tuple[str, str], Any] = {}
_CLIENT_LOCK = threading.Lock()


@dataclass(frozen=True)
class ArmScope:
    scope: str
    subscription_id: str
    resource_group: str | None = None
    provider: str | None = None
    resource_path: str | None = None


def _resource_parts(resource_id: str) -> tuple[str, str, str, str]:
    match = _RESOURCE_PARTS.fullmatch(resource_id.strip())
    if not match:
        raise ValueError("Action target must be a resource inside an Azure resource group")
    return match.group(1), match.group(2), match.group(3), match.group(4)


def _arm_scope(scope: str) -> ArmScope:
    if not isinstance(scope, str):
        raise ValueError("Action target scope must be an ARM resource ID string")
    value = scope.strip()
    if not value.startswith("/"):
        raise ValueError("Action target scope must start with /subscriptions/{subscriptionId}")
    if any(marker in value for marker in ("?", "#", "\\")):
        raise ValueError("Action target scope must not include query strings, fragments, or backslashes")
    segments = value.split("/")
    if any(
        segment in {"", ".", ".."} or re.search(r"%(?:2e|2f|5c)", segment, re.I)
        for segment in segments[1:]
    ):
        raise ValueError("Action target scope must not contain empty or traversal path segments")
    lowered = [segment.casefold() for segment in segments]
    if len(segments) < 3 or lowered[1] != "subscriptions":
        if len(segments) >= 2 and lowered[1] in {"providers", "managementgroups"}:
            raise ValueError("Management group and tenant scopes are not supported for this action")
        raise ValueError("Action target scope must be a subscription, resource group, or resource ARM ID")
    subscription_id = segments[2]
    if not _SUBSCRIPTION_ID.fullmatch(subscription_id):
        raise ValueError("Action target scope has a malformed subscription id")
    if len(segments) == 3:
        return ArmScope(scope=value, subscription_id=subscription_id)
    if len(segments) < 5 or lowered[3] != "resourcegroups":
        raise ValueError("Action target scope must be a subscription, resource group, or resource ARM ID")
    resource_group = segments[4]
    if len(segments) == 5:
        return ArmScope(scope=value, subscription_id=subscription_id, resource_group=resource_group)
    if len(segments) < 8 or lowered[5] != "providers":
        raise ValueError("Resource scopes must include /providers/{namespace}/{type}/{name}")
    provider = segments[6]
    resource_path_segments = segments[7:]
    if len(resource_path_segments) < 2 or len(resource_path_segments) % 2 != 0:
        raise ValueError("Resource scopes must contain type/name pairs after the provider namespace")
    return ArmScope(
        scope=value,
        subscription_id=subscription_id,
        resource_group=resource_group,
        provider=provider,
        resource_path="/".join(resource_path_segments),
    )


def _as_dict(value: Any) -> dict[str, Any]:
    if hasattr(value, "as_dict"):
        return value.as_dict()
    if hasattr(value, "to_dict"):
        return value.to_dict()
    return {"result": str(value)}


def _sku_capabilities(sku: Any) -> dict[str, str]:
    return {
        str(getattr(capability, "name", "")).casefold(): str(getattr(capability, "value", ""))
        for capability in (getattr(sku, "capabilities", None) or [])
    }


def _cap_number(capabilities: dict[str, str], name: str) -> int | None:
    try:
        value = int(capabilities[name.casefold()])
        return value if value >= 0 else None
    except (KeyError, TypeError, ValueError):
        return None


def _resize_constraints(vm, instance_view, sku, current_sku, sizes, usages, location, zones, power_state):
    capabilities = _sku_capabilities(sku)
    current_caps = _sku_capabilities(current_sku)
    checks: dict[str, Any] = {}

    def record(name, status="unknown", **evidence):
        checks[name] = {"status": status, **evidence}

    target_name = str(getattr(sku, "name", ""))
    record("current_cluster_sizes", "unknown" if sizes is None else (
        "listed" if any(str(getattr(size, "name", "")).casefold() == target_name.casefold() for size in sizes)
        else "not_listed"
    ), message="A size list is not a reservation or capacity guarantee; deallocation may be needed.")

    location_info = [info for info in (getattr(sku, "location_info", None) or [])
                     if str(getattr(info, "location", "")).casefold() == location.casefold()]
    supported_zones = {str(zone) for info in location_info for zone in (getattr(info, "zones", None) or [])}
    record("zone_support", "not_applicable" if not zones else (
        "supported" if set(zones).issubset(supported_zones) else "blocked"
        if location_info and all(getattr(info, "zones", None) is not None for info in location_info) else "unknown"
    ), requested_zones=zones, catalog_zones=sorted(supported_zones))
    applicable_restrictions = []
    restrictions = getattr(sku, "restrictions", None)
    ambiguous_restrictions = restrictions is None
    for restriction in (restrictions or []):
        kind = str(getattr(getattr(restriction, "type", None), "value", getattr(restriction, "type", ""))).casefold()
        info = getattr(restriction, "restriction_info", None)
        locations = list(getattr(info, "locations", None) or [])
        values = list(getattr(restriction, "values", None) or [])
        region_values = locations or values
        regions = {re.sub(r"\s+", "", str(value)).casefold() for value in region_values}
        valid_regions = {region for region in regions if re.fullmatch(r"[a-z][a-z0-9]+", region)}
        requested_region = re.sub(r"\s+", "", location).casefold()
        region_matches = requested_region in valid_regions
        region_unknown = not valid_regions or regions != valid_regions
        if not region_matches and not region_unknown:
            continue
        if kind == "location":
            applies = region_matches
            ambiguous_restrictions |= not region_matches
        elif kind == "zone":
            restricted_zones = list(getattr(info, "zones", None) or [])
            applies = region_matches and bool(set(zones) & set(map(str, restricted_zones)))
            ambiguous_restrictions |= bool(zones and (not region_matches or not restricted_zones))
        else:
            applies = False
            ambiguous_restrictions = True
        if applies:
            applicable_restrictions.append(str(getattr(restriction, "reason_code", "restricted")))
    record("subscription_restrictions", "blocked" if applicable_restrictions else (
        "unknown" if ambiguous_restrictions else "none_reported"
    ), applicable=applicable_restrictions)

    architecture = current_caps.get("cpuarchitecture")
    target_arch = capabilities.get("cpuarchitecture")
    record("architecture", "unknown" if not architecture or not target_arch else (
        "supported" if architecture.casefold() == target_arch.casefold() else "blocked"
    ), current=architecture, target=target_arch)
    generation = getattr(instance_view, "hyper_v_generation", None)
    generation = getattr(generation, "value", generation)
    supported_generations = capabilities.get("hypervgenerations", "").split(",")
    record("hyper_v_generation", "unknown" if not generation or not capabilities.get("hypervgenerations") else (
        "supported" if str(generation).casefold() in {entry.strip().casefold() for entry in supported_generations} else "blocked"
    ), current=generation, target=supported_generations)

    storage = getattr(vm, "storage_profile", None)
    disks = getattr(storage, "data_disks", None)
    maximum_disks = _cap_number(capabilities, "MaxDataDiskCount")
    record("data_disk_count", "unknown" if disks is None or maximum_disks is None else (
        "supported" if len(disks) <= maximum_disks else "blocked"
    ), count=len(disks) if disks is not None else None, maximum=maximum_disks)
    os_disk = getattr(storage, "os_disk", None)
    all_disks = ([os_disk] if os_disk else []) + list(disks or [])
    disk_types = [getattr(getattr(disk, "managed_disk", None), "storage_account_type", None) for disk in all_disks]
    disk_types = [str(getattr(kind, "value", kind)) for kind in disk_types if kind]
    premium_required = any(kind.startswith("Premium") for kind in disk_types)
    ultra_required = any(kind.startswith("Ultra") for kind in disk_types) or bool(
        getattr(getattr(vm, "additional_capabilities", None), "ultra_ssd_enabled", False)
    )
    for name, required, cap_name in [
        ("premium_storage", premium_required, "premiumio"),
        ("ultra_storage", ultra_required, "ultrassdavailable"),
    ]:
        capability = capabilities.get(cap_name, "").casefold()
        if name == "ultra_storage" and required and zones:
            zone_support = {}
            for info in location_info:
                for detail in (getattr(info, "zone_details", None) or []):
                    zone_caps = _sku_capabilities(detail)
                    for zone in (getattr(detail, "name", None) or []):
                        zone_support[str(zone)] = zone_caps.get("ultrassdavailable", "").casefold()
            observed = [zone_support.get(zone, "") for zone in zones]
            capability = "false" if "false" in observed else "true" if all(value == "true" for value in observed) else ""
        record(name, ("supported" if capability == "true" else "blocked" if capability == "false" else "unknown")
               if required else "not_required" if storage is not None and len(disk_types) == len(all_disks) else "unknown")
    diff_settings = getattr(os_disk, "diff_disk_settings", None)
    option = getattr(diff_settings, "option", None)
    ephemeral = str(getattr(option, "value", option)).casefold() == "local"
    placement = getattr(diff_settings, "placement", None)
    placement = getattr(placement, "value", placement)
    ephemeral_cap = capabilities.get("ephemeralosdisksupported", "").casefold()
    record("ephemeral_os_disk", ("supported" if ephemeral_cap == "true" else "blocked" if ephemeral_cap == "false" else "unknown")
           if ephemeral else "not_required" if os_disk is not None else "unknown", placement=placement)
    placement_cap = {
        "cachedisk": ("CachedDiskBytes", 1),
        "resourcedisk": ("MaxResourceVolumeMB", 1024 * 1024),
        "nvmedisk": ("NvmeDiskSizeInMiB", 1024 * 1024),
    }.get(str(placement or "").casefold())
    disk_size_gb = getattr(os_disk, "disk_size_gb", None)
    placement_capacity = _cap_number(capabilities, placement_cap[0]) if placement_cap else None
    placement_bytes = placement_capacity * placement_cap[1] if placement_capacity is not None else None
    record("ephemeral_disk_placement", ("supported" if placement_bytes >= disk_size_gb * 1024 ** 3 else "blocked")
           if ephemeral and placement_bytes is not None and isinstance(disk_size_gb, (int, float)) and disk_size_gb > 0
           else "not_required" if not ephemeral and os_disk else "unknown",
           placement=placement, catalog_capacity_bytes=placement_bytes, os_disk_size_gb=disk_size_gb)
    security = getattr(getattr(vm, "security_profile", None), "security_type", None)
    security = str(getattr(security, "value", security) or "")
    trusted_disabled = capabilities.get("trustedlaunchdisabled", "").casefold()
    record("security_type", "blocked" if security.casefold() == "trustedlaunch" and trusted_disabled == "true" else (
        "not_required" if security.casefold() == "standard" else "unknown"
    ), current=security or None, message="Security/image-specific eligibility is not fully established by SKU capabilities.")
    encryption_required = getattr(getattr(vm, "security_profile", None), "encryption_at_host", None)
    encryption_cap = capabilities.get("encryptionathostsupported", "").casefold()
    record("encryption_at_host", ("supported" if encryption_cap == "true" else "blocked" if encryption_cap == "false" else "unknown")
           if encryption_required is True else "not_required" if encryption_required is False else "unknown")
    record("accelerated_networking", message="NIC settings were not read; accelerated networking compatibility is unknown.")

    target_cores = _cap_number(capabilities, "vCPUs")
    current_cores = _cap_number(current_caps, "vCPUs")
    family = getattr(sku, "family", None)
    current_family = getattr(current_sku, "family", None)
    allocated = power_state.casefold() in {"running", "stopped"}
    deallocated = power_state.casefold() == "deallocated"
    delta = max(0, target_cores - current_cores) if allocated and target_cores is not None and current_cores is not None else target_cores if deallocated else None
    family_delta = delta if family and current_family and str(family).casefold() == str(current_family).casefold() else (
        target_cores if deallocated or (family and current_family and allocated) else None
    )
    usage_by_name = {str(getattr(getattr(usage, "name", None), "value", "")).casefold(): usage for usage in (usages or [])}
    quota_checks = {}
    for label, usage_name, required in [("regional_vcpus", "cores", delta), ("target_family_vcpus", str(family or "").casefold(), family_delta)]:
        usage = usage_by_name.get(usage_name)
        used, limit = getattr(usage, "current_value", None), getattr(usage, "limit", None)
        headroom = limit - used if isinstance(limit, (int, float)) and isinstance(used, (int, float)) else None
        quota_checks[label] = {"status": "unknown" if headroom is None or required is None else (
            "sufficient" if headroom >= required else "blocked"), "required_net_additional": required,
            "headroom": headroom, "usage_name": usage_name or None}
    quota = {"status": "blocked" if any(check["status"] == "blocked" for check in quota_checks.values()) else (
        "sufficient" if all(check["status"] == "sufficient" for check in quota_checks.values()) else "unknown"
    ), "checks": quota_checks, "target_vcpus": target_cores,
        "target_vcpus_available": _cap_number(capabilities, "vCPUsAvailable"),
        "message": "Quota uses catalog vCPUs and family, not size-name inference. Capacity remains unverified."}
    return checks, quota


def _tags_from_result(value: Any) -> dict[str, str]:
    properties = getattr(value, "properties", None)
    tags = getattr(properties, "tags", None) if properties is not None else None
    if tags is None and isinstance(value, dict):
        properties = value.get("properties")
        if isinstance(properties, dict):
            tags = properties.get("tags")
        else:
            tags = value.get("tags")
    return dict(tags) if isinstance(tags, dict) else {}


def _provider_request_id(exc: Exception) -> str | None:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None) or {}
    for name in ("x-ms-request-id", "x-ms-correlation-request-id", "request-id"):
        value = headers.get(name)
        if value:
            return str(value)
    return None


def _safe_exception_text(exc: Exception, limit: int = 300) -> str:
    text = re.sub(r"[\r\n\t]+", " ", str(exc)).strip()
    text = re.sub(r"\s{2,}", " ", text)
    if len(text) > limit:
        return text[: limit - 1].rstrip() + "…"
    return text


def _is_credential_error(exc: Exception) -> bool:
    try:
        from azure.core.exceptions import ClientAuthenticationError
        from azure.identity import CredentialUnavailableError
    except Exception:
        credential_types: tuple[type[BaseException], ...] = ()
    else:
        credential_types = (ClientAuthenticationError, CredentialUnavailableError)
    if credential_types and isinstance(exc, credential_types):
        return True
    name = exc.__class__.__name__.casefold()
    return "credential" in name or "authentication" in name


def execution_failure_from_exception(
    exc: Exception,
    *,
    stage: str,
    operation_submitted: bool,
    definite_rejection: bool = False,
    execution_identity: str = "managed_identity",
) -> ActionExecutionFailure:
    if isinstance(exc, ActionExecutorError):
        if operation_submitted:
            # A later token refresh failure cannot erase dispatch evidence.
            return exc.failure.model_copy(update={
                "code": "azure_operation_outcome_unknown",
                "message": "Execution authentication became unavailable after operation dispatch. Operation outcome is unknown; reconcile the resource before any retry.",
                "stage": stage,
                "operation_outcome": "unknown",
                "retry_safe": False,
            })
        return exc.failure
    status_code = getattr(exc, "status_code", None)
    error = getattr(exc, "error", None)
    provider_error_code = getattr(error, "code", None)
    request_id = _provider_request_id(exc)

    if status_code is None and (
        isinstance(exc, ValueError) or exc.__class__.__name__ == "InvalidActionPayload"
    ):
        code = "invalid_action_target"
        message = f"Invalid action target: {_safe_exception_text(exc)}"
    elif status_code is None and _is_credential_error(exc):
        if execution_identity == "obo":
            code = "obo_token_exchange_failed"
            message = (
                "Could not obtain a user ARM token for Azure execution. Sign in again "
                "and verify admin consent for Azure Service Management user_impersonation."
            )
        else:
            code = "execution_identity_unavailable"
            message = (
                "Azure execution credential is unavailable. Verify managed identity "
                "configuration and Azure role assignment."
            )
    elif status_code == 403:
        code = "azure_authorization_failed"
        message = (
            "Azure denied the backend managed identity. Verify its write role on the "
            "target resource scope."
        )
    elif status_code == 404:
        code = "azure_target_not_found"
        message = "Azure could not find the target resource at execution time."
    elif status_code == 409:
        code = "azure_conflict"
        message = "Azure rejected the change because the target resource is in a conflicting state."
    elif status_code == 429:
        code = "azure_throttled"
        message = "Azure throttled the change. Review the recorded request before retrying."
    elif status_code is not None:
        code = "azure_provider_error"
        message = "Azure rejected the requested resource change."
    else:
        code = "azure_execution_error"
        message = "The Azure resource change did not complete successfully."

    rejected = definite_rejection or (
        not operation_submitted
        and status_code is not None
        and 400 <= status_code < 500
    )
    operation_outcome = (
        "rejected"
        if rejected
        else ("unknown" if operation_submitted else "not_started")
    )
    if operation_outcome == "unknown":
        code = "azure_operation_outcome_unknown"
        message = (
            "Azure operation outcome is unknown. Reconcile the target resource before any retry."
        )

    target_scope = None
    missing_action = None
    if (status_code == 403 and execution_identity == "obo"
            and str(provider_error_code).casefold() == "authorizationfailed"):
        # Extract only the exact ARM action/scope, never echo the raw provider body.
        provider_message = str(getattr(error, "message", "") or str(exc))
        action_match = re.search(r"action ['\"]([^'\"]+)['\"]", provider_message, re.I)
        scope_match = re.search(r"scope ['\"]([^'\"]+)['\"]", provider_message, re.I)
        missing_action = action_match.group(1) if action_match else None
        target_scope = scope_match.group(1) if scope_match else None
        code = "user_lacks_write_on_scope"
        message = (
            "Azure denied this user's requested action on the target scope. Review user access; preflight is not a permission guarantee."
        )
        if operation_outcome == "unknown":
            message += " Operation outcome remains unknown; reconcile the resource before any retry."

    return ActionExecutionFailure(
        target_scope=target_scope,
        missing_action=missing_action,
        code=code,
        message=message,
        stage=stage,
        operation_outcome=operation_outcome,
        retry_safe=False,
        provider_status_code=status_code,
        provider_error_code=str(provider_error_code) if provider_error_code else None,
        provider_request_id=request_id,
    )


class ActionExecutorError(Exception):
    def __init__(self, failure: ActionExecutionFailure):
        self.failure = failure
        super().__init__(failure.message)


def _submission_was_definitely_rejected(exc: Exception) -> bool:
    status_code = getattr(exc, "status_code", None)
    return status_code in {400, 401, 403, 404, 409, 412, 422, 429}


class ActionExecutor:
    enabled = False
    simulated = False

    def preflight(self, proposal: ActionProposal) -> dict[str, Any]:
        return {
            "mode": "read_only_preflight",
            "action_id": proposal.id,
            "target_resource_id": proposal.target_resource_id,
            "live_state": {"status": "not_checked"},
            "requested_size": {"status": "not_checked"},
            "compatibility_assessment": {"status": "not_checked"},
            "authorization": {
                "status": "not_verified",
                "message": "Write authorization is not tested by preflight.",
            },
            "quota": {"status": "not_verified"},
            "capacity": {"status": "not_verified"},
            "operation_simulation": {
                "status": "not_performed",
                "reason": "No resource mutation or faithful operation simulation was performed.",
            },
            "simulated": False,
        }

    def dry_run(self, proposal: ActionProposal) -> dict[str, Any]:
        return {
            "mode": "dry_run",
            "action_id": proposal.id,
            "changes": {
                "current": proposal.current,
                "proposed": proposal.proposed,
            },
            "operation_simulated": False,
            "arm_what_if": {
                "status": "not_requested",
                "reason": "This is a change summary, not an Azure operation simulation.",
            },
        }

    def execute(self, proposal: ActionProposal, idempotency_key: str) -> dict[str, Any]:
        raise RuntimeError("Azure action execution is disabled")

    def rollback_notes(self, proposal: ActionProposal) -> str:
        return "No Azure mutation was performed."


class DemoActionExecutor(ActionExecutor):
    enabled = True
    simulated = True

    def preflight(self, proposal: ActionProposal) -> dict[str, Any]:
        result = super().preflight(proposal)
        result["mode"] = "demo"
        result["simulated"] = True
        result["quota"]["status"] = "not_checked"
        result["capacity"]["status"] = "not_checked"
        result["operation_simulation"]["reason"] = (
            "Demo mode made no Azure read or write calls."
        )
        return result

    def dry_run(self, proposal: ActionProposal) -> dict[str, Any]:
        return {
            "mode": "demo",
            "action_id": proposal.id,
            "changes": {
                "current": proposal.current,
                "proposed": proposal.proposed,
            },
            "operation_simulated": True,
            "simulation_scope": "demo_only",
            "arm_what_if": {
                "status": "not_performed",
                "reason": "Demo mode does not call ARM deployment what-if.",
            },
        }

    def execute(self, proposal: ActionProposal, idempotency_key: str) -> dict[str, Any]:
        return {
            "simulated": True,
            "action_id": proposal.id,
            "idempotency_key": idempotency_key,
            "message": "Demo mode simulated action; no Azure resource was changed.",
        }

    def rollback_notes(self, proposal: ActionProposal) -> str:
        return "Demo execution made no resource changes; no rollback is required."


class AzureActionExecutor(ActionExecutor):
    enabled = True

    def __init__(self):
        self.read_only = False
        self._credential = None
        self._request_clients: dict[tuple[str, str], Any] = {}
        self.execution_identity: str | None = None
        self.executed_as: ExecutedAs | None = None

    def for_user(self, user: Any) -> AzureActionExecutor:
        from services.actions.execution_identity import execution_identity_mode, user_credential

        # A factory may return a shared executor; never mutate it with caller state.
        executor = copy.copy(self)
        executor._request_clients = {}
        executor.execution_identity = execution_identity_mode()
        executor.executed_as = None
        executor._credential = None
        if executor.execution_identity == "obo":
            executor._credential = user_credential(user)
            executor.executed_as = executor._credential.executed_as
        return executor

    def _require_execution_identity(self) -> None:
        from services.actions.execution_identity import execution_identity_mode, identity_error

        mode = self.execution_identity or execution_identity_mode()
        if mode == "obo" and self._credential is None:
            raise identity_error(
                "execution_requires_entra_user", "Sign in with Microsoft to run this as you"
            )

    def _failure(self, exc: Exception, **kwargs: Any) -> ActionExecutionFailure:
        from services.actions.execution_identity import execution_identity_mode

        return execution_failure_from_exception(
            exc, execution_identity=self.execution_identity or execution_identity_mode(), **kwargs
        )

    def user_authorization(self, proposal: ActionProposal) -> dict[str, Any]:
        """Read ARM permissions only; no write probe or deployment what-if."""
        from services.actions.execution_identity import ARM_SCOPE

        action = {
            "vm_resize": "Microsoft.Compute/virtualMachines/write",
            "vm_deallocate": "Microsoft.Compute/virtualMachines/deallocate/action",
            "delete_unattached_disk": "Microsoft.Compute/disks/delete",
            "set_tag": "Microsoft.Resources/tags/write",
        }.get(proposal.type.value, "unknown")
        scope = proposal.target_resource_id
        status = "unknown"
        message = "User permissions were not read."
        if self.execution_identity == "obo" and self._credential is not None:
            try:
                import requests

                parsed_scope = _arm_scope(scope)
                scope = parsed_scope.scope
                url = f"https://management.azure.com{scope}/providers/Microsoft.Authorization/permissions?api-version=2022-04-01"
                blocks = []
                for _ in range(10):
                    response = requests.get(
                        url,
                        headers={"Authorization": "Bearer " + self._credential.get_token(ARM_SCOPE).token},
                        timeout=15, allow_redirects=False,
                    )
                    response.raise_for_status()
                    data = response.json()
                    values = data["value"]
                    if not isinstance(values, list) or len(blocks) + len(values) > 1000:
                        raise ValueError("Unbounded permissions response")
                    blocks.extend(values)
                    next_link = data.get("nextLink")
                    if not next_link:
                        break
                    # Never send the user token to a provider-controlled redirect/host.
                    prefix = f"https://management.azure.com{scope}/providers/Microsoft.Authorization/permissions?"
                    if not isinstance(next_link, str) or not next_link.startswith(prefix):
                        raise ValueError("Invalid permissions pagination")
                    url = next_link
                else:
                    raise ValueError("Permissions page limit exceeded")
                allowed = False
                for block in blocks:
                    actions = block.get("actions", [])
                    excluded = block.get("notActions", [])
                    if (not isinstance(actions, list) or not isinstance(excluded, list)
                            or any(not isinstance(pattern, str) for pattern in actions + excluded)):
                        raise ValueError("Invalid permissions block")
                    # notActions subtracts from its own block, not another role's grant.
                    match = lambda pattern: fnmatch.fnmatchcase(action.casefold(), pattern.casefold())
                    allowed = allowed or (any(map(match, actions)) and not any(map(match, excluded)))
                status = "yes" if allowed else "no"
                message = (
                    "Returned permissions contain an allow pattern for this action. Deny assignments, conditions, policy, locks and provider checks may still block execution."
                    if allowed else "Returned permissions do not allow this action. No write was attempted."
                )
            except Exception:
                message = "Could not establish user permissions from the read-only ARM permissions endpoint. No write was attempted."
        return UserAuthorization(status=status, action=action, scope=scope, message=message).model_dump()

    def _resource_client(self, subscription_id: str):
        self._require_execution_identity()
        key = ("resource", subscription_id)
        if self._credential is not None:
            if key not in self._request_clients:
                from azure.mgmt.resource import ResourceManagementClient

                self._request_clients[key] = ResourceManagementClient(self._credential, subscription_id)
            return self._request_clients[key]
        with _CLIENT_LOCK:
            if key not in _CLIENTS:
                from azure.mgmt.resource import ResourceManagementClient
                from utils.cached_clients import get_azure_credential

                _CLIENTS[key] = ResourceManagementClient(
                    get_azure_credential(), subscription_id
                )
            return _CLIENTS[key]

    def _compute_client(self, subscription_id: str):
        self._require_execution_identity()
        key = ("compute", subscription_id)
        if self._credential is not None:
            if key not in self._request_clients:
                from azure.mgmt.compute import ComputeManagementClient

                self._request_clients[key] = ComputeManagementClient(self._credential, subscription_id)
            return self._request_clients[key]
        with _CLIENT_LOCK:
            if key not in _CLIENTS:
                from azure.mgmt.compute import ComputeManagementClient
                from utils.cached_clients import get_azure_credential

                _CLIENTS[key] = ComputeManagementClient(
                    get_azure_credential(), subscription_id
                )
            return _CLIENTS[key]

    def preflight(self, proposal: ActionProposal) -> dict[str, Any]:
        if proposal.type.value != "vm_resize":
            raise ValueError("Read-only preflight currently supports vm_resize only")
        subscription_id, resource_group, provider, remainder = _resource_parts(
            proposal.target_resource_id
        )
        resource_type, _, resource_name = remainder.partition("/")
        if (
            provider.lower() != "microsoft.compute"
            or resource_type.lower() != "virtualmachines"
            or not resource_name
            or "/" in resource_name
        ):
            raise ValueError("vm_resize requires one Microsoft.Compute virtual machine")

        requested_size = validated_vm_size(proposal.proposed)
        client = self._compute_client(subscription_id)
        vm = client.virtual_machines.get(resource_group, resource_name)
        read_errors = []
        try:
            instance_view = client.virtual_machines.instance_view(resource_group, resource_name)
        except Exception:
            instance_view = None
            read_errors.append("instance_view")
        location = str(getattr(vm, "location", "") or "")
        hardware_profile = getattr(vm, "hardware_profile", None)
        current_size = getattr(hardware_profile, "vm_size", None)
        zones = list(getattr(vm, "zones", None) or [])
        power_state = next(
            (
                str(getattr(status, "code", "")).split("/", 1)[1]
                for status in (getattr(instance_view, "statuses", None) or [])
                if str(getattr(status, "code", "")).lower().startswith("powerstate/")
            ),
            "unknown",
        )

        try:
            regional_skus = list(client.resource_skus.list(filter=f"location eq '{location}'"))
        except Exception:
            regional_skus = []
            read_errors.append("regional_skus")
        matching_skus = [
            sku
            for sku in regional_skus
            if str(getattr(sku, "name", "")).casefold()
            == requested_size.casefold()
            and str(getattr(sku, "resource_type", "virtualMachines")).casefold() == "virtualmachines"
        ]
        sku = matching_skus[0] if matching_skus else None
        current_sku = next((item for item in regional_skus
                            if str(getattr(item, "name", "")).casefold() == str(current_size).casefold()
                            and str(getattr(item, "resource_type", "virtualMachines")).casefold() == "virtualmachines"), None)
        try:
            sizes = list(client.virtual_machines.list_available_sizes(resource_group, resource_name))
        except Exception:
            sizes = None
            read_errors.append("available_sizes")
        try:
            usages = list(client.usage.list(location))
        except Exception:
            usages = None
            read_errors.append("regional_usage")
        checks, quota = _resize_constraints(
            vm, instance_view, sku, current_sku, sizes, usages, location, zones, power_state,
        )
        checks["regional_sku"] = {"status": "unknown" if "regional_skus" in read_errors else "listed" if sku else "not_listed"}
        restrictions = []
        for restriction in (getattr(sku, "restrictions", None) or []) if sku else []:
            restriction_type = getattr(restriction, "type", None)
            restrictions.append(
                {
                    "type": getattr(restriction_type, "value", restriction_type),
                    "reason_code": getattr(
                        getattr(restriction, "reason_code", None),
                        "value",
                        getattr(restriction, "reason_code", None),
                    ),
                    "values": list(getattr(restriction, "values", None) or []),
                }
            )

        failure = proposal.execution_failure
        previous_denial = bool(
            failure
            and failure.code in {"azure_authorization_failed", "user_lacks_write_on_scope"}
            and failure.operation_outcome == "rejected"
        )
        running = power_state.casefold() == "running"
        return {
            "mode": "read_only_preflight",
            "action_id": proposal.id,
            "target_resource_id": proposal.target_resource_id,
            "live_state": {
                "status": "read",
                "location": location,
                "current_size": current_size,
                "power_state": power_state,
                "zones": zones,
            },
            "requested_size": {
                "name": requested_size,
                "regional_catalog_status": "unknown" if "regional_skus" in read_errors else "listed" if sku else "not_listed",
                "restrictions": restrictions,
                "availability_assurance": "none",
            },
            "compatibility_assessment": {
                "status": "catalog_only" if sku else "not_established",
                "checks": checks,
                "constraint_status": "blocked" if any(check["status"] == "blocked" for check in checks.values()) else "partial",
                "read_errors": read_errors,
                "message": (
                    "Regional catalog membership and reported restrictions do not "
                    "establish subscription, zone, or capacity compatibility."
                    if sku
                    else "The requested size was not returned by this regional catalog read; "
                    "no broader compatibility conclusion is inferred."
                ),
            },
            "authorization": {
                "status": "previous_attempt_denied" if previous_denial else "not_verified",
                "required_action": "Microsoft.Compute/virtualMachines/write",
                "scope": proposal.target_resource_id,
                "resize_only_permission": False,
                "message": (
                    "A prior submission was rejected for authorization."
                    if previous_denial
                    else "Preflight does not test write authorization."
                ),
            },
            "quota": quota,
            "policy_and_locks": {
                "status": "not_verified",
                "message": "Policy, deny assignments and management locks were not evaluated; permission alone is not readiness.",
            },
            "capacity": {
                "status": "not_verified",
                "message": (
                    "Regional SKU listing does not establish current cluster capacity."
                ),
            },
            "operation_simulation": {
                "status": "not_performed",
                "reason": (
                    "ARM deployment what-if previews template deployments, not this "
                    "Virtual Machines Update request. No VM write was sent."
                ),
            },
            "disruption": {
                "status": "warning" if running else "not_assessed",
                "message": (
                    "Resizing a running VM can restart it; deallocation may be required "
                    "if the size is unavailable on its current cluster. No deallocation "
                    "was attempted."
                    if running
                    else "Resize disruption was not assessed."
                ),
            },
            "simulated": False,
        }

    def dry_run(self, proposal: ActionProposal) -> dict[str, Any]:
        preview = super().dry_run(proposal)
        if proposal.type.value == "vm_resize":
            preview["mode"] = "change_summary"
            preview["arm_what_if"] = {
                "status": "not_applicable",
                "reason": (
                    "ARM deployment what-if is not a faithful simulation of the "
                    "Virtual Machines Update resize request."
                ),
            }
            return preview
        template = proposal.proposed.get("arm_template")
        if not isinstance(template, dict):
            return preview
        subscription_id, resource_group, _, _ = _resource_parts(
            proposal.target_resource_id
        )
        deployment_name = "whatif-" + hashlib.sha256(
            proposal.id.encode("utf-8")
        ).hexdigest()[:24]
        response = self._resource_client(subscription_id).deployments.begin_what_if(
            resource_group,
            deployment_name,
            {
                "properties": {
                    "mode": "Incremental",
                    "template": template,
                    "parameters": proposal.proposed.get("arm_parameters", {}),
                }
            },
        ).result()
        preview["arm_what_if"] = _as_dict(response)
        return preview

    def execute(self, proposal: ActionProposal, idempotency_key: str) -> dict[str, Any]:
        if self.read_only:
            from services.actions.execution_identity import identity_error

            raise identity_error("execution_identity_unavailable", "Read-only preflight executor cannot execute writes.")
        self._require_execution_identity()
        if proposal.type.value == "buy_reservation":
            raise ValueError("buy_reservation is recommendation-only and cannot execute")
        if proposal.type.value == "set_tag":
            scope = _arm_scope(proposal.target_resource_id)
            subscription_id = scope.subscription_id
            resource_group = scope.resource_group or ""
            provider_lower = (scope.provider or "").lower()
            resource_type_lower = ""
            resource_name = ""
            if scope.resource_path:
                resource_type_lower = scope.resource_path.split("/", 1)[0].lower()
        else:
            subscription_id, resource_group, provider, remainder = _resource_parts(
                proposal.target_resource_id
            )
            resource_type, _, resource_name = remainder.partition("/")
            if not resource_type or not resource_name or "/" in resource_name:
                raise ValueError("Action target must identify one Azure resource")
            provider_lower = provider.lower()
            resource_type_lower = resource_type.lower()
        proposed = proposal.proposed

        if proposal.type.value == "vm_resize":
            if provider_lower != "microsoft.compute" or resource_type_lower != "virtualmachines":
                raise ValueError("vm_resize requires a Microsoft.Compute virtual machine")
            size = validated_vm_size(proposed)
            from azure.mgmt.compute.models import HardwareProfile, VirtualMachineUpdate

            try:
                poller = self._compute_client(subscription_id).virtual_machines.begin_update(
                    resource_group,
                    resource_name,
                    VirtualMachineUpdate(hardware_profile=HardwareProfile(vm_size=size)),
                )
            except Exception as exc:
                raise ActionExecutorError(
                    self._failure(
                        exc,
                        stage="submit",
                        operation_submitted=True,
                        definite_rejection=_submission_was_definitely_rejected(exc),
                    )
                ) from exc
        elif proposal.type.value == "vm_deallocate":
            if provider_lower != "microsoft.compute" or resource_type_lower != "virtualmachines":
                raise ValueError("vm_deallocate requires a Microsoft.Compute virtual machine")
            try:
                poller = self._compute_client(
                    subscription_id
                ).virtual_machines.begin_deallocate(resource_group, resource_name)
            except Exception as exc:
                raise ActionExecutorError(
                    self._failure(
                        exc,
                        stage="submit",
                        operation_submitted=True,
                        definite_rejection=_submission_was_definitely_rejected(exc),
                    )
                ) from exc
        elif proposal.type.value == "delete_unattached_disk":
            if provider_lower != "microsoft.compute" or resource_type_lower != "disks":
                raise ValueError("delete_unattached_disk requires a Microsoft.Compute disk")
            disk = self._compute_client(subscription_id).disks.get(resource_group, resource_name)
            if getattr(disk, "managed_by", None):
                raise ValueError("Disk is attached; refusing to delete it")
            try:
                poller = self._compute_client(subscription_id).disks.begin_delete(
                    resource_group, resource_name
                )
            except Exception as exc:
                raise ActionExecutorError(
                    self._failure(
                        exc,
                        stage="submit",
                        operation_submitted=True,
                        definite_rejection=_submission_was_definitely_rejected(exc),
                    )
                ) from exc
        elif proposal.type.value == "set_tag":
            tags = validated_set_tag_tags(proposed)
            resource_id = scope.scope
            from azure.mgmt.resource.resources.models import Tags, TagsPatchResource

            client = self._resource_client(subscription_id)
            try:
                current = client.tags.get_at_scope(resource_id)
                before_tags = _tags_from_result(current)
            except Exception as exc:
                raise ActionExecutorError(
                    self._failure(
                        exc,
                        stage="read_current",
                        operation_submitted=False,
                        definite_rejection=_submission_was_definitely_rejected(exc),
                    )
                ) from exc
            try:
                # Merge preserves unrelated tags; a generic resource PATCH can replace them.
                poller = client.tags.begin_update_at_scope(
                    resource_id,
                    TagsPatchResource(operation="Merge", properties=Tags(tags=tags)),
                )
            except Exception as exc:
                raise ActionExecutorError(
                    self._failure(
                        exc,
                        stage="submit",
                        operation_submitted=True,
                        definite_rejection=_submission_was_definitely_rejected(exc),
                    )
                ) from exc
            try:
                result = poller.result()
            except Exception as exc:
                raise ActionExecutorError(
                    self._failure(
                        exc, stage="await_result", operation_submitted=True
                    )
                ) from exc
            return {
                "idempotency_key": idempotency_key,
                "resource_id": resource_id,
                "before_tags": before_tags,
                "after_tags": _tags_from_result(result),
                "result": _as_dict(result),
            }
        else:
            raise ValueError(f"Unsupported executable action type: {proposal.type.value}")

        try:
            result = poller.result()
        except Exception as exc:
            raise ActionExecutorError(
                self._failure(
                    exc, stage="await_result", operation_submitted=True
                )
            ) from exc
        return {
            "idempotency_key": idempotency_key,
            "resource_id": proposal.target_resource_id,
            "result": _as_dict(result),
        }

    def rollback_notes(self, proposal: ActionProposal) -> str:
        current = proposal.current
        if proposal.type.value == "vm_resize":
            size = current.get("hardware_profile", {}).get("vm_size") or current.get("vm_size")
            return f"Resize back to the original VM size {size!r} after checking capacity."
        if proposal.type.value == "vm_deallocate":
            return "Start the VM again with ComputeManagementClient.virtual_machines.begin_start."
        if proposal.type.value == "set_tag":
            before_tags = (
                proposal.execution_result.get("before_tags")
                if isinstance(proposal.execution_result, dict)
                else None
            )
            if not isinstance(before_tags, dict):
                before_tags = current.get("tags", {})
            return f"Restore the prior tag set: {json.dumps(before_tags, sort_keys=True)}."
        if proposal.type.value == "delete_unattached_disk":
            return "Deletion is irreversible; restore from a retained snapshot or backup."
        return "No automatic rollback is available; use the recorded before-state."


def get_action_executor() -> ActionExecutor:
    if os.environ.get("HARIS_DEMO_MODE", "").strip().lower() in {"1", "true", "yes"}:
        return DemoActionExecutor()
    if os.environ.get("HARIS_ACTIONS_EXECUTE", "").strip().lower() in {"1", "true", "yes"}:
        return AzureActionExecutor()
    return ActionExecutor()


def get_action_preflight_executor() -> ActionExecutor:
    if os.environ.get("HARIS_DEMO_MODE", "").strip().lower() in {"1", "true", "yes"}:
        return DemoActionExecutor()
    executor = AzureActionExecutor()
    # Preserve PR8 read/chat credentials. This instance cannot submit a write.
    executor.execution_identity = "managed_identity"
    executor.read_only = True
    return executor
