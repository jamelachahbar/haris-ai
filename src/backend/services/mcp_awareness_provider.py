"""ContextProvider that injects a live catalog of connected MCP servers.

Instead of baking the MCP server
list into the agent's static ``instructions=`` string — which only refreshes
when a new Foundry agent version is created — this re-renders the catalog every
turn via ``before_run``.

The effect: adding or removing an MCP server in Settings -> MCP Servers is
reflected on the very next request. The agent gains awareness of a newly added
server's tools (and loses a removed server's) with no rebuild and no prompt
edit. The catalog text is produced by
``services.agent_runner.render_mcp_awareness_block()``, which derives it from
the currently-enabled server set.
"""

from __future__ import annotations

import logging
from typing import Any

# Defensive import for the rc3 -> 1.6 rename.
try:
    from agent_framework._sessions import ContextProvider as _ContextProviderBase  # type: ignore
except ImportError:  # pragma: no cover — rc3 path
    from agent_framework._sessions import BaseContextProvider as _ContextProviderBase  # type: ignore

logger = logging.getLogger(__name__)


DEFAULT_SOURCE_ID = "haris.mcp_servers"


class McpAwarenessContextProvider(_ContextProviderBase):
    """Injects the live MCP-server catalog into the agent's per-turn instructions.

    The block is appended via ``SessionContext.extend_instructions`` so it
    composes cleanly with the static system prompt and ``SkillsProvider``.

    Failure mode: render errors are caught and logged at DEBUG. We never raise —
    an MCP-catalog render failure must not break an agent turn.
    """

    def __init__(self, source_id: str = DEFAULT_SOURCE_ID) -> None:
        super().__init__(source_id)

    async def before_run(
        self,
        *,
        agent: Any,
        session: Any,
        context: Any,
        state: dict[str, Any],
    ) -> None:
        try:
            # Lazy import to avoid a circular import at module load time
            # (agent_runner imports this provider inside _create_agent).
            from services.agent_runner import render_mcp_awareness_block

            block = render_mcp_awareness_block()
        except Exception as exc:  # pragma: no cover — defensive
            logger.debug("McpAwarenessContextProvider render failed: %s", exc)
            return
        if not block:
            return
        try:
            context.extend_instructions(self.source_id, block)
        except Exception as exc:  # pragma: no cover — defensive
            logger.debug("McpAwarenessContextProvider extend_instructions failed: %s", exc)


__all__ = ["McpAwarenessContextProvider", "DEFAULT_SOURCE_ID"]
