"""Offline service boundary for the installed SDK's actual invocation loop."""

import asyncio
import json

import pytest
from agent_framework import (
    Agent,
    BaseChatClient,
    ChatResponse,
    ChatResponseUpdate,
    Content,
    FunctionTool,
    Message,
    ResponseStream,
)
from agent_framework._tools import FunctionInvocationLayer
from agent_framework.openai import OpenAIResponsesClient

from services.harness.native_mcp import NativeApprovalBoundary
from services.harness.sse import ToolActivityTracker, tool_result_error


@pytest.mark.parametrize("status,output,phase", [
    ("completed", '{"rows":1}', "completed"),
    ("completed", "", "completed"),
    ("failed", None, "failed"),
    ("incomplete", None, "failed"),
])
def test_sdk_native_activity_placeholder_and_approval_link(status, output, phase):
    from openai.types.responses import ResponseOutputItemAddedEvent, ResponseOutputItemDoneEvent
    from openai.types.responses.response_output_item import McpCall

    from services.harness import native_mcp

    class NativeParser(NativeApprovalBoundary, OpenAIResponsesClient):
        pass

    mapper = object.__new__(NativeParser)
    mapper.model_id = "offline"
    request = Content.from_function_approval_request(
        "mcpr1", Content.from_function_call(
            "mcpr1", "query_costs", arguments='{"scope":"subscription"}',
            additional_properties={"server_label": "arm"},
        ),
    )
    tracker = ToolActivityTracker([])
    assert tracker.approval(request)
    tracker = ToolActivityTracker([], tracker.state)
    item = McpCall(
        id="mcp1", type="mcp_call", name="query_costs", arguments="{}",
        server_label="arm", approval_request_id="mcpr1", status="in_progress",
    )
    added = mapper._parse_chunk_from_openai(ResponseOutputItemAddedEvent(
        type="response.output_item.added", item=item, output_index=0, sequence_number=1,
    ), {}, {})
    normalized = [native_mcp.tool_content(content) for content in added.contents]
    assert not any(content is not None and content.type == "function_result"
                   for content in normalized), "SDK placeholder must not complete activity"
    call = next(content for content in normalized
                if content is not None and content.type == "function_call")
    tracker.start(call.call_id, call.name, {}, metadata=call.additional_properties)
    terminal = item.model_copy(update={"status": status, "output": output})
    done = mapper._parse_chunk_from_openai(ResponseOutputItemDoneEvent(
        type="response.output_item.done", item=terminal, output_index=0, sequence_number=2,
    ), {}, {})
    result = next(native_mcp.tool_content(content) for content in done.contents
                  if content.type == "mcp_server_tool_result")
    event = json.loads(tracker.result(
        result.call_id, call.name, {}, result.result, result.exception,
        metadata=result.additional_properties,
    )[6:-2])
    assert event["activity"]["call_id"] == "mcpr1"
    assert event["activity"]["phase"] == phase
    if output:
        assert json.loads(event["activity"]["result_payload"]) == {"rows": 1}
    assert json.loads(event["activity"]["input_payload"]) == {"scope": "subscription"}
    assert set(tracker.state) == {"mcpr1"}
    assert call.call_id == result.call_id == "mcp1"
    assert tracker.start(call.call_id, call.name, {}, metadata=call.additional_properties) is None
    assert tracker.result(
        result.call_id, call.name, {}, result.result, result.exception,
        metadata=result.additional_properties,
    ) is None


@pytest.mark.parametrize("linked", [True, False])
def test_sdk_parallel_native_activity_never_matches_by_name_alone(linked):
    from openai.types.responses import ResponseOutputItemAddedEvent
    from openai.types.responses.response_output_item import McpCall

    from services.harness import native_mcp

    class NativeParser(NativeApprovalBoundary, OpenAIResponsesClient):
        pass

    mapper = object.__new__(NativeParser)
    mapper.model_id = "offline"
    tracker = ToolActivityTracker([])
    for request_id in ("mcpr1", "mcpr2"):
        request = Content.from_function_approval_request(
            request_id, Content.from_function_call(
                request_id, "query_costs", arguments="{}",
                additional_properties={"server_label": "arm"},
            ),
        )
        tracker.approval(request)
    tracker = ToolActivityTracker([], tracker.state)
    for index in (1, 2):
        item = McpCall(
            id=f"mcp{index}", type="mcp_call", name="query_costs", arguments="{}",
            server_label="arm", approval_request_id=f"mcpr{index}" if linked else None,
            status="completed", output='{"rows":1}',
        )
        update = mapper._parse_chunk_from_openai(ResponseOutputItemAddedEvent(
            type="response.output_item.added", item=item, output_index=index, sequence_number=index,
        ), {}, {})
        call, result = [native_mcp.tool_content(content) for content in update.contents]
        tracker.start(call.call_id, call.name, {}, metadata=call.additional_properties)
        event = json.loads(tracker.result(
            result.call_id, call.name, {}, result.result, result.exception,
            metadata=result.additional_properties,
        )[6:-2])
        assert event["activity"]["call_id"] == (f"mcpr{index}" if linked else f"mcp{index}")
    assert set(tracker.state) == ({"mcpr1", "mcpr2"} if linked else
                                 {"mcpr1", "mcpr2", "mcp1", "mcp2"})
    if not linked:
        assert all(tracker.state[request_id]["last"]["phase"] == "awaiting_approval"
                   for request_id in ("mcpr1", "mcpr2"))


@pytest.mark.parametrize("link,server,canonical", [
    (None, "arm", "mcpr1"),
    ("unknown", "arm", "mcp1"),
    (None, "other", "mcp1"),
])
def test_sdk_native_activity_fallback_requires_exact_unambiguous_identity(link, server, canonical):
    from openai.types.responses.response_output_item import McpCall

    from services.harness import native_mcp

    request = Content.from_function_approval_request(
        "mcpr1", Content.from_function_call(
            "mcpr1", "query_costs", arguments="{}",
            additional_properties={"server_label": "arm"},
        ),
    )
    tracker = ToolActivityTracker([])
    tracker.approval(request)
    assert tracker.decide([request], True) == []
    assert tracker.state["mcpr1"]["last"]["phase"] == "awaiting_approval"
    item = McpCall(
        id="mcp1", type="mcp_call", name="query_costs", arguments="{}",
        server_label=server, approval_request_id=link, status="completed", output="",
    )
    result = native_mcp.tool_content(Content.from_mcp_server_tool_result(
        call_id="mcp1", output=None, raw_representation=item,
    ))
    event = json.loads(tracker.result(
        result.call_id, f"{server}___query_costs", {}, result.result, result.exception,
        metadata=result.additional_properties,
    )[6:-2])
    assert event["activity"]["call_id"] == canonical


@pytest.mark.parametrize("status,output", [
    ("calling", None), ("calling", '{"rows":1}'),
    ("in_progress", None), ("in_progress", '{"rows":1}'),
])
def test_sdk_native_nonterminal_output_never_completes(status, output):
    from openai.types.responses import ResponseOutputItemDoneEvent
    from openai.types.responses.response_output_item import McpCall

    from services.harness import native_mcp

    class NativeParser(NativeApprovalBoundary, OpenAIResponsesClient):
        pass

    mapper = object.__new__(NativeParser)
    mapper.model_id = "offline"
    item = McpCall(
        id="mcp1", type="mcp_call", name="query_costs", arguments="{}",
        server_label="arm", status=status, output=output,
    )
    update = mapper._parse_chunk_from_openai(ResponseOutputItemDoneEvent(
        type="response.output_item.done", item=item, output_index=0, sequence_number=1,
    ), {}, {})
    results = [content for content in update.contents if content.type == "mcp_server_tool_result"]
    assert results and all(native_mcp.tool_content(content) is None for content in results)


@pytest.mark.parametrize("status,terminal", [(None, False), ("completed", True)])
def test_native_empty_result_requires_terminal_evidence(status, terminal):
    from services.harness import native_mcp

    result = native_mcp.tool_content(Content.from_mcp_server_tool_result(
        call_id="mcp1", output=[], raw_representation={"status": status},
    ))
    assert (result is not None) is terminal
    if terminal:
        assert result.result == [] and result.exception is None


@pytest.mark.parametrize("status,arguments,linked,started,canonical", [
    ("incomplete", '{"scope":"A"}', True, True, "mcpr1"),
    ("completed", '{"scope":"B"}', False, True, "mcp1"),
    ("completed", '{"scope":"B"}', False, False, "mcp1"),
    ("completed", '{"scope":"A","limit":5}', False, True, "mcpr1"),
    ("completed", '{"limit":5,"scope":"A"}', False, False, "mcpr1"),
    ("completed", '{}', False, True, "mcp1"),
    ("completed", '{broken', False, False, "mcp1"),
    ("completed", '{"scope":', False, True, "mcp1"),
    ("completed", None, False, False, "mcp1"),
    ("completed", '{"scope":"B"}', True, True, "mcpr1"),
    ("completed", '{"scope":"A","token":"offline-private-credential"}', False, True, "mcpr1"),
])
def test_real_sse_native_terminal_arguments(
    monkeypatch, status, arguments, linked, started, canonical,
):
    from types import SimpleNamespace

    from openai.types.responses import ResponseOutputItemAddedEvent, ResponseOutputItemDoneEvent
    from openai.types.responses.response_output_item import McpCall

    from services import session_store, skill_eval
    from services.harness import approvals, native_mcp, runner

    class NativeParser(NativeApprovalBoundary, OpenAIResponsesClient):
        pass

    mapper = object.__new__(NativeParser)
    mapper.model_id = "offline"
    request = Content.from_function_approval_request(
        "mcpr1", Content.from_function_call(
            "mcpr1", "query_costs", arguments='{"scope":"A"}',
            additional_properties={"server_label": "arm"},
        ),
    )
    state = {"requests": [], "local_calls": []}

    class Service(OfflineService):
        async def _inner_get_response(self, *, messages, stream, options, **kwargs):
            self.requests.append(list(messages))

            async def updates():
                if len(self.requests) == 1:
                    yield ChatResponseUpdate(role="assistant", contents=[request], conversation_id="conv_args")
                    return
                if arguments is None:
                    yield ChatResponseUpdate(role="assistant", contents=[
                        Content.from_mcp_server_tool_result(call_id="mcp1", output="", raw_representation={
                            "server_label": "arm", "name": "query_costs", "status": "completed",
                        }),
                    ], conversation_id="conv_args")
                else:
                    item = McpCall(
                        id="mcp1", type="mcp_call", name="query_costs", arguments=arguments,
                        server_label="arm", approval_request_id="mcpr1" if linked else None,
                        status="in_progress",
                    )
                    if started:
                        yield mapper._parse_chunk_from_openai(ResponseOutputItemAddedEvent(
                            type="response.output_item.added", item=item, output_index=0, sequence_number=1,
                        ), {}, {})
                    terminal = McpCall(
                        **{**item.model_dump(), "status": status,
                           "output": None if status == "incomplete" else ""},
                    )
                    yield mapper._parse_chunk_from_openai(ResponseOutputItemDoneEvent(
                        type="response.output_item.done", item=terminal, output_index=0, sequence_number=2,
                    ), {}, {})
                yield ChatResponseUpdate(role="assistant", contents=[Content.from_text("Done")], conversation_id="conv_args")

            return ResponseStream(updates(), finalizer=ChatResponse.from_updates)

    class Client(NativeApprovalBoundary, FunctionInvocationLayer, Service):
        pass

    tool = native_mcp.make_tool("arm", {
        "url": "https://example.test/mcp",
        "native_mcp": {"connection_id": None, "allowed_tools": ["query_costs"]},
    })
    captured = []
    monkeypatch.setattr(runner, "_create_agent", lambda _: Agent(Client(mixed=False, state=state), tools=[tool]))
    monkeypatch.setattr(runner, "_build_tools_list", lambda *_: [tool])
    monkeypatch.setattr(runner, "require_session_owner", lambda *_: None)
    monkeypatch.setattr(runner, "_build_run_options", lambda _: {})
    monkeypatch.setattr(runner, "_capture_foundry_agent_version", captured.append)
    monkeypatch.setattr(runner, "build_follow_up_suggestions", lambda **_: [])
    monkeypatch.setattr(approvals, "build_follow_up_suggestions", lambda **_: [])
    monkeypatch.setattr(runner.config, "DEMO_CHAT_MODE", False)
    monkeypatch.setattr(runner.config, "PROJECT_ENDPOINT", "https://example.test/project")
    monkeypatch.setattr(session_store, "get_session_recorder", lambda: SimpleNamespace(set_title=lambda *_: None))
    monkeypatch.setattr(skill_eval, "get_skill_evaluator", lambda: SimpleNamespace())
    session_id = "real-native-terminal-args"
    for mapping in (runner._sessions, runner.session_pending_approvals, runner.session_conversations,
                    runner._session_last_active, runner.session_agents):
        monkeypatch.setitem(mapping, session_id, None)
        mapping.pop(session_id)
    first = "".join(runner.stream_response("costs", session_id))
    assert "awaiting_approval" in first
    assert len(captured) == 1  # the paused turn records its version for the continuation
    pending = runner.session_pending_approvals[session_id]
    second = "".join(approvals.stream_approval_response(session_id, True, [request.id]))
    assert "_haris_native_arguments" not in first + second
    assert "offline-private-credential" not in first + second
    step, = pending["tool_turn"].steps
    assert step.call_id == canonical
    assert "offline-private-credential" not in step.arguments
    if arguments and '"limit"' in arguments:
        assert json.loads(step.arguments) == {"scope": "A", "limit": 5}
    events = [json.loads(line[6:]) for line in second.splitlines() if line.startswith("data: ")]
    activities = [event["activity"] for event in events if event.get("activity")]
    phase = "failed" if status == "incomplete" else "completed"
    terminal = [activity for activity in activities if activity["phase"] == phase]
    assert len(terminal) == 1
    assert terminal[0]["call_id"] == canonical
    records = pending["activity_calls"]
    assert records[canonical]["last"]["phase"] == phase
    if canonical == "mcp1":
        assert records["mcpr1"]["last"]["phase"] == "awaiting_approval"
        assert not records["mcpr1"].get("native_calls")
        assert set(records) == {"mcpr1", "mcp1"}
    else:
        assert records["mcpr1"]["native_calls"] == ["mcp1"]
        assert set(records) == {"mcpr1"}
    assert "Done" in second and len(state["requests"]) == 2
    sent = [content for message in state["requests"][1] for content in message.contents]
    decision = next(content for content in sent if content.type == "function_approval_response")
    assert decision.id == decision.function_call.call_id == "mcpr1"


def test_sdk_native_rejection_is_same_activity_and_exact_wire_decision():
    request = Content.from_function_approval_request(
        "mcpr1", Content.from_function_call(
            "mcpr1", "query_costs", arguments="{}",
            additional_properties={"server_label": "arm"},
        ),
    )
    tracker = ToolActivityTracker([])
    tracker.approval(request)
    event = json.loads(tracker.decide([request], False)[0][6:-2])
    assert event["activity"]["call_id"] == "mcpr1"
    assert event["activity"]["phase"] == "rejected"
    assert set(tracker.state) == {"mcpr1"}
    mapper = object.__new__(OpenAIResponsesClient)
    assert mapper._prepare_messages_for_openai([
        Message("user", [request.to_function_approval_response(False)]),
    ]) == [{"type": "mcp_approval_response", "approval_request_id": "mcpr1", "approve": False}]


class OfflineService(BaseChatClient):
    def __init__(self, mixed, state=None):
        super().__init__()
        self.mixed = mixed
        state = state if state is not None else {"requests": [], "local_calls": []}
        self.requests = state["requests"]
        self.local_calls = state["local_calls"]

    async def close(self):
        pass

    async def _inner_get_response(self, *, messages, stream, options, **kwargs):
        self.requests.append(list(messages))
        if len(self.requests) == 1:
            contents = [Content.from_function_approval_request(
                "mcpr_opaque", Content.from_function_call(
                    "mcpr_opaque", "top5costlyservices", arguments="{}",
                    additional_properties={"server_label": "cost_server"},
                ),
            )]
            if self.mixed:
                contents.insert(0, Content.from_function_call("local-1", "local_lookup", arguments="{}"))
        else:
            contents = [Content.from_text("Done")]
        if stream:
            async def updates():
                yield ChatResponseUpdate(
                    role="assistant", contents=contents, conversation_id="conv_offline",
                )
                if getattr(self, "interrupt_stream", False) and len(self.requests) == 1:
                    raise RuntimeError("Offline upstream stream interrupted")
            return ResponseStream(updates(), finalizer=ChatResponse.from_updates)
        return ChatResponse(
            messages=[Message("assistant", contents)], conversation_id="conv_offline",
        )

    def local_lookup(self) -> str:
        self.local_calls.append("local-1")
        return "local result"


class OfflineClient(NativeApprovalBoundary, FunctionInvocationLayer, OfflineService):
    def __init__(self, mixed, state=None):
        super().__init__(mixed=mixed, state=state)


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("approved", [True, False])
def test_sdk_pauses_before_followup_until_hosted_decision(stream, mixed, approved):
    client = OfflineClient(mixed)

    async def consume(messages):
        response = client.get_response(
            messages, stream=stream,
            options={"tools": [client.local_lookup]},
        )
        if stream:
            async for _ in response:
                pass
            return await response.get_final_response()
        return await response

    result = asyncio.run(consume([Message("user", "costs")]))
    assert len(client.requests) == 1, "SDK requested model again before human approval"
    assert client.local_calls == (["local-1"] if mixed else [])
    request = next(content for message in result.messages for content in message.contents
                   if content.type == "function_approval_request")
    decision = request.to_function_approval_response(approved)
    assert decision.id == "mcpr_opaque"
    assert decision.function_call.additional_properties["server_label"] == "cost_server"
    continuation = [*client.pending_tool_results, Message("user", [decision])]
    mapper = object.__new__(OpenAIResponsesClient)
    wire = mapper._prepare_messages_for_openai(continuation)
    assert [item for item in wire if item["type"] == "mcp_approval_response"] == [{
        "type": "mcp_approval_response", "approval_request_id": "mcpr_opaque", "approve": approved,
    }]
    outputs = [item for item in wire if item["type"] == "function_call_output"]
    assert outputs == ([{"type": "function_call_output", "call_id": "local-1", "output": "local result"}]
                       if mixed else [])
    asyncio.run(consume(continuation))
    assert len(client.requests) == 2
    assert client.local_calls == (["local-1"] if mixed else [])


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("boundary", [True, False])
def test_local_failure_diagnostics_at_real_sdk_boundary(caplog, stream, boundary):
    class FailingService(OfflineService):
        def local_lookup(self) -> str:
            self.local_calls.append("local-1")
            raise RuntimeError("offline local failure")

    class BoundaryClient(NativeApprovalBoundary, FunctionInvocationLayer, FailingService):
        pass

    class SdkClient(FunctionInvocationLayer, FailingService):
        pass

    client = (BoundaryClient if boundary else SdkClient)(mixed=True)

    async def consume():
        response = client.get_response(
            [Message("user", "costs")], stream=stream,
            options={"tools": [client.local_lookup]},
        )
        if stream:
            async for _ in response:
                pass
            return await response.get_final_response()
        return await response

    result = asyncio.run(consume())
    failures = [content for message in result.messages for content in message.contents
                if content.type == "function_result"]
    assert len(failures) == 1
    assert failures[0].result == (
        {"isError": True, "error": "Function failed."} if boundary else "Error: Function failed."
    )
    error = failures[0].exception or tool_result_error("local_lookup", failures[0].result)
    event = json.loads(ToolActivityTracker([]).result(
        "local-1", "local_lookup", {}, failures[0].result, error,
    )[6:-2])
    assert event["status"] == "failed"
    assert event["activity"]["phase"] == "failed"
    assert client.local_calls == ["local-1"]
    assert len(client.requests) == (1 if boundary else 2)
    if boundary:
        records = [record for record in caplog.records
                   if record.name == "services.harness.native_mcp"]
        assert len(records) == 1
        assert records[0].getMessage() == (
            "Local function failed while native MCP approval is pending (RuntimeError)."
        )
        assert "offline local failure" not in records[0].getMessage()
        saved = [content for message in client.pending_tool_results for content in message.contents]
        assert len(saved) == 1 and saved[0].result == failures[0].result
    else:
        assert failures[0].exception == "offline local failure"


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("approved", [True, False])
@pytest.mark.parametrize("failure", ["unknown", "malformed"])
def test_sdk_early_failures_pause_before_hosted_decision(stream, approved, failure):
    class EarlyFailureService(OfflineService):
        def local_lookup(self, required_value: str) -> str:
            self.local_calls.append(required_value)
            return "unexpected local execution"

        async def _inner_get_response(self, **kwargs):
            response = await super()._inner_get_response(**kwargs)

            def replace_calls(contents):
                if len(self.requests) == 1:
                    contents[:1] = [Content.from_function_call(
                        call_id, "missing_lookup" if failure == "unknown" else "local_lookup",
                        arguments="{}" if failure == "unknown" else "{broken",
                    ) for call_id in ("early-1", "early-2")]

            if not kwargs.get("stream"):
                replace_calls(response.messages[0].contents)
                return response

            async def updates():
                async for update in response:
                    replace_calls(update.contents)
                    yield update

            return ResponseStream(updates(), finalizer=ChatResponse.from_updates)

    class EarlyFailureClient(NativeApprovalBoundary, FunctionInvocationLayer, EarlyFailureService):
        pass

    client = EarlyFailureClient(mixed=True)

    async def consume(messages):
        response = client.get_response(
            messages, stream=stream, options={"tools": [client.local_lookup]},
        )
        if stream:
            async for _ in response:
                pass
            return await response.get_final_response()
        return await response

    result = asyncio.run(consume([Message("user", "costs")]))
    assert len(client.requests) == 1, "SDK requested model again before human approval"
    assert result.conversation_id == "conv_offline"
    assert not result.text
    contents = [content for message in result.messages for content in message.contents]
    requests = [content for content in contents if content.type == "function_approval_request"]
    assert len(requests) == 1
    request = requests[0]
    assert request.id == "mcpr_opaque"
    assert request.function_call.additional_properties["server_label"] == "cost_server"
    failures = [content for content in contents if content.type == "function_result"]
    assert [content.call_id for content in failures] == ["early-1", "early-2"]
    for content in failures:
        if failure == "unknown":
            assert content.result == 'Error: Requested function "missing_lookup" not found.'
            assert content.exception == str(KeyError('Function "missing_lookup" not found.'))
        else:
            assert content.result == "Error: Argument parsing failed."
            assert "required_value" in content.exception
            assert "Field required" in content.exception
    saved = [content for message in client.pending_tool_results for content in message.contents]
    assert [(content.call_id, content.result, content.exception) for content in saved] == [
        (content.call_id, content.result, content.exception) for content in failures
    ]
    continuation = [*client.pending_tool_results,
                    Message("user", [request.to_function_approval_response(approved)])]
    mapper = object.__new__(OpenAIResponsesClient)
    wire = mapper._prepare_messages_for_openai(continuation)
    assert [item for item in wire if item["type"] == "mcp_approval_response"] == [{
        "type": "mcp_approval_response", "approval_request_id": "mcpr_opaque", "approve": approved,
    }]
    assert [item for item in wire if item["type"] == "function_call_output"] == [
        {"type": "function_call_output", "call_id": content.call_id, "output": content.result}
        for content in failures
    ]
    resumed = asyncio.run(consume(continuation))
    assert resumed.text == "Done"
    assert resumed.conversation_id == "conv_offline"
    assert len(client.requests) == 2
    assert client.local_calls == []
    sent = [content for message in client.requests[1] for content in message.contents]
    assert [(content.call_id, content.result, content.exception) for content in sent
            if content.type == "function_result"] == [
        (content.call_id, content.result, content.exception) for content in failures
    ]
    assert mapper._prepare_messages_for_openai(client.requests[1]) == wire
    assert client.pending_tool_results == []


def test_adapter_fails_closed_for_untested_sdk(monkeypatch):
    from services.harness import native_mcp

    monkeypatch.setattr(native_mcp, "version", lambda _: "untested")
    with pytest.raises(RuntimeError, match="compatibility review"):
        OfflineClient(True)


@pytest.mark.parametrize("stream", [True, False])
def test_local_only_sdk_loop_is_unchanged(stream):
    class LocalService(OfflineService):
        async def _inner_get_response(self, **kwargs):
            result = await super()._inner_get_response(**kwargs)
            if not kwargs.get("stream"):
                if len(self.requests) == 1:
                    result.messages[0].contents = result.messages[0].contents[:1]
                return result

            async def updates():
                async for update in result:
                    if len(self.requests) == 1:
                        update.contents = update.contents[:1]
                    yield update

            return ResponseStream(updates(), finalizer=ChatResponse.from_updates)

    class LocalClient(NativeApprovalBoundary, FunctionInvocationLayer, LocalService):
        pass

    client = LocalClient(mixed=True)
    async def consume():
        response = client.get_response(
            [Message("user", "local")], stream=stream, options={"tools": [client.local_lookup]},
        )
        if stream:
            async for _ in response:
                pass
            return await response.get_final_response()
        return await response

    result = asyncio.run(consume())
    assert result.text == "Done"
    assert len(client.requests) == 2
    assert client.local_calls == ["local-1"]
    assert client.pending_tool_results == []


@pytest.mark.parametrize("approved", [True, False])
@pytest.mark.parametrize(("interrupt", "disconnect"), [(False, False), (False, True), (True, False)])
def test_real_agent_sse_pause_and_continuation(monkeypatch, approved, interrupt, disconnect):
    from types import SimpleNamespace

    from services import session_store, skill_eval
    from services.harness import approvals, native_mcp, runner

    state = {"requests": [], "local_calls": []}
    session_id = "sdk-sse-offline"
    tool = native_mcp.make_tool("cost_server", {
        "url": "https://example.test/mcp",
        "native_mcp": {"connection_id": None, "allowed_tools": ["top5costlyservices"]},
    })

    def create(_):
        client = OfflineClient(True, state)
        client.interrupt_stream = interrupt
        return Agent(client, tools=[client.local_lookup, tool])

    monkeypatch.setattr(runner, "require_session_owner", lambda *_: None)
    monkeypatch.setattr(runner, "_build_tools_list", lambda *_: [tool])
    monkeypatch.setattr(runner, "_create_agent", create)
    monkeypatch.setattr(runner, "_build_run_options", lambda _: {})
    monkeypatch.setattr(runner, "_capture_foundry_agent_version", lambda _: None)
    monkeypatch.setattr(runner, "build_follow_up_suggestions", lambda **_: [])
    monkeypatch.setattr(approvals, "build_follow_up_suggestions", lambda **_: [])
    monkeypatch.setattr(runner.config, "DEMO_CHAT_MODE", False)
    monkeypatch.setattr(runner.config, "PROJECT_ENDPOINT", "https://example.test/project")
    monkeypatch.setattr(session_store, "get_session_recorder", lambda: SimpleNamespace(
        set_title=lambda *_: None,
    ))
    monkeypatch.setattr(skill_eval, "get_skill_evaluator", lambda: SimpleNamespace())
    for mapping in (runner._sessions, runner.session_pending_approvals, runner.session_conversations,
                    runner._session_last_active, runner.session_agents):
        monkeypatch.setitem(mapping, session_id, None)
        mapping.pop(session_id)
    output = runner.stream_response("costs", session_id)
    if disconnect:
        next(output)
        output.close()
        first = "".join(runner.stream_response("recover approval", session_id))
    else:
        first = "".join(output)
    assert len(state["requests"]) == 1
    pending = runner.session_pending_approvals[session_id]
    if interrupt:
        assert pending["status"] == "uncertain"
        assert pending["requests"][0].id == "mcpr_opaque"
        assert state["local_calls"] == []
        # A new message abandons the unresolved approval and continues in a fresh conversation
        # rather than blocking forever; this mock's second attempt happens to complete cleanly.
        recovered = "".join(runner.stream_response("bypass", session_id))
        assert "fresh conversation" in recovered and "took effect" in recovered and "Done" in recovered
        assert session_id not in runner.session_pending_approvals
        assert len(state["requests"]) == 2
        stale = "".join(approvals.stream_approval_response(session_id, approved, ["mcpr_opaque"]))
        assert "No pending approval request found" in stale
        return
    assert "approval_request" in first
    assert pending["status"] == "ready"
    assert len(pending["tool_results"]) == 1
    assert runner._sessions[session_id].service_session_id == "conv_offline"
    second = "".join(approvals.stream_approval_response(session_id, approved, ["mcpr_opaque"]))
    assert "Done" in second
    assert len(state["requests"]) == 2
    assert state["local_calls"] == ["local-1"]
    contents = [content for message in state["requests"][1] for content in message.contents]
    assert len([content for content in contents if content.type == "function_result"]) == 1
    decisions = [content for content in contents if content.type == "function_approval_response"]
    assert len(decisions) == 1 and decisions[0].approved is approved
    assert decisions[0].id == "mcpr_opaque"
    assert decisions[0].function_call.additional_properties["server_label"] == "cost_server"
    assert "Done" in "".join(approvals.stream_approval_response(session_id, approved, ["mcpr_opaque"]))
    assert len(state["requests"]) == 2


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("approved", [False, True])
@pytest.mark.parametrize("outcome", ["success", "exception", "isError", "unknown", "invalid"])
def test_real_agent_approved_local_activity(monkeypatch, native, approved, outcome):
    from types import SimpleNamespace

    from services import session_store, skill_eval
    from services.harness import approvals, native_mcp, runner, toolbox_policy

    state = {"requests": [], "calls": []}
    secret = "password=offline-secret"

    def execute(name: str, arguments: dict):
        state["calls"].append((name, arguments))
        if outcome == "exception":
            raise RuntimeError(secret)
        if outcome == "isError":
            return {"isError": True, "error": secret}
        return {"rows": [{"value": 1}]}

    tool = FunctionTool(name="call_tool_with_approval", func=execute, approval_mode="always_require")
    tool._haris_toolbox_version = "https://example.test/api/projects/p/toolboxes/t/versions/1/mcp?api-version=v1"
    arguments = {"name": "cost___lookup", "arguments": {"scope": "test", "query": secret}}
    request = Content.from_function_approval_request(
        "local-approval", Content.from_function_call(
            "approved-local-1", "missing_tool" if outcome == "unknown" else tool.name,
            arguments={} if outcome == "invalid" else arguments,
        ),
    )
    hosted = Content.from_function_approval_request(
        "hosted-approval", Content.from_function_call(
            "hosted-call", "cost___lookup", arguments="{}",
            additional_properties={"server_label": "cost"},
        ),
    )
    tools = [tool]
    if native:
        tools.append(native_mcp.make_tool("cost", {
            "url": "https://example.test/mcp",
            "native_mcp": {"connection_id": None, "allowed_tools": ["lookup"]},
        }))

    class Service(BaseChatClient):
        async def close(self):
            pass

        async def _inner_get_response(self, *, messages, stream, options, **kwargs):
            state["requests"].append(list(messages))
            contents = ([request, hosted] if native else [request]) if len(state["requests"]) == 1 else [Content.from_text("Done")]

            async def updates():
                yield ChatResponseUpdate(role="assistant", contents=contents, conversation_id="conv_local")

            return ResponseStream(updates(), finalizer=ChatResponse.from_updates)

    class LocalClient(FunctionInvocationLayer, Service):
        pass

    class MixedClient(NativeApprovalBoundary, FunctionInvocationLayer, Service):
        pass

    monkeypatch.setattr(runner, "_create_agent", lambda _: Agent((MixedClient if native else LocalClient)(), tools=tools))
    monkeypatch.setattr(runner, "_build_tools_list", lambda *_: tools)
    monkeypatch.setattr(runner, "require_session_owner", lambda *_: None)
    monkeypatch.setattr(runner, "_build_run_options", lambda _: {})
    monkeypatch.setattr(runner, "_capture_foundry_agent_version", lambda _: None)
    monkeypatch.setattr(runner, "build_follow_up_suggestions", lambda **_: [])
    monkeypatch.setattr(approvals, "build_follow_up_suggestions", lambda **_: [])
    monkeypatch.setattr(runner.config, "DEMO_CHAT_MODE", False)
    monkeypatch.setattr(runner.config, "PROJECT_ENDPOINT", "https://example.test/project")
    monkeypatch.setattr(session_store, "get_session_recorder", lambda: SimpleNamespace(set_title=lambda *_: None))
    monkeypatch.setattr(skill_eval, "get_skill_evaluator", lambda: SimpleNamespace())
    session_id = "real-local-activity"
    for mapping in (runner._sessions, runner.session_pending_approvals, runner.session_conversations,
                    runner._session_last_active, runner.session_agents):
        monkeypatch.setitem(mapping, session_id, None)
        mapping.pop(session_id)
    first = "".join(runner.stream_response("lookup", session_id))
    assert "awaiting_approval" in first
    assert len(state["requests"]) == 1 and not state["calls"]
    pending = runner.session_pending_approvals[session_id]
    assert pending["toolbox_versions"] == toolbox_policy.pending_toolbox_versions([request, hosted] if native else [request], tools)
    request_ids = [request.id, hosted.id] if native else [request.id]
    second = "".join(approvals.stream_approval_response(session_id, approved, request_ids))
    assert "Done" in second
    assert secret not in second
    events = [json.loads(line[6:]) for line in second.splitlines() if line.startswith("data: ")]
    local = [event for event in events if (event.get("activity") or {}).get("call_id") == "approved-local-1"]
    executed = approved and outcome not in ("unknown", "invalid")
    assert len(state["calls"]) == int(executed)
    assert len([event for event in local if event["activity"]["phase"] == "running"]) == int(executed)
    phase = "rejected" if not approved else "completed" if outcome == "success" else "failed"
    terminals = [event for event in local if event["activity"]["phase"] == phase]
    assert len(terminals) == 1
    if approved:
        assert terminals[0]["status"] == phase
    if executed:
        activity = terminals[0]["activity"]
        assert activity["tool_name"] == tool.name and activity["source"] == "Toolbox"
        assert activity["target_tool"] == "cost___lookup"
        assert activity["inputs"] == {"scope": "test", "query": "[redacted]"}
        assert activity["duration_ms"] >= 0
    assert not any(event["activity"]["phase"] == "awaiting_approval" for event in local)
    assert pending["status"] == "completed"
    sent = [content for message in state["requests"][1] for content in message.contents]
    assert len([content for content in sent if content.type == "function_result" and content.call_id == "approved-local-1"]) == 1
    if native:
        decisions = [content for content in sent if content.type == "function_approval_response"]
        assert len(decisions) == 1 and decisions[0].id == "hosted-approval"
        assert decisions[0].function_call.additional_properties["server_label"] == "cost"
        assert decisions[0].approved is approved
        assert not any((event.get("activity") or {}).get("call_id") == "hosted-call" and event["activity"]["phase"] in ("running", "completed") for event in events)
    assert second == "".join(approvals.stream_approval_response(session_id, not approved, request_ids))
    assert len(state["requests"]) == 2 and len(state["calls"]) == int(executed)


@pytest.fixture
def load_writes(monkeypatch):
    from services import owner_context, tool_steps

    queued = []
    monkeypatch.setattr(tool_steps._writers, "submit", queued.append)
    with owner_context.owner_context("alice", "tenant"):
        owner_context.set_current_auth_source("entra")
        yield queued


@pytest.mark.parametrize("path", ["initial", "continuation"])
@pytest.mark.parametrize("outcome", ["success", "error_dict", "error_json", "exception"])
def test_skill_load_tracking_in_stream_results(monkeypatch, path, outcome, load_writes):
    from types import SimpleNamespace

    from services import session_store, skill_eval
    from services.harness import approvals, runner

    session_id = f"skill-tracking-{path}-{outcome}"
    loads = []
    request = Content.from_function_approval_request(
        "approval-1", Content.from_function_call("approval-call", "other_tool", arguments="{}"),
    )
    result = {"isError": True} if outcome == "error_dict" else (
        '{"isError":true}' if outcome == "error_json" else "skill body"
    )
    exception = "tool failed" if outcome == "exception" else None
    state = {"runs": 0}

    class Client:
        async def close(self):
            pass

    class FakeAgent:
        client = Client()

        async def run(self, *args, **kwargs):
            state["runs"] += 1
            if path == "continuation" and state["runs"] == 1:
                yield SimpleNamespace(contents=[request], user_input_requests=[request], text="")
            else:
                contents = [
                    Content.from_function_call("load-1", "load_skill", arguments='{"skill_name":"finops-kpis"}'),
                    Content.from_function_result("load-1", result=result, exception=exception),
                ]
                yield SimpleNamespace(contents=contents, user_input_requests=[], text="Done")

    monkeypatch.setattr(runner, "_create_agent", lambda _: FakeAgent())
    monkeypatch.setattr(runner, "_build_tools_list", lambda *_: [])
    monkeypatch.setattr(runner, "require_session_owner", lambda *_: None)
    monkeypatch.setattr(runner, "_build_run_options", lambda _: {})
    monkeypatch.setattr(runner, "_capture_foundry_agent_version", lambda _: None)
    monkeypatch.setattr(runner, "build_follow_up_suggestions", lambda **_: [])
    monkeypatch.setattr(approvals, "build_follow_up_suggestions", lambda **_: [])
    monkeypatch.setattr(runner.config, "DEMO_CHAT_MODE", False)
    monkeypatch.setattr(runner.config, "PROJECT_ENDPOINT", "https://example.test/project")
    monkeypatch.setattr(session_store, "get_session_recorder", lambda: SimpleNamespace(set_title=lambda *_: None))
    monkeypatch.setattr(skill_eval, "get_skill_evaluator", lambda: SimpleNamespace(
        record_load=lambda *args: loads.append(args),
    ))
    for mapping in (runner._sessions, runner.session_pending_approvals, runner.session_conversations,
                    runner._session_last_active, runner.session_agents):
        monkeypatch.setitem(mapping, session_id, None)
        mapping.pop(session_id)

    first = "".join(runner.stream_response("load a skill", session_id))
    if path == "continuation":
        assert "awaiting_approval" in first
        output = "".join(approvals.stream_approval_response(session_id, True, [request.id]))
    else:
        output = first
    assert "Done" in output
    assert not loads
    for write in load_writes:
        write()
    assert loads == ([(session_id, "finops-kpis")] if outcome == "success" else [])
    events = [json.loads(line[6:]) for line in output.splitlines() if line.startswith("data: ")]
    phases = [(event.get("activity") or {}).get("phase") for event in events]
    assert ("completed" if outcome == "success" else "failed") in phases


@pytest.mark.parametrize("outcome", ["success", "error_dict", "exception"])
def test_skill_load_tracking_in_approved_local_tool(monkeypatch, outcome, load_writes):
    from types import SimpleNamespace

    from services import session_store, skill_eval
    from services.harness import approvals, runner

    session_id = f"approved-skill-tracking-{outcome}"
    loads = []
    requests = []

    def load_skill(skill_name: str):
        if outcome == "exception":
            raise RuntimeError("tool failed")
        return {"isError": True} if outcome == "error_dict" else "skill body"

    tool = FunctionTool(name="load_skill", func=load_skill, approval_mode="always_require")
    request = Content.from_function_approval_request(
        "approval-1", Content.from_function_call(
            "load-1", "load_skill", arguments={"skill_name": "finops-kpis"},
        ),
    )

    class Service(BaseChatClient):
        async def close(self):
            pass

        async def _inner_get_response(self, *, messages, stream, options, **kwargs):
            requests.append(list(messages))
            contents = [request] if len(requests) == 1 else [Content.from_text("Done")]

            async def updates():
                yield ChatResponseUpdate(role="assistant", contents=contents, conversation_id="conv_skill")

            return ResponseStream(updates(), finalizer=ChatResponse.from_updates)

    class Client(FunctionInvocationLayer, Service):
        pass

    monkeypatch.setattr(runner, "_create_agent", lambda _: Agent(Client(), tools=[tool]))
    monkeypatch.setattr(runner, "_build_tools_list", lambda *_: [tool])
    monkeypatch.setattr(runner, "require_session_owner", lambda *_: None)
    monkeypatch.setattr(runner, "_build_run_options", lambda _: {})
    monkeypatch.setattr(runner, "_capture_foundry_agent_version", lambda _: None)
    monkeypatch.setattr(runner, "build_follow_up_suggestions", lambda **_: [])
    monkeypatch.setattr(approvals, "build_follow_up_suggestions", lambda **_: [])
    monkeypatch.setattr(runner.config, "DEMO_CHAT_MODE", False)
    monkeypatch.setattr(runner.config, "PROJECT_ENDPOINT", "https://example.test/project")
    monkeypatch.setattr(session_store, "get_session_recorder", lambda: SimpleNamespace(set_title=lambda *_: None))
    monkeypatch.setattr(skill_eval, "get_skill_evaluator", lambda: SimpleNamespace(
        record_load=lambda *args: loads.append(args),
    ))
    for mapping in (runner._sessions, runner.session_pending_approvals, runner.session_conversations,
                    runner._session_last_active, runner.session_agents):
        monkeypatch.setitem(mapping, session_id, None)
        mapping.pop(session_id)

    first = "".join(runner.stream_response("load a skill", session_id))
    assert "awaiting_approval" in first
    output = "".join(approvals.stream_approval_response(session_id, True, [request.id]))
    assert "Done" in output
    assert not loads
    for write in load_writes:
        write()
    assert loads == ([(session_id, "finops-kpis")] if outcome == "success" else [])
    events = [json.loads(line[6:]) for line in output.splitlines() if line.startswith("data: ")]
    phases = [(event.get("activity") or {}).get("phase") for event in events]
    assert ("completed" if outcome == "success" else "failed") in phases
