"""Offline regressions exercising discovered MCP FunctionTool wrappers."""

import asyncio
import concurrent.futures
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from mcp_handlers.mcp_client import _rewrite_chart_url
from services.harness import runner, sse
from services.harness import tool_registry as registry
from services.owner_context import owner_context


def test_chart_url_rewrite_only_rewrites_internal_chart_paths():
    chart_id = "12345678-1234-1234-1234-123456789abc.png"
    assert _rewrite_chart_url(f"http://charts.internal:1122/charts/{chart_id}") == f"/api/charts/{chart_id}"
    assert _rewrite_chart_url("https://untrusted.example/chart.png") == "https://untrusted.example/chart.png"


@pytest.fixture
def wrapped_tool(monkeypatch, request):
    tool_name, async_discovery = request.param

    class Discovery:
        def __init__(self, *args, **kwargs):
            self.headers = kwargs["headers"]

        async def connect(self):
            return True

        async def list_tools(self):
            return [{"name": tool_name, "description": "recommendations",
                     "inputSchema": {"type": "object", "properties": {
                         "subscription": {"type": "string"}}}}]

        async def cleanup(self):
            pass

    monkeypatch.setattr(registry, "ServerConnection", Discovery)
    pool = AsyncMock()
    monkeypatch.setattr(runner, "mcp_pool", pool)
    sleep = Mock()
    monkeypatch.setattr(registry.time, "sleep", sleep)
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
    headers = {"Authorization": "synthetic-test-token"}

    def discover():
        return registry.get_mcp_tool_functions_from_server(
            "https://mcp.example.invalid", "http", approval_mode="always", headers=headers
        )

    async def discover_async():
        return discover()

    try:
        with owner_context("test-owner", "test-tenant"):
            tools, definitions = asyncio.run(discover_async()) if async_discovery else discover()
            assert len(tools) == len(definitions) == 1
            assert tools[0].name == definitions[0]["name"] == tool_name
            assert tools[0].approval_mode == "always_require"
            yield tools[0], pool, sleep, headers
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)
        assert not thread.is_alive()
        loop.close()


WRAPPERS = [(name, async_discovery)
            for name in ("optimization_recommendation_list", "advisor_recommendation_list")
            for async_discovery in (False, True)]


@pytest.mark.parametrize("wrapped_tool", WRAPPERS, indirect=True)
@pytest.mark.parametrize("errors, expected, attempts", [
    ([], None, 1),
    ([concurrent.futures.TimeoutError()], None, 2),
    ([ConnectionError("stale transport")], None, 2),
    ([RuntimeError("503 unavailable")], None, 2),
    ([concurrent.futures.TimeoutError(), concurrent.futures.TimeoutError()], "timed out", 2),
    ([ConnectionError("stale transport"), ConnectionError("stale transport")], "stale transport", 2),
    ([ValueError("invalid subscription")], "invalid subscription", 1),
])
def test_real_wrapped_mcp_paths(wrapped_tool, errors, expected, attempts):
    tool, pool, sleep, headers = wrapped_tool
    success = {"recommendations": [{"id": "synthetic-recommendation"}]}
    pool.execute_tool.side_effect = errors + [success]
    result = tool.func(subscription="synthetic-subscription", session="injected",
                       conversation_id="injected", agent_name="injected")
    if expected is None:
        assert json.loads(result) == success
    else:
        assert expected in result
        assert result.startswith(f"MCP tool '{tool.name}'")
        assert "free variable" not in result
    assert pool.execute_tool.await_count == attempts
    sleep.assert_called_once_with(2) if attempts == 2 else sleep.assert_not_called()
    for call in pool.execute_tool.await_args_list:
        assert call.args == ("https://mcp.example.invalid", "http", tool.name,
                             {"subscription": "synthetic-subscription"})
        assert call.kwargs == {"headers": headers}


@pytest.mark.parametrize("result", [
    "MCP tool 'advisor_recommendation_list' failed: invalid subscription",
    "MCP tool 'advisor_recommendation_list' timed out after 300s. Try again.",
    {"isError": True, "content": [{"type": "text", "text": "blocked"}]},
    '{"isError": true, "content": [{"type": "text", "text": "blocked"}]}',
    {"error": "nonempty message"},
    json.dumps({"error": "nonempty message"}),
    {"success": False, "error": "Export failed"},
    {"error": {"message": "Access denied"}},
    json.dumps({"error": {"message": "Access denied"}}),
    {"error": {"message": " ", "code": "Forbidden"}},
    json.dumps({"error": {"code": "Forbidden"}}),
])
def test_failed_mcp_results_are_not_completed_sse(result):
    event = sse.format_tool_result("advisor_recommendation_list", result=result)
    assert "failed" in event
    assert "completed" not in event


@pytest.mark.parametrize("result", [
    {"isError": False, "recommendations": []},
    "failed recommendations are excluded", "not json", None,
    "MCP tool 'another_tool' failed: not this call",
])
def test_successful_results_remain_completed_sse(result):
    assert "completed" in sse.format_tool_result("advisor_recommendation_list", result=result)


@pytest.mark.parametrize("serialized", [False, True])
@pytest.mark.parametrize("payload", [
    {"isError": False, "error": {"count": 0}},
    {"isError": False, "error": {"message": "informational", "code": "Forbidden"}},
    {"error": {"count": 0}},
    {"error": ""},
    {"error": " \t\n"},
    {"error": {"message": " \t\n", "code": ""}},
])
def test_successful_error_bearing_results_retain_provenance(payload, serialized):
    provenance = {"source": "MCP", "as_of": "2026-11-29"}
    result = {**payload, "data": [{"count": 1}], "provenance": provenance}
    if serialized:
        result = json.dumps(result)
    assert sse.tool_result_error("advisor_recommendation_list", result) is None
    event = json.loads(sse.format_tool_result("advisor_recommendation_list", result=result)[6:-2])
    assert event["status"] == "completed"
    if not serialized:
        assert event["provenance"] == provenance


@pytest.mark.parametrize("payload", [
    {"isError": False, "error": {"count": 0}},
    {"isError": False, "error": "informational"},
    {"error": {"count": 0}},
])
def test_oversized_serialized_success_is_not_converted_to_failure(payload):
    limit = runner.safe_tool_output.__defaults__[0]
    result = json.dumps({**payload, "data": ["x" * (limit + 1)]})
    output = runner.safe_tool_output(result, tool_name="advisor_recommendation_list")
    assert len(output) == limit
    assert output == result[:limit]
    assert output != '{"isError":true}'
    assert sse.tool_result_error("advisor_recommendation_list", output) is None
    event = json.loads(sse.format_tool_result("advisor_recommendation_list", result=output)[6:-2])
    assert event["status"] == "completed"


@pytest.mark.parametrize("transport", ["sse", "http"])
@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("oversized", [False, True])
async def test_transport_preserves_explicit_mcp_error(transport, failed, oversized):
    from mcp.types import TextContent

    from mcp_handlers.mcp_client import ServerConnection

    conn = ServerConnection("https://mcp.example.invalid", transport_type=transport)
    limit = runner.safe_tool_output.__defaults__[0]
    text = "synthetic-result" if not oversized else "x" * (limit + 1)
    content = [{"type": "text", "text": text}]
    result = ({"content": content, "isError": failed} if transport == "http" else
              SimpleNamespace(content=[TextContent(type="text", text=text)], isError=failed, meta=None))
    conn.session = SimpleNamespace(call_tool=AsyncMock(return_value=result))
    conn._tools_cache = [{"name": "advisor_recommendation_list"}]
    response = await conn.execute_tool("advisor_recommendation_list", {})
    assert response.get("isError", False) is failed
    assert response["content"] == text
    output = runner.safe_tool_output(response)
    assert len(output) <= limit
    if oversized and failed:
        assert json.loads(output)["isError"] is True
    else:
        assert output == json.dumps(response)[:limit]
    event = sse.format_tool_result("advisor_recommendation_list", result=output)
    assert ("failed" if failed else "completed") in event
    conn.session.call_tool.assert_awaited_once()


@pytest.mark.parametrize("wrapped_tool", [WRAPPERS[0], WRAPPERS[2]], indirect=True)
@pytest.mark.parametrize("failure", [None, "exception", "mcp_result", "timeout",
                                     "oversized_error", "oversized_success", "model_rate_limit"])
@pytest.mark.parametrize("continuation", [False, True])
def test_real_stream_accounts_for_wrapped_mcp_failures(wrapped_tool, monkeypatch, failure, continuation):
    from services import session_store, skill_eval
    from services.harness import approvals

    tool, pool, _, headers = wrapped_tool
    failed_result = {"isError": True, "content": [{"type": "text", "text": "blocked"}]}
    limit = runner.safe_tool_output.__defaults__[0]
    failed = bool(failure) and failure not in ("oversized_success", "model_rate_limit")
    if failure == "exception":
        pool.execute_tool.side_effect = ValueError("invalid subscription")
    elif failure == "timeout":
        pool.execute_tool.side_effect = concurrent.futures.TimeoutError()
    elif failure in ("oversized_error", "oversized_success"):
        # Match the transport shape: the status marker follows oversized content.
        pool.execute_tool.return_value = {"content": "x" * (limit + 1), "isError": failed}
    else:
        pool.execute_tool.return_value = failed_result if failed else {"recommendations": []}

    async def updates():
        yield SimpleNamespace(contents=[SimpleNamespace(
            type="function_call", name=tool.name, call_id="call-test",
            arguments='{"subscription": "synthetic-subscription"}')],
            user_input_requests=[], text="")
        result = tool.func(subscription="synthetic-subscription")
        assert len(result) <= limit
        if failure == "oversized_error":
            assert json.loads(result)["isError"] is True
        elif failure == "oversized_success":
            assert result == json.dumps(pool.execute_tool.return_value)[:limit]
        yield SimpleNamespace(contents=[SimpleNamespace(
            type="function_result", call_id="call-test", result=result, exception=None)],
            user_input_requests=[], text="Sources checked.")
        if failure == "model_rate_limit":
            from agent_framework.exceptions import ChatClientException
            inner = RuntimeError("HTTP 429: token quota exceeded for private-deployment in private-region")
            inner.response = SimpleNamespace(status_code=429, headers={"retry-after-ms": "1200"})
            try:
                raise inner
            except RuntimeError as cause:
                raise ChatClientException("AzureAIClient failed for private-deployment: token quota exceeded") from cause

    agent = SimpleNamespace(run=lambda *args, **kwargs: updates(),
                            client=SimpleNamespace(close=AsyncMock()))
    monkeypatch.setattr(skill_eval, "get_skill_evaluator", lambda: Mock())
    monkeypatch.setattr(session_store, "get_session_recorder", lambda: Mock())
    monkeypatch.setattr(runner, "require_session_owner", lambda *args: None)
    monkeypatch.setattr(runner, "_build_tools_list", lambda *args: [tool])
    monkeypatch.setattr(runner, "_create_agent", lambda tools: agent)
    monkeypatch.setattr(runner, "_capture_foundry_agent_version", lambda agent: None)
    monkeypatch.setattr(runner, "build_follow_up_suggestions", lambda **kwargs: [])
    monkeypatch.setattr(runner.config, "PROJECT_ENDPOINT", "https://project.example.invalid")
    monkeypatch.setattr(runner.config, "DEMO_CHAT_MODE", False)
    # Keep request state isolated without touching persistence.
    for attr in ("_sessions", "_session_last_active", "session_agents", "session_conversations",
                 "session_pending_approvals"):
        monkeypatch.setattr(runner, attr, {})
        if hasattr(approvals, attr):
            monkeypatch.setattr(approvals, attr, getattr(runner, attr))
    if continuation:
        monkeypatch.setattr(approvals, "Message", lambda role, contents: (role, contents))
        monkeypatch.setattr(approvals, "build_follow_up_suggestions", lambda **kwargs: [])
        monkeypatch.setitem(approvals._sessions, "synthetic-mcp-session",
                            SimpleNamespace(service_session_id=None))
        monkeypatch.setitem(approvals.session_pending_approvals, "synthetic-mcp-session", {
            "requests": [SimpleNamespace(id="wrapper", to_function_approval_response=lambda approved: {"approved": approved})]
        })
        chunks = approvals.stream_approval_response("synthetic-mcp-session", True, ["wrapper"])
    else:
        chunks = runner.stream_response("List recommendations", "synthetic-mcp-session")
    events = [json.loads(chunk.removeprefix("data: ")) for chunk in chunks]
    tool_events = [event for event in events if event.get("event_type") == "tool_result"]
    assert len(tool_events) == 1
    assert ("failed" if failed else "completed") in tool_events[0]["content"]
    assert tool_events[0]["status"] == ("failed" if failed else "completed")
    assert json.loads(tool_events[0]["activity"]["input_payload"]) == {"subscription": "synthetic-subscription"}
    assert pool.execute_tool.await_count >= 1
    for call in pool.execute_tool.await_args_list:
        assert call.args == ("https://mcp.example.invalid", "http", tool.name,
                             {"subscription": "synthetic-subscription"})
        assert call.kwargs == {"headers": headers}
    errors = [event for event in events if event.get("event_type") == "error"]
    assert bool(errors) is (failure == "model_rate_limit")
    if errors:
        assert len(errors) == 1
        assert "rate limited" in errors[0]["content"]
        assert "final answer" in errors[0]["content"]
        assert "Do not resubmit" in errors[0]["content"]
        assert "try again" not in errors[0]["content"]
        assert "unconfirmed" in errors[0]["content"]
        assert "private-" not in errors[0]["content"]
        assert runner.session_pending_approvals["synthetic-mcp-session"]["status"] == "uncertain"
        assert pool.execute_tool.await_count == 1  # Never replay tools after model throttling.
    assert events[-1]["event_type"] == "done"


@pytest.mark.parametrize("transport", ["sse", "http"])
async def test_transport_keeps_all_text_error_blocks(transport):
    from mcp.types import TextContent

    from mcp_handlers.mcp_client import ServerConnection

    texts = ["Cost lookup failed", '{"error":{"status_code":429,"headers":{"Retry-After":"3"}}}']
    content = [{"type": "text", "text": text} for text in texts]
    result = {"content": content, "isError": True} if transport == "http" else SimpleNamespace(
        content=[TextContent(type="text", text=text) for text in texts], isError=True, meta=None)
    conn = ServerConnection("https://mcp.example.invalid", transport_type=transport)
    conn.session = SimpleNamespace(call_tool=AsyncMock(return_value=result))
    conn._tools_cache = [{"name": "cost__get_cost_for_resource"}]
    response = await conn.execute_tool("cost__get_cost_for_resource", {})
    assert response == {"content": "\n".join(texts), "isError": True}
    assert "TextContent(" not in response["content"]
    error = sse.tool_result_error("cost__get_cost_for_resource", response)
    assert error is not None
    assert error.status_code == 429
    assert error.retry_seconds == 3
