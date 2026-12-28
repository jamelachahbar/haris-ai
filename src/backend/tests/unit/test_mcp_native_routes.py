import asyncio
import json
import queue
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from api import mcp_routes
from core import config
from services import mcp_foundry_test
from services.mcp_native_policy import ARM_MCP_URL
from services.mcp_server_store import SqliteMcpServerStore
from services.owner_context import owner_context
from utils import cached_clients


@pytest.fixture
def native_probe(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "ENTRA_TENANT_ID", "")
    payload = {
        "url": ARM_MCP_URL, "execution_mode": "foundry", "project_connection_id": "arm",
        "allowed_tools": ["cost_query"], "headers": {"x-mcp-toolset": "CostManagement"},
    }
    monkeypatch.setenv("HARIS_MCP_EXECUTION", "foundry")
    monkeypatch.setenv("HARIS_FOUNDRY_MCP_CONNECTIONS", json.dumps({"arm": {"url": ARM_MCP_URL}}))
    monkeypatch.setattr(config, "PROJECT_ENDPOINT", "https://foundry.example/api/projects/test")
    monkeypatch.setattr(config, "AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME", "test-model")
    project = MagicMock()
    project.connections.get.return_value = SimpleNamespace(target=ARM_MCP_URL)
    client = project.get_openai_client.return_value.__enter__.return_value
    client.responses.create.return_value = {"output": [{
        "type": "mcp_list_tools", "server_label": "connection_test",
        "tools": [{"name": "cost_query"}],
    }]}
    factory = MagicMock(return_value=project)
    monkeypatch.setattr(cached_clients, "get_foundry_project_client", factory)
    store = SqliteMcpServerStore(tmp_path / "catalog.sqlite")
    monkeypatch.setattr(mcp_routes, "get_mcp_server_store", lambda: store)
    monkeypatch.setattr(mcp_routes, "_clear_agent_cache", lambda: None)

    def forbidden(*args, **kwargs):
        pytest.fail("Native discovery must not touch backend MCP auth or ServerConnection")

    monkeypatch.setattr(mcp_routes, "_build_auth_headers", forbidden)
    monkeypatch.setattr(cached_clients, "get_azure_credential", forbidden)
    monkeypatch.setattr("mcp_handlers.mcp_client.ServerConnection", forbidden)
    return payload, project, client, factory, store


@pytest.fixture
def native_runtime(native_probe, monkeypatch):
    from services import mcp_server_store, runtime_scope
    from services.harness import runner, tool_registry

    _, _, _, _, store = native_probe
    monkeypatch.setattr(mcp_server_store, "get_mcp_server_store", lambda: store)
    monkeypatch.setattr(config, "MCP_SERVERS", {})
    monkeypatch.setattr(config, "MCP_SERVER_URL", "")
    monkeypatch.setattr(runner, "get_effective_mcp_servers", tool_registry.get_effective_mcp_servers)
    monkeypatch.setattr(runner, "get_mcp_tool_functions_cached", tool_registry.get_mcp_tool_functions_cached)

    def forbidden(*args, **kwargs):
        pytest.fail("Connection validation failure must not reach agent execution or local fallback")

    monkeypatch.setattr(runner, "get_mcp_tool_functions_from_server", forbidden)
    monkeypatch.setattr(runner, "_create_agent", forbidden)
    runtime_scope.invalidate_runtime_state()
    try:
        yield runner, tool_registry
    finally:
        runtime_scope.invalidate_runtime_state()


async def test_save_without_test_validates_at_runtime_and_on_cache_hit(native_probe, native_runtime):
    payload, project, client, factory, _ = native_probe
    _, registry = native_runtime
    with owner_context("alice", "tenant"):
        await mcp_routes.add_server(mcp_routes.ServerCreate(name="ARM", **payload), user={})
        factory.assert_not_called()
        tools, _ = await asyncio.to_thread(registry.get_mcp_tool_functions_cached)
        again, _ = await asyncio.to_thread(registry.get_mcp_tool_functions_cached)
    assert len(tools) == 1 and again[0] is tools[0]
    assert project.connections.get.call_count == 2
    client.responses.create.assert_not_called()
    project.get_openai_client.assert_not_called()


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("failure", ["retargeted", "missing_target", "revoked", "timeout", "sdk", "policy"])
def test_native_runtime_failure_blocks_entire_assembly(native_probe, native_runtime, monkeypatch, caplog, cached, failure):
    from services.mcp_native_policy import NativeConnectionError

    payload, project, client, _, store = native_probe
    runner, registry = native_runtime
    store.add("ARM", **payload)
    if cached:
        assert registry.get_mcp_tool_functions_cached()[0]
    if failure == "retargeted":
        project.connections.get.return_value = {"target": "https://private.example/"}
    elif failure == "missing_target":
        project.connections.get.return_value = {}
    elif failure == "policy":
        monkeypatch.setenv("HARIS_FOUNDRY_MCP_CONNECTIONS", "{}")
    else:
        error = {"revoked": RuntimeError, "timeout": TimeoutError, "sdk": AttributeError}[failure]("private token")
        if failure == "revoked":
            error.status_code = 403
        project.connections.get.side_effect = error
    with pytest.raises(NativeConnectionError) as raised:
        runner._build_tools_list(queue.Queue(), {"had_chart": False, "had_mcp_ui": False})
    assert project.connections.get.call_count == int(cached) + int(failure != "policy")
    assert "private" not in str(raised.value) + caplog.text
    client.responses.create.assert_not_called()


@pytest.mark.parametrize("failure", ["retargeted", "revoked", "retrieval"])
def test_pending_native_approval_revalidates_live_connection(native_probe, native_runtime, monkeypatch, failure):
    from services.harness import approvals, native_mcp

    payload, project, client, _, store = native_probe
    _, registry = native_runtime
    store.add("ARM", **payload)
    tools, _ = registry.get_mcp_tool_functions_cached()
    session_id = "live-native-target-changed"
    monkeypatch.setitem(approvals._sessions, session_id, SimpleNamespace(service_session_id=None))
    monkeypatch.setitem(approvals.session_pending_approvals, session_id, {
        "requests": [SimpleNamespace(id="native")], "native_mcp_contracts": native_mcp.contracts(tools),
    })
    if failure == "retargeted":
        project.connections.get.return_value = {"target": "https://other.example/"}
    else:
        error = RuntimeError("private token")
        error.status_code = 404 if failure == "revoked" else 503
        project.connections.get.side_effect = error
    pending = approvals.session_pending_approvals[session_id]
    events = "".join(approvals.stream_approval_response(session_id, True, ["native"]))
    assert "Foundry connection target" in events and "private" not in events
    assert '"event_type": "done"' in events
    assert approvals.session_pending_approvals[session_id] is pending
    assert project.connections.get.call_count == 2
    client.responses.create.assert_not_called()


@pytest.mark.parametrize("failure", ["revoked", "outage"])
def test_durable_revocation_blocks_cached_assembly_and_pending_approval(native_probe, native_runtime, monkeypatch, failure):
    from datetime import datetime, timedelta

    from auth.models import ExecutionCaller, UserSession
    from services import mcp_admin, mcp_native_policy, mcp_server_store
    from services.harness import approvals, native_mcp
    from services.runtime_scope import fingerprint

    tenant = "11111111-1111-1111-1111-111111111111"
    principal = "22222222-2222-2222-2222-222222222222"
    payload, project, client, _, store = native_probe
    runner, registry = native_runtime
    monkeypatch.setattr(mcp_server_store, "get_mcp_server_store", lambda: store)
    monkeypatch.setattr(mcp_admin, "get_mcp_server_store", lambda: store)
    monkeypatch.setenv("MCP_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("HARIS_MCP_ADMIN_PRINCIPALS", json.dumps([{"tenant_id": tenant, "object_id": principal}]))
    monkeypatch.setattr(config, "ENTRA_TENANT_ID", tenant)
    user = UserSession(user_id=principal, username="admin", tenant_id=tenant,
        expires_at=datetime.utcnow() + timedelta(hours=1))
    user._execution_caller = ExecutionCaller(principal, None, tenant, "private")
    with owner_context(principal, tenant):
        store.add("ARM", **payload)
        tools, _ = registry.get_mcp_tool_functions_cached()
        session_id = "durable-revoked"
        monkeypatch.setitem(approvals._sessions, session_id, SimpleNamespace(service_session_id=None))
        monkeypatch.setitem(approvals.session_pending_approvals, session_id, {
            "requests": [SimpleNamespace(id="native")], "native_mcp_contracts": native_mcp.contracts(tools),
        })
        before = fingerprint(mcp_native_policy.connection_policy())
        if failure == "revoked":
            record = mcp_admin.RevocationRecord(project_connection_id="arm", actor_tenant_id=tenant,
                actor_object_id=principal, updated_at="historical-revocation").model_dump()
            store.save_connection_approval(mcp_native_policy.policy_scope(), "arm", record)
            assert before != fingerprint(mcp_native_policy.connection_policy())
        else:
            monkeypatch.setattr(store, "connection_approvals", MagicMock(side_effect=RuntimeError("private token")))
        with pytest.raises(mcp_native_policy.NativeConnectionError):
            runner._build_tools_list(queue.Queue(), {"had_chart": False, "had_mcp_ui": False})
        pending = approvals.session_pending_approvals[session_id]
        events = "".join(approvals.stream_approval_response(session_id, True, ["native"]))
        assert '"event_type": "done"' in events and "private" not in events
        assert approvals.session_pending_approvals[session_id] is pending
    client.responses.create.assert_not_called()


def test_native_initial_request_failure_returns_clean_sse(native_probe, native_runtime, monkeypatch):
    from services import session_store

    payload, project, _, _, store = native_probe
    runner, _ = native_runtime
    store.add("ARM", **payload)
    project.connections.get.side_effect = RuntimeError("private token")
    monkeypatch.setattr(runner, "require_session_owner", lambda *args: None)
    monkeypatch.setattr(session_store, "get_session_recorder", MagicMock())
    monkeypatch.setattr(config, "DEMO_CHAT_MODE", False)
    events = "".join(runner.stream_response("test", "native-readback-failed"))
    assert "Foundry connection target could not be verified" in events
    assert '"event_type": "done"' in events and "private" not in events


def test_local_runtime_does_not_read_project_connections(native_probe, native_runtime, monkeypatch):
    _, _, client, factory, store = native_probe
    runner, registry = native_runtime
    store.add("Local", "https://local.example/")
    monkeypatch.setattr(runner, "get_mcp_tool_functions_from_server", lambda *args, **kwargs: (["local"], []))
    assert registry.get_mcp_tool_functions_cached()[0] == ["local"]
    factory.assert_not_called()
    client.responses.create.assert_not_called()


async def test_native_test_and_connect_use_only_guarded_foundry_discovery(native_probe):
    payload, project, client, factory, store = native_probe
    result = await mcp_routes.test_connection(mcp_routes.TestRequest(**payload), user={})
    assert result == {
        "ok": True, "connected": True, "execution_mode": "foundry",
        "test_kind": "foundry_discovery", "status": "discovered",
        "tool_count": 1, "tools": ["cost_query"],
    }
    project.connections.get.assert_called_once_with(
        "arm", include_credentials=False, connection_timeout=5, read_timeout=10, retry_total=0,
    )
    request = client.responses.create.call_args.kwargs
    assert request["tool_choice"] == "none" and request["store"] is False
    assert request["max_output_tokens"] == 64 and request["max_tool_calls"] == 1
    assert len(request["tools"]) == 1
    assert request["tools"][0]["require_approval"] == "always"
    assert request["tools"][0]["project_connection_id"] == "arm"
    assert request["tools"][0]["headers"] == payload["headers"]
    with owner_context("alice", "tenant"):
        saved = await mcp_routes.add_server(mcp_routes.ServerCreate(name="ARM", **payload), user={})
        assert saved["approval_mode"] == "always" and saved["bearer_token"] is None
        connected = await mcp_routes.connect_server(saved["key"], mcp_routes.ConnectRequest(), user={})
        assert connected["status"] == "discovered"
        assert not store.get_custom(saved["key"]).auth_connected
        with pytest.raises(HTTPException) as exc:
            await mcp_routes.connect_server(saved["key"], mcp_routes.ConnectRequest(bearer_token="secret"), user={})
        assert exc.value.status_code == 400
    assert factory.call_count == 2
    assert not any("agents" in str(call) for call in project.mock_calls)


@pytest.mark.parametrize(("output", "status"), [
    ([], "configuration_validated"),
    ([{"type": "mcp_approval_request", "approval_url": "https://secret/consent"}], "approval_required"),
    ([{"type": "mcp_call", "output": "private"}], "failed"),
    ([{"type": "mcp_list_tools", "server_label": "connection_test", "error": "private"}], "failed"),
    ([{"type": "mcp_list_tools", "server_label": "other", "tools": [{"name": "cost_query"}]}], "configuration_validated"),
    ([{"type": "mcp_list_tools", "server_label": "connection_test", "tools": [{"name": "create_budget"}]}], "tool_mismatch"),
    ([{"type": "mcp_list_tools", "server_label": "connection_test", "tools": [{"name": "cost_query"}] * 51}], "tool_mismatch"),
])
async def test_native_discovery_never_confuses_unverified_with_connected(native_probe, output, status):
    payload, project, client, _, _ = native_probe
    client.responses.create.return_value = {"output": output}
    result = await mcp_routes.test_connection(mcp_routes.TestRequest(**payload), user={})
    assert result["status"] == status and result["connected"] is False and result["ok"] is False
    assert result["tools"] == [] and result["tool_count"] == 0
    assert "private" not in json.dumps(result) and "https://secret" not in json.dumps(result)
    assert client.responses.create.call_count == 1
    project.agents.assert_not_called()


@pytest.mark.parametrize(("error", "status"), [
    (RuntimeError("private token consent URL"), "failed"),
    (AttributeError("unsupported SDK"), "configuration_validated"),
    (TimeoutError("private"), "timeout"),
])
async def test_native_discovery_redacts_errors(native_probe, error, status, caplog):
    payload, _, client, _, _ = native_probe
    client.responses.create.side_effect = error
    result = await mcp_routes.test_connection(mcp_routes.TestRequest(**payload), user={})
    assert result["status"] == status and result["connected"] is False
    assert "private" not in json.dumps(result) + caplog.text


async def test_native_authorization_error_does_not_expose_consent_url(native_probe):
    payload, project, client, _, _ = native_probe
    error = RuntimeError("https://secret/consent?token=private")
    error.status_code = 403
    project.connections.get.side_effect = error
    result = await mcp_routes.test_connection(mcp_routes.TestRequest(**payload), user={})
    assert result["status"] == "authorization_required" and not result["connected"]
    assert "https://secret" not in json.dumps(result)
    client.responses.create.assert_not_called()


@pytest.mark.parametrize("target", ["https://other.example/", ARM_MCP_URL + "?secret=x",
                                     "https://mcp.management.azure.com:443/"])
async def test_native_target_must_match_before_responses(native_probe, target):
    payload, project, client, _, _ = native_probe
    project.connections.get.return_value = {"target": target}
    result = await mcp_routes.test_connection(mcp_routes.TestRequest(**payload), user={})
    assert not result["connected"]
    client.responses.create.assert_not_called()


async def test_native_rollback_and_unapproved_policy_do_not_resolve_connections(native_probe, monkeypatch):
    payload, _, _, factory, _ = native_probe
    monkeypatch.setenv("HARIS_MCP_EXECUTION", "local")
    result = await mcp_routes.test_connection(mcp_routes.TestRequest(**payload), user={})
    assert result["status"] == "configuration_validated" and not result["connected"]
    factory.assert_not_called()
    monkeypatch.setenv("HARIS_FOUNDRY_MCP_CONNECTIONS", "{}")
    with pytest.raises(HTTPException) as exc:
        await mcp_routes.test_connection(mcp_routes.TestRequest(**payload), user={})
    assert exc.value.status_code == 400
    factory.assert_not_called()


def test_native_http_contract_and_authenticated_choices(native_probe, monkeypatch):
    payload, _, _, factory, _ = native_probe
    app = FastAPI()
    app.include_router(mcp_routes.router)
    with TestClient(app) as client:
        assert client.get("/api/mcp-servers/foundry-connections").status_code == 401
        app.dependency_overrides[mcp_routes.get_current_user] = lambda: {"id": "alice"}
        choices = client.get("/api/mcp-servers/foundry-connections")
        assert choices.status_code == 200
        assert choices.json()["execution_enabled"] is True
        assert choices.json()["connections"][0]["project_connection_id"] == "arm"
        created = client.post("/api/mcp-servers/", json={"name": "ARM", **payload})
        assert created.status_code == 201
        key = created.json()["key"]
        updated = client.put(f"/api/mcp-servers/{key}", json={"name": "Cost server"})
        assert updated.status_code == 200 and updated.json()["execution_mode"] == "foundry"
        assert client.put(f"/api/mcp-servers/{key}", json={"approval_mode": "never"}).status_code == 400
        assert client.post("/api/mcp-servers/test", json={**payload, "bearer_token": "secret"}).status_code == 400
        assert client.post("/api/mcp-servers/", json={"name": "write", **payload, "allowed_tools": ["create_budget"]}).status_code == 400
        factory.assert_not_called()
        monkeypatch.setenv("HARIS_FOUNDRY_MCP_CONNECTIONS", "bad")
        assert client.get("/api/mcp-servers/foundry-connections").status_code == 503


async def test_local_test_keeps_discovery_and_extracts_dictionary_names(monkeypatch):
    from unittest.mock import AsyncMock

    from mcp_handlers import mcp_client

    connection = SimpleNamespace(connect=AsyncMock(return_value=True),
                                 list_tools=AsyncMock(return_value=[{"name": "search"}]),
                                 cleanup=AsyncMock())
    monkeypatch.setattr(mcp_client, "ServerConnection", lambda *args, **kwargs: connection)
    result = await mcp_routes.test_connection(mcp_routes.TestRequest(url="https://local.example/"), user={})
    assert result["tools"] == ["search"] and result["status"] == "discovered"
    assert result["execution_mode"] == "local" and result["test_kind"] == "local_discovery"
    connection.cleanup.assert_awaited_once()


async def test_native_timeout_is_bounded(native_probe, monkeypatch):
    from unittest.mock import AsyncMock

    payload, _, _, factory, _ = native_probe
    monkeypatch.setattr(mcp_foundry_test.asyncio, "to_thread", AsyncMock(side_effect=TimeoutError))
    result = await mcp_routes.test_connection(mcp_routes.TestRequest(**payload, timeout_seconds=1), user={})
    assert result["status"] == "timeout" and not result["connected"]
    factory.assert_not_called()


def test_project_client_reuses_cached_credential_and_client(monkeypatch):
    import azure.ai.projects

    factory = MagicMock()
    credential = MagicMock(return_value=object())
    monkeypatch.setattr(azure.ai.projects, "AIProjectClient", factory)
    monkeypatch.setattr(cached_clients, "_foundry_project_clients", {})
    monkeypatch.setattr(cached_clients, "get_azure_credential", credential)
    endpoint = "https://foundry.example/api/projects/test"
    assert cached_clients.get_foundry_project_client(endpoint) is cached_clients.get_foundry_project_client(endpoint)
    factory.assert_called_once()
    credential.assert_called_once()
