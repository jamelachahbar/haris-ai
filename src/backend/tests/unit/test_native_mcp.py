import json
from types import SimpleNamespace

import pytest
from agent_framework import Content
from unittest.mock import Mock

from services.harness import native_mcp


@pytest.fixture(autouse=True)
def native_environment(monkeypatch):
    from core import config

    monkeypatch.setattr(config, "ENTRA_TENANT_ID", "")
    monkeypatch.delenv("HARIS_MCP_EXECUTION", raising=False)
    monkeypatch.delenv("HARIS_FOUNDRY_MCP_SERVERS", raising=False)
    monkeypatch.setattr(config, "MCP_SERVERS", {
        "microsoft_learn": {"url": "https://learn.microsoft.com/api/mcp", "enabled": True},
    })


@pytest.fixture
def project_readback(monkeypatch):
    from core import config
    from utils import cached_clients

    project = Mock()
    project.connections.get.return_value = SimpleNamespace(target="https://example.test/mcp")
    monkeypatch.setattr(config, "PROJECT_ENDPOINT", "https://foundry.example/api/projects/test")
    monkeypatch.setattr(cached_clients, "get_foundry_project_client", Mock(return_value=project))
    return project


def test_native_mcp_public_learn_by_default(monkeypatch):
    from core import config

    monkeypatch.setattr(config, "MCP_SERVERS", {
        "microsoft_learn": {"url": "https://learn.microsoft.com/api/mcp"},
    })
    assert native_mcp.configured_servers() == {"microsoft_learn": {
        "connection_id": None,
        "allowed_tools": [
            "microsoft_docs_search", "microsoft_docs_fetch", "microsoft_code_sample_search",
        ],
    }}


@pytest.mark.parametrize("target", ["https://example.test/mcp", "https://EXAMPLE.test/mcp"])
def test_connection_target_readback_is_bounded(monkeypatch, target):
    from unittest.mock import Mock
    from core import config
    from services.mcp_native_policy import validate_connection_target
    from utils import cached_clients

    project = Mock()
    project.connections.get.return_value = SimpleNamespace(target=target)
    monkeypatch.setattr(config, "PROJECT_ENDPOINT", "https://foundry.example/api/projects/test")
    monkeypatch.setattr(cached_clients, "get_foundry_project_client", lambda endpoint: project)
    assert validate_connection_target("conn", "https://example.test/mcp") is project
    project.connections.get.assert_called_once_with(
        "conn", include_credentials=False, connection_timeout=5, read_timeout=10, retry_total=0,
    )


@pytest.mark.parametrize("target", [None, "https://other.test/mcp", "https://example.test/mcp/", "https://example.test/mcp?secret=value"])
def test_connection_target_readback_fails_closed(monkeypatch, target):
    from unittest.mock import Mock
    from core import config
    from services.mcp_native_policy import NativeConnectionError, validate_connection_target
    from utils import cached_clients

    project = Mock()
    project.connections.get.return_value = {"target": target}
    monkeypatch.setattr(config, "PROJECT_ENDPOINT", "https://foundry.example/api/projects/test")
    monkeypatch.setattr(cached_clients, "get_foundry_project_client", lambda endpoint: project)
    with pytest.raises(NativeConnectionError, match="Foundry connection target") as error:
        validate_connection_target("conn", "https://example.test/mcp")
    assert "secret" not in str(error.value)


@pytest.mark.parametrize("value", [None, "{}", "bad", json.dumps({
    "microsoft_learn": {"connection_id": "conn", "allowed_tools": ["search"]},
})])
def test_local_rollback_precedes_native_json(monkeypatch, value):
    monkeypatch.setenv("HARIS_MCP_EXECUTION", "local")
    if value is not None:
        monkeypatch.setenv("HARIS_FOUNDRY_MCP_SERVERS", value)
    assert native_mcp.configured_servers() == {}


@pytest.mark.parametrize("mode", ["", "remote", "native"])
def test_invalid_execution_mode_rejected(monkeypatch, mode):
    monkeypatch.setenv("HARIS_MCP_EXECUTION", mode)
    with pytest.raises(ValueError, match="HARIS_MCP_EXECUTION"):
        native_mcp.configured_servers()


def test_explicit_empty_selection_and_removal_restore_public_default(monkeypatch):
    monkeypatch.setenv("HARIS_MCP_EXECUTION", "foundry")
    monkeypatch.setenv("HARIS_FOUNDRY_MCP_SERVERS", "{}")
    assert native_mcp.configured_servers() == {}
    monkeypatch.delenv("HARIS_FOUNDRY_MCP_SERVERS")
    assert set(native_mcp.configured_servers()) == {"microsoft_learn"}
    monkeypatch.setenv("HARIS_FOUNDRY_MCP_SERVERS", " \n ")
    assert set(native_mcp.configured_servers()) == {"microsoft_learn"}


@pytest.mark.parametrize("extra", [
    {"url": "https://learn.microsoft.com/api/mcp/"},
    {"url": "https://learn.microsoft.com/api/mcp?query=test"},
    {"url": "http://learn.microsoft.com/api/mcp"},
    {"url": "https://other.example/mcp"},
    {"headers": {"Authorization": "synthetic"}},
    {"toolbox": True},
    {"auth_mode": "obo"},
    {"auth_mode": "entra_client_credentials"},
    {"auth_mode": ""},
])
def test_default_does_not_migrate_changed_learn_configuration(monkeypatch, extra):
    from core import config

    monkeypatch.setattr(config, "MCP_SERVERS", {
        "microsoft_learn": {"url": "https://learn.microsoft.com/api/mcp", **extra},
    })
    assert native_mcp.configured_servers() == {}


@pytest.mark.parametrize("auth_mode", [None, "none"])
def test_public_default_accepts_only_no_auth_and_empty_headers(monkeypatch, auth_mode):
    from core import config

    monkeypatch.setattr(config, "MCP_SERVERS", {
        "microsoft_learn": {
            "url": "https://learn.microsoft.com/api/mcp", "headers": {}, "auth_mode": auth_mode,
        },
        "other": {"url": "https://learn.microsoft.com/api/mcp"},
    })
    assert set(native_mcp.configured_servers()) == {"microsoft_learn"}


def test_absent_learn_is_not_injected(monkeypatch):
    from core import config

    monkeypatch.setattr(config, "MCP_SERVERS", {
        "other": {"url": "https://learn.microsoft.com/api/mcp"},
    })
    assert native_mcp.configured_servers() == {}


def test_toolbox_routed_learn_is_not_injected(monkeypatch):
    from core import config

    monkeypatch.setattr(config, "PROJECT_ENDPOINT", "https://foundry.example/api/projects/test")
    routed = config.apply_toolbox_routing(
        config.MCP_SERVERS,
        "https://foundry.example/api/projects/test/toolboxes/docs/mcp?api-version=2025-05-15-preview",
        {"microsoft_learn"},
    )
    monkeypatch.setattr(config, "MCP_SERVERS", routed)
    assert "microsoft_learn" not in routed
    assert routed["foundry_toolbox"]["toolbox"] is True
    assert native_mcp.configured_servers() == {}


def test_public_native_sdk_serialization_has_no_connection_or_headers():
    from core import config

    server = {**config.MCP_SERVERS["microsoft_learn"],
              "native_mcp": native_mcp.configured_servers()["microsoft_learn"]}
    native_mcp.validate_server(server)
    tool = native_mcp.make_tool("microsoft_learn", server)
    assert tool.as_dict() == {
        "type": "mcp",
        "server_label": "microsoft_learn",
        "server_url": "https://learn.microsoft.com/api/mcp",
        "allowed_tools": [
            "microsoft_docs_search", "microsoft_docs_fetch", "microsoft_code_sample_search",
        ],
        "require_approval": "never",
    }


def test_long_native_key_uses_stable_wire_label_without_changing_tool_or_approval():
    from services.harness.sse import ToolActivityTracker

    key = "native_" + "a" * 64
    server = {
        "url": "https://example.test/mcp",
        "native_mcp": {"connection_id": "arm", "allowed_tools": ["query_costs"]},
    }
    tool = native_mcp.make_tool(key, server)
    wire = tool.as_dict()
    label = wire["server_label"]
    assert len(f"{label}___query_costs") <= 64
    assert label != key
    assert wire["project_connection_id"] == "arm"
    assert wire["allowed_tools"] == ["query_costs"]
    assert wire["require_approval"] == "always"
    assert native_mcp.make_tool(key, server).as_dict() == wire
    assert native_mcp.make_tool(key[:-1] + "b", server).as_dict()["server_label"] != label

    tracker = ToolActivityTracker([tool])
    tracker.start("call-1", f"{label}___query_costs", {})
    assert tracker.state["call-1"]["last"]["tool_name"] == f"{key}___query_costs"


def test_native_wire_label_rejects_unrepresentable_tool_name():
    key = "native_" + "a" * 64
    server = {
        "url": "https://example.test/mcp",
        "native_mcp": {"connection_id": "arm", "allowed_tools": ["x" * 31]},
    }
    wire = native_mcp.make_tool(key, server).as_dict()
    assert len(wire["server_label"]) + 13 + len(wire["allowed_tools"][0]) == 64
    server["native_mcp"]["allowed_tools"] = ["x" * 32]
    with pytest.raises(ValueError, match="tool name is too long"):
        native_mcp.make_tool(key, server)
    native_mcp.check_tool_names(["x" * 31])
    with pytest.raises(ValueError, match="tool name is too long"):
        native_mcp.check_tool_names(["x" * 32])


def test_registry_rejects_conflicting_native_wire_labels(monkeypatch):
    from services import runtime_scope
    from services.harness import runner, tool_registry

    key = "native_" + "a" * 64
    server = {
        "url": "https://example.test/mcp",
        "enabled": True,
        "native_mcp": {"connection_id": None, "allowed_tools": ["query_costs"]},
    }
    label = native_mcp.make_tool(key, server).as_dict()["server_label"]
    monkeypatch.setattr(runner, "get_effective_mcp_servers", lambda: {key: server, label: server})
    runtime_scope.invalidate_runtime_state()
    try:
        with pytest.raises(ValueError, match="same model label"):
            tool_registry.get_mcp_tool_functions_cached()
    finally:
        runtime_scope.invalidate_runtime_state()


def test_legacy_replay_length_error_explains_how_to_continue():
    wrapped = RuntimeError("Service failed")
    wrapped.__cause__ = ValueError(
        "Invalid 'messages[4].tool_calls[0].function.name': string too long. "
        "Expected a string with maximum length 64, but got a string with length 95 instead."
    )
    assert "Start a new chat" in native_mcp.replay_name_error(wrapped)
    assert native_mcp.replay_name_error(ValueError("Invalid tool name")) is None


@pytest.mark.parametrize("enabled", [True, False])
def test_default_registry_selection_honors_owner_and_skips_local_discovery(monkeypatch, enabled):
    from services import mcp_server_store, runtime_scope
    from services.harness import runner, tool_registry
    from utils import cached_clients

    def builtin_overrides(*, strict):
        assert strict is True
        return {"microsoft_learn": enabled}

    monkeypatch.setattr(mcp_server_store, "get_mcp_server_store", lambda: SimpleNamespace(
        builtin_overrides=builtin_overrides, list_custom=lambda: [],
    ))

    def unexpected_local(*args, **kwargs):
        pytest.fail("Default native Learn must not use backend credentials or local discovery")

    monkeypatch.setattr(tool_registry, "_builtin_server_headers", unexpected_local)
    monkeypatch.setattr(cached_clients, "get_foundry_project_client", unexpected_local)
    monkeypatch.setattr(runner, "get_mcp_tool_functions_from_server", unexpected_local)
    effective = tool_registry.get_effective_mcp_servers()
    assert set(effective) == {"microsoft_learn"}
    assert effective["microsoft_learn"]["enabled"] is enabled
    assert effective["microsoft_learn"]["headers"] is None
    assert effective["microsoft_learn"]["supports_prompts"] is False
    monkeypatch.setattr(runner, "get_effective_mcp_servers", lambda: effective)
    runtime_scope.invalidate_runtime_state()
    try:
        tools, definitions = tool_registry.get_mcp_tool_functions_cached()
        assert len(tools) == len(definitions) == int(enabled)
        if enabled:
            assert tools[0].as_dict()["require_approval"] == "never"
    finally:
        runtime_scope.invalidate_runtime_state()


def test_default_registry_fails_closed_when_owner_store_unavailable(monkeypatch):
    from services import mcp_server_store
    from services.harness import tool_registry

    def unavailable_store():
        raise RuntimeError("unavailable")

    monkeypatch.setattr(mcp_server_store, "get_mcp_server_store", unavailable_store)
    assert tool_registry.get_effective_mcp_servers()["microsoft_learn"]["enabled"] is False


@pytest.mark.parametrize("value", ["bad", "[]", '{"learn": {}}', '{"learn": {"connection_id": "conn", "allowed_tools": []}}'])
def test_invalid_native_mcp_settings_rejected(monkeypatch, value):
    monkeypatch.setenv("HARIS_FOUNDRY_MCP_SERVERS", value)
    with pytest.raises(ValueError):
        native_mcp.configured_servers()


def test_native_tool_has_connection_allowlist_and_required_approval(monkeypatch):
    settings = {"learn": {"connection_id": "learn-connection", "allowed_tools": ["search"]}}
    monkeypatch.setenv("HARIS_FOUNDRY_MCP_SERVERS", json.dumps(settings))
    server = {"url": "https://example.test/mcp", "native_mcp": native_mcp.configured_servers()["learn"]}
    native_mcp.validate_server(server)
    tool = native_mcp.make_tool("learn", server)
    contract = native_mcp.tool_contract(tool)
    assert contract["type"] == "mcp"
    assert contract["server_label"] == "learn"
    assert contract["project_connection_id"] == "learn-connection"
    assert contract["allowed_tools"] == ["search"]
    assert contract["require_approval"] == "always"
    assert "headers" not in contract
    assert native_mcp.contracts([lambda: None, tool]) == [contract]


@pytest.mark.parametrize("extra", [
    {"url": "http://example.test/mcp"},
    {"url": "https://secret@example.test/mcp"},
    {"toolbox": True},
    {"headers": {"x-mcp-toolset": "CostManagement"}},
    {"auth_mode": "obo"},
])
def test_native_mcp_rejects_unsafe_server_configuration(extra):
    with pytest.raises(ValueError):
        native_mcp.validate_server({"url": "https://example.test/mcp", **extra})


def test_native_discovery_skips_local_wrappers_and_keeps_other_servers(monkeypatch, project_readback):
    from services import runtime_scope
    from services.harness import runner, tool_registry

    native = {
        "url": "https://example.test/mcp", "enabled": True,
        "native_mcp": {"connection_id": "conn", "allowed_tools": ["search"]},
    }
    effective = {"learn": native, "local": {"url": "https://local.test/mcp", "enabled": True}}
    monkeypatch.setattr(runner, "get_effective_mcp_servers", lambda: effective)
    calls = []

    def discover(url, **kwargs):
        calls.append(url)
        return ["local-wrapper"], [{"name": "local-tool"}]

    monkeypatch.setattr(runner, "get_mcp_tool_functions_from_server", discover)
    runtime_scope.invalidate_runtime_state()
    try:
        tools, definitions = tool_registry.get_mcp_tool_functions_cached()
        assert calls == ["https://local.test/mcp"]
        assert len(tools) == 2 and tools[1] == "local-wrapper"
        assert native_mcp.tool_contract(tools[0])["require_approval"] == "always"
        assert "_haris_runtime_scope" not in native_mcp.tool_contract(tools[0])
        assert definitions[0]["type"] == "mcp"
        assert tool_registry.get_mcp_tool_functions_cached()[0][0] is tools[0]
        assert project_readback.connections.get.call_count == 2
        assert len(calls) == 1
    finally:
        runtime_scope.invalidate_runtime_state()


def test_native_call_and_result_use_existing_function_event_contract():
    call = Content.from_mcp_server_tool_call(
        call_id="mcp-1", tool_name="search", server_name="learn", arguments='{"query":"test"}',
    )
    result = Content.from_mcp_server_tool_result(
        call_id="mcp-1", output=[], raw_representation=SimpleNamespace(output='{"answer":"found"}', error=None),
    )
    normalized_call = native_mcp.tool_content(call)
    normalized_result = native_mcp.tool_content(result)
    assert normalized_call.type == "function_call"
    assert normalized_call.name == "learn___search"
    assert normalized_call.call_id == normalized_result.call_id == "mcp-1"
    assert normalized_result.type == "function_result"
    assert normalized_result.result == {"answer": "found"}
    assert normalized_result.exception is None
    text = Content.from_text("unchanged")
    assert native_mcp.tool_content(text) is text


def test_native_error_does_not_expose_raw_details():
    result = Content.from_mcp_server_tool_result(
        call_id="mcp-1", output=[], raw_representation={"error": {"message": "private upstream details"}},
    )
    normalized = native_mcp.tool_content(result)
    assert str(normalized.exception) == "Remote MCP execution failed"


@pytest.mark.parametrize("approved", [True, False])
def test_native_approval_continuation_preserves_human_decision(monkeypatch, approved):
    from services.harness import approvals

    tool = native_mcp.make_tool("learn", {
        "url": "https://example.test/mcp",
        "native_mcp": {"connection_id": "conn", "allowed_tools": ["search"]},
    })
    request = Content.from_function_approval_request(
        "approval-native", Content.from_function_call(
            "approval-native", "search", arguments='{"query":"test"}',
            additional_properties={"server_label": "learn"},
        ),
    )
    responses = []

    class Agent:
        client = SimpleNamespace(close=self_closing)

        def run(self, message, **kwargs):
            responses.append(message.contents[0])

            async def stream():
                contents = []
                if approved:
                    contents = [
                        Content.from_mcp_server_tool_call(call_id="mcp-1", tool_name="search", server_name="learn"),
                        Content.from_mcp_server_tool_result(
                            call_id="mcp-1", output=[],
                            raw_representation=SimpleNamespace(status="completed", output="", error=None),
                        ),
                    ]
                yield SimpleNamespace(contents=contents, user_input_requests=None, text="Finished.")
            return stream()

    session_id = "native-approval-test"
    monkeypatch.setitem(approvals._sessions, session_id, SimpleNamespace(service_session_id=None))
    monkeypatch.setitem(approvals.session_pending_approvals, session_id, {
        "requests": [request], "native_mcp_contracts": native_mcp.contracts([tool]),
    })
    monkeypatch.setattr(approvals.core, "_build_tools_list", lambda *_: [tool])
    monkeypatch.setattr(approvals.core, "_create_agent", lambda _: Agent())
    monkeypatch.setattr(approvals.core, "_capture_foundry_agent_version", lambda _: None)
    monkeypatch.setattr(approvals, "build_follow_up_suggestions", lambda **_: [])
    events = "".join(approvals.stream_approval_response(session_id, approved, [request.id]))
    assert responses[0].id == "approval-native"
    assert responses[0].approved is approved
    assert responses[0].function_call.additional_properties["server_label"] == "learn"
    assert "Finished." in events
    assert ("learn___search completed" in events) is approved


async def self_closing():
    return None


def test_custom_native_policy_fails_closed(monkeypatch):
    from services.mcp_native_policy import ARM_MCP_URL, validate_custom

    server = {"url": ARM_MCP_URL, "execution_mode": "foundry",
              "project_connection_id": "arm", "allowed_tools": ["cost_query"],
              "headers": {"x-mcp-toolset": "CostManagement"}, "approval_mode": "always"}
    monkeypatch.delenv("HARIS_FOUNDRY_MCP_CONNECTIONS", raising=False)
    with pytest.raises(ValueError, match="administrator-approved"):
        validate_custom(server)
    monkeypatch.setenv("HARIS_FOUNDRY_MCP_CONNECTIONS", json.dumps({"arm": {"url": ARM_MCP_URL}}))
    assert validate_custom(server)["project_connection_id"] == "arm"
    for fields in (
        {"allowed_tools": ["*"]}, {"allowed_tools": ["create_budget"]},
        {"headers": {"Authorization": "secret"}}, {"approval_mode": "never"},
        {"auth_mode": "entra_client_credentials"}, {"bearer_token": "secret"},
        {"url": ARM_MCP_URL + "?query=1"}, {"url": "https://mcp.management.azure.com:443/"},
        {"project_connection_id": "unapproved"},
    ):
        with pytest.raises(ValueError):
            validate_custom({**server, **fields})


def test_custom_native_registry_serializes_header_and_never_uses_local(monkeypatch, tmp_path, project_readback):
    from services import mcp_server_store, runtime_scope
    from services.harness import runner, tool_registry

    url = "https://mcp.management.azure.com/"
    project_readback.connections.get.return_value = {"target": url}
    monkeypatch.setenv("HARIS_FOUNDRY_MCP_CONNECTIONS", json.dumps({"arm": {"url": url}}))
    store = mcp_server_store.SqliteMcpServerStore(tmp_path / "native.sqlite")
    server = store.add("ARM", url, execution_mode="foundry", project_connection_id="arm",
                       allowed_tools=["cost_query"], headers={"x-mcp-toolset": "CostManagement"})
    monkeypatch.setattr(mcp_server_store, "get_mcp_server_store", lambda: store)
    monkeypatch.setattr(tool_registry.config, "MCP_SERVERS", {})
    monkeypatch.setattr(tool_registry.config, "MCP_SERVER_URL", "")
    monkeypatch.setattr(runner, "get_effective_mcp_servers", tool_registry.get_effective_mcp_servers)

    def forbidden(*args, **kwargs):
        pytest.fail("Native custom entry must never use local auth/discovery")

    monkeypatch.setattr(runner, "get_mcp_tool_functions_from_server", forbidden)
    monkeypatch.setattr(mcp_server_store, "entra_auth_headers", forbidden)
    runtime_scope.invalidate_runtime_state()
    try:
        tools, definitions = tool_registry.get_mcp_tool_functions_cached()
        assert len(tools) == len(definitions) == 1
        serialized = tools[0].as_dict()
        assert serialized["project_connection_id"] == "arm"
        assert serialized["headers"] == {"x-mcp-toolset": "CostManagement"}
        assert serialized["require_approval"] == "always"
        assert tool_registry.get_mcp_tool_functions_cached()[0][0] is tools[0]
        first_scope = runtime_scope.runtime_scope(tool_registry.get_effective_mcp_servers())
        first_contracts = native_mcp.contracts(tools)
        monkeypatch.setenv("HARIS_FOUNDRY_MCP_CONNECTIONS", json.dumps({
            "arm": {"url": url, "allowed_tools": ["cost_query"]},
        }))
        assert runtime_scope.runtime_scope(tool_registry.get_effective_mcp_servers()) != first_scope
        assert native_mcp.contracts(tool_registry.get_mcp_tool_functions_cached()[0]) != first_contracts
        monkeypatch.setenv("HARIS_MCP_EXECUTION", "local")
        readbacks = project_readback.connections.get.call_count
        assert server.key not in tool_registry.get_effective_mcp_servers()
        assert tool_registry.get_mcp_tool_functions_cached() == ([], [])
        assert project_readback.connections.get.call_count == readbacks
        monkeypatch.delenv("HARIS_MCP_EXECUTION")
        monkeypatch.setenv("HARIS_FOUNDRY_MCP_CONNECTIONS", "{}")
        with pytest.raises(ValueError, match="administrator policy changed"):
            tool_registry.get_mcp_tool_functions_cached()
    finally:
        runtime_scope.invalidate_runtime_state()


def test_effective_native_server_honors_owner_override_without_backend_credentials(monkeypatch):
    from services import mcp_server_store
    from services.harness import tool_registry

    monkeypatch.setenv("HARIS_FOUNDRY_MCP_SERVERS", json.dumps({
        "learn": {"connection_id": "conn", "allowed_tools": ["search"]},
    }))
    monkeypatch.setattr(tool_registry.config, "MCP_SERVERS", {
        "learn": {"url": "https://example.test/mcp", "enabled": True},
    })
    overrides = {}
    monkeypatch.setattr(mcp_server_store, "get_mcp_server_store", lambda: SimpleNamespace(
        builtin_overrides=lambda **_: overrides, list_custom=lambda: [],
    ))

    def unexpected_credentials(*_):
        pytest.fail("Native MCP must not mint or forward backend credentials")

    monkeypatch.setattr(tool_registry, "_builtin_server_headers", unexpected_credentials)
    effective = tool_registry.get_effective_mcp_servers()["learn"]
    assert effective["enabled"] is True
    assert effective["headers"] is None
    assert effective["supports_prompts"] is False
    overrides["learn"] = False
    assert tool_registry.get_effective_mcp_servers()["learn"]["enabled"] is False

    def unavailable_store():
        raise RuntimeError("unavailable")

    monkeypatch.setattr(mcp_server_store, "get_mcp_server_store", unavailable_store)
    assert tool_registry.get_effective_mcp_servers()["learn"]["enabled"] is False


def test_changed_native_connection_blocks_pending_approval(monkeypatch):
    from services.harness import approvals

    tool = native_mcp.make_tool("learn", {
        "url": "https://example.test/mcp",
        "native_mcp": {"connection_id": "old-conn", "allowed_tools": ["search"]},
    })
    snapshot = native_mcp.contracts([tool])
    tool["project_connection_id"] = "new-conn"
    session_id = "native-config-change"
    monkeypatch.setitem(approvals._sessions, session_id, SimpleNamespace(service_session_id=None))
    monkeypatch.setitem(approvals.session_pending_approvals, session_id, {
        "requests": [SimpleNamespace(id="policy")], "native_mcp_contracts": snapshot,
    })
    monkeypatch.setattr(approvals.core, "_build_tools_list", lambda *_: [tool])

    def unexpected_agent(_):
        pytest.fail("Changed native configuration must not resume execution")

    monkeypatch.setattr(approvals.core, "_create_agent", unexpected_agent)
    events = "".join(approvals.stream_approval_response(session_id, True, ["policy"]))
    assert "Native MCP configuration changed" in events


def test_native_tool_agent_fingerprint_changes_with_allowlist(monkeypatch):
    from services import runtime_scope
    from services.harness import runner
    from utils import cached_clients

    monkeypatch.setattr(runner.config, "PROJECT_ENDPOINT", "https://foundry.example/api/projects/test")
    monkeypatch.setattr(runner, "get_effective_mcp_servers", lambda: {})
    monkeypatch.setattr(runner, "_build_credential", lambda: object())
    monkeypatch.setattr(runner, "load_prompt", lambda _: "base")
    monkeypatch.setattr(runner, "get_skills_provider", lambda: None)
    monkeypatch.setattr(runner, "AzureAIClient", lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(runner, "Agent", lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(cached_clients, "get_azure_credential", lambda: object())
    tool = native_mcp.make_tool("learn", {
        "url": "https://example.test/mcp",
        "native_mcp": {"connection_id": "conn", "allowed_tools": ["search"]},
    })
    runtime_scope.invalidate_runtime_state()
    try:
        first = runner._create_agent([tool])
        same = runner._create_agent([tool])
        assert first.tools == [tool]
        assert first._haris_runtime_binding == same._haris_runtime_binding
        tool["allowed_tools"] = ["fetch"]
        changed = runner._create_agent([tool])
        assert first._haris_runtime_binding[1] != changed._haris_runtime_binding[1]
    finally:
        runtime_scope.invalidate_runtime_state()


@pytest.mark.parametrize("policy", ["{}", "bad", "[]", '{"arm": {}}',
                                    '{"arm":{"url":"https://mcp.management.azure.com/","allowed_tools":[]}}'])
def test_native_policy_revocation_blocks_pending_approval(monkeypatch, tmp_path, policy, project_readback):
    from services import mcp_server_store, runtime_scope
    from services.harness import approvals, runner, tool_registry

    url = "https://mcp.management.azure.com/"
    project_readback.connections.get.return_value = {"target": url}
    monkeypatch.setenv("HARIS_FOUNDRY_MCP_CONNECTIONS", json.dumps({"arm": {"url": url}}))
    store = mcp_server_store.SqliteMcpServerStore(tmp_path / "native.sqlite")
    store.add("ARM", url, execution_mode="foundry", project_connection_id="arm", allowed_tools=["cost_query"])
    monkeypatch.setattr(mcp_server_store, "get_mcp_server_store", lambda: store)
    monkeypatch.setattr(config := tool_registry.config, "MCP_SERVERS", {})
    monkeypatch.setattr(config, "MCP_SERVER_URL", "")
    monkeypatch.setattr(runner, "get_effective_mcp_servers", tool_registry.get_effective_mcp_servers)
    runtime_scope.invalidate_runtime_state()
    try:
        snapshot = native_mcp.contracts(tool_registry.get_mcp_tool_functions_cached()[0])
        assert snapshot
        session_id = "native-policy-revoked"
        monkeypatch.setitem(approvals._sessions, session_id, SimpleNamespace(service_session_id=None))
        monkeypatch.setitem(approvals.session_pending_approvals, session_id, {
            "requests": [SimpleNamespace(id="policy")], "native_mcp_contracts": snapshot,
        })
        monkeypatch.setenv("HARIS_FOUNDRY_MCP_CONNECTIONS", policy)
        monkeypatch.setattr(approvals.core, "_build_tools_list", lambda *_: tool_registry.get_mcp_tool_functions_cached()[0])

        def forbidden(*args):
            pytest.fail("Revoked native connection must not resume approval")

        monkeypatch.setattr(approvals.core, "_create_agent", forbidden)
        assert "administrator policy changed" in "".join(approvals.stream_approval_response(session_id, True, ["policy"]))
    finally:
        runtime_scope.invalidate_runtime_state()
