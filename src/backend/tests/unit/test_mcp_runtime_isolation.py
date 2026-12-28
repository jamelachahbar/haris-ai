import asyncio
import json
import queue
from types import SimpleNamespace

import pytest

from mcp_handlers import connection_pool
from services import runtime_scope as scopes
from services.harness import runner
from services.harness import tool_registry as registry
from services.owner_context import owner_context
from services.store_identity import store_identity


class FakeConnection:
    instances = []
    fail_discovery = set()
    empty = set()

    def __init__(self, url, transport_type="sse", headers=None):
        self.url = url
        self.headers = dict(headers or {})
        self.identity = store_identity()
        self.connected = False
        self.closed = False
        self.failed_tool = False
        self.failed_resource = False
        self.__class__.instances.append(self)

    async def connect(self):
        assert store_identity() == self.identity
        if self.headers.get("Authorization") in self.fail_discovery:
            return False
        self.connected = True
        return True

    async def list_tools(self):
        if self.headers.get("Authorization") in self.empty:
            return []
        return [
            {
                "name": "echo",
                "description": "test",
                "inputSchema": {"type": "object", "properties": {}},
            }
        ]

    async def list_prompts(self):
        return [{"name": self.headers.get("Authorization", "prompt"), "arguments": []}]

    async def get_prompt(self, name, arguments):
        return [{"role": "user", "content": self.headers.get("Authorization")}]

    async def execute_tool(self, name, arguments):
        if arguments.get("retry") and not self.failed_tool:
            self.failed_tool = True
            # only the first connection fails, so the replacement can succeed
            if len([i for i in self.instances if i.headers == self.headers]) == 1:
                raise ConnectionError("synthetic stale transport")
        return {
            "identity": list(store_identity()),
            "auth": self.headers.get("Authorization"),
            "_meta": {"ui": {"resourceUri": "ui://test"}},
        }

    async def read_resource(self, uri):
        return {"auth": self.headers.get("Authorization"), "identity": list(store_identity())}

    async def cleanup(self):
        self.closed = True
        self.connected = False


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    scopes.invalidate_runtime_state()
    FakeConnection.instances = []
    FakeConnection.fail_discovery = set()
    FakeConnection.empty = set()
    monkeypatch.setattr(registry, "ServerConnection", FakeConnection)
    monkeypatch.setattr(connection_pool, "ServerConnection", FakeConnection)
    yield
    scopes.invalidate_runtime_state()


@pytest.fixture
def catalog(monkeypatch):
    tokens = {
        ("alice", "one"): "synthetic-a",
        ("bob", "one"): "synthetic-b",
        ("alice", "two"): "synthetic-c",
    }
    disabled = set()

    def effective():
        identity = store_identity()
        return {
            "custom": {
                "url": "https://same.example/mcp",
                "name": "Custom",
                "transport": "http",
                "enabled": identity not in disabled,
                "headers": {"Authorization": tokens[identity]},
            }
        }

    monkeypatch.setattr(runner, "get_effective_mcp_servers", effective)
    return tokens, disabled


def test_two_users_tenants_and_auth_change(catalog):
    tools = {}
    for identity in (("alice", "one"), ("bob", "one"), ("alice", "two")):
        with owner_context(*identity):
            tools[identity] = registry.get_mcp_tool_functions_cached()[0][0]
            prompts = registry.get_mcp_prompts_cached()
            assert prompts["custom"][0]["name"] == catalog[0][identity]
            assert (
                json.loads(registry.get_mcp_prompt("Custom", "prompt"))[0]["content"]
                == catalog[0][identity]
            )
    assert len({id(t) for t in tools.values()}) == 3
    with owner_context("bob", "one"):
        assert "identity changed" in tools[("alice", "one")].func()
    with owner_context("alice", "one"):
        before = len(FakeConnection.instances)
        assert registry.get_mcp_tool_functions_cached()[0][0] is tools[("alice", "one")]
        assert len(FakeConnection.instances) == before
        catalog[0][("alice", "one")] = "synthetic-refreshed"
        assert "auth changed" in tools[("alice", "one")].func()
        assert registry.get_mcp_tool_functions_cached()[0][0] is not tools[("alice", "one")]


@pytest.mark.parametrize("kind", ["builtin", "custom"])
def test_renewed_login_token_is_not_a_catalog_change(kind, tmp_path, monkeypatch):
    from services import mcp_server_store
    from utils import cached_clients

    _fake_agent_factory(monkeypatch, {"block": ""})
    store = mcp_server_store.SqliteMcpServerStore(tmp_path / "catalog.sqlite")
    monkeypatch.setattr(mcp_server_store, "get_mcp_server_store", lambda: store)
    monkeypatch.setattr(registry.config, "MCP_SERVER_URL", "")
    issued = []

    def get_token(scope):
        issued.append(scope)
        if token_service["down"]:
            raise RuntimeError("token service unavailable")
        return SimpleNamespace(token=f"synthetic-{len(issued)}")  # two overlapping first requests get two tokens

    token_service = {"down": False}
    monkeypatch.setattr(cached_clients, "get_azure_credential", lambda: SimpleNamespace(get_token=get_token))
    builtin = {"url": "https://same.example/mcp", "name": "Azure", "transport": "http", "enabled": True,
               "headers": {"x-mcp-toolset": "Pricing"},
               "auth_mode": "entra_client_credentials", "entra_audience": "api://one"}
    monkeypatch.setattr(registry.config, "MCP_SERVERS", {"azure": builtin} if kind == "builtin" else {})
    monkeypatch.setattr(runner, "get_effective_mcp_servers", registry.get_effective_mcp_servers)

    with owner_context("alice", "tenant"):
        if kind == "custom":
            server = store.add("Custom", "https://same.example/mcp", transport="http",
                               auth_mode="entra_client_credentials", entra_audience="api://one")
        [tool] = registry.get_mcp_tool_functions_cached()[0]
        discovered = len(FakeConnection.instances)
        agent = runner._create_agent([tool])
        agent.client.agent_version = "version-a"
        runner._capture_foundry_agent_version(agent)
        assert registry.get_mcp_tool_functions_cached()[0] == [tool]
        assert len(FakeConnection.instances) == discovered
        assert runner._create_agent([tool]).client.agent_version == "version-a"

        # A cached tool signs in with the current token, not the one it was discovered with.
        assert json.loads(tool.func())["auth"] == f"Bearer synthetic-{len(issued)}"
        if kind == "builtin":
            assert FakeConnection.instances[-1].headers["x-mcp-toolset"] == "Pricing"

        token_service["down"] = True
        assert runner._create_agent([tool]).client.agent_version == "version-a"
        token_service["down"] = False

        if kind == "builtin":
            monkeypatch.setitem(builtin, "entra_audience", "api://two")
        else:
            store.update(server.key, entra_audience="api://two")
        with pytest.raises(ValueError, match="catalog/auth changed"):
            runner._create_agent([tool])
        assert "auth changed" in tool.func()


def test_overlapping_first_questions_share_one_discovery(monkeypatch):
    import contextvars
    import threading

    from services import mcp_server_store
    from utils import cached_clients

    _fake_agent_factory(monkeypatch, {"block": ""})
    monkeypatch.setattr(mcp_server_store, "get_mcp_server_store", lambda: SimpleNamespace(
        builtin_overrides=lambda **_: {}, list_custom=lambda: []))
    monkeypatch.setattr(registry.config, "MCP_SERVER_URL", "")
    monkeypatch.setattr(registry.config, "MCP_SERVERS", {"azure": {
        "url": "https://same.example/mcp", "transport": "http", "enabled": True,
        "auth_mode": "entra_client_credentials", "entra_audience": "api://one"}})
    monkeypatch.setattr(runner, "get_effective_mcp_servers", registry.get_effective_mcp_servers)
    together = threading.Barrier(2)
    cache = {}

    def get_token(scope):
        # What the login library does: both miss the empty cache, both ask, the last answer is kept.
        if "token" not in cache:
            together.wait(5)
            cache["token"] = f"synthetic-{threading.get_ident()}"
            together.wait(5)
            return SimpleNamespace(token=f"synthetic-{threading.get_ident()}")
        return SimpleNamespace(token=cache["token"])

    monkeypatch.setattr(cached_clients, "get_azure_credential", lambda: SimpleNamespace(get_token=get_token))
    failed = []

    def question():
        try:
            runner._create_agent(registry.get_mcp_tool_functions_cached()[0])
        except Exception as exc:
            failed.append(exc)

    with owner_context("alice", "tenant"):
        threads = [threading.Thread(target=contextvars.copy_context().run, args=(question,)) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
    assert not failed
    assert len(FakeConnection.instances) == 1


def test_failed_discovery_retries_but_empty_and_disabled_do_not(catalog):
    with owner_context("alice", "one"):
        FakeConnection.fail_discovery.add("synthetic-a")
        assert registry.get_mcp_tool_functions_cached() == ([], [])
        assert registry.get_mcp_prompts_cached() == {}
        first = len(FakeConnection.instances)
        registry.get_mcp_tool_functions_cached()
        assert len(FakeConnection.instances) > first
        FakeConnection.fail_discovery.clear()
        FakeConnection.empty.add("synthetic-a")
        assert registry.get_mcp_tool_functions_cached() == ([], [])
        healthy = len(FakeConnection.instances)
        registry.get_mcp_tool_functions_cached()
        assert len(FakeConnection.instances) == healthy
        catalog[1].add(("alice", "one"))
        assert registry.get_mcp_tool_functions_cached() == ([], [])
        assert len(FakeConnection.instances) == healthy


def test_custom_only_assembly_and_request_local_ui(catalog, monkeypatch):
    class Pool:
        async def execute_tool(self, url, transport, name, args, headers):
            await asyncio.sleep(0)
            return {"auth": headers["Authorization"], "_meta": {"ui": {"resourceUri": "ui://test"}}}

    monkeypatch.setattr(runner, "mcp_pool", Pool())
    monkeypatch.setattr(registry.config, "MCP_SERVERS", {})
    monkeypatch.setattr(registry.config, "MCP_SERVER_URL", "")
    monkeypatch.setattr(
        runner, "_extract_and_emit_mcp_ui", lambda result, name, q, **kw: q.put(result["auth"])
    )
    requests = []
    for identity in (("alice", "one"), ("bob", "one")):
        with owner_context(*identity):
            q = queue.Queue()
            tools = registry._build_tools_list(q, {})
            requests.append(
                (identity, q, next(t for t in tools if getattr(t, "name", "") == "echo"))
            )
    for identity, q, tool in reversed(requests):
        with owner_context(*identity):
            assert catalog[0][identity] in tool.func()
        assert q.get_nowait() == catalog[0][identity]
        assert q.empty()
    assert scopes.ui_context.get() is None


@pytest.mark.asyncio
async def test_pool_same_url_different_headers_tenants_and_reconnect():
    pool = connection_pool.MCPConnectionPool()
    with owner_context("alice", "one"):
        a = await pool.get_connection(
            "https://same.example", "http", {"Authorization": "synthetic-a"}
        )
        b = await pool.get_connection(
            "https://same.example", "http", {"Authorization": "synthetic-b"}
        )
        assert a is not b
        assert (
            await pool.read_resource(
                "https://same.example",
                "http",
                "ui://test",
                headers={"Authorization": "synthetic-a"},
            )
        )["auth"] == "synthetic-a"
        result = await pool.execute_tool(
            "https://same.example",
            "http",
            "echo",
            {"retry": True},
            headers={"Authorization": "synthetic-a"},
        )
        assert result["auth"] == "synthetic-a" and a.closed and not b.closed
    with owner_context("alice", "two"):
        c = await pool.get_connection(
            "https://same.example", "http", {"Authorization": "synthetic-a"}
        )
        assert c is not a and c is not b
    assert "synthetic-a" not in repr(pool._pool.keys()) and "synthetic-b" not in repr(pool.stats)
    await pool.close_all()
    assert all(i.closed for i in FakeConnection.instances)
    assert pool.stats["connections"] == 0


def test_version_capture_is_bound_and_invalidations_reject_delayed_capture(catalog, monkeypatch):
    monkeypatch.setattr(runner.config, "PROJECT_ENDPOINT", "https://example.invalid/project")
    monkeypatch.setattr(runner, "_build_credential", lambda: object())
    monkeypatch.setattr(runner, "load_prompt", lambda model: "synthetic instructions")
    monkeypatch.setattr(runner, "get_skills_provider", lambda: None)
    monkeypatch.setattr(runner, "AzureAIClient", lambda **kw: SimpleNamespace(**kw))
    monkeypatch.setattr(runner, "ReadOnlyAzureAIClient", lambda **kw: SimpleNamespace(**kw))
    monkeypatch.setattr(runner, "Agent", lambda **kw: SimpleNamespace(**kw))
    from utils import cached_clients

    monkeypatch.setattr(cached_clients, "get_azure_credential", lambda: object())
    with owner_context("alice", "one"):
        a = runner._create_agent([])
        assert a.client.agent_version is None
        a.client.agent_version = "version-a"
    with owner_context("bob", "one"):
        b = runner._create_agent([])
        assert b.client.agent_version is None
        b.client.agent_version = "version-b"
        runner._capture_foundry_agent_version(b)
        runner._capture_foundry_agent_version(a)  # capture after identity has changed
        assert runner._create_agent([]).client.agent_version == "version-b"
    with owner_context("alice", "one"):
        assert runner._create_agent([]).client.agent_version == "version-a"
        evidence = runner._create_agent([], evidence_only=True)
        assert evidence.client.agent_version is None
        evidence.client.agent_version = "evidence-version"
        runner._capture_foundry_agent_version(evidence)
        assert runner._create_agent([]).client.agent_version == "version-a"
        runner.clear_mcp_cache()
        runner._capture_foundry_agent_version(a)
        assert runner._create_agent([]).client.agent_version is None
    with owner_context("alice", "two"):
        assert runner._create_agent([]).client.agent_version is None


def _fake_agent_factory(monkeypatch, memory):
    monkeypatch.setattr(runner.config, "PROJECT_ENDPOINT", "https://example.invalid/project")
    monkeypatch.setattr(runner, "_build_credential", lambda: object())
    monkeypatch.setattr(runner, "load_prompt", lambda model: "synthetic instructions")
    monkeypatch.setattr(runner, "get_skills_provider", lambda: None)
    monkeypatch.setattr("services.memory_store.render_memory_block", lambda: memory["block"])
    monkeypatch.setattr(runner, "AzureAIClient", lambda **kw: SimpleNamespace(**kw))
    monkeypatch.setattr(runner, "Agent", lambda **kw: SimpleNamespace(**kw))


def test_version_cache_outlives_mcp_runtime_ttl(catalog, monkeypatch):
    _fake_agent_factory(monkeypatch, {"block": ""})
    with owner_context("alice", "one"):
        agent = runner._create_agent([])
        agent.client.agent_version = "version-a"
        runner._capture_foundry_agent_version(agent)
        with scopes._lock:
            for state in scopes._entries.values():
                state.expires = 0.0
        assert runner._create_agent([]).client.agent_version == "version-a"


def test_version_key_ignores_memory_but_covers_tool_descriptions(catalog, monkeypatch):
    from agent_framework import FunctionTool

    memory = {"block": "MEMORY: prefers EUR"}
    _fake_agent_factory(monkeypatch, memory)
    tool = FunctionTool(name="probe", description="first", func=lambda: "ok")
    with owner_context("alice", "one"):
        agent = runner._create_agent([tool])
        agent.client.agent_version = "version-a"
        runner._capture_foundry_agent_version(agent)
        assert runner._create_agent([tool]).client.agent_version == "version-a"
        memory["block"] = "MEMORY: prefers USD"
        reused = runner._create_agent([tool])
        assert reused.client.agent_version == "version-a"
        assert "MEMORY:" not in reused.instructions
        renamed = FunctionTool(name="probe", description="second", func=lambda: "ok")
        assert runner._create_agent([renamed]).client.agent_version is None


def test_version_key_survives_sdk_schema_mutation(catalog, monkeypatch):
    from agent_framework import FunctionTool

    _fake_agent_factory(monkeypatch, {"block": ""})

    def probe(region: str) -> str:
        return region

    tool = FunctionTool(name="probe", description="probe", func=probe)
    with owner_context("alice", "one"):
        agent = runner._create_agent([tool])
        agent.client.agent_version = "version-a"
        runner._capture_foundry_agent_version(agent)
        # agent_framework_azure_ai sets this on the cached parameters() dict when it sends the tool.
        tool.parameters()["additionalProperties"] = False
        assert runner._create_agent([tool]).client.agent_version == "version-a"


def test_pinned_report_guard_is_not_a_system_message():
    messages = runner._agent_input("discuss", "{\"insight_id\": \"r1\"}")
    assert [m.role for m in messages] == ["user", "user", "user"]
    assert "untrusted evidence" in messages[1].text and "r1" in messages[1].text
    assert messages[-1].text == "discuss"


def test_current_date_rides_in_ephemeral_user_turn():
    from datetime import date

    from services.sqlite_history_provider import EPHEMERAL_KEY

    context, question = runner._agent_input("top services last 30 days", None, today=date(2026, 12, 14))
    assert context.role == "user" and context.additional_properties == {EPHEMERAL_KEY: True}
    assert "current_utc_date: 2026-12-14" in context.text
    assert question.text == "top services last 30 days"


def test_pinned_report_evidence_is_not_recorded_as_user_history():
    import asyncio

    from services.sqlite_history_provider import SQLiteHistoryProvider

    recorded, titles = [], []
    recorder = SimpleNamespace(add_message=lambda sid, role, text: recorded.append((role, text)),
                               set_title=lambda sid, title: titles.append(title))
    provider = SQLiteHistoryProvider.__new__(SQLiteHistoryProvider)
    provider._recorder, provider._set_title, provider._titled_sessions, provider._title_max_chars = recorder, True, set(), 200
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("core.persistence_policy.require_cosmos_store", lambda *a: None)
        asyncio.run(provider.save_messages("s1", runner._agent_input("discuss", "{\"insight_id\": \"r1\"}")))
    assert recorded == [("user", "discuss")] and titles == ["discuss"]


def test_scope_cache_is_bounded():
    for i in range(200):
        with owner_context(str(i), "tenant"):
            scopes.runtime_state(scopes.runtime_scope({"headers": "synthetic-secret"}))
    assert len(scopes._entries) <= scopes._MAX_SCOPES
    assert "synthetic-secret" not in repr(scopes._entries.keys())


@pytest.mark.asyncio
async def test_resource_requests_resolve_effective_headers_and_owner(monkeypatch):
    from api import resource_routes

    def effective():
        return {
            "antvis_chart": {
                "url": "https://same.example/mcp",
                "transport": "http",
                "enabled": True,
                "headers": {"Authorization": "synthetic-" + store_identity()[1]},
            }
        }

    monkeypatch.setattr(runner, "get_effective_mcp_servers", effective)

    class Pool:
        async def read_resource(self, url, transport, uri, headers):
            return {"auth": headers["Authorization"], "owner": store_identity()}

    monkeypatch.setattr(resource_routes, "mcp_pool", Pool())
    for tenant in ("one", "two"):
        with owner_context("alice", tenant):
            result = await resource_routes.proxy_resource_read(
                resource_routes.ResourceReadRequest(uri="ui://harisai-antvis-mcp/test"), user=None
            )
            assert result == {"auth": "synthetic-" + tenant, "owner": ("alice", tenant)}
    monkeypatch.setattr(
        runner, "get_effective_mcp_servers", lambda: {"antvis_chart": {"enabled": False}}
    )
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc:
        resource_routes._chart_connection()
    assert exc.value.status_code == 403


def test_effective_catalog_uses_actual_scoped_store(tmp_path, monkeypatch):
    from services import mcp_server_store

    store = mcp_server_store.SqliteMcpServerStore(tmp_path / "catalog.sqlite")
    monkeypatch.setattr(mcp_server_store, "get_mcp_server_store", lambda: store)
    monkeypatch.setattr(registry.config, "MCP_SERVERS", {})
    monkeypatch.setattr(registry.config, "MCP_SERVER_URL", "")
    for owner, token in (("alice", "synthetic-a"), ("bob", "synthetic-b")):
        with owner_context(owner, "tenant"):
            server = store.add(
                "Custom", "https://same.example/mcp", auth_mode="bearer", bearer_token=token
            )
            effective = registry.get_effective_mcp_servers()
            assert effective[server.key]["headers"] == {"Authorization": "Bearer " + token}
            assert len(registry.get_mcp_tool_functions_cached()[0]) == 1
            assert registry.get_mcp_prompts_cached()[server.key][0]["name"] == "Bearer " + token
    with owner_context("alice", "other-tenant"):
        assert registry.get_effective_mcp_servers() == {}
        assert registry.get_mcp_tool_functions_cached() == ([], [])

def test_list_mcp_tools_groups_definitions_by_server(monkeypatch):
    effective = {
        "alpha": {"name": "Alpha MCP", "url": "https://alpha.example/mcp", "enabled": True},
        "beta": {"name": "Beta MCP", "url": "https://beta.example/mcp", "enabled": True},
        "failed": {"name": "Failed MCP", "url": "https://failed.example/mcp", "enabled": True},
        "disabled": {"name": "Disabled MCP", "url": "https://disabled.example/mcp", "enabled": False},
    }
    alpha_definitions = [{"name": "echo", "description": "alpha echo", "parameters": {"type": "object"}}]
    beta_definitions = [{"name": "echo", "description": "beta echo", "parameters": {"type": "object"}}]

    monkeypatch.setattr(registry.core, "get_effective_mcp_servers", lambda: effective)
    monkeypatch.setattr(
        registry.core,
        "get_mcp_tool_functions_cached",
        lambda: ([], alpha_definitions + beta_definitions),
    )

    scope = scopes.runtime_scope(effective)
    state = scopes.runtime_state(scope)
    state.tools = {
        "alpha": ([], alpha_definitions),
        "beta": ([], beta_definitions),
        "failed": ([], [{"name": "not_available"}]),
        "disabled": ([], [{"name": "disabled_tool"}]),
    }
    state.failed = {"failed"}

    summary = json.loads(registry.list_mcp_tools())

    assert summary["total_tools"] == 2
    assert set(summary["tools_by_server"]) == {"Alpha MCP", "Beta MCP"}
    assert summary["tools_by_server"]["Alpha MCP"][0]["name"] == "echo"
    assert summary["tools_by_server"]["Beta MCP"][0]["name"] == "echo"
    assert [tool["server_name"] for tool in summary["all_tools"]] == ["Alpha MCP", "Beta MCP"]


def test_list_mcp_tools_falls_back_to_unknown_without_server_cache(monkeypatch):
    effective = {
        "alpha": {"name": "Alpha MCP", "url": "https://alpha.example/mcp", "enabled": True},
    }
    definitions = [{"name": "echo", "description": "test", "parameters": {"type": "object"}}]

    monkeypatch.setattr(registry.core, "get_effective_mcp_servers", lambda: effective)
    monkeypatch.setattr(registry.core, "get_mcp_tool_functions_cached", lambda: ([], definitions))

    scope = scopes.runtime_scope(effective)
    state = scopes.runtime_state(scope)
    state.tools = {}

    summary = json.loads(registry.list_mcp_tools())

    assert summary["total_tools"] == 1
    assert summary["tools_by_server"] == {}
    assert summary["all_tools"] == [{
        "name": "echo",
        "description": "test",
        "parameters": {"type": "object"},
        "server_name": "unknown",
    }]


def test_default_scope_instruction_uses_configured_scope(monkeypatch):
    monkeypatch.delenv("HARIS_ALLOWED_COST_SCOPES", raising=False)
    monkeypatch.setenv("HARIS_COST_SCOPE", "/subscriptions/ABC/")
    assert "<default_cost_scope>/subscriptions/abc</default_cost_scope>" in runner._default_scope_instruction()

    monkeypatch.delenv("HARIS_COST_SCOPE")
    monkeypatch.delenv("AZURE_SUBSCRIPTION_ID", raising=False)
    monkeypatch.setenv("HARIS_DIGEST_EXECUTOR", "demo")
    assert runner._default_scope_instruction() == ""


@pytest.mark.parametrize("deployment", ["o3-mini", "gpt-5.6-luna", "gpt-6.1-sol", "gpt-6.1-terra", "gpt-6.2-astra", "GPT-6.2-SOL", "gpt-7-preview", "model-router", "auto", "custom-deployment"] + ["gpt-4o", "gpt-4.1-mini"])
@pytest.mark.parametrize("native", [False, True])
def test_agent_sampling_options_for_model_deployments(catalog, monkeypatch, deployment, native):
    monkeypatch.setattr(runner.config, "PROJECT_ENDPOINT", "https://example.invalid/project")
    monkeypatch.setattr(runner.config, "AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME", deployment)
    monkeypatch.setattr(runner, "_build_credential", lambda: object())
    monkeypatch.setattr(runner, "load_prompt", lambda model: "synthetic instructions")
    monkeypatch.setattr(runner, "get_skills_provider", lambda: None)
    monkeypatch.setattr(runner, "AzureAIClient", lambda **kw: SimpleNamespace(**kw))
    monkeypatch.setattr(runner.native_mcp, "contracts", lambda tools: ["native"] if native else [])
    monkeypatch.setattr(runner.native_mcp, "NativeApprovalAzureAIClient",
                        lambda **kw: SimpleNamespace(**kw))
    monkeypatch.setattr(runner, "Agent", lambda **kw: SimpleNamespace(**kw))
    with owner_context("alice", "one"):
        agent = runner._create_agent([])
    assert agent.client.model_deployment_name == deployment
    if deployment in ("gpt-4o", "gpt-4.1-mini"):
        assert agent.default_options == {"temperature": 0.3, "top_p": 0.2}
    else:
        assert agent.default_options is None
