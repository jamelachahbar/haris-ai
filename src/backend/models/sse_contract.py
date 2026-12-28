"""Versioned wire contract for Haris streaming events."""

import json
from typing import Annotated, Literal, Union

from pydantic import BaseModel, Field, TypeAdapter

CONTRACT_VERSION = "1.0"


class Provenance(BaseModel):
    source: str | None = None
    scope: str | None = None
    window: str | None = None
    currency: str | None = None
    as_of: str | None = None
    query_hash: str | None = None
    row_count: int | None = None
    cost_metric: str | None = None


class StreamEvent(BaseModel):
    role: str = "agent"
    agent: str = "Haris"
    content: str = ""
    streaming: bool = True
    contract_version: Literal["1.0"] = CONTRACT_VERSION


class TextDelta(StreamEvent):
    event_type: Literal["text_delta"] = "text_delta"


class ThinkingStep(StreamEvent):
    event_type: Literal["thinking_step"] = "thinking_step"
    role: Literal["thinking"] = "thinking"


class SystemMessage(StreamEvent):
    event_type: Literal["system_message"] = "system_message"
    role: Literal["system"] = "system"


class ToolActivity(BaseModel):
    call_id: str = Field(min_length=1, max_length=200)
    tool_name: str = Field(max_length=160)
    source: Literal["Toolbox", "Tool"] = "Tool"
    target_tool: str | None = Field(default=None, max_length=160)
    phase: Literal["running", "completed", "failed", "awaiting_approval", "rejected"] = "running"
    inputs: dict[str, str | int | float | bool | None] = Field(default_factory=dict)
    result_summary: str | None = Field(default=None, max_length=240)
    duration_ms: int | None = Field(default=None, ge=0)
    input_payload: str | None = Field(default=None, max_length=8192)
    result_payload: str | None = Field(default=None, max_length=8192)
    input_payload_truncated: bool | None = None
    result_payload_truncated: bool | None = None


class ToolCallStart(SystemMessage):
    event_type: Literal["tool_call_start"] = "tool_call_start"
    activity: ToolActivity | None = None


class ToolResult(SystemMessage):
    event_type: Literal["tool_result"] = "tool_result"
    tool_name: str | None = None
    provenance: Provenance | None = None
    status: Literal["completed", "failed"] | None = None
    activity: ToolActivity | None = None


class ApprovalRequest(StreamEvent):
    event_type: Literal["approval_request"] = "approval_request"
    role: Literal["approval_request"] = "approval_request"
    streaming: bool = False


class UiBlock(StreamEvent):
    event_type: Literal["ui_block"] = "ui_block"
    role: Literal["mcp_ui"] = "mcp_ui"
    streaming: bool = False


class ChartBlock(StreamEvent):
    event_type: Literal["chart"] = "chart"
    chart_data: str
    chart_format: str
    chart_type: str
    chart_included: Literal["true"] = "true"
    chart_url: str | None = None


class AnomalySummary(StreamEvent):
    event_type: Literal["anomaly_summary"] = "anomaly_summary"
    role: Literal["anomaly_summary"] = "anomaly_summary"
    streaming: bool = False


class FollowUps(StreamEvent):
    event_type: Literal["follow_ups"] = "follow_ups"
    role: Literal["follow_up_suggestions"] = "follow_up_suggestions"
    streaming: bool = False


class ErrorEvent(StreamEvent):
    event_type: Literal["error"] = "error"
    error: str | None = None


class TokenUsage(BaseModel):
    role: Literal["system"] = "system"
    event: Literal["token_usage"] = "token_usage"
    token_usage: dict
    session_token_usage: dict | None = None
    context_usage: dict
    contract_version: Literal["1.0"] = CONTRACT_VERSION
    event_type: Literal["token_usage"] = "token_usage"


class Done(BaseModel):
    content: Literal["[DONE]"] = "[DONE]"
    contract_version: Literal["1.0"] = CONTRACT_VERSION
    event_type: Literal["done"] = "done"
    reply_seq: int | None = Field(default=None, strict=True, gt=0, lt=2**53)
    reply_id: str | None = Field(default=None, pattern=r"^reply:[0-9a-f]{32}$")


SseEvent = Annotated[
    Union[
        TextDelta, ThinkingStep, SystemMessage, ToolCallStart, ToolResult,
        ApprovalRequest, UiBlock, ChartBlock, AnomalySummary, FollowUps,
        ErrorEvent, TokenUsage, Done,
    ],
    Field(discriminator="event_type"),
]


def encode_sse(event: SseEvent) -> str:
    """Keep the existing data-only SSE framing and omit unset metadata."""
    payload = event.model_dump(exclude_none=True)
    if isinstance(event, TokenUsage) and event.session_token_usage is None:
        payload["session_token_usage"] = None
    return f"data: {json.dumps(payload)}\n\n"


def contract_schema() -> dict:
    return TypeAdapter(SseEvent).json_schema()
