"""Regression: the approval continuation branch runs end to end.

Live dev (2026-10-02) failed every approval with
``NameError: name 'otel_context' is not defined`` because approvals.py used
the OpenTelemetry context API without importing it.
"""

import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from agent_framework import Content, FunctionTool

BACKEND = Path(__file__).resolve().parents[2]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services.harness import approvals  # noqa: E402


class _Request:
    id = "approval-regression"

    def to_function_approval_response(self, approved):
        return {"approved": approved}


class _Client:
    closed = False

    async def close(self):
        _Client.closed = True


class _Agent:
    client = _Client()

    def run(self, *_args, **_kwargs):
        async def _stream():
            yield SimpleNamespace(contents=[], user_input_requests=None, text="Tag applied.")

        return _stream()


def test_approval_continuation_streams_without_otel_name_error(monkeypatch):
    session_id = "session-approval-regression"
    monkeypatch.setitem(
        approvals.session_pending_approvals,
        session_id,
        {"requests": [_Request()], "original_input": "tag it"},
    )
    monkeypatch.setitem(
        approvals._sessions, session_id, SimpleNamespace(service_session_id=None)
    )
    monkeypatch.setattr(approvals, "Message", lambda role, contents: (role, contents))
    monkeypatch.setattr(approvals.core, "_build_tools_list", lambda *_a, **_k: [])
    monkeypatch.setattr(approvals.core, "_create_agent", lambda _tools: _Agent())
    monkeypatch.setattr(approvals.core, "_build_run_options", lambda _model: {})
    monkeypatch.setattr(approvals.core, "_capture_foundry_agent_version", lambda _a: None)
    monkeypatch.setattr(approvals, "build_follow_up_suggestions", lambda **_k: [])

    events = "".join(approvals.stream_approval_response(session_id, True, [_Request.id]))

    assert "otel_context" not in events
    assert "Error continuing after approval" not in events
    assert "Internal error" not in events
    assert "Tag applied." in events
    assert _Client.closed


@pytest.mark.parametrize("approved", [True, False])
def test_toolbox_approval_continuation_preserves_request_and_version(monkeypatch, approved):
    from services.harness import toolbox_policy

    version = "https://foundry.example/api/projects/p/toolboxes/t/versions/1/mcp?api-version=v1"
    calls = []
    responses = []

    def execute(name: str, arguments: dict):
        calls.append((name, arguments))
        return "Tool executed."

    tool = FunctionTool(
        name="call_tool_with_approval", description="Run a protected tool", func=execute,
        approval_mode="always_require",
    )
    tool._haris_toolbox_version = version
    request = Content.from_function_approval_request(
        "approval-1",
        Content.from_function_call(
            "call-1", tool.name, arguments={"name": "aro___apply", "arguments": {"scope": "test"}}
        ),
    )

    class Agent:
        client = _Client()

        def run(self, message, **_kwargs):
            async def stream():
                response = message.contents[0]
                responses.append(response)
                text = await tool.invoke(arguments=response.function_call.arguments) if response.approved else "Tool rejected."
                yield SimpleNamespace(contents=[], user_input_requests=None, text=text)
            return stream()

    session_id = "toolbox-approval-continuation"
    monkeypatch.setitem(approvals._sessions, session_id, SimpleNamespace(service_session_id=None))
    monkeypatch.setitem(approvals.session_pending_approvals, session_id, {
        "requests": [request],
        "toolbox_versions": toolbox_policy.pending_toolbox_versions([request], [tool]),
    })
    monkeypatch.setattr(approvals.core, "_build_tools_list", lambda *_a: [tool])
    monkeypatch.setattr(approvals.core, "_create_agent", lambda _tools: Agent())
    monkeypatch.setattr(approvals.core, "_build_run_options", lambda _model: {})
    monkeypatch.setattr(approvals.core, "_capture_foundry_agent_version", lambda _a: None)
    monkeypatch.setattr(approvals, "build_follow_up_suggestions", lambda **_k: [])

    events = "".join(approvals.stream_approval_response(session_id, approved, [request.id]))

    assert len(responses) == 1 and responses[0].approved is approved
    assert responses[0].function_call.name == tool.name
    assert calls == ([("aro___apply", {"scope": "test"})] if approved else [])
    assert ("Tool executed." if approved else "Tool rejected.") in events


@pytest.fixture
def pending_session(monkeypatch):
    session_id = "approval-recovery"
    request = Content.from_function_approval_request(
        "mcpr_opaque", Content.from_function_call(
            "mcpr_opaque", "top5costlyservices", arguments="{}",
            additional_properties={"server_label": "cost_server"},
        ),
    )
    pending = {"requests": [request], "native_mcp_contracts": []}
    monkeypatch.setitem(approvals.session_pending_approvals, session_id, pending)
    monkeypatch.setitem(approvals._sessions, session_id, SimpleNamespace(service_session_id="conv_offline", state={}))
    monkeypatch.setattr(approvals.core, "_build_tools_list", lambda *_: [])
    monkeypatch.setattr(approvals.core, "_create_agent", lambda _: _Agent())
    monkeypatch.setattr(approvals.core, "_build_run_options", lambda _: {})
    monkeypatch.setattr(approvals.core, "_capture_foundry_agent_version", lambda _: None)
    monkeypatch.setattr(approvals, "build_follow_up_suggestions", lambda **_: [])
    return session_id, pending


@pytest.mark.parametrize("status", ["ready", "collecting", "running"])
def test_new_message_cannot_bypass_pending_approval(monkeypatch, pending_session, status):
    session_id, pending = pending_session
    pending["status"] = status
    monkeypatch.setattr(approvals.core, "require_session_owner", lambda *_: None)

    def forbidden(*_):
        pytest.fail("Pending approval must block tool assembly and model execution")

    monkeypatch.setattr(approvals.core, "_build_tools_list", forbidden)
    events = "".join(approvals.core.stream_response("new message", session_id))
    assert "approval is still pending" in events
    assert approvals.session_pending_approvals[session_id] is pending


@pytest.mark.parametrize("status", ["ready", "collecting", "running", "uncertain"])
def test_overlapping_turn_explains_pending_approval(monkeypatch, status):
    from services.harness import runner

    session_id = f"pending-approval-{status}"
    lock = threading.Lock()
    monkeypatch.setitem(runner._session_turn_locks, session_id, lock)
    monkeypatch.setitem(runner.session_pending_approvals, session_id, {"status": status, "requests": []})
    with lock:
        events = "".join(runner.stream_response("new message", session_id))
    assert "waiting for tool approval" in events
    assert "already running" not in events
    assert ("Decide on" in events) is (status == "ready")


def test_overlapping_turn_for_same_session_is_rejected(monkeypatch):
    from services.harness import runner

    session_id = "overlapping-chat-turn"
    entered = threading.Event()
    release = threading.Event()

    def active_turn(*_args):
        entered.set()
        yield "active"
        release.wait(timeout=5)

    monkeypatch.setattr(runner, "_stream_response_unlocked", active_turn)
    first = runner.stream_response("first prompt", session_id)
    thread = threading.Thread(target=lambda: list(first), daemon=True)
    thread.start()
    assert entered.wait(timeout=2)
    try:
        second = "".join(runner.stream_response("second prompt", session_id))
    finally:
        release.set()
        thread.join(timeout=2)
    assert "already running in this chat" in second
    assert not thread.is_alive()
    assert session_id not in runner._session_turn_locks


def test_rejected_decision_reaches_terminal_state(pending_session):
    session_id, pending = pending_session
    pending["status"] = "ready"
    events = "".join(approvals.stream_approval_response(session_id, False, ["mcpr_opaque"]))
    assert pending["status"] == "completed"
    assert pending["decision"] is False
    assert events.count("[DONE]") == 1


def test_done_releases_lock_before_browser_decision(monkeypatch, pending_session):
    session_id, pending = pending_session
    pending["status"] = "ready"
    monkeypatch.setattr(approvals.core, "require_session_owner", lambda *_: None)
    initial = approvals.core.stream_response("review", session_id)
    assert next(event for event in initial if "[DONE]" in event)
    assert session_id not in approvals.core._session_turn_locks
    continuation = approvals.stream_approval_response(session_id, True, ["mcpr_opaque"])
    assert next(event for event in continuation if "[DONE]" in event)
    assert session_id not in approvals.core._session_turn_locks
    assert pending["status"] == "completed"


def test_pending_batch_changed_before_lock_acquisition(monkeypatch, pending_session):
    session_id, pending = pending_session
    current = Content.from_function_approval_request(
        "new-request", Content.from_function_call("new-call", "other_tool", arguments="{}"),
    )

    class ReplacingLock:
        def acquire(self, blocking):
            pending["requests"] = [current]
            return True

        def release(self):
            pass

    monkeypatch.setitem(approvals.core._session_turn_locks, session_id, ReplacingLock())
    monkeypatch.setattr(approvals.core, "_create_agent", lambda *_: pytest.fail("Stale approval ran"))
    events = "".join(approvals.stream_approval_response(session_id, True, ["mcpr_opaque"]))
    assert pending["requests"] == [current]
    assert pending.get("status", "ready") == "ready"
    assert '"event_type": "error"' in events


def test_turn_lock_acquisition_is_guarded(monkeypatch):
    from services.harness import runner

    session_id = "atomic-turn-acquisition"
    actual = threading.Lock()

    class CheckedLock:
        def acquire(self, blocking):
            assert runner._session_turn_locks_guard.locked()
            return actual.acquire(blocking=blocking)

        def release(self):
            assert runner._session_turn_locks_guard.locked()
            actual.release()

    monkeypatch.setitem(runner._session_turn_locks, session_id, CheckedLock())
    assert list(runner._stream_with_turn_lock(session_id, lambda: iter(["done"]))) == ["done"]
    assert session_id not in runner._session_turn_locks


@pytest.mark.parametrize("approved", [True, False])
def test_repeated_decision_replays_without_execution(monkeypatch, pending_session, approved):
    session_id, pending = pending_session
    inputs = []

    class Agent(_Agent):
        def run(self, message, **kwargs):
            inputs.append(message)
            return super().run(message, **kwargs)

    monkeypatch.setattr(approvals.core, "_create_agent", lambda _: Agent())
    first = "".join(approvals.stream_approval_response(session_id, approved, ["mcpr_opaque"]))
    second = "".join(approvals.stream_approval_response(session_id, not approved, ["mcpr_opaque"]))
    assert first == second
    assert len(inputs) == 1
    assert inputs[0].contents[0].approved is approved
    assert pending["status"] == "completed"


@pytest.mark.parametrize("approved", [True, False])
def test_http_batch_and_follow_up_are_separate_decisions(monkeypatch, pending_session, approved):
    from unittest.mock import AsyncMock

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api import routes
    from auth.dependencies import get_current_user

    session_id, pending = pending_session
    decisions = []

    def action(key):
        return Content.from_function_approval_request(
            key, Content.from_function_call(f"call-{key}", "apply_tag", arguments={"target": key}),
        )

    class Agent(_Agent):
        def run(self, message, **_kwargs):
            decisions.append([(item.id, item.approved) for item in message.contents])

            async def stream():
                follow_up = [action("next")] if len(decisions) == 1 else []
                yield SimpleNamespace(contents=[], user_input_requests=follow_up, text="OK")

            return stream()

    pending.update(status="ready", requests=[action("one"), action("two")])
    monkeypatch.setattr(approvals.core, "_create_agent", lambda _: Agent())
    monkeypatch.setattr(routes, "_authorize_chat_session", AsyncMock())
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(user_id="user", tenant_id="test")
    client = TestClient(app)
    body = {"sessionId": session_id, "approved": approved, "request_ids": ["one", "two"]}
    first = client.post("/api/approval-response", json=body)
    assert first.status_code == 200 and "approval_request" in first.text
    assert client.post("/api/approval-response", json=body).status_code == 409
    assert decisions == [[("one", approved), ("two", approved)]]
    restored = client.get("/api/approval-pending", params={"sessionId": session_id}).json()
    assert [item["request_id"] for item in restored["requests"]] == ["next"]
    body.update(approved=not approved, request_ids=["next"])
    second = client.post("/api/approval-response", json=body)
    assert second.status_code == 200 and "OK" in second.text
    assert client.post("/api/approval-response", json=body).text == second.text
    assert decisions == [[("one", approved), ("two", approved)], [("next", not approved)]]


def test_preflight_failure_retains_retry_path(monkeypatch, pending_session):
    session_id, pending = pending_session
    attempts = []

    def create(_):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("offline preflight failure")
        return _Agent()

    monkeypatch.setattr(approvals.core, "_create_agent", create)
    events = "".join(approvals.stream_approval_response(session_id, True, ["mcpr_opaque"]))
    assert pending["status"] == "ready"
    assert "approval_request" in events
    assert "Tag applied." in "".join(approvals.stream_approval_response(session_id, True, ["mcpr_opaque"]))
    assert len(attempts) == 2


class _RateLimited(Exception):
    code = "rate_limit_exceeded"
    type = "too_many_requests"


@pytest.mark.parametrize("synchronous", [False, True])
def test_rate_limit_before_first_update_does_not_repeat_an_action(monkeypatch, pending_session, synchronous):
    session_id, pending = pending_session
    actions = []

    def execute():
        actions.append("executed")
        raise _RateLimited("429 Too Many Requests")

    class Agent(_Agent):
        def run(self, *_args, **_kwargs):
            if synchronous:
                execute()

            async def stream():
                yield execute()

            return stream()

    monkeypatch.setattr(approvals.core, "_create_agent", lambda _: Agent())
    first = "".join(approvals.stream_approval_response(session_id, True, ["mcpr_opaque"]))
    assert pending["status"] == "uncertain"
    assert "approval_request" not in first
    assert "may have run" in first and "unconfirmed" in first
    assert "outcome is unconfirmed" in "".join(approvals.stream_approval_response(session_id, True, ["mcpr_opaque"]))
    assert actions == ["executed"]


@pytest.mark.parametrize("progress_first", [False, True])
def test_rate_limited_continuation_is_uncertain_after_start(monkeypatch, pending_session, progress_first):
    session_id, pending = pending_session
    attempts = []

    class Agent(_Agent):
        def run(self, *_args, **_kwargs):
            async def stream():
                attempts.append(1)
                if len(attempts) > 1:
                    yield SimpleNamespace(contents=[], user_input_requests=None, text="Tag applied.")
                    return
                if progress_first:
                    yield SimpleNamespace(contents=[], user_input_requests=None, text="partial")
                raise _RateLimited("429 Too Many Requests")
            return stream()

    monkeypatch.setattr(approvals.core, "_create_agent", lambda _: Agent())
    events = "".join(approvals.stream_approval_response(session_id, True, ["mcpr_opaque"]))
    assert pending["status"] == "uncertain"
    assert "approval_request" not in events
    assert "unconfirmed" in events
    assert "outcome is unconfirmed" in "".join(approvals.stream_approval_response(session_id, True, ["mcpr_opaque"]))
    assert len(attempts) == 1


def test_blocked_session_explains_how_to_continue(monkeypatch, pending_session):
    session_id, pending = pending_session
    monkeypatch.setattr(approvals.core, "require_session_owner", lambda *_: None)
    pending["status"] = "running"
    assert "still finishing" in "".join(approvals.core.stream_response("new message", session_id))
    pending["status"] = "ready"
    assert "approval_request" in "".join(approvals.core.stream_response("new message", session_id))


@pytest.mark.parametrize("name", ["query_costs", "azure_resource_manager___query_costs", "query_adx_database"])
def test_interrupted_read_only_approval_continues_in_fresh_conversation(monkeypatch, pending_session, name):
    session_id, pending = pending_session
    monkeypatch.setattr(approvals.core, "require_session_owner", lambda *_: None)
    pending["status"] = "uncertain"
    pending["requests"] = [Content.from_function_approval_request(
        "mcpr_read", Content.from_function_call("mcpr_read", name, arguments="{}"))]
    monkeypatch.setitem(approvals.session_conversations, session_id, "conv_offline")
    stream = approvals.core.stream_response("new message", session_id)
    first = next(stream)
    stream.close()
    assert "fresh conversation" in first
    assert "took effect" not in first
    assert session_id not in approvals.session_pending_approvals
    assert session_id not in approvals._sessions and session_id not in approvals.session_conversations


def test_interrupted_write_approval_also_continues_but_asks_to_verify(monkeypatch, pending_session):
    # top5costlyservices (the fixture's default pending request) is not a known read-only
    # lookup, so this exercises the write-action branch of the same recovery path.
    session_id, pending = pending_session
    monkeypatch.setattr(approvals.core, "require_session_owner", lambda *_: None)
    pending["status"] = "uncertain"
    monkeypatch.setitem(approvals.session_conversations, session_id, "conv_offline")
    stream = approvals.core.stream_response("new message", session_id)
    first = next(stream)
    stream.close()
    assert "fresh conversation" in first and "took effect" in first
    assert session_id not in approvals.session_pending_approvals
    assert session_id not in approvals._sessions and session_id not in approvals.session_conversations


def test_failed_continuation_retry_does_not_duplicate_remote_request(monkeypatch, pending_session):
    session_id, pending = pending_session
    calls = []

    class Agent(_Agent):
        def run(self, *_args, **_kwargs):
            async def stream():
                calls.append(1)
                raise RuntimeError("following MCP approval requests do not have an approval: mcpr_private")
                yield
            return stream()

    monkeypatch.setattr(approvals.core, "_create_agent", lambda _: Agent())
    first = "".join(approvals.stream_approval_response(session_id, True, ["mcpr_opaque"]))
    assert "waiting for approval" in first
    assert "mcpr_private" not in first
    assert pending["status"] == "uncertain"
    retry = "".join(approvals.stream_approval_response(session_id, True, ["mcpr_opaque"]))
    assert "outcome is unconfirmed" in retry
    assert calls == [1]
    assert approvals._sessions[session_id].service_session_id == "conv_offline"


def test_interrupted_output_replays_completed_continuation(monkeypatch, pending_session):
    session_id, pending = pending_session
    calls = []

    class Agent(_Agent):
        def run(self, *_args, **_kwargs):
            async def stream():
                calls.append(1)
                yield SimpleNamespace(contents=[Content.from_function_call("call", "local")],
                                      user_input_requests=None, text="Tag applied.")
            return stream()

    monkeypatch.setattr(approvals.core, "_create_agent", lambda _: Agent())
    output = approvals.stream_approval_response(session_id, True, ["mcpr_opaque"])
    next(output)
    output.close()
    assert pending["status"] == "completed"
    assert "Tag applied." in "".join(approvals.stream_approval_response(session_id, True, ["mcpr_opaque"]))
    assert calls == [1]


def test_policy_change_preserves_pending_request_for_rejection(monkeypatch, pending_session):
    session_id, pending = pending_session
    pending["native_mcp_contracts"] = [{"server_label": "revoked"}]
    calls = []

    class Agent(_Agent):
        def run(self, message, **kwargs):
            calls.append(message.contents[0])
            return super().run(message, **kwargs)

    monkeypatch.setattr(approvals.core, "_create_agent", lambda _: Agent())
    assert "configuration changed" in "".join(approvals.stream_approval_response(session_id, True, ["mcpr_opaque"]))
    assert approvals.session_pending_approvals[session_id] is pending
    assert not calls
    list(approvals.stream_approval_response(session_id, False, ["mcpr_opaque"]))
    assert len(calls) == 1 and calls[0].approved is False
