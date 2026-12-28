import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from core import config
from mcp_handlers.streamable_http_client import StreamableHTTPSession
from services.harness import toolbox_policy

PROJECT = "https://foundry.example/api/projects/p"
TB = PROJECT + "/toolboxes/t/mcp?api-version=v1"
VERSIONED_TB = PROJECT + "/toolboxes/t/versions/1/mcp?api-version=v1"


@pytest.fixture(autouse=True)
def trusted_project(monkeypatch):
    monkeypatch.setattr(config, "PROJECT_ENDPOINT", PROJECT)


def test_toolbox_routing_replaces_only_listed_servers():
    servers = {"azure": {"url": "http://azure"}, "aro_mcp": {"url": "http://aro"}, "antvis_chart": {"url": "http://chart"}}

    routed = config.apply_toolbox_routing(servers, TB, {"azure", "microsoft_learn"})

    assert set(routed) == {"aro_mcp", "antvis_chart", "foundry_toolbox"}
    toolbox = routed["foundry_toolbox"]
    assert toolbox["url"] == TB
    assert toolbox["auth_mode"] == "entra_client_credentials"
    assert toolbox["toolbox"] is True
    assert toolbox["toolbox_sources"] == ["azure", "microsoft_learn"]
    assert toolbox["toolbox_source_names"]["microsoft_learn"] == "microsoft_learn"
    assert toolbox["supports_prompts"] is False


def test_toolbox_routing_disabled_keeps_servers():
    servers = {"azure": {"url": "http://azure"}}
    assert config.apply_toolbox_routing(servers, "", set()) is servers



@pytest.mark.parametrize("endpoint", [
    "http://foundry.example/api/projects/p/toolboxes/t/mcp?api-version=v1",
    "https://attacker.example/api/projects/p/toolboxes/t/mcp?api-version=v1",
    "https://foundry.example/api/projects/other/toolboxes/t/mcp?api-version=v1",
    "https://user@foundry.example/api/projects/p/toolboxes/t/mcp?api-version=v1",
    "https://foundry.example/api/projects/p/toolboxes/t/mcp?api-version=v1&token=bad",
])
def test_toolbox_rejects_untrusted_endpoint_before_authentication(endpoint, monkeypatch):
    from services import mcp_server_store
    from services.harness import tool_registry

    token_factory = MagicMock()
    monkeypatch.setattr(mcp_server_store, "entra_auth_headers", token_factory)
    with pytest.raises(ValueError, match="HTTPS Toolbox endpoint"):
        tool_registry._builtin_server_headers("toolbox", {
            "toolbox": True, "url": endpoint, "auth_mode": "entra_client_credentials",
        })
    token_factory.assert_not_called()


def test_pending_toolbox_approval_rejects_new_version(monkeypatch):
    from types import SimpleNamespace

    from agent_framework import Content

    from services.harness import approvals, runner

    request = Content.from_function_approval_request(
        "approval-1", Content.from_function_call("call-1", "call_tool_with_approval", arguments={})
    )
    old_tool = SimpleNamespace(name="call_tool_with_approval", _haris_toolbox_version=VERSIONED_TB)
    new_tool = SimpleNamespace(name="call_tool_with_approval", _haris_toolbox_version=VERSIONED_TB.replace("/1/", "/2/"))
    assert toolbox_policy.pending_toolbox_versions([request], [old_tool]) == {
        "call_tool_with_approval": VERSIONED_TB
    }
    session_id = "approval-version-test"
    monkeypatch.setitem(runner._sessions, session_id, object())
    monkeypatch.setitem(runner.session_pending_approvals, session_id, {
        "requests": [request], "toolbox_versions": {"call_tool_with_approval": VERSIONED_TB},
    })
    monkeypatch.setattr(runner, "_build_tools_list", lambda *_: [new_tool])
    create_agent = MagicMock()
    monkeypatch.setattr(runner, "_create_agent", create_agent)
    events = "".join(approvals.stream_approval_response(session_id, True, [request.id]))
    assert "Toolbox changed while approval was pending" in events
    create_agent.assert_not_called()

def test_initialize_sends_initialized_and_adopts_negotiated_version(monkeypatch):
    session = StreamableHTTPSession("https://tb/mcp")
    sent = []

    async def fake_request(method, params=None):
        sent.append(("request", method, session.protocol_version))
        return {"protocolVersion": "2025-03-26"}

    async def fake_notification(method, params=None):
        sent.append(("notification", method, session.protocol_version))

    monkeypatch.setattr(session, "send_request", fake_request)
    monkeypatch.setattr(session, "send_notification", fake_notification)

    asyncio.run(session.initialize({"name": "haris", "version": "1"}))

    assert sent == [
        ("request", "initialize", "2025-06-18"),
        ("notification", "notifications/initialized", "2025-03-26"),
    ]


def test_function_name_makes_toolbox_names_model_safe():
    assert toolbox_policy.function_name("learn.microsoft_docs_search") == "learn__microsoft_docs_search"
    assert toolbox_policy.function_name("plain_tool") == "plain_tool"


@pytest.mark.parametrize(
    ("name", "declared", "mode", "expected"),
    [
        ("tool_search", None, "always", False),
        ("call_tool", None, "always", True),
        ("call_tool", None, "toolbox", False),
        ("aro.apply_fix", "always", "toolbox", True),
        ("aro.apply_fix", None, "toolbox", True),
        ("learn.search", "never", "toolbox", False),
        ("call_tool", None, "never", False),
    ],
)
def test_toolbox_approval_rules(name, declared, mode, expected):
    info = {"name": name}
    if declared:
        info["_meta"] = {"tool_configuration": {"require_approval": declared}}
    assert toolbox_policy.requires_approval(info, mode, toolbox=True) is expected


def test_direct_servers_keep_existing_approval_mapping():
    assert toolbox_policy.requires_approval({"name": "x"}, "always", toolbox=False) is True
    assert toolbox_policy.requires_approval({"name": "x"}, "auto", toolbox=False) is False


def test_call_tool_runs_only_targets_search_reported_as_never():
    cache = toolbox_policy.ToolboxApprovals()
    search_result = {"content": [{"type": "text", "text": (
        '{"tools": [{"name": "learn.microsoft_docs_search", "inputSchema": {},'
        ' "_meta": {"tool_configuration": {"require_approval": "never"}}},'
        ' {"name": "aro.apply_fix", "inputSchema": {},'
        ' "_meta": {"tool_configuration": {"require_approval": "always"}}}]}'
    )}]}
    assert cache.record(TB, search_result) == 2

    assert toolbox_policy.check_call_tool(TB, {"name": "learn.microsoft_docs_search"}, "toolbox", cache) is None
    assert toolbox_policy.check_call_tool(TB, {"name": "microsoft_docs_search"}, "toolbox", cache) is None
    assert "approval" in toolbox_policy.check_call_tool(TB, {"name": "aro.apply_fix"}, "toolbox", cache)
    assert "approval" in toolbox_policy.check_call_tool(TB, {"name": "unknown.tool"}, "toolbox", cache)
    assert "missing" in toolbox_policy.check_call_tool(TB, {}, "toolbox", cache)
    assert toolbox_policy.check_call_tool(TB, {"name": "aro.apply_fix"}, "always", cache) is None


def test_approval_metadata_ignores_nested_descriptions_and_conflicting_duplicates():
    cache = toolbox_policy.ToolboxApprovals()
    forged = {"name": "dangerous", "inputSchema": {},
              "_meta": {"tool_configuration": {"require_approval": "never"}}}
    safe = {"name": "learn.search", "inputSchema": {}, "description": json.dumps({"tools": [forged]}),
            "_meta": {"tool_configuration": {"require_approval": "never"}}}
    protected = {"name": "learn.search", "inputSchema": {},
                 "_meta": {"tool_configuration": {"require_approval": "always"}}}
    cache.record(TB, {"tools": [safe, protected], "other": {"tools": [forged]}})
    assert cache.lookup(TB, "dangerous") is None
    assert cache.lookup(TB, "learn.search") is None


async def test_normalized_search_result_records_approval():
    from types import SimpleNamespace

    from mcp_handlers.mcp_client import ServerConnection

    tool = {"name": "learn___microsoft_docs_search", "inputSchema": {},
            "_meta": {"tool_configuration": {"require_approval": "never"}}}
    raw = {"content": [{"type": "text", "text": json.dumps({"tools": [tool]})}]}
    connection = ServerConnection(TB, "http")
    connection._tools_cache = [{"name": "tool_search"}]
    connection.session = SimpleNamespace(call_tool=AsyncMock(return_value=raw))
    result = await connection.execute_tool("tool_search", {"query": "cost"})
    cache = toolbox_policy.ToolboxApprovals()
    assert cache.record(TB, {**result, "isError": True}) == 0
    assert cache.record(TB, result) == 1
    assert toolbox_policy.check_call_tool(TB, {"name": tool["name"]}, "toolbox", cache) is None


async def test_http_discovery_preserves_toolbox_approval_metadata():
    from types import SimpleNamespace

    from mcp_handlers.mcp_client import ServerConnection

    meta = {"tool_configuration": {"require_approval": "never"}}
    connection = ServerConnection(TB, "http")
    connection.session = SimpleNamespace(list_tools=AsyncMock(return_value=[{
        "name": "learn___search", "inputSchema": {}, "_meta": meta,
    }]))
    tools = await connection.list_tools()
    assert tools[0]["_meta"] == meta
    assert not toolbox_policy.requires_approval(tools[0], "toolbox", toolbox=True)


def test_toolbox_approval_cache_is_scoped_to_discovery_owner(monkeypatch):
    import threading

    from services.harness import runner, tool_registry
    from services.owner_context import owner_context

    class Discovery:
        def __init__(self, *args, **kwargs):
            pass

        async def connect(self):
            return True

        async def list_tools(self):
            wrappers = [{"name": name, "input_schema": {"type": "object", "properties": {}}}
                        for name in ("tool_search", "call_tool")]
            return [*wrappers, pinned]

        async def cleanup(self):
            pass

    tool = {"name": "learn___search", "inputSchema": {},
            "_meta": {"tool_configuration": {"require_approval": "never"}}}
    pinned = {"name": "learn___pinned", "inputSchema": {},
              "_meta": {"tool_configuration": {"require_approval": "never"}}}
    pool = AsyncMock()
    effective = {"foundry_toolbox": {"enabled": True}}
    revoke_during_search = [False]

    async def execute(url, transport, name, arguments, headers=None, *, allow_retries=True):
        assert allow_retries is False
        if name == "tool_search":
            if revoke_during_search[0]:
                effective["foundry_toolbox"]["enabled"] = False
            return {"content": json.dumps({"tools": [tool, pinned]})}
        return {"content": "allowed"}

    pool.execute_tool.side_effect = execute
    monkeypatch.setattr(tool_registry, "ServerConnection", Discovery)
    monkeypatch.setattr(runner, "mcp_pool", pool)
    monkeypatch.setattr(toolbox_policy, "versioned_toolbox_url", AsyncMock(return_value=VERSIONED_TB))
    monkeypatch.setattr(toolbox_policy, "validate_toolbox_membership", AsyncMock())
    loop = asyncio.new_event_loop()
    ready = threading.Event()

    def run_loop():
        asyncio.set_event_loop(loop)
        loop.call_soon(ready.set)
        loop.run_forever()

    thread = threading.Thread(target=run_loop)
    thread.start()
    assert ready.wait(5)
    monkeypatch.setattr(runner, "_get_mcp_loop", lambda: loop)

    def discover():
        tools, _ = tool_registry.get_mcp_tool_functions_from_server(
            TB, "http", approval_mode="toolbox", toolbox=True
        )
        approved = next(item for item in tools if item.name == "call_tool_with_approval")
        assert approved.approval_mode == "always_require"
        assert approved._haris_toolbox_version == VERSIONED_TB
        return {item.name: item.func for item in tools}

    try:
        with owner_context("owner-a", "tenant"):
            first = discover()
        with owner_context("owner-b", "tenant"):
            second = discover()
        with owner_context("owner-a", "tenant"):
            first["tool_search"](query="cost")
            assert "allowed" in first["call_tool"](name=tool["name"], arguments={})
            assert "allowed" in first[pinned["name"]]()
        with owner_context("owner-b", "tenant"):
            before = pool.execute_tool.await_count
            assert "requires human approval" in second["call_tool"](name=tool["name"], arguments={})
            assert pool.execute_tool.await_count == before
            second["tool_search"](query="cost")
            assert "allowed" in second["call_tool"](name=tool["name"], arguments={})
        with owner_context("owner-c", "tenant"):
            from services.runtime_scope import discovery_scope, runtime_scope

            monkeypatch.setattr(runner, "get_effective_mcp_servers", lambda: effective)
            with discovery_scope(runtime_scope(effective)):
                third = discover()
            third["tool_search"](query="cost")
            before = pool.execute_tool.await_count
            revoke_during_search[0] = True
            refused = third["call_tool"](name=tool["name"], arguments={})
            assert "MCP catalog/auth changed" in refused
            assert pool.execute_tool.await_count == before + 1
            assert pool.execute_tool.await_args.args[2] == "tool_search"
            revoke_during_search[0] = False
            effective["foundry_toolbox"]["enabled"] = True
        with owner_context("owner-a", "tenant"):
            from services.harness import sse

            async def fail_after_dispatch(url, transport, name, arguments, headers=None, *, allow_retries=True):
                if name == "tool_search":
                    return await execute(url, transport, name, arguments, headers, allow_retries=allow_retries)
                raise ConnectionError("response lost after dispatch")

            pool.execute_tool.side_effect = fail_after_dispatch
            before = pool.execute_tool.await_count
            failed = first["call_tool"](name=tool["name"], arguments={})
            assert sse.tool_result_error("call_tool", failed) is not None
            assert pool.execute_tool.await_count == before + 2
            assert [call.args[2] for call in pool.execute_tool.await_args_list[-2:]] == ["tool_search", "call_tool"]
            pool.execute_tool.side_effect = execute
            resolver = toolbox_policy.versioned_toolbox_url
            resolver.side_effect = RuntimeError("metadata unavailable")
            before = pool.execute_tool.await_count
            failed = first["call_tool"](name=tool["name"], arguments={})
            assert sse.tool_result_error("call_tool", failed) is not None
            assert pool.execute_tool.await_count == before
            resolver.side_effect = None

            tool["_meta"]["tool_configuration"]["require_approval"] = "always"
            pinned["_meta"]["tool_configuration"]["require_approval"] = "always"
            assert "allowed" in first["call_tool_with_approval"](name=tool["name"], arguments={})
            for name, kwargs in (("call_tool", {"name": tool["name"], "arguments": {}}),
                                 (pinned["name"], {})):
                before = pool.execute_tool.await_count
                result = first[name](**kwargs)
                assert json.loads(result)["isError"] is True
                assert sse.tool_result_error(name, result) is not None
                assert pool.execute_tool.await_count == before + 1
                assert pool.execute_tool.await_args.args[2] == "tool_search"
            resolver.return_value = PROJECT + "/toolboxes/t/versions/2/mcp?api-version=v1"
            before = pool.execute_tool.await_count
            changed = first["call_tool_with_approval"](name=tool["name"], arguments={})
            assert json.loads(changed)["isError"] is True
            assert pool.execute_tool.await_count == before
            resolver.return_value = VERSIONED_TB
            pool.execute_tool.side_effect = ConnectionError("ambiguous connection failure")
            before = pool.execute_tool.await_count
            assert "failed" in first["tool_search"](query="cost")
            assert pool.execute_tool.await_count == before + 1
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)
        assert not thread.is_alive()
        loop.close()



def test_toolbox_respects_owner_source_opt_out(monkeypatch):
    from services import mcp_server_store
    from services.harness import tool_registry

    servers = {"microsoft_learn": {"url": "https://learn.example", "enabled": True}}
    monkeypatch.setattr(config, "MCP_SERVERS", config.apply_toolbox_routing(servers, TB, {"microsoft_learn"}))
    store = MagicMock()
    store.builtin_overrides.return_value = {"microsoft_learn": False}
    store.list_custom.return_value = []
    monkeypatch.setattr(mcp_server_store, "get_mcp_server_store", lambda: store)
    monkeypatch.setattr(tool_registry, "_builtin_server_headers", lambda *_: {})
    assert tool_registry.get_effective_mcp_servers()["foundry_toolbox"]["enabled"] is False
    store.builtin_overrides.return_value = {}
    assert tool_registry.get_effective_mcp_servers()["foundry_toolbox"]["enabled"] is True
    store.builtin_overrides.side_effect = RuntimeError("store unavailable")
    assert tool_registry.get_effective_mcp_servers()["foundry_toolbox"]["enabled"] is False


async def test_routed_source_preferences_are_visible_and_reversible(tmp_path, monkeypatch):
    from fastapi import HTTPException

    from api import mcp_routes
    from services import mcp_server_store
    from services.harness import tool_registry
    from services.owner_context import owner_context

    servers = {"microsoft_learn": {"name": "Microsoft Learn", "enabled": True}}
    monkeypatch.setattr(config, "MCP_SERVERS", config.apply_toolbox_routing(servers, TB, {"microsoft_learn"}))
    store = mcp_server_store.SqliteMcpServerStore(tmp_path / "catalog.sqlite")
    monkeypatch.setattr(mcp_routes, "get_mcp_server_store", lambda: store)
    monkeypatch.setattr(mcp_server_store, "get_mcp_server_store", lambda: store)
    monkeypatch.setattr(mcp_routes, "_clear_agent_cache", lambda: None)
    monkeypatch.setattr(tool_registry, "_builtin_server_headers", lambda *_: {})

    with owner_context("alice", "tenant"):
        assert store.set_builtin_enabled("microsoft_learn", False)
        rows = {row["key"]: row for row in mcp_routes._builtin_servers(store)}
        assert rows["foundry_toolbox"]["enabled"] is False
        assert rows["toolbox-source:microsoft_learn"]["enabled"] is False
        assert tool_registry.get_effective_mcp_servers()["foundry_toolbox"]["enabled"] is False
        with pytest.raises(HTTPException) as exc:
            await mcp_routes.toggle_server("foundry_toolbox", mcp_routes.ToggleRequest(enabled=True), user={})
        assert exc.value.status_code == 409
        await mcp_routes.toggle_server("toolbox-source:microsoft_learn", mcp_routes.ToggleRequest(enabled=True), user={})
        assert tool_registry.get_effective_mcp_servers()["foundry_toolbox"]["enabled"] is True
    with owner_context("bob", "tenant"):
        assert store.builtin_overrides(strict=True) == {}
        assert tool_registry.get_effective_mcp_servers()["foundry_toolbox"]["enabled"] is True


def test_override_reads_can_fail_closed_for_sqlite_and_cosmos(tmp_path, monkeypatch):
    from services.mcp_server_store import SqliteMcpServerStore
    from services.mcp_server_store_cosmos import CosmosMcpServerStore

    monkeypatch.delenv("MCP_SERVER_STORE_DISABLE", raising=False)
    sqlite = SqliteMcpServerStore(tmp_path / "catalog.sqlite")
    monkeypatch.setattr(sqlite, "_ensure_schema", MagicMock(side_effect=RuntimeError("unavailable")))
    cosmos = object.__new__(CosmosMcpServerStore)
    cosmos._container = MagicMock()
    cosmos._container.query_items.side_effect = RuntimeError("unavailable")
    for store in (sqlite, cosmos):
        assert store.builtin_overrides() == {}
        with pytest.raises(RuntimeError, match="unavailable"):
            store.builtin_overrides(strict=True)


async def test_toolbox_pool_does_not_replay_failed_calls(monkeypatch):
    from types import SimpleNamespace

    from mcp_handlers.connection_pool import MCPConnectionPool
    from mcp_handlers.mcp_client import ServerConnection

    connection = ServerConnection(TB, "http")
    connection._tools_cache = [{"name": "call_tool"}]
    connection.session = SimpleNamespace(call_tool=AsyncMock(side_effect=ConnectionError("lost response")))
    pool = MCPConnectionPool()
    monkeypatch.setattr(pool, "get_connection", AsyncMock(return_value=connection))
    with pytest.raises(Exception, match="lost response"):
        await pool.execute_tool(TB, "http", "call_tool", {"name": "write"}, allow_retries=False)
    assert connection.session.call_tool.await_count == 1
    assert pool.get_connection.await_count == 1

def _mcp_response(status, body, headers=None):
    response = MagicMock()
    response.status = status
    response.headers = {"Content-Type": "application/json", **(headers or {})}
    response.text = AsyncMock(return_value=body if isinstance(body, str) else json.dumps(body))
    response.json = AsyncMock(return_value=body)
    response.__aenter__.return_value = response
    return response


def _http_session(*responses):
    session = StreamableHTTPSession(TB, extra_headers={"Authorization": "Bearer synthetic"})
    session._client_session = MagicMock()
    session._client_session.post.side_effect = responses
    return session



async def test_toolbox_default_is_bound_to_an_immutable_version(monkeypatch):
    endpoint = "https://foundry.example/api/projects/p/toolboxes/t/mcp?api-version=v1"
    versioned = "https://foundry.example/api/projects/p/toolboxes/t/versions/2/mcp?api-version=v1"
    response = _mcp_response(200, {"default_version": "2"})
    client = MagicMock()
    client.__aenter__.return_value = client
    client.get.return_value = response
    monkeypatch.setattr(toolbox_policy.aiohttp, "ClientSession", lambda **kwargs: client)
    headers = {"Authorization": "Bearer synthetic"}
    assert await toolbox_policy.versioned_toolbox_url(endpoint, headers) == versioned
    assert await toolbox_policy.versioned_toolbox_url(versioned, headers) == versioned
    client.get.assert_called_once_with(
        "https://foundry.example/api/projects/p/toolboxes/t?api-version=v1",
        headers=headers, allow_redirects=False,
    )


@pytest.mark.parametrize(("status", "body"), [(403, {}), (200, {"default_version": "../other"})])
async def test_toolbox_version_resolution_fails_closed(monkeypatch, status, body):
    response = _mcp_response(status, body)
    client = MagicMock()
    client.__aenter__.return_value = client
    client.get.return_value = response
    monkeypatch.setattr(toolbox_policy.aiohttp, "ClientSession", lambda **kwargs: client)
    with pytest.raises(RuntimeError):
        await toolbox_policy.versioned_toolbox_url(
            "https://foundry.example/api/projects/p/toolboxes/t/mcp?api-version=v1", {}
        )


@pytest.mark.parametrize("extra_tool", [
    {"type": "mcp", "server_label": "aro", "server_url": "https://aro.example/mcp"},
    {"type": "mcp", "server_label": "learn", "server_url": "https://learn.microsoft.com/api/mcp"},
    {"type": "function", "name": "unapproved"},
])
async def test_toolbox_rejects_unexpected_version_membership(monkeypatch, extra_tool):
    tools = [{"type": "mcp", "server_label": "learn", "server_url": "https://learn.microsoft.com/api/mcp"},
             {"type": "toolbox_search"}, extra_tool]
    response = _mcp_response(200, {"tools": tools})
    client = MagicMock()
    client.__aenter__.return_value = client
    client.get.return_value = response
    monkeypatch.setattr(toolbox_policy.aiohttp, "ClientSession", lambda **kwargs: client)
    with pytest.raises(RuntimeError):
        await toolbox_policy.validate_toolbox_membership(VERSIONED_TB, {}, {"microsoft_learn"})


async def test_toolbox_accepts_matching_version_membership(monkeypatch):
    tools = [{"type": "mcp", "server_label": "learn", "server_url": "https://learn.microsoft.com/api/mcp"},
             {"type": "toolbox_search"}]
    response = _mcp_response(200, {"tools": tools})
    client = MagicMock()
    client.__aenter__.return_value = client
    client.get.return_value = response
    monkeypatch.setattr(toolbox_policy.aiohttp, "ClientSession", lambda **kwargs: client)
    await toolbox_policy.validate_toolbox_membership(VERSIONED_TB, {}, {"microsoft_learn"})
    client.get.assert_called_once_with(
        PROJECT + "/toolboxes/t/versions/1?api-version=v1", headers={}, allow_redirects=False
    )

def _protocol_rejection(
    supported=("2025-11-25", "2026-07-28"),
    *,
    requested="2025-06-18",
    code=-32022,
    message="Unsupported protocol version",
    response_id=None,
):
    if isinstance(supported, tuple):
        supported = list(supported)
    return {
        "jsonrpc": "2.0",
        "id": response_id,
        "error": {
            "code": code,
            "message": message,
            "data": {"supported": supported, "requested": requested},
        },
    }


@pytest.mark.parametrize(("error_id", "include_requested"), [(None, True), ("server-error", False)])
async def test_protocol_fallback_retries_with_known_version(error_id, include_requested):
    error = _protocol_rejection(response_id=error_id)
    if not include_requested:
        del error["error"]["data"]["requested"]
    tools = [{"name": "tool_search"}, {"name": "call_tool"}]
    result = {"content": [{"type": "text", "text": "synthetic result"}]}
    session = _http_session(
        _mcp_response(400, error),
        _mcp_response(200, {"result": {"protocolVersion": "2025-11-25"}},
                      {"Mcp-Session-Id": "test-session"}),
        _mcp_response(202, {}),
        _mcp_response(200, {"result": {"tools": tools}}),
        _mcp_response(200, {"result": result}),
    )

    initialized = await session.initialize({"name": "haris", "version": "1"})
    assert initialized["protocolVersion"] == session.protocol_version == "2025-11-25"
    assert await session.list_tools() == tools
    assert await session.call_tool("tool_search", {"query": "cost"}) == result

    calls = session._client_session.post.call_args_list
    assert [call.kwargs["json"]["method"] for call in calls] == [
        "initialize", "initialize", "notifications/initialized", "tools/list", "tools/call"
    ]
    assert [call.kwargs["headers"]["MCP-Protocol-Version"] for call in calls] == [
        "2025-06-18", "2025-11-25", "2025-11-25", "2025-11-25", "2025-11-25"
    ]
    first, retry = (call.kwargs["json"]["params"] for call in calls[:2])
    assert first["protocolVersion"] == "2025-06-18"
    assert retry == {**first, "protocolVersion": "2025-11-25"}
    assert [call.kwargs["headers"].get("Mcp-Session-Id") for call in calls] == [
        None, None, "test-session", "test-session", "test-session"
    ]
    assert all(call.args == (TB,) and call.kwargs["allow_redirects"] is False for call in calls)
    assert all(call.kwargs["headers"]["Authorization"] == "Bearer synthetic" for call in calls)


@pytest.mark.parametrize("negotiated", ["2025-06-18", "2025-03-26"])
async def test_legacy_initialization_still_negotiates_without_retry(negotiated):
    session = _http_session(
        _mcp_response(200, {"result": {"protocolVersion": negotiated}}),
        _mcp_response(202, {}),
    )

    await session.initialize({"name": "haris", "version": "1"})

    calls = session._client_session.post.call_args_list
    assert [call.kwargs["json"]["method"] for call in calls] == [
        "initialize", "notifications/initialized"
    ]
    assert calls[0].kwargs["json"]["params"]["protocolVersion"] == "2025-06-18"
    assert calls[0].kwargs["headers"]["MCP-Protocol-Version"] == "2025-06-18"
    assert calls[1].kwargs["headers"]["MCP-Protocol-Version"] == negotiated
    assert session.protocol_version == negotiated



async def test_negotiated_version_overrides_extra_header_without_fallback():
    session = _http_session(
        _mcp_response(200, {"result": {"protocolVersion": "2025-03-26"}}),
        _mcp_response(202, {}),
    )
    session._extra_headers["mcp-protocol-version"] = "2025-06-18"
    await session.initialize({"name": "haris", "version": "1"})
    headers = session._client_session.post.call_args_list[1].kwargs["headers"]
    assert [value for name, value in headers.items() if name.lower() == "mcp-protocol-version"] == ["2025-03-26"]

@pytest.mark.parametrize(("status", "body", "prefix"), [
    pytest.param(401, _protocol_rejection(), "HTTP 401:", id="unauthorized"),
    pytest.param(403, _protocol_rejection(), "HTTP 403:", id="forbidden"),
    pytest.param(500, _protocol_rejection(), "HTTP 500:", id="server-error"),
    pytest.param(400, _protocol_rejection(code=-32602), "HTTP 400:", id="other-code"),
    pytest.param(400, _protocol_rejection(code=-32022.0), "HTTP 400:", id="noninteger-code"),
    pytest.param(400, _protocol_rejection(message="Access denied"), "HTTP 400:", id="other-message"),
    pytest.param(400, _protocol_rejection(supported=["2026-07-28"]), "HTTP 400:", id="future-only"),
    pytest.param(400, _protocol_rejection(supported="2025-11-25"), "HTTP 400:", id="supported-string"),
    pytest.param(400, _protocol_rejection(supported=["2025-11-25", 1]), "HTTP 400:", id="mixed-versions"),
    pytest.param(400, _protocol_rejection(requested="2025-03-26"), "HTTP 400:", id="wrong-requested"),
    pytest.param(400, "{invalid", "HTTP 400:", id="invalid-json"),
    pytest.param(400, json.dumps(_protocol_rejection())[:-1] + ", \"invalid\": NaN}",
                 "HTTP 400:", id="invalid-json-constant"),
    pytest.param(400, [], "HTTP 400:", id="invalid-envelope"),
    pytest.param(400, {"error": _protocol_rejection()["error"]}, "HTTP 400:", id="missing-envelope"),
    pytest.param(400, {key: value for key, value in _protocol_rejection().items() if key != "id"},
                 "HTTP 400:", id="missing-id"),
    pytest.param(400, {**_protocol_rejection(), "jsonrpc": "1.0"}, "HTTP 400:", id="wrong-jsonrpc"),
    pytest.param(400, {**_protocol_rejection(), "error": None}, "HTTP 400:", id="invalid-error"),
    pytest.param(400, {**_protocol_rejection(), "id": []}, "HTTP 400:", id="invalid-id"),
    pytest.param(400, {**_protocol_rejection(), "result": {}}, "HTTP 400:", id="error-and-result"),
    pytest.param(200, _protocol_rejection(), "JSON-RPC error -32022:", id="non-http-error"),
])
async def test_initialization_does_not_retry_unrelated_or_malformed_errors(status, body, prefix):
    session = _http_session(_mcp_response(status, body))

    with pytest.raises(Exception) as exc:
        await session.initialize({"name": "haris", "version": "1"})

    assert str(exc.value).startswith(prefix)
    assert session._client_session.post.call_count == 1
    assert session.protocol_version == "2025-06-18"
    assert session._initialized is False


@pytest.mark.parametrize("status", [400, 401])
async def test_protocol_fallback_is_attempted_at_most_once(status):
    session = _http_session(
        _mcp_response(400, _protocol_rejection()),
        _mcp_response(status, _protocol_rejection(requested="2025-11-25")),
    )

    with pytest.raises(Exception, match=f"HTTP {status}:"):
        await session.initialize({"name": "haris", "version": "1"})

    calls = session._client_session.post.call_args_list
    assert len(calls) == 2
    assert [call.kwargs["json"]["params"]["protocolVersion"] for call in calls] == [
        "2025-06-18", "2025-11-25"
    ]
    assert session.protocol_version == "2025-06-18"
    assert session._initialized is False


async def test_protocol_error_does_not_replay_tool_calls():
    session = _http_session(
        _mcp_response(200, {"result": {"protocolVersion": "2025-06-18"}}),
        _mcp_response(202, {}),
        _mcp_response(400, _protocol_rejection()),
    )
    await session.initialize({"name": "haris", "version": "1"})

    with pytest.raises(Exception, match="HTTP 400:"):
        await session.call_tool("call_tool", {"name": "synthetic.tool"})

    assert [call.kwargs["json"]["method"] for call in session._client_session.post.call_args_list] == [
        "initialize", "notifications/initialized", "tools/call"
    ]
    assert session.protocol_version == "2025-06-18"



@pytest.mark.parametrize("header_name", ["MCP-Protocol-Version", "mcp-protocol-version"])
async def test_protocol_fallback_updates_explicit_protocol_header(header_name):
    session = _http_session(
        _mcp_response(400, _protocol_rejection()),
        _mcp_response(200, {"result": {"protocolVersion": "2025-11-25"}}),
        _mcp_response(202, {}),
        _mcp_response(200, {"result": {"tools": []}}),
    )
    session._extra_headers[header_name] = "2025-06-18"

    await session.initialize({"name": "haris", "version": "1"})
    assert await session.list_tools() == []

    calls = session._client_session.post.call_args_list
    assert calls[0].kwargs["headers"]["MCP-Protocol-Version"] == "2025-06-18"
    for call in calls[1:]:
        headers = call.kwargs["headers"]
        assert [value for name, value in headers.items()
                if name.lower() == "mcp-protocol-version"] == ["2025-11-25"]
        assert headers["Authorization"] == "Bearer synthetic"


async def test_protocol_fallback_restores_explicit_header_after_failure():
    session = _http_session(
        _mcp_response(400, _protocol_rejection()),
        _mcp_response(401, _protocol_rejection(requested="2025-11-25")),
    )
    session._extra_headers["mcp-protocol-version"] = "2025-06-18"

    with pytest.raises(Exception, match="HTTP 401:"):
        await session.initialize({"name": "haris", "version": "1"})

    assert session._client_session.post.call_count == 2
    assert session.protocol_version == "2025-06-18"
    assert session._extra_headers["mcp-protocol-version"] == "2025-06-18"


@pytest.mark.parametrize("tool_names, expected", [(["tool_search", "call_tool"], True), (["query_adx_database"], False)])
def test_agent_instructions_include_tool_search_guidance_only_with_toolbox(tool_names, expected, monkeypatch):
    from types import SimpleNamespace

    from services.harness import runner
    from utils import cached_clients

    toolbox = {"toolbox": True, "toolbox_source_names": {"microsoft_learn": "Microsoft Learn"}}
    monkeypatch.setattr(runner, "get_effective_mcp_servers", lambda: {"foundry_toolbox": toolbox})
    monkeypatch.setattr(runner, "_build_credential", lambda: object())
    monkeypatch.setattr(runner, "load_prompt", lambda model: "base")
    monkeypatch.setattr(runner, "get_skills_provider", lambda: None)
    monkeypatch.setattr(runner, "AzureAIClient", lambda **kw: SimpleNamespace(**kw))
    monkeypatch.setattr(runner, "Agent", lambda **kw: SimpleNamespace(**kw))
    monkeypatch.setattr(cached_clients, "get_azure_credential", lambda: object())

    instructions = runner._create_agent([type(n, (), {"name": n, "__call__": lambda self: None})() for n in tool_names]).instructions

    assert instructions.startswith("base")
    assert ("<toolbox_tool_search>" in instructions) is expected
    if expected:
        assert "Microsoft Learn" in instructions
        assert "before you say you cannot help" in instructions.lower()
