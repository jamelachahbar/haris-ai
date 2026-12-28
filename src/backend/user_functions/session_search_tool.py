"""Read-only access to the caller's recorded conversations."""

import logging
from typing import Any, Dict, Optional

# Optional agent_framework import — keeps these functions unit-testable in
# environments (CI / .venv-skilleval) that don't have the full framework
# installed. When the framework is absent, @tool becomes a no-op passthrough
# decorator. Production import path still wires the real decorator.
try:
    from agent_framework import tool  # type: ignore
except ImportError:  # pragma: no cover
    def tool(*dargs, **dkwargs):  # type: ignore
        # Support both bare @tool and @tool(description=...)
        if dargs and callable(dargs[0]) and not dkwargs:
            return dargs[0]
        def _wrap(fn):
            return fn
        return _wrap

from services.session_store import SEARCH_DESCRIPTION, get_session_recorder
from services.owner_context import has_current_owner_context

logger = logging.getLogger(__name__)


@tool(
    description=(
        f"Search the caller's past chats. {SEARCH_DESCRIPTION} "
        "Returns matching chats with bookends, a message window and recorded tool_steps "
        "without tool results. Use session_scroll for more context."
    )
)
def session_search(query: str, limit: int = 3, role_filter: Optional[str] = None) -> Dict[str, Any]:
    """
    Find past sessions matching a keyword query.

    Args:
        query: Plain words and double-quoted phrases only.
        limit: Max sessions to return (1-10). Default 3.
        role_filter: Optional comma-separated role filter, e.g. "user,assistant".
            Defaults to user and assistant. Pass "user" to find your own past phrasings.

    Returns:
        {
          "query": "...",
          "count": N,
          "hits": [
            {
              "session_id": "...",
              "title": "first user message of that session",
              "when": "ISO-8601",
              "snippet": "excerpt",
              "match_message_id": 123,
              "bookend_start": [3 messages],   # the goal
              "messages": [±5 around match],   # context, anchor flagged
              "bookend_end": [3 messages],     # the resolution
              "tool_steps": [...],
              "messages_before": int,
              "messages_after": int
            },
            ...
          ]
        }
    """
    try:
        roles = None
        if not has_current_owner_context():
            raise PermissionError("Verified caller context is required.")
        if role_filter:
            roles = [r.strip() for r in role_filter.split(",") if r.strip()]
        limit = max(1, min(int(limit), 10))
        hits = get_session_recorder().search(query, limit=limit, role_filter=roles)
        return {
            "query": query,
            "count": len(hits),
            "hits": [h.to_dict() for h in hits],
        }
    except Exception as exc:
        logger.exception("session_search failed")
        return {
            "query": query,
            "error": f"Session recall failed: {exc}",
            "hits": [],
            "count": 0,
        }


# ---------------------------------------------------------------------------
# 2) Scroll: get ±N messages around a known anchor message id
# ---------------------------------------------------------------------------


@tool(
    description=(
        "Get a window of messages around a specific message id in a past "
        "session with recorded tool_steps for that window. Use this after session_search when the default window "
        "isn't enough context — pass the match_message_id (or any id from a "
        "prior window) as the anchor. To scroll forward in the session pass "
        "the LAST message id from the previous window; to scroll backward "
        "pass the FIRST. The boundary message appears in both windows so "
        "you can stitch them together. When messages_before or "
        "messages_after is < window, you're at the start or end of the "
        "session."
    )
)
def session_scroll(session_id: str, around_message_id: int, window: int = 5) -> Dict[str, Any]:
    """
    Fetch a ±window window of messages around an anchor in a past session.

    Args:
        session_id: The session id from a session_search hit.
        around_message_id: The anchor message id to center the window on.
        window: Messages on each side of the anchor (1-20). Default 5.

    Returns:
        {
          "session_id": "...",
          "messages": [{id, role, content, timestamp, is_anchor}, ...],
          "tool_steps": [...],
          "messages_before": int,
          "messages_after": int
        }
    """
    try:
        window = max(1, min(int(window), 20))
        if not has_current_owner_context():
            raise PermissionError("Verified caller context is required.")
        result = get_session_recorder().scroll(
            session_id, around_message_id=int(around_message_id), window=window
        )
        return result
    except Exception as exc:
        logger.exception("session_scroll failed")
        return {
            "session_id": session_id,
            "error": f"Session scroll failed: {exc}",
            "messages": [],
            "tool_steps": [],
            "messages_before": 0,
            "messages_after": 0,
        }


# ---------------------------------------------------------------------------
# 3) Recent: most-recent-first browse, no keyword
# ---------------------------------------------------------------------------


@tool(
    description=(
        "List Haris's most recent past conversations chronologically. Use "
        "this when the user asks an open-ended 'what was I working on' / "
        "'what did we do recently' question without naming a topic. For "
        "topic-shaped questions, prefer session_search."
    )
)
def session_recent(limit: int = 5) -> Dict[str, Any]:
    """
    Browse the most recent sessions.

    Args:
        limit: Max sessions to return (1-20). Default 5.

    Returns:
        {
          "sessions": [
            {session_id, title, started_at, last_active, message_count, preview, source},
            ...
          ]
        }
    """
    try:
        limit = max(1, min(int(limit), 20))
        if not has_current_owner_context():
            raise PermissionError("Verified caller context is required.")
        sessions = get_session_recorder().browse(limit=limit)
        return {"count": len(sessions), "sessions": sessions}
    except Exception as exc:
        logger.exception("session_recent failed")
        return {"error": f"Session browse failed: {exc}", "sessions": [], "count": 0}
