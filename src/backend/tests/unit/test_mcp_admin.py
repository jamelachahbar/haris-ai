import json
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from auth.mcp_admin import admin_status, require_mcp_admin
from auth.models import ExecutionCaller, UserSession
from core import config
from services import mcp_admin, mcp_native_policy, mcp_server_store
from services.owner_context import owner_context

TENANT = "11111111-1111-1111-1111-111111111111"
OBJECT = "22222222-2222-2222-2222-222222222222"
OTHER = "33333333-3333-3333-3333-333333333333"
_REAL_ARM = mcp_admin._arm


def _connect_request(connection=None, **changes):
    return mcp_admin.UnifiedConnectRequest.model_validate({
        "preset_id": "arm", "name": "ARM costs", "project_connection_id": connection,
        "allowed_tools": ["query_costs"], "acknowledge_unverified": True, **changes,
    })


def test_connector_contract_and_connect_http(management, monkeypatch):
    from uuid import uuid4

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api import mcp_routes
    from auth.dependencies import get_current_user

    user, _, store, _, _, calls, _, _ = management
    monkeypatch.setattr(mcp_routes, "get_mcp_server_store", lambda: store)
    monkeypatch.setattr(config, "MCP_SERVERS", {"microsoft_learn": {
        "url": mcp_admin.LEARN_URL, "enabled": True}})
    clear = MagicMock()
    monkeypatch.setattr(mcp_routes, "_clear_agent_cache", clear)
    app = FastAPI()
    app.include_router(mcp_routes.router)
    app.dependency_overrides[get_current_user] = lambda: user
    with TestClient(app) as client:
        presets = client.get("/api/mcp-servers/connectors").json()["connectors"]
        assert calls == []
        arm, learn = presets
        assert arm["audience"] == mcp_admin.ARM_AUDIENCE
        assert arm["audience_provenance"] == mcp_admin.ARM_AUDIENCE_PROVENANCE
        assert arm["identity_compatibility"] == "unverified"
        assert arm["auth_methods"] == ["ProjectManagedIdentity"] and arm["headers"] == mcp_admin.ARM_HEADERS
        assert set(arm["reviewed_tool_cap"]) == mcp_admin.ARM_READ_TOOLS
        assert learn["already_added"] and learn["builtin_key"] == "microsoft_learn"
        assert learn["connection_kind"] == "builtin" and learn["audience"] is None
        body = _connect_request().model_dump()
        for field in ("audience", "url", "tenant_id", "principal_id", "headers", "credentials"):
            result = client.post("/api/mcp-servers/admin/connect", json={**body, field: "untrusted"},
                                 headers={"Idempotency-Key": str(uuid4())})
            assert result.status_code == 422 and calls == []
        for key in (None, "invalid", "x" * 36):
            headers = {"Idempotency-Key": key} if key else {}
            assert client.post("/api/mcp-servers/admin/connect", json=body, headers=headers).status_code == 422
        operation = str(uuid4())
        result = client.post("/api/mcp-servers/admin/connect", json=body,
                             headers={"Idempotency-Key": operation})
        assert result.status_code == 200 and result.json()["operation_id"] == operation
        assert result.json()["discovery_status"] == "not_tested" and result.json()["cost_status"] == "not_tested"
        clear.assert_called_once_with()
        listing = client.get("/api/mcp-servers/").json()
        assert not listing["builtin"][0]["auth_connected"]
        assert listing["custom"][0]["origin"] == "native" and listing["custom"][0]["next_request_ready"]
        assert len(store.list_custom()) == 1
        user._execution_caller = None
        denied = client.post("/api/mcp-servers/admin/connect", json=body,
                             headers={"Idempotency-Key": operation})
        assert denied.status_code == 403 and denied.json()["stage"] == "authorize"


@pytest.mark.parametrize("mode", ["valid", "truncated", "invalid_next", "repeat", "denied"])
def test_existing_choices_are_bounded_real_and_sanitized(management, monkeypatch, mode):
    user, _, _, _, _, calls, _, resource = management
    original = mcp_admin._arm
    collection_path = f"{resource}/connections"
    count = 0

    def candidate(name, **changes):
        return {"id": f"{resource}/connections/{name}", "credentials": "private",
                "properties": {"category": "RemoteTool", "authType": "ProjectManagedIdentity",
                    "target": mcp_admin.ARM_MCP_URL, "audience": mcp_admin.ARM_AUDIENCE,
                    "metadata": {"private": "private"}, **changes}}

    def arm(method, path, **kwargs):
        nonlocal count
        assert method == "GET"
        if path.startswith(collection_path):
            count += 1
            if mode == "denied":
                raise mcp_admin.McpAdminError("permission_denied", 403)
            data = {"value": [candidate("existing"), candidate("wrong", audience="wrong"),
                              candidate("auth", authType="None")]}
            if mode == "truncated":
                data["value"] = [candidate(f"c{index}") for index in range(101)]
            elif mode in {"invalid_next", "repeat"}:
                data["nextLink"] = "https://evil.example/" if mode == "invalid_next" else (
                    "https://management.azure.com" + collection_path)
            return data
        return original(method, path, **kwargs)

    monkeypatch.setattr(mcp_admin, "_arm", arm)
    if mode in {"invalid_next", "repeat", "denied"}:
        with pytest.raises(mcp_admin.McpAdminError) as error:
            mcp_admin.existing_connections(user)
        assert error.value.status_code == (403 if mode == "denied" else 502)
    else:
        data = mcp_admin.existing_connections(user)
        assert data["truncated"] == (mode == "truncated")
        assert len(data["existing_connections"]) == (100 if mode == "truncated" else 1)
        assert data["existing_connections"][0]["status"] == "untracked"
        assert "private" not in json.dumps(data)
    assert count <= 2 and all(call[0] == "GET" for call in calls)


def test_owner_insert_is_atomic_and_operations_are_isolated(connect_backend, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from uuid import uuid4

    user, _, store, _, _, _, _, _ = connect_backend
    result, code = mcp_admin.connect(user, _connect_request(), str(uuid4()))
    assert code == 200
    native = {"url": mcp_admin.ARM_MCP_URL, "execution_mode": "foundry", "approval_mode": "always",
              "project_connection_id": result.project_connection_id,
              "allowed_tools": ["query_costs"], "headers": mcp_admin.ARM_HEADERS}
    scope = mcp_native_policy.policy_scope()

    def insert(_index):
        with owner_context(OTHER, TENANT):
            return store.ensure_native_owner(scope, "same", native).key

    with ThreadPoolExecutor(max_workers=4) as pool:
        keys = list(pool.map(insert, range(8)))
    assert len(set(keys)) == 1
    with owner_context(OTHER, TENANT):
        assert len(store.list_custom(strict=True)) == 1
    op = str(uuid4())
    assert store.connect_operation(scope, op, {"intent": "a"}) == {"intent": "a"}
    assert store.connect_operation(scope, op, {"intent": "b"}) == {"intent": "a"}
    for owner, tenant, other_scope in ((OTHER, TENANT, scope), (OBJECT, OTHER, scope),
                                      (OBJECT, TENANT, "different-project")):
        with owner_context(owner, tenant):
            assert store.connect_operation(other_scope, op) is None
    monkeypatch.setattr(config, "PROJECT_ENDPOINT", "https://account.services.ai.azure.com/api/projects/other")
    assert store.list_custom(strict=True) == []


def test_compound_expected_revision_and_ack_fail_before_writes(management):
    from uuid import uuid4

    user, _, _, _, _, calls, _, _ = management
    result, code = mcp_admin.connect(user, _connect_request(acknowledge_unverified=False), str(uuid4()))
    assert code == 422 and result.error.code == "unverified_acknowledgement_required" and calls == []
    first, code = mcp_admin.connect(user, _connect_request(), str(uuid4()))
    assert code == 200
    calls.clear()
    result, code = mcp_admin.connect(user, _connect_request(first.project_connection_id,
        expected_revision="a" * 32), str(uuid4()))
    assert code == 409 and all(call[0] == "GET" for call in calls)


def test_retry_retains_reserved_identifiers_when_delegated_read_fails(management, monkeypatch):
    from uuid import uuid4

    user, _, store, _, _, _, _, _ = management
    operation = str(uuid4())
    save_owner = store.ensure_native_owner
    monkeypatch.setattr(store, "ensure_native_owner", MagicMock(side_effect=RuntimeError("outage")))
    first, code = mcp_admin.connect(user, _connect_request(), operation)
    assert code == 503
    monkeypatch.setattr(store, "ensure_native_owner", save_owner)
    monkeypatch.setattr(mcp_admin, "_verified_project", MagicMock(
        side_effect=mcp_admin.McpAdminError("permission_denied", 403)))
    retry, code = mcp_admin.connect(user, _connect_request(), operation)
    assert code == 403 and retry.status == "partial"
    assert retry.project_connection_id == first.project_connection_id
    assert retry.publication_revision == first.publication_revision
    assert not retry.next_request_ready


def test_catalog_storage_outage_is_sanitized_503(management, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api import mcp_routes
    from auth.dependencies import get_current_user

    user, _, store, _, _, _, _, _ = management
    monkeypatch.setattr(mcp_routes, "get_mcp_server_store", lambda: store)
    monkeypatch.setattr(store, "list_custom", MagicMock(side_effect=RuntimeError("private token")))
    app = FastAPI()
    app.include_router(mcp_routes.router)
    app.dependency_overrides[get_current_user] = lambda: user
    with TestClient(app) as client:
        response = client.get("/api/mcp-servers/")
    assert response.status_code == 503 and "private" not in response.text


def test_policy_compare_save_never_overwrites_revocation(connect_backend):
    from uuid import uuid4

    user, _, store, _, _, _, _, _ = connect_backend
    first, code = mcp_admin.connect(user, _connect_request(), str(uuid4()))
    assert code == 200
    scope = mcp_native_policy.policy_scope()
    approved = store.connection_approvals(scope)[first.project_connection_id]
    mcp_admin.set_approval(user, first.project_connection_id, mcp_admin.ApprovalRequest(approved=False))
    with pytest.raises(ValueError):
        store.save_connection_approval(scope, first.project_connection_id, approved, expected_record=approved)
    assert store.connection_approvals(scope)[first.project_connection_id]["status"] == "revoked"


@pytest.fixture(params=["sqlite", "cosmos"])
def connect_backend(request, management, monkeypatch):
    if request.param == "sqlite":
        return management
    from azure.cosmos.exceptions import CosmosResourceExistsError, CosmosResourceNotFoundError

    from services.mcp_server_store_cosmos import CosmosMcpServerStore
    from tests.unit.test_store_identity_isolation import FakeContainer

    class Container(FakeContainer):
        def create_item(self, body):
            if (body["ownerId"], body["id"]) in self.docs:
                raise CosmosResourceExistsError(status_code=409)
            return super().create_item(body)

        def read_item(self, item, partition_key):
            if (partition_key, item) not in self.docs:
                raise CosmosResourceNotFoundError(status_code=404)
            return super().read_item(item, partition_key)

    store = CosmosMcpServerStore.__new__(CosmosMcpServerStore)
    store._container = Container()
    monkeypatch.setattr(mcp_server_store, "get_mcp_server_store", lambda: store)
    monkeypatch.setattr(mcp_admin, "get_mcp_server_store", lambda: store)
    return (*management[:2], store, *management[3:])


def test_compound_create_replay_and_changed_intent(connect_backend):
    from uuid import uuid4

    user, _, store, project, client, calls, connections, _ = connect_backend
    operation = str(uuid4())
    body = _connect_request()
    first, code = mcp_admin.connect(user, body, operation)
    assert code == 200 and first.next_request_ready
    assert len(first.project_connection_id) <= 33
    assert mcp_admin.connect(user, body, operation)[0] == first
    calls.clear()
    result, code = mcp_admin.connect(user, _connect_request(name="Changed"), operation)
    assert code == 409 and result.error.code == "idempotency_intent_conflict" and calls == []
    assert len(connections) == 1 and len(store.list_custom(strict=True)) == 1
    project.agents.assert_not_called()
    client.responses.create.assert_not_called()


@pytest.mark.parametrize("method", ["PUT", "PATCH"])
def test_compound_unknown_cloud_write_reconciles_without_new_revision(connect_backend, monkeypatch, method):
    from uuid import uuid4

    user, _, store, _, _, calls, connections, _ = connect_backend
    operation = str(uuid4())
    original = mcp_admin._arm
    failed = False

    def arm(verb, path, **kwargs):
        nonlocal failed
        data = original(verb, path, **kwargs)
        if verb == method and not failed:
            failed = True
            raise mcp_admin.McpAdminError("unknown", 502)
        return data

    monkeypatch.setattr(mcp_admin, "_arm", arm)
    partial, code = mcp_admin.connect(user, _connect_request(), operation)
    assert code == 502 and partial.status == "partial" and partial.error.outcome_unknown
    result, code = mcp_admin.connect(user, _connect_request(), operation)
    assert code == 200 and result.publication_revision == partial.publication_revision
    assert len(connections) == 1 and len(store.list_custom()) == 1
    assert len([call for call in calls if call[0] == method]) == 1


@pytest.mark.parametrize("drift", ["revoked", "target", "target_variant", "audience", "identity",
                                   "disabled", "tools", "boolean_version"])
def test_compound_replay_cannot_restore_changed_configuration(connect_backend, monkeypatch, drift):
    from uuid import uuid4

    user, _, store, _, _, calls, connections, resource = connect_backend
    operation = str(uuid4())
    body = _connect_request()
    first, code = mcp_admin.connect(user, body, operation)
    assert code == 200
    if drift == "revoked":
        mcp_admin.set_approval(user, first.project_connection_id, mcp_admin.ApprovalRequest(approved=False))
    elif drift in {"target", "audience"}:
        connections[f"{resource}/connections/{first.project_connection_id}"]["properties"][drift] = "https://wrong.example/"
    elif drift == "target_variant":
        connections[f"{resource}/connections/{first.project_connection_id}"]["properties"]["target"] = mcp_admin.ARM_MCP_URL.rstrip("/")
    elif drift == "boolean_version":
        metadata = connections[f"{resource}/connections/{first.project_connection_id}"]["properties"]["metadata"]
        marker = json.loads(metadata[mcp_native_policy.POLICY_METADATA_KEY])
        marker["version"] = True
        metadata[mcp_native_policy.POLICY_METADATA_KEY] = json.dumps(marker)
    elif drift == "identity":
        original = mcp_admin._arm

        def arm(method, path, **kwargs):
            data = original(method, path, **kwargs)
            if path == resource:
                data["identity"]["principalId"] = OBJECT
            return data

        monkeypatch.setattr(mcp_admin, "_arm", arm)
    elif drift == "disabled":
        store.set_enabled(first.server_key, False)
    else:
        store.update(first.server_key, name="Preserved edit", allowed_tools=["query_costs"])
        assert mcp_admin.connect(user, body, operation)[1] == 200
        assert store.get_custom(first.server_key).name == "Preserved edit"
        return
    calls.clear()
    result, code = mcp_admin.connect(user, body, operation)
    assert code == 409 and not result.next_request_ready
    assert all(call[0] == "GET" for call in calls)
    if drift == "disabled":
        assert not store.get_custom(first.server_key).enabled


@pytest.mark.parametrize("selection", [["forecast_costs", "query_costs"], ["query_costs"]])
def test_existing_owner_selection_is_compared_without_order_or_overwrite(connect_backend, selection):
    from uuid import uuid4

    user, _, store, _, _, calls, connections, _ = connect_backend
    original_tools = ["query_costs", "forecast_costs"]
    first, code = mcp_admin.connect(user, _connect_request(allowed_tools=original_tools), str(uuid4()))
    assert code == 200
    calls.clear()
    result, code = mcp_admin.connect(user, _connect_request(
        first.project_connection_id, allowed_tools=selection,
    ), str(uuid4()))
    assert code == (200 if set(selection) == set(original_tools) else 409)
    assert result.server_key == first.server_key
    assert store.get_custom(first.server_key).allowed_tools == original_tools
    assert len(store.list_custom()) == len(connections) == 1
    assert all(call[0] == "GET" for call in calls)
    if code == 409:
        assert result.error.code == "owner_tools_conflict"
        assert not result.error.retryable and not result.next_request_ready


@pytest.mark.parametrize("conflict", ["tools", "disabled", "duplicate"])
def test_existing_draft_owner_conflict_fails_before_publication(connect_backend, monkeypatch, conflict):
    from uuid import uuid4

    user, _, store, _, _, calls, connections, resource = connect_backend
    first, code = mcp_admin.connect(user, _connect_request(
        allowed_tools=sorted(mcp_admin.ARM_READ_TOOLS),
    ), str(uuid4()))
    assert code == 200
    if conflict == "disabled":
        store.set_enabled(first.server_key, False)
    elif conflict == "duplicate":
        store.add("Duplicate", mcp_admin.ARM_MCP_URL, execution_mode="foundry", approval_mode="always",
                  project_connection_id=first.project_connection_id,
                  allowed_tools=sorted(mcp_admin.ARM_READ_TOOLS), headers=mcp_admin.ARM_HEADERS)
    scope = mcp_native_policy.policy_scope()
    approved = store.connection_approvals(scope)[first.project_connection_id]
    draft = {**approved, "status": "draft", "publication_revision": uuid4().hex}
    store.save_connection_approval(scope, first.project_connection_id, draft, expected_record=approved)
    connections[f"{resource}/connections/{first.project_connection_id}"]["properties"]["metadata"][
        mcp_native_policy.POLICY_METADATA_KEY
    ] = json.dumps(mcp_native_policy.publication_marker(draft))
    remote_before = json.loads(json.dumps(connections))
    owners_before = store.list_custom(strict=True)
    save_policy = MagicMock(wraps=mcp_admin._save)
    save_owner = MagicMock(wraps=store.ensure_native_owner)
    monkeypatch.setattr(mcp_admin, "_save", save_policy)
    monkeypatch.setattr(store, "ensure_native_owner", save_owner)
    calls.clear()

    result, code = mcp_admin.connect(user, _connect_request(first.project_connection_id), str(uuid4()))

    assert all(call[0] == "GET" for call in calls)
    save_policy.assert_not_called()
    save_owner.assert_not_called()
    expected_code = {"tools": "owner_tools_conflict", "disabled": "owner_registration_disabled",
                     "duplicate": "duplicate_owner_registration"}[conflict]
    assert code == 409 and result.error.code == expected_code
    assert result.stage == "resolve" and result.status == "failed"
    assert result.server_key == (None if conflict == "duplicate" else first.server_key)
    assert result.project_connection_id == first.project_connection_id
    if conflict == "duplicate":
        assert result.model_dump() == {
            "stage": "resolve", "status": "failed", "operation_id": result.operation_id,
            "project_connection_id": first.project_connection_id, "server_key": None,
            "publication_revision": None, "metadata_status": "unverified",
            "discovery_status": "not_tested", "cost_status": "not_tested",
            "next_request_ready": False,
            "error": {"code": "duplicate_owner_registration", "retryable": False, "outcome_unknown": False},
        }
    assert not result.next_request_ready and not result.error.retryable
    assert store.connection_approvals(scope)[first.project_connection_id] == draft
    assert store.list_custom(strict=True) == owners_before
    assert connections == remote_before


@pytest.mark.parametrize("changes", [
    {"url": "https://wrong.example/"}, {"execution_mode": "local"},
    {"static_headers": {}}, {"approval_mode": "never"}, {"auth_mode": "bearer"},
    {"bearer_token": "private-token"}, {"entra_audience": "private-audience"},
    {"entra_scope": "private-scope"},
])
def test_existing_owner_immutable_configuration_preflight(connect_backend, monkeypatch, changes):
    from dataclasses import replace
    from uuid import uuid4

    user, _, store, _, _, calls, connections, _ = connect_backend
    first, code = mcp_admin.connect(user, _connect_request(), str(uuid4()))
    assert code == 200
    owner_before = store.get_custom(first.server_key)
    policy_before = store.connection_approvals(mcp_native_policy.policy_scope())
    remote_before = json.loads(json.dumps(connections))
    stale_owner = replace(owner_before, **changes)
    listing = MagicMock(return_value=[stale_owner])
    save_policy = MagicMock(wraps=mcp_admin._save)
    save_owner = MagicMock(wraps=store.ensure_native_owner)
    monkeypatch.setattr(store, "list_custom", listing)
    monkeypatch.setattr(mcp_admin, "_save", save_policy)
    monkeypatch.setattr(store, "ensure_native_owner", save_owner)
    calls.clear()

    result, code = mcp_admin.connect(user, _connect_request(first.project_connection_id), str(uuid4()))

    assert code == 409 and result.error.code == "stale_owner_configuration"
    assert result.stage == "resolve" and result.status == "failed"
    assert result.server_key == first.server_key and result.project_connection_id == first.project_connection_id
    assert not result.error.retryable and not result.next_request_ready
    assert "private" not in result.model_dump_json()
    listing.assert_called_once_with(strict=True)
    save_policy.assert_not_called()
    save_owner.assert_not_called()
    assert all(call[0] == "GET" for call in calls)
    assert store.get_custom(first.server_key) == owner_before
    assert store.connection_approvals(mcp_native_policy.policy_scope()) == policy_before
    assert connections == remote_before


def test_reserved_draft_retry_preflights_new_owner_conflict(connect_backend, monkeypatch):
    from uuid import uuid4

    user, setup, store, _, _, calls, connections, _ = connect_backend
    setup = setup.model_copy(update={"audience": mcp_admin.ARM_AUDIENCE,
                                    "allowed_tools": sorted(mcp_admin.ARM_READ_TOOLS)})
    draft = mcp_admin.setup_connection(user, setup, create=True)
    connection = draft["project_connection_id"]
    body = _connect_request(connection)
    operation = str(uuid4())
    publish = mcp_admin._publish
    monkeypatch.setattr(mcp_admin, "_publish", MagicMock(
        side_effect=mcp_admin.McpAdminError("permission_denied", 403)))
    partial, code = mcp_admin.connect(user, body, operation)
    assert code == 403 and partial.status == "partial" and partial.stage == "publish_remote"
    scope = mcp_native_policy.policy_scope()
    approved = {**draft, "status": "approved"}
    store.save_connection_approval(scope, connection, approved, expected_record=draft)
    owner = store.ensure_native_owner(scope, "Existing", {
        "url": mcp_admin.ARM_MCP_URL, "execution_mode": "foundry", "approval_mode": "always",
        "project_connection_id": connection, "allowed_tools": sorted(mcp_admin.ARM_READ_TOOLS),
        "headers": mcp_admin.ARM_HEADERS,
    })
    store.save_connection_approval(scope, connection, draft, expected_record=approved)
    remote_before = json.loads(json.dumps(connections))
    owners_before = store.list_custom(strict=True)
    monkeypatch.setattr(mcp_admin, "_publish", publish)
    calls.clear()

    result, code = mcp_admin.connect(user, body, operation)

    assert code == 409 and result.error.code == "owner_tools_conflict"
    assert result.stage == "resolve" and result.status == "partial"
    assert result.server_key == owner.key and result.project_connection_id == connection
    assert result.publication_revision == partial.publication_revision
    assert not result.error.retryable and not result.next_request_ready
    assert all(call[0] == "GET" for call in calls)
    assert store.connection_approvals(scope)[connection] == draft
    assert store.list_custom(strict=True) == owners_before
    assert connections == remote_before


@pytest.mark.parametrize("conflict", ["disabled", "duplicate", "tools"])
def test_owner_registration_is_rechecked_after_insert(connect_backend, monkeypatch, conflict):
    from uuid import uuid4

    user, _, store, _, _, _, connections, resource = connect_backend
    ensure_owner = store.ensure_native_owner

    def save_owner(scope, name, native):
        server = ensure_owner(scope, name, native)
        if conflict == "disabled":
            store.set_enabled(server.key, False)
        elif conflict == "duplicate":
            store.add("Duplicate", server.url, execution_mode="foundry", approval_mode="always",
                      project_connection_id=server.project_connection_id,
                      allowed_tools=server.allowed_tools, headers=server.static_headers)
        else:
            store.update(server.key, allowed_tools=["query_costs"])
        return server

    monkeypatch.setattr(store, "ensure_native_owner", save_owner)
    result, code = mcp_admin.connect(user, _connect_request(
        allowed_tools=["query_costs", "forecast_costs"],
    ), str(uuid4()))

    expected_code = {"disabled": "owner_registration_disabled", "duplicate": "duplicate_owner_registration",
                     "tools": "owner_tools_conflict"}[conflict]
    assert code == 409 and result.error.code == expected_code
    assert result.stage == "save_owner_row" and result.status == "partial"
    if conflict == "duplicate":
        assert result.server_key is None
        assert len(store.list_custom(strict=True)) == 2
        assert result.model_dump() == {
            "stage": "save_owner_row", "status": "partial", "operation_id": result.operation_id,
            "project_connection_id": result.project_connection_id, "server_key": None,
            "publication_revision": result.publication_revision, "metadata_status": "verified",
            "discovery_status": "not_tested", "cost_status": "not_tested",
            "next_request_ready": False,
            "error": {"code": "duplicate_owner_registration", "retryable": False, "outcome_unknown": False},
        }
        policy = store.connection_approvals(mcp_native_policy.policy_scope())[result.project_connection_id]
        assert policy["status"] == "approved"
        metadata = connections[f"{resource}/connections/{result.project_connection_id}"]["properties"]["metadata"]
        assert json.loads(metadata[mcp_native_policy.POLICY_METADATA_KEY]) == mcp_native_policy.publication_marker(policy)
    else:
        assert result.server_key
    assert result.operation_id and result.project_connection_id and result.publication_revision
    assert not result.error.retryable and not result.next_request_ready


def test_compound_approved_reference_reuses_policy_for_another_owner(connect_backend):
    from uuid import uuid4

    user, _, store, _, _, calls, connections, _ = connect_backend
    first, code = mcp_admin.connect(user, _connect_request(allowed_tools=["query_costs", "forecast_costs"]), str(uuid4()))
    assert code == 200
    calls.clear()
    with owner_context(OTHER, TENANT):
        second, code = mcp_admin.connect(user, _connect_request(first.project_connection_id), str(uuid4()))
        assert code == 200 and len(store.list_custom()) == 1
        assert second.publication_revision == first.publication_revision
    assert len(store.list_custom()) == 1 and len(connections) == 1
    assert all(call[0] == "GET" for call in calls)


@pytest.mark.parametrize("failure", ["reservation", "policy_read", "owner_write", "remote_denied"])
def test_compound_failures_are_safe_and_resumable(connect_backend, monkeypatch, failure):
    from uuid import uuid4

    user, _, store, _, client, calls, _, _ = connect_backend
    if failure == "reservation":
        monkeypatch.setattr(store, "connect_operation", MagicMock(side_effect=RuntimeError("private token")))
    elif failure == "policy_read":
        monkeypatch.setattr(store, "connection_approvals", MagicMock(side_effect=RuntimeError("private token")))
    elif failure == "owner_write":
        monkeypatch.setattr(store, "ensure_native_owner", MagicMock(side_effect=RuntimeError("private token")))
    else:
        original = mcp_admin._arm

        def arm(method, path, **kwargs):
            if method != "GET":
                raise mcp_admin.McpAdminError("permission_denied", 403)
            return original(method, path, **kwargs)

        monkeypatch.setattr(mcp_admin, "_arm", arm)
    result, code = mcp_admin.connect(user, _connect_request(), str(uuid4()))
    assert code == (403 if failure == "remote_denied" else 503)
    assert not result.next_request_ready and "private" not in result.model_dump_json()
    assert not store.list_custom()
    if failure in {"reservation", "policy_read"}:
        assert calls == []
    if failure == "owner_write":
        assert result.project_connection_id and result.stage == "save_owner_row"
    client.responses.create.assert_not_called()


def test_compound_import_exact_existing_id_and_local_override(connect_backend, monkeypatch):
    from uuid import uuid4

    user, _, store, _, _, calls, connections, resource = connect_backend
    name = "existing-" + "x" * 91
    connections[f"{resource}/connections/{name}"] = {"id": f"{resource}/connections/{name}", "properties": {
        "category": "RemoteTool", "authType": "ProjectManagedIdentity", "target": mcp_admin.ARM_MCP_URL,
        "audience": mcp_admin.ARM_AUDIENCE, "metadata": {"unrelated": "preserved"}}}
    monkeypatch.setenv("HARIS_MCP_EXECUTION", "local")
    result, code = mcp_admin.connect(user, _connect_request(name), str(uuid4()))
    assert code == 200 and result.project_connection_id == name and not result.next_request_ready
    assert not any(call[0] == "PUT" for call in calls)
    assert len([call for call in calls if call[0] == "PATCH"]) == 2
    assert len(store.list_custom()) == 1
    assert connections[f"{resource}/connections/{name}"]["properties"]["metadata"]["unrelated"] == "preserved"


def test_connect_registry_assembly_and_agent_fingerprint(management, monkeypatch):
    from types import SimpleNamespace
    from uuid import uuid4

    from services import runtime_scope
    from services.harness import native_mcp, runner, tool_registry

    user, _, _, project, client, _, connections, resource = management
    monkeypatch.setattr(config, "MCP_SERVERS", {})
    monkeypatch.setattr(config, "MCP_SERVER_URL", "")
    monkeypatch.setenv("HARIS_FOUNDRY_MCP_SERVERS", "{}")
    monkeypatch.setattr(runner, "get_effective_mcp_servers", tool_registry.get_effective_mcp_servers)
    monkeypatch.setattr(runner, "_build_credential", lambda: object())
    monkeypatch.setattr(runner, "load_prompt", lambda _: "base")
    monkeypatch.setattr(runner, "get_skills_provider", lambda: None)
    monkeypatch.setattr(runner, "AzureAIClient", lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(runner, "Agent", lambda **kwargs: SimpleNamespace(**kwargs))
    runtime_scope.invalidate_runtime_state()
    try:
        before = runtime_scope.fingerprint(tool_registry.get_effective_mcp_servers())
        first_agent = runner._create_agent([])
        result, code = mcp_admin.connect(user, _connect_request(), str(uuid4()))
        assert code == 200
        project.connections.get.return_value = connections[f"{resource}/connections/{result.project_connection_id}"]["properties"]
        effective = tool_registry.get_effective_mcp_servers()
        assert result.server_key in effective and runtime_scope.fingerprint(effective) != before
        tools, _ = tool_registry.get_mcp_tool_functions_cached()
        contracts = native_mcp.contracts(tools)
        assert len(contracts) == 1
        assert tools[0]["project_connection_id"] == result.project_connection_id
        assert tools[0]["allowed_tools"] == ["query_costs"]
        assert tools[0]["require_approval"] == "always"
        next_agent = runner._create_agent(tools)
        assert first_agent._haris_runtime_binding[1] != next_agent._haris_runtime_binding[1]
        project.agents.assert_not_called()
        client.responses.create.assert_not_called()
    finally:
        runtime_scope.invalidate_runtime_state()


def test_compound_resumes_existing_draft_after_owner_write_failure(connect_backend, monkeypatch):
    from uuid import uuid4

    user, setup, store, project, client, calls, connections, _ = connect_backend
    setup = setup.model_copy(update={"audience": "api://22bfbae3-f4e7-485f-be43-8cee15065084"})
    draft = mcp_admin.setup_connection(user, setup, create=True)
    connection = draft["project_connection_id"]
    body = mcp_admin.UnifiedConnectRequest(
        preset_id="arm", name="ARM costs", project_connection_id=connection,
        allowed_tools=["query_costs"], acknowledge_unverified=True,
    )
    operation = str(uuid4())
    save_owner = store.ensure_native_owner
    monkeypatch.setattr(store, "ensure_native_owner", MagicMock(side_effect=RuntimeError("private")))
    result, code = mcp_admin.connect(user, body, operation)
    assert code == 503 and result.stage == "save_owner_row" and result.status == "partial"
    revision = result.publication_revision
    monkeypatch.setattr(store, "ensure_native_owner", save_owner)
    result, code = mcp_admin.connect(user, body, operation)
    assert code == 200 and result.status == "complete" and result.next_request_ready
    assert result.project_connection_id == connection and result.publication_revision == revision
    assert len(connections) == 1 and len(store.list_custom()) == 1
    assert len([call for call in calls if call[0] == "PATCH"]) == 1
    assert mcp_admin.connect(user, body, operation)[0].server_key == result.server_key
    project.agents.assert_not_called()
    client.responses.create.assert_not_called()


@pytest.fixture
def administrator(monkeypatch):
    monkeypatch.setattr(config, "ENTRA_TENANT_ID", TENANT)
    monkeypatch.setattr(config, "PROJECT_ENDPOINT", "https://account.services.ai.azure.com/api/projects/project")
    monkeypatch.setenv("FOUNDRY_PROJECT_RESOURCE_ID", f"/subscriptions/{OTHER}/resourceGroups/test/providers/"
        "Microsoft.CognitiveServices/accounts/account/projects/project")
    monkeypatch.setenv("HARIS_MCP_ADMIN_PRINCIPALS", json.dumps([
        {"tenant_id": TENANT, "object_id": OBJECT},
    ]))
    user = UserSession(user_id=OBJECT, username="admin", tenant_id=TENANT,
                       expires_at=datetime.utcnow() + timedelta(hours=1))
    user._execution_caller = ExecutionCaller(OBJECT, None, TENANT, "private-token")
    return user


def test_admin_requires_exact_verified_delegated_principal(administrator):
    assert admin_status(administrator) == (True, "setup_available")
    assert require_mcp_admin(administrator) is administrator
    assert "private-token" not in repr(administrator)


@pytest.mark.parametrize("caller", [None, (OBJECT, OTHER)])
def test_cookie_demo_app_only_and_other_principals_denied(administrator, caller):
    administrator._execution_caller = (
        ExecutionCaller(caller[0], None, caller[1], "private-token") if caller else None
    )
    with pytest.raises(HTTPException) as raised:
        require_mcp_admin(administrator)
    assert raised.value.status_code == 403


@pytest.mark.parametrize("bootstrap", ["[]", "{}", "null", "bad", '[{"tenant_id":"bad","object_id":"bad"}]',
                                       '[{"tenant_id":null,"object_id":true}]'])
def test_admin_bootstrap_is_not_authority(administrator, monkeypatch, bootstrap):
    monkeypatch.setenv("HARIS_MCP_ADMIN_PRINCIPALS", bootstrap)
    assert admin_status(administrator) == (True, "setup_available")


def test_serialized_admin_flags_cannot_authorize(administrator):
    spoofed = UserSession.model_validate({**administrator.model_dump(), "admin": True,
        "_execution_caller": {"oid": OBJECT, "tenant_id": TENANT, "bearer_token": "fake"}})
    assert not admin_status(spoofed)[0]


@pytest.fixture
def management(administrator, monkeypatch, tmp_path):
    from services.harness import native_mcp
    from utils import cached_clients

    assert callable(native_mcp.make_tool)
    resource = (f"/subscriptions/{OTHER}/resourceGroups/test/providers/"
                "Microsoft.CognitiveServices/accounts/account/projects/project")
    monkeypatch.setenv("FOUNDRY_PROJECT_RESOURCE_ID", resource)
    monkeypatch.setenv("HARIS_FOUNDRY_MCP_CONNECTIONS", "{}")
    monkeypatch.delenv("MCP_SERVER_STORE_DISABLE", raising=False)
    monkeypatch.setenv("MCP_STORE_BACKEND", "sqlite")
    monkeypatch.setattr(config, "ENTRA_TENANT_ID", TENANT)
    monkeypatch.setattr(config, "PROJECT_ENDPOINT", "https://account.services.ai.azure.com/api/projects/project")
    monkeypatch.setattr(config, "AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME", "model")
    monkeypatch.setenv("HARIS_MCP_EXECUTION", "foundry")
    store = mcp_server_store.SqliteMcpServerStore(tmp_path / "admin.sqlite")
    monkeypatch.setattr(mcp_server_store, "get_mcp_server_store", lambda: store)
    monkeypatch.setattr(mcp_admin, "get_mcp_server_store", lambda: store)
    project = MagicMock()
    project.connections.get.return_value = {"target": mcp_native_policy.ARM_MCP_URL}
    monkeypatch.setattr(cached_clients, "get_foundry_project_client", lambda endpoint: project)
    client = project.get_openai_client.return_value.__enter__.return_value
    client.responses.create.return_value = {"output": [{"type": "mcp_list_tools", "server_label": "connection_test",
        "tools": [{"name": "query_costs"}, {"name": "create_budget"}, {"name": "unknown"}]}]}
    setup = mcp_admin.ConnectionSetup(name="costs", url=mcp_native_policy.ARM_MCP_URL,
        audience="https://management.azure.com/", allowed_tools=["query_costs", "forecast_costs"],
        headers={"x-mcp-toolset": "CostManagement"})
    connections = {}
    calls = []

    def arm(method, path, *, user, body=None, missing_ok=False):
        calls.append((method, path, body))
        if path == resource:
            return {"properties": {"endpoints": {"AI Foundry API": config.PROJECT_ENDPOINT}},
                    "identity": {"type": "SystemAssigned", "tenantId": TENANT, "principalId": OTHER}}
        if method == "GET" and path == f"{resource}/connections":
            return {"value": list(connections.values())}
        if method == "PUT":
            connections[path] = {"id": path, **body}
        if method == "PATCH" and path in connections:
            connections[path]["properties"].update(body["properties"])
        if path not in connections:
            if missing_ok:
                return None
            raise mcp_admin.McpAdminError("not found", 404)
        return connections[path]

    monkeypatch.setattr(mcp_admin, "_arm", arm)
    with owner_context(OBJECT, TENANT):
        yield administrator, setup, store, project, client, calls, connections, resource


def test_create_draft_then_explicit_approval_and_shared_choices(management):
    user, setup, store, project, client, calls, connections, resource = management
    draft = mcp_admin.setup_connection(user, setup, create=True)
    name = draft["project_connection_id"]
    assert name.startswith("costs-") and draft["status"] == "draft"
    assert [call[0] for call in calls] == ["GET", "GET", "PUT", "GET"]
    props = calls[2][2]["properties"]
    assert {key: value for key, value in props.items() if key != "metadata"} == {
        "category": "RemoteTool", "authType": "ProjectManagedIdentity",
        "target": setup.url, "audience": setup.audience}
    assert json.loads(props["metadata"][mcp_native_policy.POLICY_METADATA_KEY])["state"] == "draft"
    assert mcp_native_policy.connection_policy() == {}
    approved = mcp_admin.set_approval(user, name, mcp_admin.ApprovalRequest(approved=True, allowed_tools=["query_costs"]))
    assert approved["actor_object_id"] == OBJECT and approved["actor_tenant_id"] == TENANT
    with owner_context("another-user", TENANT):
        assert mcp_native_policy.connection_policy() == {name: {"url": setup.url, "allowed_tools": ["query_costs"],
            "policy_revision": approved["updated_at"], "publication_revision": approved["publication_revision"],
            "publication_proof": mcp_native_policy.publication_marker(approved)}}
    with owner_context(OBJECT, OTHER):
        assert mcp_native_policy.connection_policy() == {}
    project.connections.get.assert_not_called()
    client.responses.create.assert_not_called()


def test_import_registers_metadata_and_draft_hidden_from_users(management):
    user, setup, _, _, _, calls, connections, resource = management
    connections[f"{resource}/connections/costs"] = {"properties": {"category": "RemoteTool",
        "authType": "ProjectManagedIdentity", "target": setup.url, "audience": setup.audience}}
    record = mcp_admin.setup_connection(user, setup, create=False)
    assert record["project_connection_id"] == "costs" and record["status"] == "draft"
    assert [call[0] for call in calls] == ["GET", "GET", "PATCH", "GET"]
    assert mcp_native_policy.connection_policy() == {}
    assert len(mcp_admin.list_connections(user)["connections"]) == 1


@pytest.mark.parametrize("create", [False, True])
def test_revoked_full_record_reimports_as_verified_unpublished_draft(management, create):
    user, setup, _, _, _, calls, connections, resource = management
    if not create:
        connections[f"{resource}/connections/{setup.name}"] = {"properties": {
            "category": "RemoteTool", "authType": "ProjectManagedIdentity",
            "target": setup.url, "audience": setup.audience}}
    draft = mcp_admin.setup_connection(user, setup, create=create)
    name = draft["project_connection_id"]
    mcp_admin.set_approval(user, name, mcp_admin.ApprovalRequest(approved=True, allowed_tools=["query_costs"]))
    revoked = mcp_admin.set_approval(user, name, mcp_admin.ApprovalRequest(approved=False))
    assert revoked["url"] == setup.url and mcp_native_policy.connection_policy() == {}
    calls.clear()
    imported = mcp_admin.setup_connection(user, setup.model_copy(update={"name": name}), create=False)
    assert imported["status"] == "draft" and imported["project_connection_id"] == name
    assert imported["url"] == setup.url and imported["allowed_tools"] == setup.allowed_tools
    assert imported["headers"] == setup.headers and imported["project_principal_id"] == OTHER
    assert [call[0] for call in calls] == ["GET", "GET", "PATCH", "GET"]
    assert mcp_native_policy.connection_policy() == {}


def test_revoked_tombstone_reimports_as_verified_unpublished_draft(management, monkeypatch):
    user, setup, store, project, _, calls, connections, resource = management
    monkeypatch.setenv("HARIS_FOUNDRY_MCP_CONNECTIONS", json.dumps({setup.name: {"url": setup.url}}))
    revoked = mcp_admin.RevocationRecord(project_connection_id=setup.name, actor_tenant_id=TENANT,
        actor_object_id=OBJECT, updated_at="legacy").model_dump()
    store.save_connection_approval(mcp_native_policy.policy_scope(), setup.name, revoked)
    assert "url" not in revoked and mcp_native_policy.connection_policy() == {}
    connections[f"{resource}/connections/{setup.name}"] = {"properties": {
        "category": "RemoteTool", "authType": "ProjectManagedIdentity",
        "target": setup.url, "audience": setup.audience}}
    imported = mcp_admin.setup_connection(user, setup, create=False)
    assert imported["status"] == "draft" and imported["url"] == setup.url
    assert imported["allowed_tools"] == setup.allowed_tools and imported["headers"] == setup.headers
    assert [call[0] for call in calls] == ["GET", "GET", "PATCH", "GET"]
    project.connections.get.assert_not_called()
    assert mcp_native_policy.connection_policy() == {}


@pytest.mark.parametrize("tombstone", [False, True])
@pytest.mark.parametrize("failure", ["target", "audience", "authType", "category", "id", "identity",
                                    "endpoint", "readback", "unauthorized", "pin"])
def test_revoked_reimport_failure_preserves_revocation(management, monkeypatch, tombstone, failure):
    user, setup, store, project, _, calls, connections, resource = management
    connections[f"{resource}/connections/{setup.name}"] = {"properties": {
        "category": "RemoteTool", "authType": "ProjectManagedIdentity",
        "target": setup.url, "audience": setup.audience}}
    if not tombstone:
        mcp_admin.setup_connection(user, setup, create=False)
        mcp_admin.set_approval(user, setup.name,
            mcp_admin.ApprovalRequest(approved=True, allowed_tools=["query_costs"]))
    if tombstone:
        record = mcp_admin.RevocationRecord(project_connection_id=setup.name, actor_tenant_id=TENANT,
            actor_object_id=OBJECT, updated_at="legacy").model_dump()
        store.save_connection_approval(mcp_native_policy.policy_scope(), setup.name, record)
    else:
        mcp_admin.set_approval(user, setup.name, mcp_admin.ApprovalRequest(approved=False))
    before = mcp_native_policy.approval_records()
    calls.clear()
    project.connections.get.reset_mock()
    original = mcp_admin._arm

    def arm(method, path, **kwargs):
        if failure == "readback" and path != resource:
            raise mcp_admin.McpAdminError("unavailable", 502)
        data = original(method, path, **kwargs)
        if path == resource:
            if failure == "identity":
                data["identity"]["tenantId"] = OTHER
            elif failure == "endpoint":
                data["properties"]["endpoints"] = {"AI Foundry API": "https://other.example/"}
        elif failure in {"target", "audience", "authType", "category"}:
            data["properties"][failure] = "https://wrong.example/"
        elif failure == "id":
            data["id"] = f"{resource}/connections/other"
        return data

    monkeypatch.setattr(mcp_admin, "_arm", arm)
    if failure == "unauthorized":
        user._execution_caller = ExecutionCaller(OBJECT, None, OTHER, "private-token")
    elif failure == "pin":
        monkeypatch.delenv("FOUNDRY_PROJECT_RESOURCE_ID")
    with pytest.raises((ValueError, HTTPException)):
        mcp_admin.setup_connection(user, setup, create=False)
    assert mcp_native_policy.approval_records() == before
    assert mcp_native_policy.connection_policy() == {}
    assert all(call[0] == "GET" for call in calls)
    project.connections.get.assert_not_called()
    if failure in {"unauthorized", "pin"}:
        assert calls == []


@pytest.mark.parametrize("status", ["draft", "approved"])
def test_import_never_overwrites_active_record(management, status):
    user, setup, _, _, _, calls, _, _ = management
    draft = mcp_admin.setup_connection(user, setup, create=True)
    name = draft["project_connection_id"]
    if status == "approved":
        mcp_admin.set_approval(user, name, mcp_admin.ApprovalRequest(approved=True, allowed_tools=["query_costs"]))
    before = mcp_native_policy.approval_records()
    calls.clear()
    with pytest.raises(mcp_admin.McpAdminError) as raised:
        mcp_admin.setup_connection(user, setup.model_copy(update={"name": name}), create=False)
    assert raised.value.status_code == 409 and all(call[0] == "GET" for call in calls)
    assert mcp_native_policy.approval_records() == before


def test_create_maximum_base_roundtrips_generated_name_without_truncation(management):
    user, setup, _, project, _, calls, _, resource = management
    setup = mcp_admin.ConnectionSetup.model_validate({**setup.model_dump(), "name": "a" * 80})
    draft = mcp_admin.setup_connection(user, setup, create=True)
    name = draft["project_connection_id"]
    assert len(name) == 93 and name.startswith(setup.name + "-")
    mcp_admin.set_approval(user, name, mcp_admin.ApprovalRequest(approved=True, allowed_tools=["query_costs"]))
    assert name in mcp_native_policy.connection_policy()
    mcp_admin.set_approval(user, name, mcp_admin.ApprovalRequest(approved=False))
    imported_setup = mcp_admin.ConnectionSetup.model_validate({**setup.model_dump(), "name": name})
    calls.clear()
    imported = mcp_admin.setup_connection(user, imported_setup, create=False)
    assert imported["name"] == name and imported["project_connection_id"] == name
    assert [call[0] for call in calls] == ["GET", "GET", "PATCH", "GET"]
    project.connections.get.assert_not_called()
    assert mcp_admin.ConnectionList.model_validate(mcp_admin.list_connections(user)).connections[0].name == name
    assert mcp_native_policy.connection_policy() == {}


@pytest.mark.parametrize("create,length,status", [(True, 81, 400), (False, 100, 201), (False, 101, 422)])
def test_http_connection_name_boundaries(management, monkeypatch, create, length, status):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api import mcp_routes
    from auth.dependencies import get_current_user

    user, setup, _, project, _, calls, connections, resource = management
    name = "a" * length
    connections[f"{resource}/connections/{name}"] = {"properties": {"category": "RemoteTool",
        "authType": "ProjectManagedIdentity", "target": setup.url, "audience": setup.audience}}
    app = FastAPI()
    app.include_router(mcp_routes.router)
    app.dependency_overrides[get_current_user] = lambda: user
    monkeypatch.setattr(mcp_routes, "_clear_agent_cache", lambda: None)
    prefix = "/api/mcp-servers/admin/foundry-connections"
    with TestClient(app) as client:
        response = client.post(prefix + ("" if create else "/import"), json={**setup.model_dump(), "name": name})
        assert response.status_code == status
        if status == 201:
            assert response.json()["name"] == name and response.json()["project_connection_id"] == name
            assert response.json()["status"] == "draft"
            assert [call[0] for call in calls] == ["GET", "GET", "PATCH", "GET"]
            project.connections.get.assert_not_called()
            assert client.get(prefix).json()["connections"][0]["name"] == name
        else:
            assert calls == []
            project.connections.get.assert_not_called()
            assert mcp_native_policy.approval_records() == {}
    assert mcp_native_policy.connection_policy() == {}


def test_existing_create_collision_never_overwrites(management, monkeypatch):
    from types import SimpleNamespace

    user, setup, _, _, _, calls, connections, resource = management
    monkeypatch.setattr(mcp_admin, "uuid4", lambda: SimpleNamespace(hex="a" * 32))
    connections[f"{resource}/connections/costs-{'a' * 12}"] = {"private": "existing"}
    with pytest.raises(mcp_admin.McpAdminError) as raised:
        mcp_admin.setup_connection(user, setup, create=True)
    assert raised.value.status_code == 409 and all(call[0] == "GET" for call in calls)
    assert mcp_native_policy.approval_records() == {}


@pytest.mark.parametrize("failure", ["get403", "get500", "target", "audience", "authType", "category", "id", "identity", "endpoint", "readback"])
def test_management_failures_never_publish_or_save_draft(management, monkeypatch, failure):
    user, setup, _, project, _, calls, connections, resource = management
    original = mcp_admin._arm

    def arm(method, path, **kwargs):
        if failure == "readback" and method == "GET" and path in connections:
            raise mcp_admin.McpAdminError("unavailable", 502)
        if failure.startswith("get") and method == "GET" and path != resource:
            raise mcp_admin.McpAdminError("safe failure", int(failure[3:]))
        data = original(method, path, **kwargs)
        if data is not None:
            if failure == "identity" and path == resource:
                data["identity"]["tenantId"] = OTHER
            elif failure == "endpoint" and path == resource:
                data["properties"]["endpoints"] = {"AI Foundry API": "https://other.example/"}
            elif path != resource and failure in {"target", "audience", "authType", "category"}:
                data["properties"][failure] = "https://wrong.example/"
            elif path != resource and failure == "id":
                data["id"] = resource.replace("/project", "/other") + "/connections/wrong"
        return data

    monkeypatch.setattr(mcp_admin, "_arm", arm)
    with pytest.raises(ValueError):
        mcp_admin.setup_connection(user, setup, create=True)
    assert mcp_native_policy.approval_records() == {}
    if failure.startswith("get") or failure in {"identity", "endpoint"}:
        assert all(call[0] != "PUT" for call in calls)


def test_revoke_legacy_missing_connection_cannot_mutate_policy(management, monkeypatch):
    user, setup, _, _, _, calls, connections, resource = management
    monkeypatch.setenv("HARIS_FOUNDRY_MCP_CONNECTIONS", json.dumps({"legacy": {"url": setup.url}}))
    assert "legacy" in mcp_native_policy.connection_policy()
    with pytest.raises(mcp_admin.McpAdminError) as error:
        mcp_admin.set_approval(user, "legacy", mcp_admin.ApprovalRequest(approved=False))
    assert error.value.status_code == 404
    assert "legacy" in mcp_native_policy.connection_policy()
    connections[f"{resource}/connections/legacy"] = {"properties": {"category": "RemoteTool",
        "authType": "ProjectManagedIdentity", "target": setup.url, "audience": setup.audience}}
    record = mcp_admin.set_approval(user, "legacy", mcp_admin.ApprovalRequest(approved=False))
    assert record["status"] == "revoked" and any(call[0] == "PATCH" for call in calls)
    assert "legacy" not in mcp_native_policy.connection_policy()
    approved = mcp_admin.set_approval(user, "legacy",
        mcp_admin.ApprovalRequest(approved=True, allowed_tools=["query_costs"]))
    assert approved["status"] == "approved" and approved["publication_revision"] != record["publication_revision"]


def test_store_outage_does_not_restore_legacy_or_attempt_creation(management, monkeypatch):
    user, setup, store, _, _, calls, _, _ = management
    monkeypatch.setenv("HARIS_FOUNDRY_MCP_CONNECTIONS", json.dumps({"legacy": {"url": setup.url}}))
    monkeypatch.setattr(store, "connection_approvals", MagicMock(side_effect=RuntimeError("private token")))
    with pytest.raises(ValueError, match="storage is unavailable"):
        mcp_native_policy.connection_policy()
    with pytest.raises(mcp_admin.McpAdminError) as raised:
        mcp_admin.setup_connection(user, setup, create=True)
    assert raised.value.status_code == 503 and calls == []
    assert "private" not in str(raised.value)


def test_durable_policy_project_and_tenant_isolation(management, monkeypatch):
    user, setup, _, _, _, _, _, _ = management
    draft = mcp_admin.setup_connection(user, setup, create=True)
    name = draft["project_connection_id"]
    mcp_admin.set_approval(user, name, mcp_admin.ApprovalRequest(approved=True, allowed_tools=["query_costs"]))
    assert name in mcp_native_policy.connection_policy()
    monkeypatch.setattr(config, "PROJECT_ENDPOINT", "https://account.services.ai.azure.com/api/projects/other")
    assert mcp_native_policy.connection_policy() == {}
    assert mcp_admin.list_connections(user) == {"connections": []}
    monkeypatch.setattr(config, "ENTRA_TENANT_ID", OTHER)
    with owner_context("someone", OTHER):
        assert mcp_native_policy.connection_policy() == {}
    with pytest.raises(HTTPException) as raised:
        mcp_admin.list_connections(user)
    assert raised.value.status_code == 403
    assert not mcp_admin.capabilities(user).can_manage


def test_reapproval_with_same_cap_changes_pending_approval_fingerprint(management):
    from services.runtime_scope import fingerprint

    user, setup, _, _, _, _, _, _ = management
    draft = mcp_admin.setup_connection(user, setup, create=True)
    name = draft["project_connection_id"]
    request = mcp_admin.ApprovalRequest(approved=True, allowed_tools=["query_costs"])
    mcp_admin.set_approval(user, name, request)
    before = fingerprint(mcp_native_policy.connection_policy())
    mcp_admin.set_approval(user, name, mcp_admin.ApprovalRequest(approved=False))
    assert mcp_native_policy.connection_policy() == {}
    mcp_admin.set_approval(user, name, request)
    assert before != fingerprint(mcp_native_policy.connection_policy())


@pytest.mark.parametrize("corruption", [{"status": "approved"}, [], {"wrong": {"status": "revoked"}}])
def test_invalid_durable_policy_never_falls_back_to_env(management, monkeypatch, corruption):
    _, setup, store, _, _, _, _, _ = management
    monkeypatch.setenv("HARIS_FOUNDRY_MCP_CONNECTIONS", json.dumps({"legacy": {"url": setup.url}}))
    monkeypatch.setattr(store, "connection_approvals", lambda scope: corruption)
    with pytest.raises(ValueError, match="storage is unavailable"):
        mcp_native_policy.connection_policy()


@pytest.mark.parametrize("tools", [[], ["create_budget"], ["cost_query"], ["query_costs", "query_costs"]])
def test_approval_cannot_expand_or_corrupt_reviewed_cap(management, tools):
    user, setup, _, _, _, _, _, _ = management
    draft = mcp_admin.setup_connection(user, setup, create=True)
    with pytest.raises(ValueError):
        mcp_admin.set_approval(user, draft["project_connection_id"],
                               mcp_admin.ApprovalRequest(approved=True, allowed_tools=tools))
    assert mcp_native_policy.connection_policy() == {}


def test_failed_policy_write_leaves_external_connection_unpublished(management, monkeypatch):
    user, setup, store, _, _, calls, connections, _ = management
    monkeypatch.setattr(store, "save_connection_approval", MagicMock(side_effect=RuntimeError("private token")))
    with pytest.raises(mcp_admin.McpAdminError) as raised:
        mcp_admin.setup_connection(user, setup, create=True)
    assert raised.value.status_code == 503 and "private" not in str(raised.value)
    assert any(call[0] == "PUT" for call in calls) and len(connections) == 1
    assert mcp_native_policy.connection_policy() == {}


@pytest.mark.parametrize("outcome", ["denied", "consent", "malformed", "success"])
def test_manager_list_collection_read_gates_local_records(management, monkeypatch, outcome):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api import mcp_routes
    from auth.dependencies import get_current_user
    from services.actions import execution_identity
    from utils import cached_clients

    user, setup, store, _, _, _, _, resource = management
    draft = mcp_admin.setup_connection(user, setup, create=True)
    revoked = mcp_admin.RevocationRecord(project_connection_id="revoked", actor_tenant_id=TENANT,
        actor_object_id=OBJECT, updated_at="historical-revocation").model_dump()
    store.save_connection_approval(mcp_native_policy.policy_scope(), "revoked", revoked)
    monkeypatch.setenv("HARIS_MCP_ADMIN_PRINCIPALS", "[]")
    project = {"properties": {"endpoints": {"AI Foundry API": config.PROJECT_ENDPOINT}},
               "identity": {"type": "SystemAssigned", "tenantId": TENANT, "principalId": OTHER}}
    http = MagicMock()
    project_response = MagicMock(status_code=200)
    project_response.iter_content.return_value = [json.dumps(project).encode()]
    collection_response = MagicMock(status_code=403 if outcome == "denied" else 200)
    collection = {} if outcome == "malformed" else {"value": [{
        "id": f"{resource}/connections/untracked", "properties": {"metadata": {"private": "untracked"}},
    }]}
    collection_response.iter_content.return_value = [json.dumps(collection).encode()]
    http.request.return_value.__enter__.side_effect = [project_response, collection_response]
    credential = MagicMock()
    credential.get_token.return_value.token = "delegated-token"
    if outcome == "consent":
        credential.get_token.side_effect = [credential.get_token.return_value,
            execution_identity.identity_error("execution_consent_required", "private consent details")]
    delegated = MagicMock(return_value=credential)
    backend = MagicMock(side_effect=AssertionError("backend identity forbidden"))
    records = MagicMock(wraps=mcp_admin._records) if outcome == "success" else MagicMock(
        side_effect=AssertionError("local records forbidden"))
    approvals = MagicMock(wraps=store.connection_approvals) if outcome == "success" else MagicMock(
        side_effect=AssertionError("local approvals forbidden"))
    save = MagicMock(side_effect=AssertionError("reads must not publish"))
    monkeypatch.setattr(mcp_admin, "_arm", _REAL_ARM)
    monkeypatch.setattr(mcp_admin, "_records", records)
    monkeypatch.setattr(store, "connection_approvals", approvals)
    monkeypatch.setattr(store, "save_connection_approval", save)
    monkeypatch.setattr(execution_identity, "user_credential", delegated)
    monkeypatch.setattr(cached_clients, "get_azure_credential", backend)
    monkeypatch.setattr(cached_clients, "get_foundry_management_http_client", lambda: http)
    app = FastAPI()
    app.include_router(mcp_routes.router)
    app.dependency_overrides[get_current_user] = lambda: user
    with TestClient(app) as client:
        response = client.get("/api/mcp-servers/admin/foundry-connections")
    assert response.status_code == {"denied": 403, "consent": 403, "malformed": 502, "success": 200}[outcome]
    expected_calls = [
        ("GET", f"https://management.azure.com{resource}"),
        ("GET", f"https://management.azure.com{resource}/connections"),
    ]
    assert [call.args for call in http.request.call_args_list] == expected_calls[:1 if outcome == "consent" else 2]
    for call in http.request.call_args_list:
        assert call.kwargs == {"params": {"api-version": mcp_admin.API_VERSION},
            "headers": {"Authorization": "Bearer delegated-token"}, "json": None,
            "timeout": (5, 10), "allow_redirects": False, "stream": True}
    assert delegated.call_count == 2
    credential.get_token.assert_called_with("https://management.azure.com/.default")
    if outcome == "success":
        assert response.json() == {"connections": [draft, revoked]}
        records.assert_called_once_with()
        approvals.assert_called_once_with(mcp_native_policy.policy_scope())
    else:
        records.assert_not_called()
        approvals.assert_not_called()
    assert "private" not in response.text and "untracked" not in response.text
    if outcome == "consent":
        assert response.json() == {"detail": "consent_required"}
    save.assert_not_called()
    backend.assert_not_called()


@pytest.mark.parametrize("outcome", ["success", "denied", "endpoint", "tenant", "identity", "principal", "selector"])
def test_managed_identity_endpoint_is_delegated_pinned_and_read_only(management, monkeypatch, outcome):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api import mcp_routes
    from auth.dependencies import get_current_user
    from services.actions import execution_identity
    from utils import cached_clients

    user, _, store, project, client, _, _, resource = management
    data = {"properties": {"endpoints": {"AI Foundry API": config.PROJECT_ENDPOINT}},
            "identity": {"type": "SystemAssigned", "tenantId": TENANT, "principalId": OTHER},
            "secrets": "private"}
    if outcome == "endpoint":
        data["properties"]["endpoints"] = {"API": "https://wrong.example/"}
    elif outcome in {"tenant", "identity", "principal"}:
        key, value = {"tenant": ("tenantId", OTHER), "identity": ("type", "UserAssigned"),
                      "principal": ("principalId", "invalid")}[outcome]
        data["identity"][key] = value
    http = MagicMock()
    response = http.request.return_value.__enter__.return_value
    response.status_code = 403 if outcome == "denied" else 200
    response.iter_content.return_value = [json.dumps(data).encode()]
    credential = MagicMock()
    credential.get_token.return_value.token = "delegated-token"
    delegated = MagicMock(return_value=credential)
    backend = MagicMock(side_effect=AssertionError("backend identity forbidden"))
    save = MagicMock(side_effect=AssertionError("read must not write"))
    monkeypatch.setattr(mcp_admin, "_arm", _REAL_ARM)
    monkeypatch.setattr(execution_identity, "user_credential", delegated)
    monkeypatch.setattr(cached_clients, "get_azure_credential", backend)
    monkeypatch.setattr(cached_clients, "get_foundry_management_http_client", lambda: http)
    monkeypatch.setattr(store, "save_connection_approval", save)
    app = FastAPI()
    app.include_router(mcp_routes.router)
    app.dependency_overrides[get_current_user] = lambda: user
    with TestClient(app) as browser:
        result = browser.get("/api/mcp-servers/admin/managed-identities" +
                             ("?client_id=arbitrary" if outcome == "selector" else ""))
    assert result.status_code == (200 if outcome == "success" else 403 if outcome == "denied" else 422 if outcome == "selector" else 409)
    if outcome == "success":
        assert result.json() == {"identities": [{"id": OTHER, "name": "project",
            "identity_type": "SystemAssigned", "principal_id": OTHER,
            "tenant_id": TENANT, "resource_id": resource}]}
    else:
        assert "identities" not in result.json()
    assert "private" not in result.text
    assert [call.args for call in http.request.call_args_list] == ([] if outcome == "selector" else
        [("GET", f"https://management.azure.com{resource}")])
    if outcome != "selector":
        delegated.assert_called_once_with(user)
        credential.get_token.assert_called_once_with("https://management.azure.com/.default")
        assert http.request.call_args.kwargs["headers"] == {"Authorization": "Bearer delegated-token"}
    backend.assert_not_called()
    save.assert_not_called()
    project.connections.get.assert_not_called()
    client.responses.create.assert_not_called()


@pytest.mark.parametrize("failure", ["project_denied", "connection_denied", "principal", "endpoint", "target"])
async def test_admin_metadata_failure_never_returns_proof(management, monkeypatch, failure):
    user, setup, _, project, client, calls, _, resource = management
    draft = mcp_admin.setup_connection(user, setup, create=True)
    original = mcp_admin._arm
    calls.clear()

    def arm(method, path, **kwargs):
        assert method == "GET"
        if failure == "project_denied" or (failure == "connection_denied" and path != resource):
            raise mcp_admin.McpAdminError("permission_denied", 403)
        data = original(method, path, **kwargs)
        if path == resource and failure == "principal":
            data["identity"]["principalId"] = OBJECT
        elif path == resource and failure == "endpoint":
            data["properties"]["endpoints"] = {"API": "https://wrong.example/"}
        elif path != resource and failure == "target":
            data["properties"]["target"] = "https://wrong.example/"
        return data

    monkeypatch.setattr(mcp_admin, "_arm", arm)
    with pytest.raises(mcp_admin.McpAdminError):
        await mcp_admin.test_connection(user, draft["project_connection_id"])
    assert all(call[0] == "GET" for call in calls)
    project.connections.get.assert_not_called()
    client.responses.create.assert_not_called()
    from services.mcp_foundry_test import _result
    assert not mcp_admin.DiscoveryResult.model_validate(_result("configuration_validated")).metadata_verified


def test_arm_missing_only_404_allows_creation(management, monkeypatch):
    from services.actions import execution_identity
    from utils import cached_clients

    user = management[0]
    http = MagicMock()
    response = http.request.return_value.__enter__.return_value
    response.status_code = 404
    monkeypatch.setattr(execution_identity, "user_credential", MagicMock())
    monkeypatch.setattr(mcp_admin, "_arm", _REAL_ARM)
    monkeypatch.setattr(cached_clients, "get_foundry_management_http_client", lambda: http)
    assert mcp_admin._arm("GET", "/trusted", user=user, missing_ok=True) is None
    response.status_code = 403
    with pytest.raises(mcp_admin.McpAdminError):
        mcp_admin._arm("GET", "/trusted", user=user, missing_ok=True)


async def test_admin_validation_never_uses_backend_foundry_identity(management):
    user, setup, _, project, client, _, _, _ = management
    draft = mcp_admin.setup_connection(user, setup, create=True)
    result = await mcp_admin.test_connection(user, draft["project_connection_id"])
    assert result["status"] == "configuration_validated" and not result["connected"] and result["tools"] == []
    assert result["metadata_verified"] is True and result["verification_scope"] == "metadata"
    assert not result["ok"] and result["tool_count"] == 0
    assert mcp_admin.DiscoveryResult.model_validate(result).metadata_verified
    project.connections.get.assert_not_called()
    client.responses.create.assert_not_called()
    assert mcp_native_policy.connection_policy() == {}
    project.agents.assert_not_called()


@pytest.mark.parametrize("output,status", [([], "configuration_validated"),
    ([{"type": "mcp_call", "output": "private"}], "failed"),
    ([{"type": "mcp_approval_request", "approval_url": "private"}], "approval_required"),
    ([{"type": "mcp_list_tools", "server_label": "connection_test", "tools": [{"name": "create_budget"}]}], "tool_mismatch")])
async def test_provisional_discovery_never_fakes_connection(management, output, status):
    user, setup, _, _, client, _, _, _ = management
    draft = mcp_admin.setup_connection(user, setup, create=True)
    client.responses.create.return_value = {"output": output}
    result = await mcp_admin.test_connection(user, draft["project_connection_id"])
    assert result["status"] == "configuration_validated" and not result["connected"] and result["tools"] == []
    client.responses.create.assert_not_called()
    assert "private" not in json.dumps(result)


@pytest.mark.parametrize("changes", [{"allowed_tools": ["create_budget"]}, {"allowed_tools": ["cost_query"]},
    {"allowed_tools": ["unknown"]}, {"allowed_tools": ["*"]}, {"headers": {"Authorization": "private"}},
    {"auth_type": "UserAssignedManagedIdentity"}, {"bearer_token": "private"},
    {"audience": "https://management.azure.com/.default"}, {"url": "https://unknown.example/"},
    {"url": "http://mcp.management.azure.com/"}])
def test_new_setup_rejects_unreviewed_tools_headers_identity_and_scope(changes):
    payload = {"name": "costs", "url": mcp_native_policy.ARM_MCP_URL,
               "audience": "https://management.azure.com/", "allowed_tools": ["query_costs"]}
    with pytest.raises(ValueError):
        mcp_admin.ConnectionSetup.model_validate({**payload, **changes})


@pytest.mark.parametrize("delegated", [False, True])
def test_admin_http_denies_nonadmins_before_store_or_sdk(management, monkeypatch, delegated):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api import mcp_routes
    from auth.dependencies import get_current_user

    user, setup, _, _, _, calls, _, _ = management
    user._execution_caller = ExecutionCaller(OBJECT, None, OTHER, "private") if delegated else None
    app = FastAPI()
    app.include_router(mcp_routes.router)
    app.dependency_overrides[get_current_user] = lambda: user
    forbidden = MagicMock(side_effect=AssertionError("must deny before storage"))
    monkeypatch.setattr(mcp_admin, "_records", forbidden)
    with TestClient(app) as client:
        capabilities = client.get("/api/mcp-servers/admin/capabilities")
        assert capabilities.status_code == 200 and not capabilities.json()["can_manage"]
        prefix = "/api/mcp-servers/admin/foundry-connections"
        for method, path, body in [("GET", "/api/mcp-servers/admin/managed-identities", None),
            ("GET", prefix, None), ("POST", prefix, setup.model_dump()),
            ("POST", prefix + "/import", setup.model_dump()), ("POST", prefix + "/costs/test", None),
            ("PUT", prefix + "/costs/approval", {"approved": False})]:
            assert client.request(method, path, json=body).status_code == 403
    forbidden.assert_not_called()
    assert calls == []


def test_authenticated_capabilities_missing_pin_and_safe_api_roundtrip(management, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api import mcp_routes
    from auth.dependencies import get_current_user

    user, setup, _, _, _, _, _, _ = management
    app = FastAPI()
    app.include_router(mcp_routes.router)
    app.dependency_overrides[get_current_user] = lambda: user
    monkeypatch.setattr(mcp_routes, "_clear_agent_cache", lambda: None)
    with TestClient(app) as client:
        assert client.get("/api/mcp-servers/admin/capabilities").json() == {
            "can_manage": True, "creation_enabled": True, "reason": "setup_available"}
        prefix = "/api/mcp-servers/admin/foundry-connections"
        response = client.post(prefix, json=setup.model_dump())
        assert response.status_code == 201
        name = response.json()["project_connection_id"]
        assert client.get(prefix).json()["connections"][0]["status"] == "draft"
        assert client.put(f"{prefix}/{name}/approval", json={"approved": True,
            "allowed_tools": ["query_costs"]}).status_code == 200
        assert "private" not in json.dumps(client.get(prefix).json())
        assert client.put(f"{prefix}/{name}/approval", json={"approved": False}).json()["status"] == "revoked"
        monkeypatch.delenv("FOUNDRY_PROJECT_RESOURCE_ID")
        assert client.get("/api/mcp-servers/admin/capabilities").json() == {
            "can_manage": True, "creation_enabled": False, "reason": "project_configuration_required"}


@pytest.mark.parametrize("code", [200, 201, 301, 401, 403, 404, 429, 500])
def test_arm_transport_uses_delegated_scope_no_redirects_bounded_io_and_safe_errors(management, monkeypatch, code):
    from services.actions import execution_identity
    from utils import cached_clients

    user = management[0]
    credential = MagicMock()
    credential.get_token.return_value.token = "private-token"
    http = MagicMock()
    response = http.request.return_value.__enter__.return_value
    response.status_code = code
    response.iter_content.return_value = [b'{"properties":{}}']
    monkeypatch.setattr(execution_identity, "user_credential", lambda user: credential)
    monkeypatch.setattr(mcp_admin, "_arm", _REAL_ARM)
    monkeypatch.setattr(cached_clients, "get_foundry_management_http_client", lambda: http)
    if code in (200, 201):
        assert mcp_admin._arm("GET", "/trusted", user=user) == {"properties": {}}
    else:
        with pytest.raises(mcp_admin.McpAdminError) as raised:
            mcp_admin._arm("GET", "/trusted", user=user)
        assert "private" not in str(raised.value)
    credential.get_token.assert_called_once_with("https://management.azure.com/.default")
    kwargs = http.request.call_args.kwargs
    assert kwargs["allow_redirects"] is False and kwargs["timeout"] == (5, 10) and kwargs["stream"] is True
    assert kwargs["params"] == {"api-version": "2025-04-01-preview"}


def test_arm_metadata_size_limit(management, monkeypatch):
    from services.actions import execution_identity
    from utils import cached_clients

    user = management[0]
    http = MagicMock()
    response = http.request.return_value.__enter__.return_value
    response.status_code = 200
    response.iter_content.return_value = [b" " * 262145]
    monkeypatch.setattr(execution_identity, "user_credential", MagicMock())
    monkeypatch.setattr(mcp_admin, "_arm", _REAL_ARM)
    monkeypatch.setattr(cached_clients, "get_foundry_management_http_client", lambda: http)
    with pytest.raises(mcp_admin.McpAdminError, match="metadata limit"):
        mcp_admin._arm("GET", "/trusted", user=user)


def test_user_write_denied_never_uses_backend_identity_or_saves(management, monkeypatch):
    from services.actions import execution_identity
    from utils import cached_clients

    user, _, store, _, _, _, _, _ = management
    credential = MagicMock()
    credential.get_token.return_value.token = "delegated-token"
    delegated = MagicMock(return_value=credential)
    backend = MagicMock(side_effect=AssertionError("backend identity forbidden"))
    http = MagicMock()
    http.request.return_value.__enter__.return_value.status_code = 403
    save = MagicMock()
    monkeypatch.setattr(execution_identity, "user_credential", delegated)
    monkeypatch.setattr(cached_clients, "get_azure_credential", backend)
    monkeypatch.setattr(cached_clients, "get_foundry_management_http_client", lambda: http)
    monkeypatch.setattr(store, "save_connection_approval", save)
    with pytest.raises(mcp_admin.McpAdminError) as raised:
        _REAL_ARM("PUT", "/trusted", user=user, body={"properties": {"metadata": {"draft": "yes"}}})
    assert raised.value.status_code == 403
    delegated.assert_called_once_with(user)
    backend.assert_not_called()
    save.assert_not_called()


def test_metadata_publication_write_and_readback_precede_local_state(management):
    user, setup, _, _, client, calls, connections, resource = management
    connections[f"{resource}/connections/{setup.name}"] = {"properties": {
        "category": "RemoteTool", "authType": "ProjectManagedIdentity", "target": setup.url,
        "audience": setup.audience, "metadata": {"unrelated": "preserved"}}}
    draft = mcp_admin.setup_connection(user, setup, create=False)
    assert [call[0] for call in calls] == ["GET", "GET", "PATCH", "GET"]
    assert set(calls[2][2]["properties"]) == {"metadata", "authType"}
    assert calls[2][2]["properties"]["authType"] == "ProjectManagedIdentity"
    assert calls[2][2]["properties"]["metadata"]["unrelated"] == "preserved"
    assert draft["publication_revision"]
    approved = mcp_admin.set_approval(user, setup.name,
        mcp_admin.ApprovalRequest(approved=True, allowed_tools=["query_costs"]))
    assert approved["publication_revision"] != draft["publication_revision"]
    metadata = connections[f"{resource}/connections/{setup.name}"]["properties"]["metadata"]
    assert json.loads(metadata[mcp_native_policy.POLICY_METADATA_KEY]) == mcp_native_policy.publication_marker(approved)
    client.responses.create.assert_not_called()


@pytest.mark.parametrize("corruption", ["revoked", "draft", "revision", "allowed_tools", "headers", "actor_object_id",
    "project_scope", "malformed", "missing", "null", "boolean_version"])
def test_remote_policy_proof_blocks_stale_local_approval(management, corruption):
    user, setup, _, project, _, _, connections, resource = management
    draft = mcp_admin.setup_connection(user, setup, create=True)
    name = draft["project_connection_id"]
    mcp_admin.set_approval(user, name, mcp_admin.ApprovalRequest(approved=True, allowed_tools=["query_costs"]))
    metadata = dict(connections[f"{resource}/connections/{name}"]["properties"]["metadata"])
    project.connections.get.return_value = {"target": setup.url, "metadata": metadata}
    assert mcp_native_policy.validate_connection_target(name, setup.url) is project
    marker = json.loads(metadata[mcp_native_policy.POLICY_METADATA_KEY])
    if corruption in {"revoked", "draft"}:
        marker["state"] = corruption
    else:
        marker[corruption] = "tampered"
    metadata[mcp_native_policy.POLICY_METADATA_KEY] = json.dumps(marker)
    if corruption == "malformed":
        metadata[mcp_native_policy.POLICY_METADATA_KEY] = "not-json"
    elif corruption == "missing":
        metadata.clear()
    elif corruption == "null":
        metadata[mcp_native_policy.POLICY_METADATA_KEY] = None
    elif corruption == "boolean_version":
        marker.pop("boolean_version")
        marker["version"] = True
        metadata[mcp_native_policy.POLICY_METADATA_KEY] = json.dumps(marker)
    with pytest.raises(mcp_native_policy.NativeConnectionError):
        mcp_native_policy.validate_connection_target(name, setup.url)


def test_cloud_revoke_local_failure_blocks_previous_approval(management, monkeypatch):
    user, setup, store, project, _, _, connections, resource = management
    draft = mcp_admin.setup_connection(user, setup, create=True)
    name = draft["project_connection_id"]
    mcp_admin.set_approval(user, name, mcp_admin.ApprovalRequest(approved=True, allowed_tools=["query_costs"]))
    monkeypatch.setattr(store, "save_connection_approval", MagicMock(side_effect=RuntimeError("outage")))
    with pytest.raises(mcp_admin.McpAdminError):
        mcp_admin.set_approval(user, name, mcp_admin.ApprovalRequest(approved=False))
    assert mcp_native_policy.approval_records()[name]["status"] == "approved"
    project.connections.get.return_value = connections[f"{resource}/connections/{name}"]["properties"]
    with pytest.raises(mcp_native_policy.NativeConnectionError):
        mcp_native_policy.validate_connection_target(name, setup.url)


@pytest.mark.parametrize("operation", ["create", "import", "approve", "revoke"])
def test_reader_cannot_change_shared_policy_on_write403(management, monkeypatch, operation):
    from services.actions import execution_identity
    from utils import cached_clients

    user, setup, store, _, _, _, connections, resource = management
    connections[f"{resource}/connections/{setup.name}"] = {"properties": {
        "category": "RemoteTool", "authType": "ProjectManagedIdentity",
        "target": setup.url, "audience": setup.audience}}
    if operation in {"approve", "revoke"}:
        mcp_admin.setup_connection(user, setup, create=False)
    if operation == "revoke":
        mcp_admin.set_approval(user, setup.name, mcp_admin.ApprovalRequest(approved=True, allowed_tools=["query_costs"]))
    before = mcp_native_policy.approval_records()
    original = mcp_admin._arm
    http = MagicMock()
    http.request.return_value.__enter__.return_value.status_code = 403
    backend = MagicMock(side_effect=AssertionError("backend identity forbidden"))
    monkeypatch.setattr(execution_identity, "user_credential", MagicMock())
    monkeypatch.setattr(cached_clients, "get_azure_credential", backend)
    monkeypatch.setattr(cached_clients, "get_foundry_management_http_client", lambda: http)
    save = MagicMock()
    monkeypatch.setattr(store, "save_connection_approval", save)

    def arm(method, path, **kwargs):
        return (_REAL_ARM if method in {"PUT", "PATCH"} else original)(method, path, **kwargs)

    monkeypatch.setattr(mcp_admin, "_arm", arm)
    with pytest.raises(mcp_admin.McpAdminError) as caught:
        if operation in {"create", "import"}:
            mcp_admin.setup_connection(user, setup, create=operation == "create")
        else:
            mcp_admin.set_approval(user, setup.name,
                mcp_admin.ApprovalRequest(approved=operation == "approve", allowed_tools=["query_costs"]))
    assert caught.value.status_code == 403 and "permission_denied" in str(caught.value)
    assert mcp_native_policy.approval_records() == before
    save.assert_not_called()
    backend.assert_not_called()


@pytest.mark.parametrize("failure", ["readback", "missing", "unavailable"])
def test_unverified_metadata_update_never_saves(management, monkeypatch, failure):
    user, setup, store, _, _, _, _, _ = management
    draft = mcp_admin.setup_connection(user, setup, create=True)
    name = draft["project_connection_id"]
    before = mcp_native_policy.approval_records()
    original = mcp_admin._arm
    written = False
    save = MagicMock()
    monkeypatch.setattr(store, "save_connection_approval", save)

    def arm(method, path, **kwargs):
        nonlocal written
        if "/connections/" in path:
            if failure in {"missing", "unavailable"}:
                raise mcp_admin.McpAdminError("Connection unavailable; retry after restoring delegated access", 404 if failure == "missing" else 502)
            if method == "PATCH":
                written = True
            elif written and method == "GET":
                raise mcp_admin.McpAdminError("Readback unavailable", 502)
        return original(method, path, **kwargs)

    monkeypatch.setattr(mcp_admin, "_arm", arm)
    with pytest.raises(mcp_admin.McpAdminError):
        mcp_admin.set_approval(user, name, mcp_admin.ApprovalRequest(approved=False))
    assert mcp_native_policy.approval_records() == before
    save.assert_not_called()


def test_admin_transport_keeps_two_callers_tokens_isolated(management, monkeypatch):
    import msal

    from utils import cached_clients

    user = management[0]
    monkeypatch.setattr(config, "ENTRA_API_CLIENT_ID", "api-app")
    monkeypatch.setenv("AZURE_CLIENT_ID", "uami")
    backend = MagicMock(side_effect=AssertionError("backend ARM identity forbidden"))
    monkeypatch.setattr(cached_clients, "get_azure_credential", backend)
    assertion = MagicMock()
    assertion.get_token.return_value.token = "federated-assertion"
    monkeypatch.setattr(cached_clients, "get_federated_assertion_credential", lambda client_id: assertion)
    exchange = MagicMock()
    exchange.acquire_token_on_behalf_of.side_effect = lambda token, **kwargs: {
        "access_token": "obo-" + token, "expires_in": 3600}
    monkeypatch.setattr(msal, "ConfidentialClientApplication", MagicMock(return_value=exchange))
    http = MagicMock()
    response = http.request.return_value.__enter__.return_value
    response.status_code = 200
    response.iter_content.side_effect = lambda **kwargs: [b'{}']
    monkeypatch.setattr(cached_clients, "get_foundry_management_http_client", lambda: http)
    second = user.model_copy()
    second._execution_caller = ExecutionCaller(OTHER, None, TENANT, "second-token")
    _REAL_ARM("GET", "/trusted", user=user)
    _REAL_ARM("GET", "/trusted", user=second)
    assert [call.kwargs["headers"]["Authorization"] for call in http.request.call_args_list] == [
        "Bearer obo-private-token", "Bearer obo-second-token"]
    assert exchange.acquire_token_on_behalf_of.call_count == 2
    backend.assert_not_called()


@pytest.mark.parametrize("approved", [False, True])
def test_remote_update_local_failure_blocks_cached_tools_and_pending_approval(management, monkeypatch, approved):
    from types import SimpleNamespace

    from services import runtime_scope
    from services.harness import approvals, native_mcp, runner, tool_registry

    user, setup, store, project, client, _, connections, resource = management
    draft = mcp_admin.setup_connection(user, setup, create=True)
    name = draft["project_connection_id"]
    mcp_admin.set_approval(user, name,
        mcp_admin.ApprovalRequest(approved=True, allowed_tools=setup.allowed_tools))
    store.add("ARM", setup.url, execution_mode="foundry", project_connection_id=name,
        allowed_tools=["query_costs"], headers=setup.headers)
    project.connections.get.return_value = connections[f"{resource}/connections/{name}"]["properties"]
    monkeypatch.setattr(config, "MCP_SERVERS", {})
    monkeypatch.setattr(config, "MCP_SERVER_URL", "")
    monkeypatch.setenv("HARIS_FOUNDRY_MCP_SERVERS", "{}")
    monkeypatch.setattr(runner, "get_effective_mcp_servers", tool_registry.get_effective_mcp_servers)
    monkeypatch.setattr(approvals.core, "_build_tools_list", lambda *_: tool_registry.get_mcp_tool_functions_cached()[0])
    agent = MagicMock(side_effect=AssertionError("Must fail before agent/model execution"))
    monkeypatch.setattr(runner, "_create_agent", agent)
    runtime_scope.invalidate_runtime_state()
    try:
        tools, _ = tool_registry.get_mcp_tool_functions_cached()
        assert tool_registry.get_mcp_tool_functions_cached()[0][0] is tools[0]
        session_id = "remote-publication-local-outage"
        monkeypatch.setitem(approvals._sessions, session_id, SimpleNamespace(service_session_id=None))
        pending = {"requests": [SimpleNamespace(id="admin")], "native_mcp_contracts": native_mcp.contracts(tools)}
        monkeypatch.setitem(approvals.session_pending_approvals, session_id, pending)
        monkeypatch.setattr(store, "save_connection_approval", MagicMock(side_effect=RuntimeError("outage")))
        with pytest.raises(mcp_admin.McpAdminError):
            mcp_admin.set_approval(user, name,
                mcp_admin.ApprovalRequest(approved=approved, allowed_tools=["query_costs"]))
        with pytest.raises(mcp_native_policy.NativeConnectionError):
            tool_registry.get_mcp_tool_functions_cached()
        events = "".join(approvals.stream_approval_response(session_id, True, ["admin"]))
        assert "Foundry connection target could not be verified" in events
        assert '"event_type": "done"' in events
        assert approvals.session_pending_approvals[session_id] is pending
        agent.assert_not_called()
        client.responses.create.assert_not_called()
    finally:
        runtime_scope.invalidate_runtime_state()


@pytest.mark.parametrize("code,reason", [
    ("execution_consent_required", "consent_required"),
    ("execution_identity_unavailable", "authorization_required"),
    ("execution_interaction_required", "authorization_required"),
])
def test_admin_obo_failures_are_safe_and_never_request_arm(management, monkeypatch, code, reason):
    from services.actions import execution_identity
    from utils import cached_clients

    user = management[0]
    monkeypatch.setattr(execution_identity, "user_credential",
        MagicMock(side_effect=execution_identity.identity_error(code, "private upstream details")))
    http = MagicMock()
    backend = MagicMock(side_effect=AssertionError("backend identity forbidden"))
    monkeypatch.setattr(cached_clients, "get_foundry_management_http_client", lambda: http)
    monkeypatch.setattr(cached_clients, "get_azure_credential", backend)
    with pytest.raises(mcp_admin.McpAdminError) as caught:
        _REAL_ARM("PATCH", "/trusted", user=user, body={})
    assert caught.value.status_code == 403 and str(caught.value) == reason
    backend.assert_not_called()
    http.request.assert_not_called()


@pytest.mark.parametrize("scp", [None, ""])
def test_missing_delegated_scope_never_reaches_admin_store_or_sdk(management, monkeypatch, scp):
    from auth import entra_auth

    monkeypatch.setattr(entra_auth, "ENTRA_REQUIRED_ROLE", "")
    monkeypatch.setattr(entra_auth, "decode_token", lambda token: {"oid": OBJECT, "tid": TENANT, "scp": scp})
    user = entra_auth.authenticate_bearer_token("app-only-token")
    store = MagicMock(side_effect=AssertionError("must reject before store"))
    monkeypatch.setattr(mcp_admin, "_records", store)
    with pytest.raises(HTTPException) as caught:
        mcp_admin.list_connections(user)
    assert caught.value.status_code == 403
    assert management[5] == []
    store.assert_not_called()


def test_missing_pin_http_fails_before_sdk_or_store(management, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api import mcp_routes
    from auth.dependencies import get_current_user

    user, setup, _, _, _, calls, _, _ = management
    monkeypatch.delenv("FOUNDRY_PROJECT_RESOURCE_ID")
    store = MagicMock(side_effect=AssertionError("pin must precede store"))
    monkeypatch.setattr(mcp_admin, "_records", store)
    app = FastAPI()
    app.include_router(mcp_routes.router)
    app.dependency_overrides[get_current_user] = lambda: user
    with TestClient(app) as client:
        response = client.post("/api/mcp-servers/admin/foundry-connections", json=setup.model_dump())
        assert response.status_code == 503
        assert client.get("/api/mcp-servers/admin/capabilities").json() == {
            "can_manage": True, "creation_enabled": False, "reason": "project_configuration_required"}
    store.assert_not_called()
    assert calls == []


def test_markerless_legacy_approval_preserved_but_cloud_revoke_respected(management):
    user, setup, store, project, _, _, connections, resource = management
    draft = mcp_admin.setup_connection(user, setup, create=True)
    name = draft["project_connection_id"]
    historical = {**draft, "status": "approved"}
    historical.pop("publication_revision")
    store.save_connection_approval(mcp_native_policy.policy_scope(), name, historical)
    project.connections.get.return_value = {"target": setup.url, "metadata": {}}
    assert mcp_native_policy.validate_connection_target(name, setup.url) is project
    assert name in mcp_native_policy.connection_policy()
    assert "publication_revision" not in mcp_native_policy.connection_policy()[name]
    before = mcp_native_policy.approval_records()
    metadata = dict(connections[f"{resource}/connections/{name}"]["properties"]["metadata"])
    marker = json.loads(metadata[mcp_native_policy.POLICY_METADATA_KEY])
    marker["state"] = "revoked"
    metadata[mcp_native_policy.POLICY_METADATA_KEY] = json.dumps(marker)
    project.connections.get.return_value = {"target": setup.url, "metadata": metadata}
    with pytest.raises(mcp_native_policy.NativeConnectionError):
        mcp_native_policy.validate_connection_target(name, setup.url)
    assert mcp_native_policy.approval_records() == before
