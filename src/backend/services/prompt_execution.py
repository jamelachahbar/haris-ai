"""Read-only background prompt execution on the existing live Haris agent.

The pinned AzureAIClient freezes tools in an agent version, so runtime tools
cannot safely be substituted. Reuse the existing haris-agent version, disable
all model tools, and inject bounded persisted context. Never create a new remote
agent/version or load interactive OBO/user memory for scheduled synthesis.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from models.sse_contract import Done, Provenance, ToolCallStart, ToolResult
from services.owner_context import owner_context

MAX_RESPONSE_CHARS = 32_000
MAX_CAPTURE_BYTES = 80_000
logger = logging.getLogger(__name__)


class PromptExecutionError(RuntimeError):
    def __init__(self, code: str, *, source_error: Exception | None = None):
        super().__init__(code)
        self.code = code
        self.source_error = source_error


class PromptCapture(BaseModel):
    model_config = ConfigDict(extra="forbid")
    response_text: str
    events: list[dict[str, Any]] = Field(default_factory=list)
    tool_outputs: list[dict[str, Any]] = Field(default_factory=list)
    trace: dict[str, Any] = Field(default_factory=dict)


@asynccontextmanager
async def _read_only_agent(harness):
    agent = harness._create_agent([], evidence_only=True)
    try:
        yield agent
    finally:
        close = getattr(agent.client, "_close_client_if_needed", None)
        if close:
            try:
                await close()
            except Exception:
                logger.warning("Read-only Haris client cleanup failed")


async def execute_read_only_prompt(
    prompt: str, *, session_id: str, owner_id: str, tenant_id: str,
    context_outputs: list[dict[str, Any]] | None = None, harness=None,
) -> PromptCapture:
    """Same Haris factory, prompt, AgentSession and Agent.run as the live chat."""
    if len(prompt) > 100_000:
        raise PromptExecutionError("synthesis_input_limit")
    outputs = copy.deepcopy(context_outputs or [])
    if len(json.dumps(outputs, ensure_ascii=True, allow_nan=False)) > MAX_CAPTURE_BYTES:
        raise PromptExecutionError("synthesis_capture_limit")
    events = []
    for output in outputs:
        if output.get("tool_name") != "read_persisted_finops_evidence" or output.get("invocation") != "context_read":
            raise PromptExecutionError("unsafe_synthesis_context")
        events.append(ToolCallStart(content="Reading persisted FinOps evidence...").model_dump())
        provenance = (output.get("result") or {}).get("provenance") or {}
        wire = {key: value for key, value in provenance.items() if key in Provenance.model_fields}
        events.append(ToolResult(content="Persisted FinOps evidence read completed", tool_name=output["tool_name"],
                                 provenance=Provenance(**wire)).model_dump(exclude_none=True))
    if harness is None:
        from services import agent_runner as harness
    started = datetime.now(timezone.utc).isoformat()
    with owner_context(owner_id, tenant_id):
        async with _read_only_agent(harness) as agent:
            # A new one-shot worker has no in-process cached version. Resolve the
            # existing live Haris version with a read, fail if unavailable; never let
            # AzureAIClient create a digest-specific version as an implicit fallback.
            if not agent.client.agent_version:
                try:
                    existing = await agent.client.project_client.agents.get("haris-agent")
                    version = existing.versions.latest.version
                    if not version:
                        raise ValueError("Missing Haris version")
                    agent.client.agent_version = version
                except Exception as exc:
                    raise PromptExecutionError("haris_agent_unavailable", source_error=exc) from None
            session = harness.AgentSession(session_id=session_id)
            parts = []
            response_id = None
            observed_model = None
            model = harness.select_agent_model()
            options = {**harness._build_run_options(model), "tool_choice": "none"}
            stream = agent.run(prompt, stream=True, session=session, options=options)
            try:
                async for update in stream:
                    if getattr(update, "user_input_requests", None):
                        raise PromptExecutionError("synthesis_approval_not_allowed")
                    response_id = getattr(update, "response_id", None) or response_id
                    observed_model = getattr(update, "model_id", None) or observed_model
                    for content in getattr(update, "contents", None) or []:
                        kind = getattr(content, "type", None)
                        # Never capture/store chain-of-thought. Only final assistant
                        # text, IDs and deterministic input reads are report artifacts.
                        if kind and kind not in {"text", "text_reasoning", "usage", "data"}:
                            raise PromptExecutionError("unsupported_synthesis_content")
                    text = getattr(update, "text", None)
                    if text:
                        parts.append(text)
                        if sum(len(part) for part in parts) > MAX_RESPONSE_CHARS:
                            raise PromptExecutionError("synthesis_output_limit")
                if not "".join(parts).strip():
                    raise PromptExecutionError("synthesis_incomplete")
            finally:
                if hasattr(stream, "aclose"):
                    await stream.aclose()
            trace_id = None
            try:
                from opentelemetry import trace
                span = trace.get_current_span().get_span_context()
                trace_id = f"{span.trace_id:032x}" if span.is_valid else None
            except Exception:
                pass  # telemetry must fail soft
            return PromptCapture(
                response_text="".join(parts), events=events + [Done().model_dump()], tool_outputs=outputs,
                trace={"adapter": "haris-live-prompt", "agent": "Haris", "session_id": session_id,
                       "conversation_id": getattr(session, "service_session_id", None),
                       "response_id": response_id, "model": observed_model, "requested_model": model,
                       "agent_version": str(agent.client.agent_version),
                       "execution_profile": "persisted-evidence-read-only", "credential_source": "cached_azure_credential",
                       "execution_identity": "managed_identity_or_local_cli", "obo_used": False,
                       "owner_id": owner_id, "tenant_id": tenant_id, "started_at": started,
                       "completed_at": datetime.now(timezone.utc).isoformat(), "trace_id": trace_id,
                       "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
                       "model_tool_calls": 0, "context_reads": len(outputs), "tool_choice": "none"},
            )
