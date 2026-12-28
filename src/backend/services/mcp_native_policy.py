"""Administrator policy for owner-managed native MCP references."""

import hashlib
import json
import os
from urllib.parse import urlsplit
from uuid import UUID

ARM_MCP_URL = "https://mcp.management.azure.com/"
ARM_READ_TOOLS = frozenset({
    "query_costs", "query_aks_costs", "forecast_costs", "list_dimensions",
    "list_budgets", "get_budget", "list_alerts", "list_benefit_utilization",
    "get_benefit_recommendations", "list_reservation_transactions", "get_retail_prices",
})
LEGACY_ARM_READ_TOOLS = frozenset({
    "cost_query", "get_budgets", "get_cost_forecast", "get_cost_details",
})
POLICY_METADATA_KEY = "haris_mcp_policy_v1"


def publication_marker(record: dict) -> dict:
    return {
        "version": 1, "state": record["status"], "project_scope": policy_scope(),
        "connection_id": record["project_connection_id"], "url": record["url"],
        "audience": record["audience"], "allowed_tools": sorted(record["allowed_tools"]),
        "headers": record["headers"], "revision": record["publication_revision"],
        "actor_tenant_id": record["actor_tenant_id"], "actor_object_id": record["actor_object_id"],
    }


class NativeConnectionError(ValueError):
    def __init__(self, message: str, status: str = "failed"):
        super().__init__(message)
        self.status = status


def validate_connection_target(connection_id: str, url: str):
    """Read a bounded target snapshot; Foundry may retarget after this check."""
    from collections.abc import Mapping

    from core import config
    from utils.cached_clients import get_foundry_project_client

    try:
        if not config.PROJECT_ENDPOINT:
            raise ValueError
        project = get_foundry_project_client(config.PROJECT_ENDPOINT)
        connection = project.connections.get(
            connection_id, include_credentials=False,
            connection_timeout=5, read_timeout=10, retry_total=0,
        )
        target = connection.get("target") if isinstance(connection, Mapping) else getattr(connection, "target", None)
        matches = isinstance(target, str) and canonical_url(target) == canonical_url(url)
        metadata = connection.get("metadata", {}) if isinstance(connection, Mapping) else getattr(connection, "metadata", {})
        record = approval_records().get(connection_id) if config.ENTRA_TENANT_ID else None
        revision = record.get("publication_revision") if record else None
        if not isinstance(metadata, dict):
            raise ValueError
        marker = metadata.get(POLICY_METADATA_KEY)
        if POLICY_METADATA_KEY in metadata or revision:
            if (not record or record["status"] != "approved" or not revision
                    or not isinstance(marker, str) or len(marker) > 32768
                or json.dumps(json.loads(marker), sort_keys=True) != json.dumps(publication_marker(record), sort_keys=True)):
                raise ValueError
    except Exception as exc:
        status = "failed"
        if getattr(exc, "status_code", None) in (401, 403):
            status = "authorization_required"
        elif isinstance(exc, TimeoutError):
            status = "timeout"
        elif isinstance(exc, (AttributeError, TypeError, ImportError)):
            status = "configuration_validated"
        raise NativeConnectionError(
            "Foundry connection target could not be verified. Start a new request after administrator review.", status,
        ) from None
    if not matches:
        raise NativeConnectionError("Foundry connection target does not match approved endpoint.", "target_mismatch")
    return project


def canonical_url(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https" or not parsed.hostname
        or parsed.username or parsed.password or parsed.query or parsed.fragment
        or parsed.port is not None
    ):
        raise ValueError("Native MCP requires HTTPS without credentials, port, query or fragment")
    return f"https://{parsed.hostname}{parsed.path or '/'}"


def policy_scope() -> str:
    from core import config

    try:
        tenant = str(UUID(config.ENTRA_TENANT_ID))
        endpoint = canonical_url(config.PROJECT_ENDPOINT)
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Configure a trusted Entra tenant and Foundry project endpoint") from None
    return "mcp-admin:" + hashlib.sha256(f"{tenant}|{endpoint}".encode()).hexdigest()


def approval_records() -> dict:
    from services.mcp_server_store import _mcp_backend, get_mcp_server_store
    from services.mcp_server_store_cosmos import CosmosMcpServerStore

    try:
        store = get_mcp_server_store()
        if _mcp_backend() in {"cosmos", "cosmosdb", "azure-cosmos"} and not isinstance(store, CosmosMcpServerStore):
            raise RuntimeError("Configured policy storage is unavailable")
        records = store.connection_approvals(policy_scope())
        if not isinstance(records, dict) or len(records) > 100:
            raise ValueError
        from services.mcp_admin import ConnectionRecord, RevocationRecord

        validated = {}
        for name, record in records.items():
            model = ConnectionRecord if "url" in record else RevocationRecord
            data = model.model_validate(record).model_dump()
            if name != data["project_connection_id"]:
                raise ValueError
            validated[name] = data
        return validated
    except Exception:
        raise ValueError("Native MCP administrator policy storage is unavailable") from None


def connection_policy() -> dict:
    from core import config
    from services.owner_context import current_identity_tenant_id

    durable = {}
    if config.ENTRA_TENANT_ID:
        try:
            if str(UUID(current_identity_tenant_id() or "")) != str(UUID(config.ENTRA_TENANT_ID)):
                return {}
        except (ValueError, TypeError, AttributeError):
            return {}
        durable = approval_records()
    try:
        policy = json.loads(os.getenv("HARIS_FOUNDRY_MCP_CONNECTIONS", "{}"))
        if not isinstance(policy, dict) or len(policy) > 100:
            raise ValueError
        for connection, settings in policy.items():
            if (
                not isinstance(connection, str) or not connection.strip()
                or connection != connection.strip() or len(connection) > 256
                or not isinstance(settings, dict)
                or set(settings) - {"url", "allowed_tools"}
                or canonical_url(settings["url"]) != settings["url"]
            ):
                raise ValueError
            cap = settings.get("allowed_tools")
            if cap is not None and (
                not isinstance(cap, list) or not cap or len(cap) > 50
                or any(not isinstance(tool, str) or not tool or tool == "*" for tool in cap)
            ):
                raise ValueError
        for connection, record in durable.items():
            policy.pop(connection, None)
            if record["status"] == "approved":
                policy[connection] = {"url": record["url"], "allowed_tools": record["allowed_tools"],
                                      "policy_revision": record["updated_at"]}
                if record.get("publication_revision"):
                    policy[connection]["publication_revision"] = record["publication_revision"]
                    policy[connection]["publication_proof"] = publication_marker(record)
        return policy
    except (ValueError, TypeError, KeyError, AttributeError):
        raise ValueError("Native MCP administrator connection policy is invalid") from None


def validate_static_headers(server: dict) -> None:
    hostname = urlsplit(server.get("url") or "").hostname or ""
    if hostname.rstrip(".") == "mcp.management.azure.com" and server.get("url") != ARM_MCP_URL:
        raise ValueError("ARM MCP requires the exact canonical root endpoint")
    headers = server.get("headers") or {}
    if headers and (
        server.get("url") != ARM_MCP_URL
        or headers != {"x-mcp-toolset": "CostManagement"}
    ):
        raise ValueError("Only ARM MCP x-mcp-toolset=CostManagement static header is permitted")
    if server.get("url") == ARM_MCP_URL:
        tools = server.get("allowed_tools")
        if tools is None:
            tools = (server.get("native_mcp") or {}).get("allowed_tools")
        if not tools or not set(tools) <= ARM_READ_TOOLS | LEGACY_ARM_READ_TOOLS:
            raise ValueError("ARM MCP requires an explicit read-only CostManagement tool allowlist")


def validate_custom(server: dict) -> dict:
    mode = server.get("execution_mode", "local")
    if mode not in {"local", "foundry"}:
        raise ValueError("execution_mode must be local or foundry")
    if mode == "local":
        if server.get("headers") or server.get("project_connection_id") or server.get("allowed_tools"):
            raise ValueError("Native MCP fields require execution_mode=foundry")
        return {"execution_mode": "local", "project_connection_id": None,
                "allowed_tools": [], "headers": {}}
    if server.get("auth_mode", "none") != "none" or any(
        server.get(field) for field in ("bearer_token", "entra_audience", "entra_scope")
    ):
        raise ValueError("Foundry MCP requires auth_mode=none and no backend credentials")
    if server.get("approval_mode") not in (None, "always"):
        raise ValueError("Foundry MCP requires approval_mode=always")
    if server.get("transport", "streamable-http") != "streamable-http":
        raise ValueError("Foundry MCP requires streamable-http transport")
    connection = server.get("project_connection_id")
    tools = server.get("allowed_tools")
    if not isinstance(connection, str) or not connection.strip():
        raise ValueError("Foundry MCP requires project_connection_id")
    if (
        not isinstance(tools, list) or not tools or len(tools) > 50
        or any(not isinstance(tool, str) or not tool.strip() or len(tool) > 128
               or "*" in tool for tool in tools)
        or len(set(tools)) != len(tools)
    ):
        raise ValueError("Foundry MCP requires explicit nonempty allowed_tools (maximum 50)")
    url = server.get("url")
    if not isinstance(url, str) or canonical_url(url) != url:
        raise ValueError("Foundry MCP requires a canonical HTTPS URL")
    approved = connection_policy().get(connection)
    if not approved or approved["url"] != url:
        raise ValueError("Foundry MCP connection and URL are not administrator-approved")
    if "allowed_tools" in approved and not set(tools) <= set(approved["allowed_tools"]):
        raise ValueError("Requested tools exceed administrator connection policy")
    validate_static_headers(server)
    return {"execution_mode": "foundry", "project_connection_id": connection,
            "allowed_tools": list(tools), "headers": dict(server.get("headers") or {})}
