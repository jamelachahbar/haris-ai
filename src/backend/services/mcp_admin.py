"""Pinned-project MCP setup and durable publication; never used as agent tools."""

import asyncio
import hashlib
import json
import os
import re
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

from auth.mcp_admin import admin_status, require_mcp_admin
from auth.models import UserSession
from core import config
from services.mcp_native_policy import (
    ARM_MCP_URL,
    ARM_READ_TOOLS,
    POLICY_METADATA_KEY,
    approval_records,
    canonical_url,
    policy_scope,
    publication_marker,
    validate_static_headers,
)
from services.mcp_server_store import CustomServer, get_mcp_server_store

API_VERSION = "2025-04-01-preview"
UPDATE_API_VERSION = "2025-06-01"
LEARN_URL = "https://learn.microsoft.com/api/mcp"
ARM_AUDIENCE = "api://22bfbae3-f4e7-485f-be43-8cee15065084"
ARM_AUDIENCE_PROVENANCE = ARM_MCP_URL + ".well-known/oauth-protected-resource"
ARM_HEADERS = {"x-mcp-toolset": "CostManagement"}
READ_CAPS = {
    ARM_MCP_URL: ARM_READ_TOOLS,
    LEARN_URL: frozenset({"microsoft_docs_search", "microsoft_docs_fetch", "microsoft_code_sample_search"}),
}
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}\Z")
_PROJECT = re.compile(
    r"/subscriptions/([0-9a-fA-F-]{36})/resourceGroups/([A-Za-z0-9_.()-]{1,90})"
    r"/providers/Microsoft\.CognitiveServices/accounts/([A-Za-z0-9_-]{1,64})"
    r"/projects/([A-Za-z0-9_-]{1,64})\Z", re.IGNORECASE,
)


class McpAdminError(ValueError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


class ConnectionSetup(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
    url: str = Field(max_length=2048)
    audience: str = Field(min_length=1, max_length=256)
    auth_type: Literal["ProjectManagedIdentity"] = "ProjectManagedIdentity"
    allowed_tools: list[str] = Field(min_length=1, max_length=50)
    headers: dict[str, str] = Field(default_factory=dict, max_length=1)

    @model_validator(mode="after")
    def reviewed_read_only_setup(self):
        if canonical_url(self.url) != self.url:
            raise ValueError("Use a canonical HTTPS endpoint")
        audience = urlsplit(self.audience)
        if (self.audience != self.audience.strip() or any(char.isspace() for char in self.audience)
                or not self.audience.startswith(("https://", "api://"))
                or not audience.hostname or audience.username or audience.password
                or audience.query or audience.fragment or audience.port is not None
                or self.audience.endswith("/.default")):
            raise ValueError("Supply the downstream resource audience, not an OAuth scope")
        cap = READ_CAPS.get(self.url, frozenset())
        if not set(self.allowed_tools) <= cap or len(set(self.allowed_tools)) != len(self.allowed_tools):
            raise ValueError("Only reviewed read-only tool names for this endpoint are supported")
        validate_static_headers(self.model_dump())
        return self


class ConnectionRecord(ConnectionSetup):
    project_connection_id: str
    status: Literal["draft", "approved", "revoked"]
    actor_tenant_id: str
    actor_object_id: str
    project_principal_id: str
    updated_at: str
    publication_revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")


class ApprovalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approved: bool
    allowed_tools: list[str] = Field(default_factory=list, max_length=50)


class UnifiedConnectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preset_id: Literal["arm"]
    name: str = Field(min_length=1, max_length=80)
    auth_type: Literal["ProjectManagedIdentity"] = "ProjectManagedIdentity"
    project_connection_id: str | None = Field(default=None, min_length=1, max_length=100,
                                               pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
    allowed_tools: list[str] = Field(min_length=1, max_length=50)
    expected_revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    acknowledge_unverified: bool = False

    @model_validator(mode="after")
    def reviewed_subset(self):
        if (not self.name.strip() or len(set(self.allowed_tools)) != len(self.allowed_tools)
                or not set(self.allowed_tools) <= ARM_READ_TOOLS):
            raise ValueError("Select a nonempty reviewed ARM read-only tool subset and display name")
        return self


class ConnectError(BaseModel):
    code: str
    retryable: bool
    outcome_unknown: bool = False


class ConnectResult(BaseModel):
    stage: Literal["authorize", "resolve", "verify_metadata", "publish_remote", "save_policy",
                   "save_owner_row", "complete"] = "authorize"
    status: Literal["complete", "partial", "failed"] = "failed"
    operation_id: str
    project_connection_id: str | None = None
    server_key: str | None = None
    publication_revision: str | None = None
    metadata_status: Literal["verified", "unverified"] = "unverified"
    discovery_status: Literal["not_tested", "verified", "failed"] = "not_tested"
    cost_status: Literal["not_tested"] = "not_tested"
    next_request_ready: bool = False
    error: ConnectError | None = None


def _remote_marker(existing: dict) -> dict | None:
    try:
        metadata = existing["properties"].get("metadata", {})
        if not isinstance(metadata, dict) or any(
            not isinstance(key, str) or not isinstance(value, str) for key, value in metadata.items()
        ):
            raise ValueError
        raw = metadata.get(POLICY_METADATA_KEY)
        if raw is None:
            return None
        if len(raw) > 32768:
            raise ValueError
        marker = json.loads(raw)
        if not isinstance(marker, dict) or type(marker.get("version")) is not int or marker["version"] != 1:
            raise ValueError
        return marker
    except (KeyError, ValueError, TypeError):
        raise McpAdminError("Connection publication metadata requires fresh review", 409) from None


def _validate_owner_registration(server: CustomServer, request: UnifiedConnectRequest,
                                 result: ConnectResult) -> None:
    result.server_key = server.key
    if not server.enabled:
        raise McpAdminError("owner_registration_disabled", 409)
    if (server.execution_mode != "foundry" or server.url != ARM_MCP_URL
            or server.project_connection_id != result.project_connection_id
            or server.static_headers != ARM_HEADERS or server.approval_mode != "always"
            or server.auth_mode != "none" or server.bearer_token or server.entra_audience or server.entra_scope):
        raise McpAdminError("stale_owner_configuration", 409)
    if set(server.allowed_tools or []) != set(request.allowed_tools):
        raise McpAdminError("owner_tools_conflict", 409)


def _check_existing_owner_registration(scope: str, request: UnifiedConnectRequest,
                                        result: ConnectResult) -> None:
    matches = [server for server in get_mcp_server_store().list_custom(strict=True)
               if server.project_connection_id == result.project_connection_id
               and server.project_scope in (None, scope)]
    if len(matches) > 1:
        result.server_key = None
        raise McpAdminError("duplicate_owner_registration", 409)
    if matches:
        _validate_owner_registration(matches[0], request, result)


def connect(user: UserSession, request: UnifiedConnectRequest, operation_id: str) -> tuple[ConnectResult, int]:
    result = ConnectResult(operation_id=operation_id)
    reserved = False
    try:
        scope = _authorize(user)
        operation_id = str(UUID(operation_id))
        result.operation_id = operation_id
        if not request.acknowledge_unverified:
            raise McpAdminError("unverified_acknowledgement_required", 422)
        project_resource_id()
        result.stage = "resolve"
        store = get_mcp_server_store()
        intent = hashlib.sha256(json.dumps(request.model_dump(), sort_keys=True).encode()).hexdigest()
        operation_scope = scope + ":" + hashlib.sha256(project_resource_id().lower().encode()).hexdigest()
        operation = store.connect_operation(operation_scope, operation_id)
        if operation and operation["intent"] != intent:
            raise McpAdminError("idempotency_intent_conflict", 409)
        if operation:
            reserved = True
            result.project_connection_id = operation["connection"]
            result.publication_revision = operation["approved"]["publication_revision"]
        records = _records()
        resource, principal = _verified_project(user)
        name = operation["connection"] if operation else request.project_connection_id or (
            "h" + hashlib.sha256(f"{operation_scope}|{user._execution_caller.oid}|{operation_id}".encode()).hexdigest()[:32])
        result.project_connection_id = name
        _check_existing_owner_registration(scope, request, result)
        if operation is None:
            current = records.get(name)
            if current and current["status"] == "revoked":
                raise McpAdminError("revoked_connection_requires_review", 409)
            if request.expected_revision != (current or {}).get("publication_revision") and (
                request.expected_revision is not None
            ):
                raise McpAdminError("stale_revision", 409)
            setup = ConnectionSetup(name=name, url=ARM_MCP_URL, audience=ARM_AUDIENCE,
                                    allowed_tools=request.allowed_tools, headers=ARM_HEADERS)
            existing = _arm("GET", f"{resource}/connections/{name}", user=user,
                            missing_ok=request.project_connection_id is None)
            if existing is not None:
                _verify_connection(existing, setup, resource, name)
                if existing["properties"]["target"] != ARM_MCP_URL:
                    raise McpAdminError("Preset target must match exactly", 409)
            if current:
                if (current.get("project_principal_id") != principal
                        or current.get("url") != ARM_MCP_URL or current.get("audience") != ARM_AUDIENCE
                        or current.get("headers") != ARM_HEADERS
                        or not set(request.allowed_tools) <= set(current["allowed_tools"])):
                    raise McpAdminError("stale_configuration", 409)
                if _remote_marker(existing) != publication_marker(current):
                    raise McpAdminError("stale_publication", 409)
            elif existing and _remote_marker(existing) is not None:
                raise McpAdminError("untracked_publication_requires_review", 409)
            if len(records) >= 100 and not current:
                raise McpAdminError("connection_limit", 409)
            draft = current or ConnectionRecord(
                **setup.model_dump(), status="draft", project_connection_id=name,
                project_principal_id=principal, actor_tenant_id=user._execution_caller.tenant_id,
                actor_object_id=user._execution_caller.oid, updated_at=datetime.now(UTC).isoformat(),
                publication_revision=uuid4().hex,
            ).model_dump()
            approved = dict(draft)
            if draft["status"] != "approved":
                approved.update(status="approved", allowed_tools=request.allowed_tools,
                    publication_revision=uuid4().hex, updated_at=datetime.now(UTC).isoformat(),
                    actor_tenant_id=user._execution_caller.tenant_id,
                    actor_object_id=user._execution_caller.oid)
            operation = store.connect_operation(operation_scope, operation_id, {
                "intent": intent, "connection": name, "principal": principal,
                "base": current, "draft": draft, "approved": approved,
                "create": existing is None,
            })
            if operation["intent"] != intent:
                raise McpAdminError("idempotency_intent_conflict", 409)
        reserved = True
        name = operation["connection"]
        result.project_connection_id = name
        approved, draft = operation["approved"], operation["draft"]
        result.publication_revision = approved["publication_revision"]
        result.stage = "verify_metadata"
        if principal != operation["principal"]:
            raise McpAdminError("project_identity_changed", 409)
        current = _records().get(name)
        if current not in (operation["base"], draft, approved):
            raise McpAdminError("stale_configuration", 409)
        if current and current["status"] == "revoked":
            raise McpAdminError("revoked_connection_requires_review", 409)
        setup = ConnectionSetup.model_validate({key: approved[key] for key in ConnectionSetup.model_fields})
        path = f"{resource}/connections/{name}"
        existing = _arm("GET", path, user=user, missing_ok=operation["create"] and current is None)
        if existing is None:
            result.stage = "publish_remote"
            _arm("PUT", path, user=user, body={"properties": {
                "category": "RemoteTool", "authType": "ProjectManagedIdentity",
                "target": ARM_MCP_URL, "audience": ARM_AUDIENCE,
                "metadata": {POLICY_METADATA_KEY: json.dumps(publication_marker(draft), sort_keys=True)},
            }})
            existing = _arm("GET", path, user=user)
        _verify_connection(existing, setup, resource, name)
        if existing["properties"]["target"] != ARM_MCP_URL:
            raise McpAdminError("Preset target must match exactly", 409)
        marker = _remote_marker(existing)
        if marker not in (publication_marker(draft), publication_marker(approved), None):
            raise McpAdminError("stale_publication", 409)
        if marker is None:
            if current is not None or operation["create"]:
                raise McpAdminError("publication_missing", 409)
            result.stage = "publish_remote"
            _publish(user, draft, resource, existing, prepared=True)
            existing = _arm("GET", path, user=user)
            marker = _remote_marker(existing)
            if marker != publication_marker(draft):
                raise McpAdminError("stale_publication", 409)
        result.metadata_status = "verified"
        if marker != publication_marker(approved):
            if current == approved:
                raise McpAdminError("stale_publication", 409)
            result.stage = "save_policy"
            if current is None:
                _save(scope, name, draft, expected_record=current)
            result.stage = "publish_remote"
            _publish(user, approved, resource, existing, prepared=True)
        result.stage = "save_policy"
        latest = _records().get(name)
        if latest not in (operation["base"], draft, approved):
            raise McpAdminError("stale_configuration", 409)
        if latest != approved:
            _save(scope, name, approved, expected_record=latest)
        result.stage = "save_owner_row"
        server = store.ensure_native_owner(scope, request.name.strip(), {
            "url": ARM_MCP_URL, "execution_mode": "foundry", "project_connection_id": name,
            "allowed_tools": request.allowed_tools, "headers": ARM_HEADERS, "approval_mode": "always",
        })
        _validate_owner_registration(server, request, result)
        _check_existing_owner_registration(scope, request, result)
        result.stage, result.status = "complete", "complete"
        result.next_request_ready = os.getenv("HARIS_MCP_EXECUTION", "foundry").strip().lower() == "foundry"
        return result, 200
    except Exception as exc:
        code = exc.status_code if isinstance(exc, (McpAdminError, HTTPException)) else 503
        code = code if code in (401, 403, 409, 422, 502, 503) else 502
        error_code = str(exc) if isinstance(exc, McpAdminError) and re.fullmatch(r"[a-z_]+", str(exc)) else {
            401: "authorization_required", 403: "permission_denied", 409: "configuration_conflict",
            422: "invalid_request", 502: "management_unavailable", 503: "storage_unavailable",
        }[code]
        result.status = "partial" if reserved else "failed"
        result.error = ConnectError(code=error_code, retryable=code in (502, 503),
            outcome_unknown=result.stage in ("publish_remote", "save_owner_row") and code in (502, 503))
        return result, code


class RevocationRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_connection_id: str
    status: Literal["revoked"] = "revoked"
    actor_tenant_id: str
    actor_object_id: str
    updated_at: str
    publication_revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")


class Capabilities(BaseModel):
    can_manage: bool
    creation_enabled: bool
    reason: str


class ConnectionList(BaseModel):
    connections: list[ConnectionRecord | RevocationRecord]


class ManagedIdentity(BaseModel):
    id: str
    name: str
    identity_type: Literal["SystemAssigned"] = "SystemAssigned"
    principal_id: str
    tenant_id: str
    resource_id: str


class ManagedIdentityList(BaseModel):
    identities: list[ManagedIdentity]


class ConnectorPreset(BaseModel):
    id: Literal["arm", "learn"]
    name: str
    description_short: str
    endpoint: str
    auth_methods: list[str]
    audience: str | None = None
    audience_provenance: str | None = None
    identity_compatibility: Literal["unverified", "not_applicable"]
    reviewed_tool_cap: list[str]
    default_tools: list[str]
    headers: dict[str, str]
    connection_kind: Literal["project_connection", "builtin"]
    builtin_key: str | None = None
    already_added: bool = False


class ConnectorList(BaseModel):
    connectors: list[ConnectorPreset]


class ExistingConnection(BaseModel):
    project_connection_id: str
    name: str
    preset_id: Literal["arm"] = "arm"
    endpoint: str = ARM_MCP_URL
    auth_type: Literal["ProjectManagedIdentity"] = "ProjectManagedIdentity"
    audience: str = ARM_AUDIENCE
    project_principal_id: str
    status: Literal["draft", "approved", "revoked", "untracked"]
    publication_revision: str | None = None
    metadata_status: Literal["verified"] = "verified"


class ExistingConnectionList(BaseModel):
    existing_connections: list[ExistingConnection]
    truncated: bool


def connectors() -> dict:
    store = get_mcp_server_store()
    overrides = store.builtin_overrides(strict=True)
    learn = [(key, settings) for key, settings in (config.MCP_SERVERS or {}).items()
             if settings.get("url") == LEARN_URL]
    builtin_key = learn[0][0] if learn else None
    enabled = bool(learn and overrides.get(builtin_key, learn[0][1].get("enabled", False)))
    return ConnectorList(connectors=[
        ConnectorPreset(id="arm", name="Azure Resource Manager MCP",
            description_short="Reviewed read-only CostManagement tools; identity compatibility unverified.",
            endpoint=ARM_MCP_URL, auth_methods=["ProjectManagedIdentity"], audience=ARM_AUDIENCE,
            audience_provenance=ARM_AUDIENCE_PROVENANCE, identity_compatibility="unverified",
            reviewed_tool_cap=sorted(ARM_READ_TOOLS), default_tools=["query_costs"],
            headers=ARM_HEADERS, connection_kind="project_connection"),
        ConnectorPreset(id="learn", name="Microsoft Learn",
            description_short="Public, connectionless built-in documentation tools.",
            endpoint=LEARN_URL, auth_methods=["none"], identity_compatibility="not_applicable",
            reviewed_tool_cap=sorted(READ_CAPS[LEARN_URL]), default_tools=sorted(READ_CAPS[LEARN_URL]),
            headers={}, connection_kind="builtin", builtin_key=builtin_key, already_added=enabled),
    ]).model_dump()


def existing_connections(user: UserSession) -> dict:
    _authorize(user)
    resource, principal = _verified_project(user)
    path = f"{resource}/connections"
    seen = set()
    candidates = []
    truncated = False
    for _page in range(3):
        if path in seen:
            raise McpAdminError("Invalid repeated management continuation", 502)
        seen.add(path)
        collection = _arm("GET", path, user=user)
        if not isinstance(collection, dict) or not isinstance(collection.get("value"), list):
            raise McpAdminError("Foundry connection collection could not be verified", 502)
        remaining = 100 - len(candidates)
        candidates.extend(collection["value"][:remaining])
        next_link = collection.get("nextLink")
        if not next_link:
            truncated = len(collection["value"]) > remaining
            break
        if not isinstance(next_link, str) or len(next_link) > 4096:
            raise McpAdminError("Invalid management continuation", 502)
        parsed = urlsplit(next_link)
        if (parsed.scheme != "https" or parsed.netloc != "management.azure.com"
                or parsed.path.lower() != f"{resource}/connections".lower() or parsed.fragment):
            raise McpAdminError("Untrusted management continuation", 502)
        query = parse_qsl(parsed.query, keep_blank_values=True)
        if any(key not in {"api-version", "$skiptoken", "skiptoken"}
               or (key == "api-version" and value != API_VERSION) for key, value in query):
            raise McpAdminError("Untrusted management continuation parameters", 502)
        path = parsed.path + ("?" + parsed.query if parsed.query else "")
        truncated = True
        if len(candidates) >= 100:
            break
    records = _records()
    choices = []
    for data in candidates:
        try:
            connection_id = data["id"]
            name = connection_id.rsplit("/", 1)[1]
            _name(name)
            setup = ConnectionSetup(name=name, url=ARM_MCP_URL, audience=ARM_AUDIENCE,
                                    allowed_tools=["query_costs"], headers=ARM_HEADERS)
            _verify_connection(data, setup, resource, name)
            if data["properties"]["target"] != ARM_MCP_URL:
                continue
            record = records.get(name)
            if record and record.get("project_principal_id", principal) != principal:
                continue
            choices.append(ExistingConnection(project_connection_id=name, name=record.get("name", name)
                if record else name, project_principal_id=principal,
                status=record["status"] if record else "untracked",
                publication_revision=record.get("publication_revision") if record else None))
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return ExistingConnectionList(existing_connections=choices, truncated=truncated).model_dump()


class DiscoveryResult(BaseModel):
    ok: bool
    connected: bool
    execution_mode: Literal["foundry"] = "foundry"
    test_kind: Literal["foundry_discovery"] = "foundry_discovery"
    status: str
    tool_count: int
    tools: list[str]
    error: str | None = None
    metadata_verified: bool = False
    verification_scope: Literal["metadata"] | None = None


def project_resource_id() -> str:
    resource = os.getenv("FOUNDRY_PROJECT_RESOURCE_ID", "").strip().rstrip("/")
    match = _PROJECT.fullmatch(resource)
    if not match:
        raise McpAdminError("Configure FOUNDRY_PROJECT_RESOURCE_ID for the trusted runtime project", 503)
    try:
        UUID(match[1])
        policy_scope()
    except ValueError:
        raise McpAdminError("Configure the trusted project endpoint and Entra tenant", 503) from None
    return resource


def capabilities(user: UserSession) -> Capabilities:
    allowed, reason = admin_status(user)
    if allowed:
        try:
            _authorize(user)
            project_resource_id()
        except HTTPException as exc:
            if exc.status_code == 403:
                return Capabilities(can_manage=False, creation_enabled=False, reason="authorization_required")
            return Capabilities(can_manage=True, creation_enabled=False, reason="project_configuration_required")
        except McpAdminError as exc:
            if exc.status_code == 403:
                return Capabilities(can_manage=False, creation_enabled=False, reason="authorization_required")
            return Capabilities(can_manage=True, creation_enabled=False, reason="project_configuration_required")
        except ValueError:
            return Capabilities(can_manage=True, creation_enabled=False, reason="project_configuration_required")
    return Capabilities(can_manage=allowed, creation_enabled=allowed, reason=reason)


def _authorize(user: UserSession) -> str:
    require_mcp_admin(user)
    try:
        if UUID(user._execution_caller.tenant_id) != UUID(config.ENTRA_TENANT_ID):
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise McpAdminError("Administrator tenant does not match the trusted project tenant", 403) from None
    return policy_scope()


def _arm(method: str, resource: str, *, user: UserSession, body: dict | None = None, missing_ok: bool = False) -> dict | None:
    from services.actions.execution_identity import user_credential
    from utils.cached_clients import get_foundry_management_http_client

    _authorize(user)
    try:
        token = user_credential(user).get_token("https://management.azure.com/.default")
        with get_foundry_management_http_client().request(
            method, f"https://management.azure.com{resource}",
            params={"api-version": UPDATE_API_VERSION if method == "PATCH" else API_VERSION},
            headers={"Authorization": f"Bearer {token.token}"},
            json=body, timeout=(5, 10), allow_redirects=False, stream=True,
        ) as response:
            if response.status_code == 404 and missing_ok:
                return None
            if response.status_code not in (200, 201):
                code = response.status_code if response.status_code in (401, 403, 404) else 502
                reason = "permission_denied" if code == 403 else "authorization_required" if code == 401 else "management_request_failed"
                raise McpAdminError(f"{reason}: review delegated user RBAC, consent and project configuration", code)
            chunks = bytearray()
            for chunk in response.iter_content(chunk_size=8192):
                chunks.extend(chunk)
                if len(chunks) > 262144:
                    raise McpAdminError("Foundry management response exceeded the metadata limit", 502)
            data = json.loads(chunks)
            if not isinstance(data, dict):
                raise ValueError
            return data
    except McpAdminError:
        raise
    except Exception as exc:
        from services.actions.executor import ActionExecutorError

        if isinstance(exc, ActionExecutorError):
            reason = "consent_required" if exc.failure.code == "execution_consent_required" else "authorization_required"
            raise McpAdminError(reason, 403) from None
        raise McpAdminError("Foundry management request could not be verified", 502) from None


def _verified_project(user: UserSession) -> tuple[str, str]:
    resource = project_resource_id()
    data = _arm("GET", resource, user=user)
    try:
        endpoints = data["properties"]["endpoints"]
        if not isinstance(endpoints, dict) or canonical_url(config.PROJECT_ENDPOINT) not in (
            canonical_url(value) for value in endpoints.values() if isinstance(value, str)
        ):
            raise ValueError
        identity = data["identity"]
        if identity["type"] != "SystemAssigned" or UUID(identity["tenantId"]) != UUID(config.ENTRA_TENANT_ID):
            raise ValueError
        principal = str(UUID(identity["principalId"]))
    except (KeyError, ValueError, TypeError, AttributeError):
        raise McpAdminError("ARM project endpoint or managed identity does not match trusted runtime configuration", 409) from None
    return resource, principal


def managed_identities(user: UserSession) -> dict:
    _authorize(user)
    resource, principal = _verified_project(user)
    return {"identities": [ManagedIdentity(
        id=principal, name=resource.rsplit("/", 1)[1], principal_id=principal,
        tenant_id=str(UUID(config.ENTRA_TENANT_ID)), resource_id=resource,
    ).model_dump()]}


def _name(name: str) -> str:
    if not _NAME.fullmatch(name):
        raise McpAdminError("Invalid project connection name")
    return name


def _verify_connection(data: dict, setup: ConnectionSetup, resource: str, name: str) -> None:
    expected_id = f"{resource}/connections/{name}"
    try:
        if data.get("id", expected_id).lower() != expected_id.lower():
            raise ValueError
        props = data["properties"]
        if (props["category"] != "RemoteTool" or props["authType"] != "ProjectManagedIdentity"
                or canonical_url(props["target"]) != setup.url or props["audience"] != setup.audience):
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError):
        raise McpAdminError("Connection project, target, authentication or audience does not match", 409) from None


def _records() -> dict[str, dict]:
    try:
        records = approval_records()
        return {name: (ConnectionRecord if "url" in record else RevocationRecord).model_validate(record).model_dump()
            for name, record in records.items()}
    except Exception:
        raise McpAdminError("MCP administrator policy storage is unavailable or invalid", 503) from None


def _save(scope: str, name: str, record: dict, *, expected_record=...) -> dict:
    try:
        store = get_mcp_server_store()
        if expected_record is ...:
            store.save_connection_approval(scope, name, record)
        else:
            store.save_connection_approval(scope, name, record, expected_record=expected_record)
    except Exception as exc:
        if getattr(exc, "status_code", None) in (409, 412) or isinstance(exc, ValueError):
            raise McpAdminError("Policy changed concurrently; reload and retry", 409) from None
        raise McpAdminError("MCP administrator policy could not be saved", 503) from None
    return record


def _publish(user: UserSession, record: dict, resource: str, existing: dict, *, prepared: bool = False) -> dict:
    name = record["project_connection_id"]
    setup = ConnectionSetup.model_validate({key: record[key] for key in ConnectionSetup.model_fields})
    _verify_connection(existing, setup, resource, name)
    metadata = existing["properties"].get("metadata", {})
    if not isinstance(metadata, dict) or any(
        not isinstance(key, str) or not isinstance(value, str) for key, value in metadata.items()
    ):
        raise McpAdminError("Connection metadata must be a string map", 409)
    if not prepared:
        record["publication_revision"] = uuid4().hex
    marker = json.dumps(publication_marker(record), sort_keys=True, separators=(",", ":"))
    metadata = {**metadata, POLICY_METADATA_KEY: marker}
    path = f"{resource}/connections/{name}"
    _arm("PATCH", path, user=user, body={"properties": {
        "authType": existing["properties"]["authType"], "metadata": metadata}})
    readback = _arm("GET", path, user=user)
    _verify_connection(readback, setup, resource, name)
    if prepared and readback["properties"]["target"] != ARM_MCP_URL:
        raise McpAdminError("Preset target must match exactly", 409)
    if readback["properties"].get("metadata") != metadata:
        raise McpAdminError("Connection policy write could not be verified; reload and retry", 409)
    return record


def list_connections(user: UserSession) -> dict:
    _authorize(user)
    resource, _ = _verified_project(user)
    collection = _arm("GET", f"{resource}/connections", user=user)
    if not isinstance(collection, dict) or not isinstance(collection.get("value"), list):
        raise McpAdminError("Foundry connection collection could not be verified", 502)
    return {"connections": [record for _, record in sorted(_records().items())]}


def setup_connection(user: UserSession, setup: ConnectionSetup, *, create: bool) -> dict:
    scope = _authorize(user)
    if create and len(setup.name) > 80:
        raise McpAdminError("Create connection names must be at most 80 characters")
    records = _records()
    resource, principal = _verified_project(user)
    name = _name(f"{setup.name}-{uuid4().hex[:12]}" if create else setup.name)
    if name in records and (create or records[name]["status"] != "revoked"):
        raise McpAdminError("Connection already managed; revoke or review its existing record", 409)
    if len(records) >= 100 and name not in records:
        raise McpAdminError("Maximum 100 managed connections per project", 409)
    path = f"{resource}/connections/{name}"
    existing = _arm("GET", path, user=user, missing_ok=create)
    record = ConnectionRecord(
        **setup.model_dump(), project_connection_id=name, status="draft",
        project_principal_id=principal, actor_tenant_id=user._execution_caller.tenant_id,
        actor_object_id=user._execution_caller.oid, updated_at=datetime.now(UTC).isoformat(),
        publication_revision=uuid4().hex,
    ).model_dump()
    if create:
        if existing is not None:
            raise McpAdminError("Connection already exists; no overwrite performed", 409)
        result = _arm("PUT", path, user=user, body={"properties": {
            "category": "RemoteTool", "authType": "ProjectManagedIdentity",
            "target": setup.url, "audience": setup.audience,
            "metadata": {POLICY_METADATA_KEY: json.dumps(publication_marker(record), sort_keys=True, separators=(",", ":"))},
        }})
        if "properties" in result:
            _verify_connection(result, setup, resource, name)
        existing = _arm("GET", path, user=user)
    _verify_connection(existing, setup, resource, name)
    if create:
        try:
            if json.loads(existing["properties"]["metadata"][POLICY_METADATA_KEY]) != publication_marker(record):
                raise ValueError
        except (KeyError, ValueError, TypeError):
            raise McpAdminError("Connection draft metadata write could not be verified", 409) from None
    else:
        record = _publish(user, record, resource, existing)
    return _save(scope, name, record)


def get_record(user: UserSession, name: str) -> dict:
    _authorize(user)
    record = _records().get(_name(name))
    if record is None:
        raise McpAdminError("Managed connection not found", 404)
    return record


def verify_record(user: UserSession, name: str) -> dict:
    record = get_record(user, name)
    if "url" not in record:
        raise McpAdminError("Reimport the revoked connection before approval or testing", 409)
    resource, principal = _verified_project(user)
    if principal != record["project_principal_id"]:
        raise McpAdminError("Project managed identity changed; administrator review required", 409)
    _verify_connection(_arm("GET", f"{resource}/connections/{_name(name)}", user=user),
                       ConnectionSetup.model_validate({key: record[key] for key in ConnectionSetup.model_fields}),
                       resource, name)
    return record


def set_approval(user: UserSession, name: str, request: ApprovalRequest) -> dict:
    scope = _authorize(user)
    if request.approved:
        record = verify_record(user, name)
        if (not request.allowed_tools or len(set(request.allowed_tools)) != len(request.allowed_tools)
            or not set(request.allowed_tools) <= set(record["allowed_tools"])):
            raise McpAdminError("Select a nonempty subset of the reviewed read-only tool cap")
        record["allowed_tools"] = request.allowed_tools
        ConnectionRecord.model_validate(record)
        record["status"] = "approved"
    else:
        record = _records().get(_name(name), {"project_connection_id": name})
        if "url" not in record:
            from services.mcp_native_policy import connection_policy

            legacy = connection_policy().get(name)
            if not legacy:
                raise McpAdminError("Reimport the revoked connection before updating policy", 409)
            resource, principal = _verified_project(user)
            existing = _arm("GET", f"{resource}/connections/{_name(name)}", user=user)
            setup = ConnectionSetup(name=name, url=legacy["url"],
                audience=existing["properties"].get("audience", ""),
                allowed_tools=legacy.get("allowed_tools") or sorted(READ_CAPS.get(legacy["url"], [])))
            record.update(setup.model_dump(), project_principal_id=principal)
        record["status"] = "revoked"
    record.update(actor_tenant_id=user._execution_caller.tenant_id, actor_object_id=user._execution_caller.oid,
                  updated_at=datetime.now(UTC).isoformat())
    resource, principal = _verified_project(user)
    if principal != record["project_principal_id"]:
        raise McpAdminError("Project managed identity changed; review required", 409)
    record = _publish(user, record, resource,
        _arm("GET", f"{resource}/connections/{_name(name)}", user=user))
    return _save(scope, name, record)


async def test_connection(user: UserSession, name: str) -> dict:
    from services.mcp_foundry_test import _result

    _authorize(user)
    await asyncio.to_thread(verify_record, user, name)
    result = _result("configuration_validated", error="Delegated ARM configuration validated only; delegated Foundry discovery is unavailable. Execution not verified.")
    return {**result, "metadata_verified": True, "verification_scope": "metadata"}
