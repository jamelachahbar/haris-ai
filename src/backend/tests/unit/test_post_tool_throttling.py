"""Offline rc3 invocation loop with the real OpenAI Responses HTTP client."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from agent_framework import Agent, FunctionTool
from agent_framework.azure import AzureAIClient
from openai import AsyncOpenAI, RateLimitError

from services.harness import approvals, model_retry, native_mcp, runner


def _events(*events: dict) -> httpx.Response:
    data = "".join(
        f"event: {event['type']}\ndata: {json.dumps(dict(event, sequence_number=index))}\n\n"
        for index, event in enumerate(events)
    )
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=data)


def _tool_call(*, hosted=False) -> httpx.Response:
    if hosted:
        item = dict(type="mcp_approval_request", id="mcpr_1", server_label="microsoft_learn",
                    name="microsoft_docs_search", arguments="{}")
    else:
        item = dict(type="function_call", id="fc_1", call_id="call_1", name="lookup", arguments="{}")
    events = [dict(type="response.output_item.added", output_index=0, item=item)]
    if not hosted:
        events.append(dict(type="response.function_call_arguments.delta", output_index=0,
                           item_id="fc_1", delta="{}"))
    return _events(
        *events,
        dict(type="response.output_item.done", output_index=0, item=item),
        dict(type="response.completed", response=dict(id="resp_1", model="offline",
             conversation={"id": "conv_local"}, output=[item], usage=None)),
    )


def _answer() -> httpx.Response:
    return _events(dict(type="response.output_text.delta", delta="Done", output_index=0,
                        item_id="msg_1", content_index=0, logprobs=[]))


def _limited(code="rate_limit_exceeded", **headers) -> httpx.Response:
    return httpx.Response(429, headers=headers or {"retry-after-ms": "1"},
                          json={"error": {"code": code, "message": "private-upstream-detail"}})


def _client(upstream, *, native=False) -> AzureAIClient:
    def openai_client():
        return AsyncOpenAI(api_key="offline", http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(upstream),
        ))

    project = SimpleNamespace(_config=SimpleNamespace(endpoint="https://offline.test"),
                              get_openai_client=openai_client)
    client_cls = native_mcp.NativeApprovalAzureAIClient if native else AzureAIClient
    return client_cls(project_client=project, model_deployment_name="offline",
                      agent_name="offline", agent_version="1")


@pytest.fixture
def chat(monkeypatch):
    session_id = "mocked-post-tool"
    monkeypatch.setattr(runner, "require_session_owner", lambda *_: None)
    monkeypatch.setattr(runner, "_build_run_options", lambda _: {})
    monkeypatch.setattr(runner, "_capture_foundry_agent_version", lambda _: None)
    monkeypatch.setattr(runner, "_record_submitted_user", AsyncMock())
    monkeypatch.setattr(runner, "build_follow_up_suggestions", lambda **_: [])
    monkeypatch.setattr(approvals, "build_follow_up_suggestions", lambda **_: [])
    monkeypatch.setattr(runner.config, "DEMO_CHAT_MODE", False)
    monkeypatch.setattr(runner.config, "PROJECT_ENDPOINT", "https://example.test/project")
    for mapping in (runner._sessions, runner.session_pending_approvals, runner.session_conversations,
                    runner._session_last_active, runner.session_agents):
        monkeypatch.setitem(mapping, session_id, None)
        mapping.pop(session_id)

    def run(respond, *, decision=None, learn=False, hosted=False, unsafe=False):
        requests = []
        calls = []

        def lookup() -> str:
            calls.append("lookup")
            return "local-result"

        def upstream(request: httpx.Request) -> httpx.Response:
            assert request.headers["x-stainless-retry-count"] == "0"
            requests.append(json.loads(request.content))
            if len(requests) == 1:
                return _tool_call(hosted=hosted)
            return respond(request, len(requests) - 1)

        tools = [FunctionTool(name="lookup", func=lookup, approval_mode=(
            "always_require" if decision is not None else "never_require"
        ))]
        if learn:
            tools.append(native_mcp.make_tool("microsoft_learn", {
                "url": "https://other.test/mcp" if unsafe else "https://learn.microsoft.com/api/mcp",
                "native_mcp": {"connection_id": None, "allowed_tools": [
                    "microsoft_docs_search", "microsoft_docs_fetch", "microsoft_code_sample_search",
                ]},
            }))
        monkeypatch.setattr(runner, "_build_tools_list", lambda *_: tools)
        monkeypatch.setattr(runner, "_create_agent", lambda _: Agent(_client(upstream, native=learn), tools=tools))
        wire = "".join(runner.stream_response("lookup", session_id))
        if decision is not None:
            assert "awaiting_approval" in wire and not calls and len(requests) == 1
            pending = runner.session_pending_approvals[session_id]
            ids = [request.id for request in pending["requests"]]
            wire = "".join(approvals.stream_approval_response(session_id, decision, ids))
            if pending["status"] == "completed":
                assert wire == "".join(approvals.stream_approval_response(session_id, decision, ids))
            else:
                assert pending["status"] == "uncertain"
        assert "private-upstream-detail" not in wire
        events = [json.loads(line[6:]) for line in wire.splitlines() if line.startswith("data: ")]
        return calls, requests, events

    return run


@pytest.mark.parametrize("decision", [None, True])
@pytest.mark.parametrize("learn", [False, True])
def test_local_inference(chat, decision, learn) -> None:
    calls, requests, events = chat(
        lambda _, attempt: _limited() if attempt == 1 else _answer(), decision=decision, learn=learn,
    )
    assert calls == ["lookup"]
    assert len(requests) == 3
    assert requests[1] == requests[2]
    assert requests[1]["input"] == [{
        "type": "function_call_output", "call_id": "call_1", "output": "local-result",
    }]
    assert [event.get("content") for event in events if event.get("role") == "agent"] == ["Done"]
    assert [event["activity"]["phase"] for event in events if event.get("activity")] == [
        "running", "completed",
    ]
    assert events[-3]["role"] == "system" and "Waiting" in events[-3]["content"]
    assert events[-2]["content"] == "Done" and events[-1]["event_type"] == "done"


@pytest.mark.parametrize("approved", [True, False])
def test_hosted_decision_never_retried(chat, approved) -> None:
    calls, requests, events = chat(lambda *_: _limited(), decision=approved, learn=True, hosted=True)
    assert not calls and len(requests) == 2
    assert requests[1]["input"] == [{
        "type": "mcp_approval_response", "approval_request_id": "mcpr_1", "approve": approved,
    }]
    errors = [event["content"] for event in events if event["event_type"] == "error"]
    assert len(errors) == 1 and "try again" not in errors[0].lower()
    assert ("may have run" in errors[0]) is approved
    assert ("rejection" in errors[0]) is not approved


@pytest.mark.parametrize("failure", [
    "timeout", "transport", "server", "quota", "too_long", "veto", "native", "partial", "rejected",
])
def test_no_retry_on_unsafe_or_unconfirmed_failure(chat, failure, caplog) -> None:
    streamed = []

    class BrokenStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield _answer().content
            streamed.append(True)
            raise RateLimitError("private-upstream-detail", response=httpx.Response(
                429, request=requests_in_flight[0],
            ), body=None)

    requests_in_flight = []

    def respond(request, attempt):
        requests_in_flight.append(request)
        if failure == "partial":
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=BrokenStream())
        if failure == "timeout":
            raise httpx.ReadTimeout("HTTP 429 private-upstream-detail", request=request)
        if failure == "transport":
            raise httpx.ReadError("HTTP 429 private-upstream-detail", request=request)
        if failure == "server":
            return httpx.Response(503, json={"error": {"message": "HTTP 429 private-upstream-detail"}})
        if failure == "quota":
            return _limited("insufficient_quota")
        if failure == "too_long":
            return _limited(**{"retry-after": "120"})
        if failure == "veto":
            return _limited(**{"x-should-retry": "false"})
        return _limited()

    calls, requests, events = chat(respond, decision=False if failure == "rejected" else None,
                                   learn=failure == "native", unsafe=True)
    assert calls == ([] if failure == "rejected" else ["lookup"])
    assert len(requests) == 2 and bool(streamed) == (failure == "partial")
    assert not any("Waiting" in event.get("content", "") for event in events)
    errors = [event["content"] for event in events if event["event_type"] == "error"]
    assert len(errors) == 1 and "try again" not in errors[0].lower()
    assert "private-upstream-detail" not in caplog.text
    if failure == "rejected":
        assert "rejection" in errors[0] and "approved action" not in errors[0]


@pytest.mark.parametrize("headers,delays", [
    ({"x-ms-retry-after-ms": "1250"}, [1.25, 1.25]),
    ({"Retry-After": "3.5"}, [3.5, 3.5]),
    ({"unrelated": "2"}, [1, 2]),
])
def test_retry_budget_and_single_notice(chat, monkeypatch, headers, delays) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr(model_retry, "asyncio", SimpleNamespace(
        sleep=sleep, timeout_at=asyncio.timeout_at, get_running_loop=asyncio.get_running_loop,
    ))
    calls, requests, events = chat(lambda *_: _limited(**headers), decision=True)
    assert [call.args[0] for call in sleep.await_args_list] == delays
    assert calls == ["lookup"] and len(requests) == 4
    assert requests[1] == requests[2] == requests[3]
    assert sum("Waiting" in event.get("content", "") for event in events) == 1
    errors = [event["content"] for event in events if event["event_type"] == "error"]
    assert len(errors) == 1 and "may have run" in errors[0] and "try again" not in errors[0]


def test_no_retry_of_finalizer(chat, monkeypatch) -> None:
    finish = runner._finalize_completed_stream
    finalized = []

    async def fail_after_finalizing(stream):
        await finish(stream)
        finalized.append(True)
        raise RateLimitError("private-upstream-detail", response=httpx.Response(
            429, request=httpx.Request("POST", "https://offline.test/responses"),
        ), body=None)

    monkeypatch.setattr(runner, "_finalize_completed_stream", fail_after_finalizing)
    calls, requests, events = chat(lambda *_: _answer())
    assert calls == ["lookup"] and len(requests) == 2 and finalized == [True]
    assert sum(event.get("content") == "Done" for event in events) == 1
    assert [event["event_type"] for event in events[-2:]] == ["error", "done"]


@pytest.mark.asyncio
@pytest.mark.parametrize("conflicts,status,succeeds", [
    (2, 409, True), (2, 412, True), (9, 409, False), (9, 412, False), (1, 403, False),
])
async def test_agent_version_creation_retries_only_conflicts(monkeypatch, conflicts, status, succeeds) -> None:
    from azure.core.exceptions import HttpResponseError

    monkeypatch.setattr(model_retry, "asyncio", SimpleNamespace(sleep=AsyncMock()))
    client = _client(lambda _: _answer())
    client.agent_version = None
    attempts = []

    async def create_version(**kwargs):
        attempts.append(kwargs["agent_name"])
        if len(attempts) <= conflicts:
            error = HttpResponseError("modified concurrently")
            error.status_code = status
            raise error
        return SimpleNamespace(version="23")

    client.project_client.agents = SimpleNamespace(create_version=create_version)
    model_retry.retry_version_conflicts(client)
    if succeeds:
        reference = await client._get_agent_reference_or_create({"model": "offline"}, "Instructions")
        assert reference["version"] == client.agent_version == "23"
        assert len(attempts) == conflicts + 1
    else:
        with pytest.raises(HttpResponseError):
            await client._get_agent_reference_or_create({"model": "offline"}, "Instructions")
        assert len(attempts) == (1 if status == 403 else model_retry._VERSION_RETRIES + 1)


@pytest.mark.asyncio
async def test_cancel_during_backoff() -> None:
    requests = []
    calls = []
    waiting = asyncio.Event()

    def lookup() -> str:
        calls.append("lookup")
        return "local-result"

    def upstream(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return _tool_call() if len(requests) == 1 else _limited(**{"Retry-After": "15"})

    async def consume():
        client = _client(upstream)
        tools = [FunctionTool(name="lookup", func=lookup)]
        completed = set()
        model_retry.PostToolRetry(completed, waiting.set).bind(client, tools)
        agent = Agent(client, tools=tools)
        async for update in agent.run("lookup", stream=True):
            completed.update(content.call_id for content in update.contents if content.type == "function_result")

    task = asyncio.create_task(consume())
    await asyncio.wait_for(waiting.wait(), timeout=3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls == ["lookup"] and len(requests) == 2
