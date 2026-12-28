"""Human-in-the-loop approval continuation."""

import asyncio
import contextvars
import logging
import queue
import threading
from datetime import datetime, timezone
from typing import Any, Generator
from agent_framework import Message
from opentelemetry import context as otel_context
from core import config
from services.follow_up_suggestions import build_follow_up_suggestions, format_follow_up_suggestions_sse
from services.mcp_native_policy import NativeConnectionError
from services.tool_steps import ToolTurn, current_turn
from user_functions.memory_tool import approved_forget_target
from . import runner as core
from . import toolbox_policy
from . import native_mcp
from .runner import (_sessions, _session_last_active, session_pending_approvals, session_conversations,
    _merge_tool_arguments, _parse_tool_arguments, format_adx_response)
from .sse import (
    StreamTiming, TokenBatcher, ToolActivityTracker, format_done, format_error, format_streaming_sse,
    tool_result_error,
)

logger = logging.getLogger(__name__)


def stream_approval_response(
    session_id: str, approved: bool, request_ids: list[str],
) -> Generator[str, None, None]:
    yield from core._stream_with_turn_lock(
        session_id, lambda: _stream_approval_response_unlocked(session_id, approved, request_ids)
    )


def _stream_approval_response_unlocked(
    session_id: str, approved: bool, request_ids: list[str],
) -> Generator[str, None, str]:
    """
    Resume a paused agent stream after the user approves or rejects a tool call.

    Retrieves the pending approval Content objects stored by stream_response(),
    constructs approval-response Messages, and runs a new agent stream to
    continue the conversation from where it left off.
    """
    timing = StreamTiming()
    pending = session_pending_approvals.get(session_id)
    if not pending:
        yield format_error("❌ No pending approval request found for this session.", role="system")
        return format_done()

    if pending.get("status") in ("collecting", "running", "uncertain"):
        yield format_error(
            "The decision is still processing or its outcome is unconfirmed. Do not resubmit the request."
            if pending.get("decision") is False else
            "Approval is still running or its outcome is unconfirmed. Do not resubmit the action. "
            "Check whether the action took effect, then start a new chat.",
            role="system",
        )
        return format_done()
    if not core.approval_batch_matches(pending, request_ids):
        yield format_error("Approval changed. Review the pending actions again.", role="system")
        return format_done()
    if pending.get("status") == "completed":
        yield from pending.get("events", [])
        return pending.get("terminal") or format_done()

    agent_session = _sessions.get(session_id)
    if not agent_session:
        yield format_error("❌ Session not found — cannot resume.", role="system")
        return format_done()

    pending_requests = list(pending["requests"])
    original_input = pending.get("original_input", "")
    action = "approved" if approved else "rejected"
    logger.info(
        f"Tool call {action} for session {session_id[:8]}..., "
        f"{len(pending_requests)} request(s)"
    )

    event_queue: queue.Queue = queue.Queue()
    request_ui_state = {"had_chart": False, "had_mcp_ui": False}
    batcher = TokenBatcher()
    parent_otel_ctx = otel_context.get_current()
    _session_last_active[session_id] = datetime.now(tz=timezone.utc)

    try:
        all_tools = core._build_tools_list(event_queue, request_ui_state)
    except NativeConnectionError as exc:
        yield format_error(str(exc), role="system")
        yield from core._approval_request_events(pending_requests)
        return format_done()
    if approved and pending.get("native_mcp_contracts", []) != native_mcp.contracts(all_tools):
        yield format_error("Native MCP configuration changed while approval was pending. Reject this request or ask an administrator to restore the reviewed policy.", role="system")
        yield from core._approval_request_events(pending_requests)
        return format_done()
    previous_versions = pending.get("toolbox_versions", {})
    if approved and previous_versions:
        current_versions = toolbox_policy.pending_toolbox_versions(pending_requests, all_tools)
        if current_versions != previous_versions:
            yield format_error("Toolbox changed while approval was pending. Reject this request or restore the reviewed version.", role="system")
            yield from core._approval_request_events(pending_requests)
            return format_done()

    # Build continuation input matching the framework's internal pattern
    # (AgentExecutor.handle_user_input_response). The session's conversation_id
    # already carries the full context (original query + assistant tool call),
    # so we only send the approval responses as a single user Message.
    with core._approval_lock:
        already_processing = (
            session_pending_approvals.get(session_id) is not pending
            or pending.get("status", "ready") != "ready"
            or not core.approval_batch_matches(pending, request_ids)
        )
        if not already_processing:
            approval_message = Message("user", [
                request.to_function_approval_response(approved) for request in pending_requests
            ])
            pending["status"] = "running"
            pending["decision"] = approved
            pending["events"] = []
    if already_processing:
        yield format_error("Approval is already being processed.", role="system")
        return format_done()

    continuation_input = [*pending["tool_results"], approval_message] if pending.get("tool_results") else approval_message
    activity_tracker = ToolActivityTracker(all_tools, pending.get("activity_calls"))
    decision_events = activity_tracker.decide(pending_requests, approved)

    def emit(event):
        if event is not None:
            pending["events"].append(event)
        event_queue.put(event)

    async def _run_approval_async():
        token = otel_context.attach(parent_otel_ctx)
        turn = pending.get("tool_turn") or ToolTurn(session_id)
        turn.begin_segment()
        turn_token = current_turn.set(turn)
        forget_token = approved_forget_target.set(pending.get("forget_target") if approved else None)
        finalized = False
        requested = {call.call_id: call for request in pending_requests
                     if (call := getattr(request, "function_call", None)) is not None}
        agent = None
        started = False
        succeeded = False
        try:
            for event in decision_events:
                emit(event)
            agent = core._create_agent(all_tools)

            def local_start(call):
                if buffered := batcher.flush():
                    emit(format_streaming_sse(format_adx_response(buffered)))
                emit(activity_tracker.start(
                    call.call_id, call.name, _parse_tool_arguments(call.arguments),
                ))

            def local_result(call, content):
                arguments = _parse_tool_arguments(call.arguments)
                result = content.result
                error = tool_result_error(call.name, result)
                if content.exception:
                    error = tool_result_error(call.name, {"isError": True})
                core._completed_tool(turn, activity_tracker, content, call.name, arguments, error is None)
                emit(activity_tracker.result(call.call_id, call.name, arguments, result, error))

            captured_results = native_mcp.observe_local_approvals(
                agent.client, pending_requests if approved else [], local_start, local_result,
            )
            retry = core._bind_model_retry(
                agent, all_tools, turn, batcher, emit,
                allow=approved and len(requested) == len(pending_requests) and not pending.get("tool_results")
                and all(not call.additional_properties.get("server_label") for call in requested.values()),
            )

            started = True
            stream = agent.run(
                continuation_input,
                stream=True,
                session=agent_session,
                options=core._build_run_options(config.AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME or "gpt-4o"),
            )

            _active_tool_calls: dict[str, str] = {}
            _active_tool_args: dict[str, Any] = {}
            _pending_follow_up_approvals: list = []
            assistant_response_parts: list[str] = []

            async for update in stream:
                for content in (update.contents or []):
                    if content.type.startswith("mcp_") or content.type == "function_approval_request":
                        retry.enabled = False
                    content = native_mcp.tool_content(content)
                    if content is None:
                        continue
                    if content.type in ("function_call", "function_result"):
                        if content.call_id in captured_results or content.call_id in turn.completed:
                            continue
                        if not approved and content.call_id in requested:
                            continue
                    if content.type == "function_call":
                        if content.call_id:
                            _active_tool_args[content.call_id] = _merge_tool_arguments(
                                _active_tool_args.get(content.call_id),
                                getattr(content, "arguments", None),
                            )
                        if not content.name:
                            continue
                        if content.call_id and content.call_id not in _active_tool_calls:
                            _active_tool_calls[content.call_id] = content.name
                            if buffered := batcher.flush():
                                emit(format_streaming_sse(format_adx_response(buffered)))
                            logger.info(f"Tool call: {content.name}")
                        if event := activity_tracker.start(
                            content.call_id, content.name,
                            _parse_tool_arguments(_active_tool_args.get(content.call_id)),
                            metadata=getattr(content, "additional_properties", None),
                        ):
                            emit(event)
                    elif content.type == "function_result":
                        request_call = requested.get(content.call_id)
                        tool_name = _active_tool_calls.pop(content.call_id, getattr(request_call, "name", "tool"))
                        tool_args = _parse_tool_arguments(_active_tool_args.pop(content.call_id, None))
                        if not tool_args and request_call is not None:
                            tool_args = _parse_tool_arguments(request_call.arguments)
                        tool_result = getattr(content, "result", None)
                        tool_error = content.exception or tool_result_error(tool_name, tool_result)
                        core._completed_tool(turn, activity_tracker, content, tool_name, tool_args, tool_error is None)
                        if tool_error is not None:
                            if event := activity_tracker.result(
                                content.call_id, tool_name, tool_args, tool_result, tool_error,
                                metadata=getattr(content, "additional_properties", None),
                            ):
                                emit(event)
                            logger.warning("Tool %s failed: %s", tool_name, type(tool_error).__name__)
                        else:
                            if event := activity_tracker.result(
                                content.call_id, tool_name, tool_args, tool_result, None,
                                metadata=getattr(content, "additional_properties", None),
                            ):
                                emit(event)
                            logger.info(f"Tool {tool_name} completed")

                # Collect follow-up approval requests (e.g. agent retries same tool after error)
                if update.user_input_requests:
                    known_ids = {request.id for request in _pending_follow_up_approvals}
                    _pending_follow_up_approvals.extend(
                        request for request in update.user_input_requests if request.id not in known_ids
                    )
                    session_pending_approvals[session_id] = {
                        "requests": _pending_follow_up_approvals,
                        "original_input": original_input,
                        "tool_turn": turn,
                        "status": "collecting",
                        "tool_results": getattr(agent.client, "pending_tool_results", []),
                        "activity_calls": activity_tracker.state,
                        "native_mcp_contracts": native_mcp.contracts(all_tools),
                        "toolbox_versions": toolbox_policy.pending_toolbox_versions(
                            _pending_follow_up_approvals, all_tools
                        ),
                    }
                    for request in update.user_input_requests:
                        if event := activity_tracker.approval(request):
                            emit(event)

                text = update.text
                if text:
                    timing.mark_token()
                    assistant_response_parts.append(text)
                    batcher.add_token(text)
                    if chunk := batcher.get_if_ready():
                        emit(format_streaming_sse(format_adx_response(chunk)))

            if remaining := batcher.flush():
                emit(format_streaming_sse(format_adx_response(remaining)))
            finalized = await core._finalize_completed_stream(stream)

            # If the agent needs another approval (e.g. retry after KQL error), re-pause
            if _pending_follow_up_approvals:
                await core._bind_forget_target(session_pending_approvals[session_id])
                session_pending_approvals[session_id]["status"] = "ready"
                for event in core._approval_request_events(_pending_follow_up_approvals):
                    emit(event)
                logger.info(
                    f"Follow-up approval required for {len(_pending_follow_up_approvals)} tool(s) "
                    f"in session {session_id[:8]}... (agent retrying after tool error)"
                )

            if not _pending_follow_up_approvals:
                assistant_response_text = "".join(assistant_response_parts).strip()

                # PR #74: assistant turn persistence moved to
                # SQLiteHistoryProvider.save_messages (framework after_run hook).

                suggestions = build_follow_up_suggestions(
                    user_input=original_input,
                    assistant_text=assistant_response_text,
                    had_chart=request_ui_state["had_chart"],
                    had_mcp_ui=request_ui_state["had_mcp_ui"],
                )
                if suggestions:
                    emit(format_follow_up_suggestions_sse(suggestions))

            if agent_session.service_session_id:
                session_conversations[session_id] = agent_session.service_session_id

            core._capture_foundry_agent_version(agent)
            succeeded = True

        except Exception as e:
            metadata = core._stream_error_metadata(e)
            logger.error(
                "Approval continuation error for session %s; upstream_metadata=%s",
                session_id[:8], metadata,
            )
            safe_error = native_mcp.approval_error(e)
            if started and safe_error is e:
                emit(format_error(core._interrupted_response(e, approved=approved), role="system"))
            else:
                emit(format_error(safe_error))
        finally:
            approved_forget_target.reset(forget_token)
            current_turn.reset(turn_token)
            pending["terminal"] = core._flush_turn(
                turn, agent, finalized,
                succeeded and not _pending_follow_up_approvals and bool(assistant_response_text),
            )
            current_pending = session_pending_approvals.get(session_id)
            if current_pending is pending:
                pending["status"] = "completed" if succeeded else (
                    "uncertain" if started else "ready")
                pending["decision"] = approved
            elif current_pending and not succeeded:
                current_pending["status"] = "uncertain" if started else "ready"
                current_pending["decision"] = approved
            if not started and not succeeded and current_pending is pending:
                for event in core._approval_request_events(pending_requests):
                    emit(event)
            otel_context.detach(token)
            try:
                if agent is not None:
                    await agent.client.close()
            except Exception:
                pass  # best-effort; never block the sentinel
            emit(None)

    def _thread_target():
        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                loop.run_until_complete(_run_approval_async())
            finally:
                try:
                    remaining_tasks = asyncio.all_tasks(loop)
                    for task in remaining_tasks:
                        task.cancel()
                    if remaining_tasks:
                        loop.run_until_complete(asyncio.gather(*remaining_tasks, return_exceptions=True))
                    loop.run_until_complete(loop.shutdown_asyncgens())
                finally:
                    loop.close()
        except Exception as e:
            logger.error(f"Approval thread crashed for session {session_id[:8]}: {e}", exc_info=True)
            pending["status"] = "uncertain"
            pending["decision"] = approved
            emit(format_error(native_mcp.approval_error(e)))
            emit(None)

    # Same context copy as the main agent thread: without it the approved tool call
    # writes under the default owner rather than the caller's.
    ctx = contextvars.copy_context()
    bg_thread = threading.Thread(target=lambda: ctx.run(_thread_target), daemon=True)
    bg_thread.start()
    with core._session_turn_locks_guard:
        core._session_turn_workers[session_id] = bg_thread

    try:
        while True:
            try:
                item = event_queue.get(timeout=600)
            except queue.Empty:
                logger.warning(f"Approval continuation timed out for session {session_id[:8]}")
                yield format_error(core._interrupted_response(TimeoutError(), approved=approved), role="system")
                return format_done()
            if item is None:
                break
            timing.observe_sse(item)
            yield item
    finally:
        timing.log("approval")
        bg_thread.join(timeout=core._worker_join_timeout)

    return pending.get("terminal") or format_done()
