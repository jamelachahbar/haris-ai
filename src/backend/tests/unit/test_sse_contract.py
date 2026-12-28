"""Wire-level contract and backward-compatible runner imports."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import TypeAdapter, ValidationError

from models.sse_contract import (
    CONTRACT_VERSION,
    AnomalySummary,
    ApprovalRequest,
    ChartBlock,
    Done,
    ErrorEvent,
    FollowUps,
    Provenance,
    SseEvent,
    SystemMessage,
    TextDelta,
    ThinkingStep,
    TokenUsage,
    ToolCallStart,
    ToolResult,
    UiBlock,
    contract_schema,
    encode_sse,
)
from services import agent_runner
from services.harness import runner
from services.harness.sse import format_done, format_tool_result


def test_stream_timing_separates_model_token_from_delivered_chart(monkeypatch, caplog):
    from services.harness import sse

    ticks = iter([10.0, 10.2, 11.5, 12.0])
    monkeypatch.setattr(sse.time, "perf_counter", lambda: next(ticks))
    timing = sse.StreamTiming()
    timing.observe_sse(encode_sse(SystemMessage(content="Working")))
    timing.observe_sse(encode_sse(ToolResult(content="Done")))
    timing.observe_sse(encode_sse(ChartBlock(chart_data="base64", chart_format="png", chart_type="anomaly")))
    timing.mark_token()
    timing.mark_token()
    timing.observe_sse(encode_sse(TextDelta(content="Result")))
    assert timing.first_output_ms == pytest.approx(200)
    assert timing.ttft_ms == pytest.approx(1500)
    with caplog.at_level("INFO", logger=sse.__name__):
        timing.log("chat")
    assert "ttft_ms=1500.0 first_output_ms=200.0 total_ms=2000.00" in caplog.text
    assert "base64" not in caplog.text


def test_stream_timing_without_model_text_stays_unmeasured(monkeypatch):
    from services.harness import sse

    ticks = iter([10.0, 10.5])
    monkeypatch.setattr(sse.time, "perf_counter", lambda: next(ticks))
    timing = sse.StreamTiming()
    for event in ("invalid", "data: {", encode_sse(ErrorEvent(error="blocked")), encode_sse(Done())):
        timing.observe_sse(event)
    assert timing.ttft_ms is None
    assert timing.first_output_ms is None
    timing.observe_sse(encode_sse(TextDelta(content="Answer")))
    assert timing.first_output_ms == pytest.approx(500)


def test_facade_shares_runner_state_and_public_functions():
    assert agent_runner is runner
    assert agent_runner.stream_response is runner.stream_response
    assert agent_runner.stream_approval_response is runner.stream_approval_response
    assert agent_runner.load_prompt is runner.load_prompt
    assert agent_runner.get_mcp_tool_functions_cached is runner.get_mcp_tool_functions_cached


def test_leaf_modules_import_independently():
    result = subprocess.run(
        [sys.executable, "-c",
         "import services.harness.tool_registry; "
         "import services.harness.prompts; "
         "import services.harness.approvals"],
        cwd=Path(__file__).resolve().parents[2],
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("event", [
    TextDelta(content="hello"),
    ThinkingStep(content="checking costs"),
    SystemMessage(content="status"),
    ToolCallStart(content="Running query..."),
    ApprovalRequest(content='{"request_id":"123"}'),
    UiBlock(content='{"type":"mcp_ui"}'),
    ChartBlock(chart_data="base64", chart_format="png", chart_type="anomaly"),
    AnomalySummary(content='{"type":"anomaly_summary"}'),
    FollowUps(content='{"suggestions":[]}'),
    ErrorEvent(error="offline"),
    TokenUsage(token_usage={"total": 10}, context_usage={"percentage_used": 5}),
    ToolResult(content="query completed", provenance=Provenance(
        source="ADX", scope="subscription", window="2026-09",
        currency="USD", as_of="2026-10-01", query_hash="abc123",
    )),
    Done(),
])
def test_events_round_trip(event):
    encoded = encode_sse(event)
    assert encoded.startswith("data: ") and encoded.endswith("\n\n")
    body = json.loads(encoded[6:-2])
    assert body["contract_version"] == CONTRACT_VERSION
    assert TypeAdapter(SseEvent).validate_python(body) == event


def test_provenance_is_optional_on_tool_results():
    assert "provenance" not in json.loads(format_tool_result("query")[6:-2])
    assert json.loads(format_done()[6:-2])["content"] == "[DONE]"
    with pytest.raises(ValidationError):
        ToolResult(provenance={"query_hash": 123})


def test_activity_metadata_is_optional_and_correlated():
    from models.sse_contract import ToolActivity

    activity = ToolActivity(call_id="call-1", tool_name="call_tool", source="Toolbox",
                            target_tool="learn.microsoft_docs_search", inputs={"query": "gateway"})
    started = json.loads(encode_sse(ToolCallStart(activity=activity))[6:-2])
    completed = json.loads(encode_sse(ToolResult(activity=activity.model_copy(update={
        "phase": "completed", "duration_ms": 12,
    })))[6:-2])
    assert started["activity"]["call_id"] == completed["activity"]["call_id"] == "call-1"
    assert completed["activity"]["duration_ms"] == 12
    assert "activity" not in json.loads(encode_sse(ToolCallStart())[6:-2])
    assert "activity" not in json.loads(format_tool_result("query")[6:-2])
    with pytest.raises(ValidationError):
        ToolActivity(call_id="call-1", tool_name="query", phase="thinking")


def test_activity_tracker_resolves_toolbox_and_bounds_details():
    from types import SimpleNamespace

    from services.harness.sse import ToolActivityTracker

    tracker = ToolActivityTracker([SimpleNamespace(name="call_tool", _haris_toolbox_version="private")])
    arguments = {"name": "learn.microsoft_docs_search", "arguments": {
        "query": "gateway", "token": "SENSITIVE", "scope": "Bearer SENSITIVE",
        "search": "https://private.example?sig=SENSITIVE", "limit": 4,
    }}
    started = tracker.start("call-1", "call_tool", arguments)
    assert tracker.start("call-1", "call_tool", arguments) is None
    event = json.loads(tracker.result("call-1", "call_tool", arguments,
                                    {"content": [{"text": "SENSITIVE"}]}, None)[6:-2])
    assert "SENSITIVE" not in started + json.dumps(event)
    assert "private.example" not in started + json.dumps(event)
    assert event["activity"]["target_tool"] == "learn.microsoft_docs_search"
    assert event["activity"]["source"] == "Toolbox"
    assert event["activity"]["inputs"] == {
        "query": "gateway", "scope": "[redacted]", "search": "[redacted]", "limit": 4,
    }
    assert event["activity"]["result_summary"] == "Received 1 content."
    assert event["activity"]["duration_ms"] >= 0
    assert tracker.start("call-2", "call_tool", arguments) is not None
    assert ToolActivityTracker([])._activity("local", "call_tool", arguments, "running").target_tool is None


@pytest.mark.parametrize("query", [
    '{"password":"short-secret"}',
    r'{"url":"https:\/\/private.example\/path"}',
    'find {"api_key":"short-secret"}',
    r'find {\"api_key\":\"short-secret\"}',
    r'find https:\/\/private.example\/path',
    '[{"nested":{"token":"short-secret"}}]',
])
def test_activity_tracker_redacts_encoded_inputs(query):
    from services.harness.sse import ToolActivityTracker

    tracker = ToolActivityTracker([])
    arguments = {"query": query}
    started = tracker.start("encoded", "search", arguments)
    completed = tracker.result("encoded", "search", arguments, {"private": query}, None)
    assert "short-secret" not in started + completed
    assert "private.example" not in started + completed
    assert json.loads(started[6:-2])["activity"]["inputs"]["query"] == "[redacted]"
    assert json.loads(completed[6:-2])["activity"]["inputs"]["query"] == "[redacted]"


def test_activity_tracker_carries_approval_state_without_executing_tools():
    from types import SimpleNamespace

    from services.harness.sse import ToolActivityTracker

    call = SimpleNamespace(call_id="call-1", name="call_tool_with_approval",
                           arguments='{"name":"cost.query","arguments":{"query":"costs"}}')
    request = SimpleNamespace(id="approval-1", function_call=call)
    tools = [SimpleNamespace(name=call.name, _haris_toolbox_version="private")]
    tracker = ToolActivityTracker(tools)
    waiting = json.loads(tracker.approval(request)[6:-2])["activity"]
    assert waiting["phase"] == "awaiting_approval"
    assert waiting["call_id"] == "call-1"
    assert waiting["target_tool"] == "cost.query"
    resumed = ToolActivityTracker(tools, tracker.state)
    resumed.decide([request], False)
    event = json.loads(resumed.result("call-1", call.name, {}, None, None)[6:-2])
    assert event["activity"]["phase"] == "rejected"
    assert event["activity"]["target_tool"] == "cost.query"


def test_activity_actual_payload_preserves_query_and_rows():
    from services.harness.sse import ToolActivityTracker

    tracker = ToolActivityTracker([])
    arguments = {"query_adxquery": 'Costs | where Service == "Compute"', "options": {"top": 2}}
    started = json.loads(tracker.start("payload", "query_adx_database", arguments)[6:-2])
    result = {"rows": [{"service": "Compute", "cost": 12}], "provenance": {"source": "ADX"}}
    completed = json.loads(tracker.result("payload", "query_adx_database", {}, result, None)[6:-2])
    assert json.loads(started["activity"]["input_payload"]) == arguments
    assert json.loads(completed["activity"]["result_payload"]) == result
    assert completed["activity"]["input_payload_truncated"] is False
    assert completed["activity"]["result_payload_truncated"] is False


@pytest.mark.parametrize("result", [
    {"rows": [{"cost": 12}], "count": 1}, [1, "Compute", True, None],
    42, 3.5, False, "", 'Reference: Costs | where Service == "Compute"',
])
def test_activity_payload_actual_value_types(result):
    from services.harness.sse import ToolActivityTracker

    event = json.loads(ToolActivityTracker([]).result("values", "lookup", {}, result, None)[6:-2])
    activity = event["activity"]
    assert activity["result_payload_truncated"] is False
    if isinstance(result, str):
        assert activity["result_payload"] == result
    else:
        assert json.loads(activity["result_payload"]) == result
    assert TypeAdapter(SseEvent).validate_python(event).activity.result_payload == activity["result_payload"]


def test_activity_payload_decodes_toolbox_arguments_and_json_response():
    from types import SimpleNamespace

    from services.harness.sse import ToolActivityTracker

    tracker = ToolActivityTracker([SimpleNamespace(name="call_tool", _haris_toolbox_version="v1")])
    inner = {"query_adxquery": 'Costs | where Service == "Compute"', "database": "billing"}
    arguments = {"name": "query_adx_database", "arguments": json.dumps(inner)}
    started = json.loads(tracker.start("toolbox-payload", "call_tool", arguments)[6:-2])
    activity = started["activity"]
    assert activity["target_tool"] == "query_adx_database"
    assert json.loads(activity["input_payload"]) == inner
    event = json.loads(tracker.result("toolbox-payload", "call_tool", {},
                                    json.dumps({"rows": [{"cost": 12}]}), None)[6:-2])
    assert event["activity"]["result_payload"] == '{\n  "rows": [\n    {\n      "cost": 12\n    }\n  ]\n}'


@pytest.mark.parametrize("private", [
    {"nested": [{"API.Key": "short-secret", "safe": 2}]},
    {"accessToken": "short-secret", "connection_string": "short-secret"},
    {"Cookie": "short-secret", "Authorization": "short-secret", "password": "short-secret"},
    {"chain_of_thought": "short-secret", "reasoning": "short-secret", "headers": {"other": "short-secret"}},
    {"errorMessage": "short-secret", "error": {"message": "short-secret"}},
    '{"nested":[{"api_key":"short-secret"}],"safe":2}',
    r'find {\"api_key\":\"short-secret\"}',
    r'find {\"api\u005fkey\":\"short-secret\"}',
    'Authorization: Bearer short-secret', 'Basic short-secret',
    'eyJhbGciOiJIUzI1NiJ9.eyJwcml2YXRlIjoic2hvcnQtc2VjcmV0In0.signature',
    'https://user:short-secret@example.com/path',
    'https://example.com/path?sig=short-secret&sv=2026',
    'https://example.com/path?api%5Fkey=short-secret',
    'https%3A%2F%2Fexample.com%2Fpath%3Fsig%3Dshort-secret',
    r'{"url":"https:\/\/private.example\/path?sig=short-secret"}',
])
def test_activity_payload_redacts_credentials_and_private_metadata(private):
    from services.harness.sse import ToolActivityTracker

    tracker = ToolActivityTracker([])
    started = tracker.start("privacy", "lookup", {"value": private})
    completed = tracker.result("privacy", "lookup", {}, {"data": private, "rows": [1]}, None)
    wire = started + completed
    assert "short-secret" not in wire
    assert "eyJhbGciOiJIUzI1NiJ9" not in wire
    assert "private.example" not in wire
    assert json.loads(completed[6:-2])["activity"]["result_payload"]


def test_activity_payload_long_reference_is_real_prefix_and_scans_beyond_preview():
    from services.harness.sse import ToolActivityTracker

    reference = ("KQL reference: Costs | summarize sum(Cost) by Service.\n" * 500)[:24159]
    tracker = ToolActivityTracker([])
    activity = json.loads(tracker.result("reference", "get_kql_reference", {}, reference, None)[6:-2])["activity"]
    assert activity["result_payload"] == reference[:8192]
    assert activity["result_payload_truncated"] is True
    protected = reference + '\napi_key="short-secret"'
    activity = json.loads(tracker.result("protected", "lookup", {}, protected, None)[6:-2])["activity"]
    assert activity["result_payload"] == "[redacted]"


@pytest.mark.parametrize("kind", ["cycle", "nodes", "depth", "text", "binary", "exception", "keys"])
def test_activity_payload_bounded_inspection(kind):
    from services.harness.sse import ToolActivityTracker

    if kind == "cycle":
        result = ["safe"]
        result.append(result)
    elif kind == "nodes":
        result = [{"row": index} for index in range(2000)]
    elif kind == "depth":
        result = "safe"
        for _ in range(20):
            result = {"nested": result}
    elif kind == "text":
        result = "safe " * 14000 + "api_key=short-secret"
    elif kind == "binary":
        result = b"short-secret"
    elif kind == "exception":
        result = RuntimeError("short-secret")
    else:
        result = {"{}": 1, "long" * 100: "short-secret"}
    activity = json.loads(ToolActivityTracker([]).result("bounded", "lookup", {}, result, None)[6:-2])["activity"]
    assert len(activity["result_payload"]) <= 8192
    assert "short-secret" not in activity["result_payload"]
    assert activity["result_payload_truncated"] is True


@pytest.mark.parametrize("explicit", [True, False])
def test_activity_payload_failure_uses_safe_projection(explicit):
    from services.harness.sse import MCPToolError, ToolActivityTracker

    result = {"isError": True, "error": {"status_code": 403, "message": "short-secret"}}
    error = MCPToolError(403) if explicit else None
    event = json.loads(ToolActivityTracker([]).result("failed", "lookup", {}, result, error)[6:-2])
    assert event["activity"]["phase"] == event["status"] == "failed"
    assert json.loads(event["activity"]["result_payload"]) == {"category": "permissions", "status_code": 403}
    assert "short-secret" not in json.dumps(event)


@pytest.mark.parametrize("authorization", ["Bearer short-secret", "Basic short-secret"])
def test_activity_payload_suppresses_known_authorization_echo(authorization):
    from services.harness.sse import ToolActivityTracker

    tracker = ToolActivityTracker([])
    tracker.start("echo", "lookup", {"headers": {"Authorization": authorization}})
    event = tracker.result("echo", "lookup", {}, {"data": "short-secret"}, None)
    assert "short-secret" not in event
    assert json.loads(json.loads(event[6:-2])["activity"]["result_payload"])["data"] == "[redacted]"


@pytest.mark.parametrize("kind", [
    "padding", "reversed", "cycle", "depth", "text", "private_text", "serialized_nodes",
    "serialized_depth", "fragments", "unsupported", "invalid_key",
])
def test_activity_payload_incomplete_secret_inspection_omits_echo(kind):
    from services.harness.sse import ToolActivityTracker

    arguments = {"headers": {"Authorization": "Bearer s3cr3t"}, "padding": list(range(1024))}
    if kind == "reversed":
        arguments = dict(reversed(list(arguments.items())))
    elif kind == "cycle":
        arguments["padding"] = arguments
    elif kind == "depth":
        arguments["padding"] = "safe"
        for _ in range(14):
            arguments["padding"] = {"nested": arguments["padding"]}
    elif kind == "text":
        arguments["padding"] = "safe " * 14000
    elif kind == "private_text":
        arguments["headers"]["other"] = "safe " * 14000
    elif kind == "serialized_nodes":
        arguments["padding"] = json.dumps(list(range(1024)))
    elif kind == "serialized_depth":
        arguments["padding"] = json.dumps("safe")
        for _ in range(14):
            arguments["padding"] = json.dumps(arguments["padding"])
    elif kind == "fragments":
        arguments["padding"] = "[" * 129
    elif kind == "unsupported":
        arguments["padding"] = b"s3cr3t"
    elif kind == "invalid_key":
        arguments["padding"] = {"long" * 100: "s3cr3t"}
    tracker = ToolActivityTracker([])
    started = tracker.start("incomplete", "lookup", arguments)
    completed = tracker.result("incomplete", "lookup", {}, {"data": "s3cr3t"}, None)
    assert "s3cr3t" not in started + completed
    for wire in (started, completed):
        activity = json.loads(wire[6:-2])["activity"]
        assert activity["inputs"] == {}
        assert "omitted" in activity["input_payload"]
        assert activity["input_payload_truncated"] is True
    activity = json.loads(completed[6:-2])["activity"]
    assert "omitted" in activity["result_payload"]
    assert activity["result_payload_truncated"] is True


@pytest.mark.parametrize("credential", ["s3cr3t", "%73%33%63%72%33%74"])
@pytest.mark.parametrize("echo", ["s3cr3t", "%73%33%63%72%33%74"])
@pytest.mark.parametrize("container", ["json", "assignment", "url"])
def test_activity_payload_serialized_credential_echo_is_redacted(credential, echo, container):
    from services.harness.sse import ToolActivityTracker

    value = {"json": json.dumps({"token": credential}), "assignment": "password=" + credential,
             "url": "https://private.example/path?sig=" + credential}[container]
    tracker = ToolActivityTracker([])
    started = tracker.start("serialized", "lookup", {
        "value": value, "query": echo, "scope": "public",
    })
    completed = tracker.result("serialized", "lookup", {}, {"data": echo}, None)
    assert "s3cr3t" not in started + completed
    assert "%73%33%63%72%33%74" not in started + completed
    activity = json.loads(completed[6:-2])["activity"]
    assert activity["inputs"]["query"] == "[redacted]"
    assert activity["inputs"]["scope"] == "public"
    assert json.loads(activity["result_payload"])["data"] == "[redacted]"
    assert activity["result_payload_truncated"] is False


@pytest.mark.parametrize("value", [
    "https://user:s3cr3t@example.com/path",
    "https://user:%73%33%63%72%33%74@example.com/path",
    "https%3A%2F%2Fuser%3As3cr3t%40example.com%2Fpath",
    "https%3A%2F%2Fuser%3A%2573%2533%2563%2572%2533%2574%40example.com%2Fpath",
    "https://example.com/path?sig=s3cr3t&sv=2026",
    "https://example.com/path?token=%73%33%63%72%33%74",
    "https://example.com/path?api%5Fkey=s3cr3t",
    "use Bearer s3cr3t for lookup",
    "use Basic s3cr3t for lookup",
    "Authorization: Bearer s3cr3t",
    'use password="s3cr3t" for lookup',
])
@pytest.mark.parametrize("echo", ["s3cr3t", "%73%33%63%72%33%74"])
def test_activity_payload_explicit_credential_under_benign_field_suppresses_echo(value, echo):
    from services.harness.sse import ToolActivityTracker, _activity_secrets

    tracker = ToolActivityTracker([])
    started = tracker.start("echo", "lookup", {"value": value})
    completed = tracker.result("echo", "lookup", {}, {"data": echo}, None)
    secrets, complete = _activity_secrets({"value": value})
    assert complete is True and "s3cr3t" in secrets
    for wire in (started, completed):
        assert "s3cr3t" not in wire and "%73%33%63%72%33%74" not in wire
        activity = json.loads(wire[6:-2])["activity"]
        assert json.loads(activity["input_payload"])["value"] == "[redacted]"
        assert activity["input_payload_truncated"] is False
        assert TypeAdapter(SseEvent).validate_python(json.loads(wire[6:-2])).activity
    activity = json.loads(completed[6:-2])["activity"]
    assert json.loads(activity["result_payload"])["data"] == "[redacted]"
    assert activity["result_payload_truncated"] is False


@pytest.mark.parametrize("value", [
    "https://user:s3cr3t@[invalid/path",
    "https://example.com/path?" + "&".join(["safe=1"] * 128 + ["sig=s3cr3t"]),
])
def test_activity_payload_unparseable_credential_url_omits_echo(value):
    from services.harness.sse import ToolActivityTracker, _activity_secrets

    tracker = ToolActivityTracker([])
    started = tracker.start("unparseable", "lookup", {"value": value})
    completed = tracker.result("unparseable", "lookup", {}, {"data": "s3cr3t"}, None)
    assert _activity_secrets({"value": value})[1] is False
    assert "s3cr3t" not in started + completed
    for wire in (started, completed):
        activity = json.loads(wire[6:-2])["activity"]
        assert "omitted" in activity["input_payload"]
        assert activity["input_payload_truncated"] is True
    activity = json.loads(completed[6:-2])["activity"]
    assert "omitted" in activity["result_payload"]
    assert activity["result_payload_truncated"] is True


def test_activity_payload_query_credential_preserves_encoded_delimiters():
    from services.harness.sse import ToolActivityTracker, _activity_secrets

    arguments = {"value": "https://example.com/path?signature=s3cr3t%26tail%3Dvalue"}
    tracker = ToolActivityTracker([])
    started = tracker.start("delimiters", "lookup", arguments)
    completed = tracker.result("delimiters", "lookup", {}, {"data": "s3cr3t&tail=value"}, None)
    secrets, complete = _activity_secrets(arguments)
    assert complete is True and "s3cr3t&tail=value" in secrets
    assert "s3cr3t" not in started + completed
    assert json.loads(json.loads(completed[6:-2])["activity"]["result_payload"])["data"] == "[redacted]"


def test_activity_payload_serialized_public_query_remains_useful():
    from services.harness.sse import ToolActivityTracker

    query = {"query": "Costs | summarize sum(Cost) by Service", "top": 2}
    tracker = ToolActivityTracker([])
    started = tracker.start("public-json", "lookup", {"value": json.dumps(query)})
    completed = tracker.result("public-json", "lookup", {}, {"data": query["query"]}, None)
    assert json.loads(json.loads(started[6:-2])["activity"]["input_payload"])["value"] == query
    activity = json.loads(completed[6:-2])["activity"]
    assert json.loads(activity["result_payload"])["data"] == query["query"]
    assert activity["input_payload_truncated"] is False
    assert activity["result_payload_truncated"] is False


def test_activity_secret_collection_reports_complete_and_neutral_budget():
    from services.harness.sse import ToolActivityTracker, _activity_secrets

    secrets, complete = _activity_secrets({"value": '{"token":"s3cr3t"}', "rows": [1, 2]})
    assert complete is True and "s3cr3t" in secrets
    assert _activity_secrets({"rows": list(range(1024))})[1] is False
    reference = ("KQL reference: Costs | summarize sum(Cost) by Service.\n" * 500)[:24159]
    assert _activity_secrets({"reference": reference}) == (set(), True)
    tracker = ToolActivityTracker([])
    tracker.start("complete-reference", "lookup", {"reference": reference})
    activity = json.loads(tracker.result("complete-reference", "lookup", {}, reference, None)[6:-2])["activity"]
    assert activity["result_payload"] == reference[:8192]
    assert activity["result_payload_truncated"] is True


def test_activity_payload_unavailable_and_legacy_contract():
    from models.sse_contract import ToolActivity
    from services.harness.sse import ToolActivityTracker

    tracker = ToolActivityTracker([])
    event = json.loads(tracker.result("unavailable", "lookup", {}, None, None)[6:-2])
    assert "result_payload" not in event["activity"]
    assert "result_payload_truncated" not in event["activity"]
    legacy = ToolActivity(call_id="legacy", tool_name="lookup")
    encoded = json.loads(encode_sse(ToolResult(activity=legacy))[6:-2])
    assert all(field not in encoded["activity"] for field in (
        "input_payload", "result_payload", "input_payload_truncated", "result_payload_truncated",
    ))
    assert TypeAdapter(SseEvent).validate_python(encoded).activity == legacy
    with pytest.raises(ValidationError):
        ToolActivity(call_id="oversized", tool_name="lookup", result_payload="a" * 8193)


def test_checked_in_schema_matches_export():
    path = Path(__file__).resolve().parents[4] / "contracts" / "sse-contract.schema.json"
    schema = contract_schema()
    assert "provenance" in schema["$defs"]["ToolResult"]["properties"]
    assert "provenance" not in schema["$defs"]["ToolResult"].get("required", [])
    assert json.loads(path.read_text(encoding="utf-8")) == schema, (
        "Run python scripts/export_contract.py to regenerate the checked-in SSE schema."
    )


@pytest.mark.parametrize("payload, status, wording", [
    ({"error": {"status_code": 429, "headers": {"Retry-After": "2.2"}}}, 429, "wait 3 seconds"),
    ({"content": [{"type": "text", "text": '{"error":{"code":"AuthorizationFailed","message":"secret=SENSITIVE"}}'}]}, 403, "permission"),
    ({"error": {"code": "AuthenticationFailed"}}, 401, "Reconnect"),
    ({"content": "HTTP 400: secret=SENSITIVE"}, 400, "inputs"),
    ({"error": {"details": [{"statusCode": 404}]}}, 404, "scope"),
    ({"content": "2026-11-29T16:30:17.403 token=SENSITIVE account 429"}, None, "server connection"),
    ({"error": {"code": "SENSITIVE", "message": "https://private.invalid?token=SENSITIVE"}}, None, "server connection"),
])
def test_explicit_mcp_failure_is_safe_and_actionable(payload, status, wording, caplog):
    from services.harness.sse import tool_result_error

    result = json.dumps({"isError": True, **payload})
    error = tool_result_error("cost__get_cost_for_resource", result)
    assert error.status_code == status
    event = json.loads(format_tool_result("cost__get_cost_for_resource", error=error)[6:-2])
    assert event["status"] == "failed"
    assert wording in event["content"]
    assert "SENSITIVE" not in event["content"] + caplog.text
    assert "private.invalid" not in event["content"] + caplog.text
    assert "category=" in caplog.text
    assert "provenance" not in event


@pytest.mark.parametrize("headers, expected", [
    ({"Retry-After": "1.25"}, 1.25),
    ({"retry-after-ms": "1250"}, 1.25),
    ({"X-MS-RETRY-AFTER-MS": "1250"}, 1.25),
    ({"Retry-After": "nan"}, None),
    ({"Retry-After": "-2"}, None),
    ({"Retry-After": "tomorrow"}, None),
    ({}, None),
])
def test_wrapped_model_throttling_uses_only_real_retry_headers(headers, expected):
    from types import SimpleNamespace

    from agent_framework.exceptions import ChatClientException

    from services.harness.sse import format_error
    from utils.retry_handler import is_rate_limit_error, retry_after_seconds

    inner = RuntimeError("SDK sensitive details")
    inner.response = SimpleNamespace(status_code=429, headers=headers)
    outer = ChatClientException("AzureAIClient private deployment private region")
    outer.__cause__ = inner
    inner.__context__ = outer  # SDK chains can contain cycles.
    assert is_rate_limit_error(outer)
    assert retry_after_seconds(outer) == expected
    message = json.loads(format_error(outer)[6:-2])["content"]
    assert "Haris is temporarily rate limited by its AI service." in message
    assert ("wait 2 seconds" if expected else "wait a moment") in message
    assert "private" not in message and "SDK" not in message and "AzureAIClient" not in message


def test_http_date_retry_header_and_non_throttled_error():
    from datetime import UTC, datetime, timedelta
    from email.utils import format_datetime

    from utils.retry_handler import is_rate_limit_error, retry_after_seconds, user_error_message

    error = RuntimeError("HTTP 429 Too Many Requests")
    error.headers = {"Retry-After": format_datetime(datetime.now(UTC) + timedelta(seconds=60))}
    assert 58 <= retry_after_seconds(error) <= 60
    assert not is_rate_limit_error(RuntimeError("2026-11-29T16:30:17.429 resource 429"))
    assert user_error_message(ValueError("Invalid query: missing subscription")) == "Invalid query: missing subscription"


@pytest.mark.parametrize("continuation", [False, True])
async def test_route_fallback_rate_limit_has_visible_content(monkeypatch, continuation):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from api import routes

    error = RuntimeError("AzureAIClient private deployment token quota exceeded")

    def broken_stream(*args):
        yield 'data: {"content":"starting"}\n\n'
        raise error

    monkeypatch.setattr(routes, "_authorize_chat_session", AsyncMock())
    user = SimpleNamespace(user_id="synthetic-owner", tenant_id="synthetic-tenant", username="test")
    if continuation:
        monkeypatch.setitem(routes.session_pending_approvals, "synthetic-fallback", {
            "requests": [SimpleNamespace(id="fallback")], "status": "ready",
        })
        monkeypatch.setattr(routes, "stream_approval_response", broken_stream)
        response = await routes.approval_response(
            routes.ApprovalResponseInput(sessionId="synthetic-fallback", approved=True, request_ids=["fallback"]), user)
    else:
        response = await routes.ask_stream(
            service=SimpleNamespace(stream_conversation=broken_stream), user=user,
            prompt="synthetic", sessionId="synthetic-fallback")
    events = [json.loads(chunk.removeprefix("data: ")) async for chunk in response.body_iterator]
    assert events[-1]["event_type"] == "error"
    assert events[-1]["content"] == "Haris is temporarily rate limited by its AI service. Please wait a moment, then try again."
