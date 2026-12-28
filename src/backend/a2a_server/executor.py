"""Haris AgentExecutor — bridges A2A requests into the existing agent pipeline.

Implements the a2a.server.agent_execution.AgentExecutor interface so that
incoming A2A tasks are executed by the same Foundry-backed agent that handles
the normal chat API.
"""

import asyncio
import json
import logging

from a2a.helpers.proto_helpers import new_task
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskUpdater
from a2a.types import Part, TaskState

logger = logging.getLogger(__name__)


class HarisAgentExecutor(AgentExecutor):
    """Execute A2A tasks by delegating to the existing Haris agent runner.

    The approach:
    1. Extract the user's text from the A2A request context.
    2. Call ``stream_response()`` from ``services.agent_runner`` (which
       creates the Foundry-backed Agent and streams responses via SSE).
    3. Collect the streamed SSE chunks and push them as A2A task updates.
    """

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        if context.current_task is None:
            # The SDK requires the initial task before any status or artifact events.
            await event_queue.enqueue_event(new_task(
                task_id=context.task_id,
                context_id=context.context_id,
                state=TaskState.TASK_STATE_SUBMITTED,
                history=[context.message] if context.message is not None else [],
            ))

        user_input = context.get_user_input()
        if not user_input:
            await updater.failed(
                message=updater.new_agent_message([Part(text="No text input provided in the A2A request.")])
            )
            return

        await updater.start_work()

        try:
            # Use context_id as the session_id to maintain A2A conversation continuity
            session_id = context.context_id or context.task_id

            # Import here to avoid circular imports at module level
            from services.agent_runner import stream_response

            # Run the sync generator in a thread to avoid blocking the event loop
            collected_text = await asyncio.to_thread(
                _collect_stream, stream_response(user_input, session_id)
            )

            if collected_text:
                await updater.add_artifact([Part(text=collected_text)])
                await updater.complete()
            else:
                await updater.failed(
                    message=updater.new_agent_message([Part(text="Agent returned an empty response.")])
                )
        except Exception as exc:
            logger.error("A2A executor error (%s)", type(exc).__name__)
            await updater.failed(
                message=updater.new_agent_message([Part(text="Agent error: unable to complete the request.")])
            )

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        updater = TaskUpdater(event_queue, context.task_id, context.context_id)
        await updater.cancel()


def _collect_stream(generator) -> str:
    """Consume the SSE generator and extract the concatenated agent text."""
    parts: list[str] = []
    for sse_line in generator:
        if not sse_line.startswith("data: "):
            continue
        payload = sse_line[len("data: "):].strip()
        try:
            data = json.loads(payload)
        except (json.JSONDecodeError, ValueError):
            continue

        content = data.get("content", "")
        if content == "[DONE]":
            break
        role = data.get("role", "agent")
        if role == "agent" and content:
            parts.append(content)
    return "".join(parts)
