import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from agent_framework import Content

from services.harness import approvals, sse


@pytest.mark.parametrize("label", ["passphrase", "Pass phrase", "pass_word", "password"])
def test_activity_omits_inline_credentials(label):
    arguments = {"query": f"find records {label} CANARY"}
    tracker = sse.ToolActivityTracker([])
    assert "CANARY" not in tracker.start("call-1", "query_costs", arguments)
    assert "CANARY" not in tracker.result("call-1", "query_costs", arguments, arguments, None)


@pytest.mark.parametrize("result", [
    "Error: Skill 'missing' not found.",
    "Error: Skill '../../secret\nwith 'quotes'' not found.",
    "Error: Skill name must not be empty.",
    "Error: Skill name cannot be empty.",
    {"isError": True, "error": {"message": "unavailable"}},
    '{"isError": true, "error": {"message": "unavailable"}}',
])
def test_load_skill_failures_produce_failed_events(result):
    error = sse.tool_result_error("load_skill", result)
    assert isinstance(error, Exception)
    event = json.loads(sse.ToolActivityTracker([]).result(
        "call-1", "load_skill", {"skill_name": "missing"}, result, error,
    )[6:-2])
    assert event["status"] == "failed"
    assert event["activity"]["phase"] == "failed"
    assert "secret" not in json.dumps(event)


@pytest.mark.parametrize("name", ["propose_new_skill", "propose_skill_update"])
@pytest.mark.parametrize("result", [
    "Failed to propose skill: Skill store unavailable",
    "Error proposing skill: skill service unavailable.",
    "Error: workflow_steps must contain at least one step.",
    "Skill transaction outcome unknown. Inspect proposed and active skills before retrying.",
])
def test_unsaved_skill_proposals_are_not_shown_as_completed(name, result):
    event = json.loads(sse.ToolActivityTracker([]).result("call-1", name, {}, result, None)[6:-2])
    assert event["status"] == "failed" and event["activity"]["phase"] == "failed"


@pytest.mark.parametrize("name,result", [
    ("load_skill", "# Skill instructions\nError: this is valid guidance."),
    ("load_skill", "Error: Skill 'missing' not found. More guidance follows."),
    ("load_skill", "Error: Skill name must not be empty.\n"),
    ("load_skill", {"isError": False, "error": "valid data"}),
    ("other_tool", "Error: Skill 'missing' not found."),
    ("read_skill_resource", "Error: Skill name must not be empty."),
    ("propose_skill_update", "Skill 'cost-review' proposed successfully (authored by llm). Review your private draft."),
])
def test_unrelated_or_valid_results_are_not_load_failures(name, result):
    assert sse.tool_result_error(name, result) is None
    event = json.loads(sse.ToolActivityTracker([]).result(
        "call-1", name, {}, result, None,
    )[6:-2])
    assert event["status"] == "completed"
    assert event["activity"]["phase"] == "completed"


@pytest.mark.parametrize("local", [False, True])
@pytest.mark.parametrize("skill_name,result,exception,expected_load", [
    ("missing", "Skill instructions", None, True),
    ("missing", "Error: Skill 'missing' not found.", None, False),
    ("../../secret", "Error: Skill '../../secret' not found.", None, False),
    ("", "Error: Skill name must not be empty.", None, False),
    ("missing", {"isError": True, "error": {"message": "unavailable"}}, None, False),
    ("missing", None, RuntimeError("tool failed"), False),
])
def test_approval_stream_records_only_successful_skill_loads(
    monkeypatch, local, skill_name, result, exception, expected_load,
):
    from services import owner_context, skill_eval, tool_steps

    session_id = "approval-skill-test"
    call = SimpleNamespace(type="function_call", call_id="call-1", name="load_skill",
                           arguments={"skill_name": skill_name})
    content = SimpleNamespace(type="function_result", call_id=call.call_id, result=result, exception=exception)
    client = SimpleNamespace(close=AsyncMock())
    evaluator = SimpleNamespace(record_load=Mock())

    async def run(*_args, **_kwargs):
        if local:
            client.local_result(call, content)
        yield SimpleNamespace(contents=[] if local else [call, content], user_input_requests=None, text="")

    def observe_local_approvals(agent_client, _requests, _start, on_result):
        agent_client.local_result = on_result
        return set()

    monkeypatch.setitem(approvals._sessions, session_id, SimpleNamespace(service_session_id=None))
    request = Content.from_function_approval_request(
        "approval-skill", Content.from_function_call(call.call_id, call.name, arguments=call.arguments),
    )
    monkeypatch.setitem(approvals.session_pending_approvals, session_id, {"requests": [request]})
    monkeypatch.setattr(approvals, "_session_last_active", {})
    monkeypatch.setattr(approvals.core, "_build_tools_list", lambda *_args: [])
    monkeypatch.setattr(approvals.core, "_create_agent", lambda _: SimpleNamespace(client=client, run=run))
    monkeypatch.setattr(approvals.core, "_capture_foundry_agent_version", lambda _: None)
    monkeypatch.setattr(approvals.native_mcp, "observe_local_approvals", observe_local_approvals)
    monkeypatch.setattr(approvals, "build_follow_up_suggestions", lambda **_kwargs: [])
    monkeypatch.setattr(skill_eval, "get_skill_evaluator", lambda: evaluator)
    queued = []
    monkeypatch.setattr(tool_steps._writers, "submit", queued.append)
    with owner_context.owner_context("alice", "tenant"):
        owner_context.set_current_auth_source("entra")
        events = [json.loads(event[6:-2]) for event in approvals.stream_approval_response(session_id, True, [request.id])]
    evaluator.record_load.assert_not_called()
    for write in queued:
        write()

    if expected_load:
        evaluator.record_load.assert_called_once_with(session_id, skill_name)
    else:
        evaluator.record_load.assert_not_called()
    result_event = next(event for event in events if event.get("event_type") == "tool_result")
    assert result_event["status"] == ("completed" if expected_load else "failed")
