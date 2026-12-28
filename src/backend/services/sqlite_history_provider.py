"""SQLite-backed HistoryProvider for Microsoft Agent Framework.

Bridges the durable session_store (PR #71 — SQLite + FTS5) onto the
framework's native HistoryProvider primitive (rc3: ``BaseHistoryProvider``,
1.6+: ``HistoryProvider`` — same shape).

Design (PR #74, audit-only mode):
  - ``load_messages=False`` — we do NOT load history from SQLite.
    Conversation replay is still owned by Azure AI Foundry server-side
    conversations (via ``AgentSession.service_session_id``). This avoids
    fighting the Foundry conversations API and keeps PR #74 a pure
    refactor of the WRITE path.
  - ``store_inputs=True`` / ``store_outputs=True`` — every user message
    and every assistant turn is persisted via the framework's
    ``after_run`` hook instead of three scattered ``recorder.add_message``
    calls in ``agent_runner.py``.
  - Title is set on the first user-role message of a session (mirrors the
    behaviour previously done inline at the user-input recording site).

Forward-compat note for the Foundry → Cosmos migration:
  This class deliberately mirrors ``CosmosHistoryProvider``'s constructor
  shape (``endpoint``-style ctor + async context manager). When/if we
  flip Haris off ``AzureAIClient`` onto ``FoundryChatClient`` and
  swap SQLite for Cosmos, the change at the call site in
  ``agent_runner.py`` is one-line: replace ``SQLiteHistoryProvider(...)``
  with ``CosmosHistoryProvider(...)``. Both subclass the same
  ``HistoryProvider`` base; ``Agent(context_providers=[...])`` doesn't care.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
import weakref
from pathlib import Path
from typing import Any, Optional, Sequence

# Defensive import: rc3 uses BaseHistoryProvider; 1.6+ renames to HistoryProvider.
# Try both so this module survives the eventual framework upgrade with no edit.
try:
    from agent_framework._sessions import HistoryProvider as _HistoryProviderBase  # type: ignore
except ImportError:  # pragma: no cover — rc3 path
    from agent_framework._sessions import BaseHistoryProvider as _HistoryProviderBase  # type: ignore

from agent_framework import Message

from services.session_store import SessionRecorder, get_session_recorder
from services.tool_steps import current_turn, note_message

logger = logging.getLogger(__name__)


DEFAULT_SOURCE_ID = "haris.session_store"
_PENDING_EVENT_KEY = "haris_pending_user_event"
_RECENT_EVENT_KEY = "haris_recent_history_events"
_MAX_PENDING_EVENT_ID = 1024
_MAX_PENDING_CONTENT = 262144
_MAX_PENDING_EVENTS = 128
_MAX_PENDING_TOTAL_CONTENT = 1048576


class _PendingEvent:
    __slots__ = ("session_id", "owner_id", "tenant_id", "event_id", "content", "digest", "key_digest", "role", "message_ref", "segment_id")

    def __init__(self, session_id: str, owner_id: str, tenant_id: str,
                 event_id: str, content: str, role: str = "user", message: Any = None) -> None:
        self.session_id = session_id
        self.owner_id = owner_id
        self.tenant_id = tenant_id
        self.event_id = event_id if len(event_id) <= _MAX_PENDING_EVENT_ID else None
        self.content = content if len(content) <= _MAX_PENDING_CONTENT else None
        self.role = role
        turn = current_turn.get()
        self.segment_id = turn.segment_id if turn and role in {"assistant", "user"} else None
        self.digest = self._digest(event_id, content)
        self.key_digest = hashlib.sha256(event_id.encode("utf-8")).digest()
        try:
            self.message_ref = weakref.ref(message) if message is not None else None
        except TypeError:
            self.message_ref = None

    @staticmethod
    def _digest(event_id: str, content: str) -> bytes:
        digest = hashlib.sha256()
        digest.update(len(event_id).to_bytes(8, "big"))
        digest.update(event_id.encode("utf-8"))
        digest.update(content.encode("utf-8"))
        return digest.digest()

    def to_dict(self) -> dict[str, bool]:
        return {"blocked": True}


class _PendingEvents:
    __slots__ = ("events", "blocked")

    def __init__(self, events: list[_PendingEvent]) -> None:
        self.events = events
        self.blocked = False

    def to_dict(self) -> dict[str, bool]:
        return {"blocked": True}


class _RecentEvents:
    __slots__ = ("scope", "events")

    def __init__(self, scope: tuple[str, str, str]) -> None:
        self.scope = scope
        self.events: list[tuple[Any, bytes]] = []

    def to_dict(self) -> dict[str, bool]:
        return {"active": False}


class SQLiteHistoryProvider(_HistoryProviderBase):
    """Persists agent conversation turns to the durable SQLite session_store.

    Audit-only mode: this provider WRITES every input/output message to
    the local SQLite DB (the same one ``session_search`` reads from), but
    does NOT load history back into the agent's context. Foundry retains
    ownership of conversation replay via ``service_session_id``.

    Args:
        source_id: Stable identifier for this provider's persisted messages.
            Other providers can filter by this when ``store_context_from``
            is used. Defaults to ``"haris.session_store"``.
        recorder: Optional injected ``SessionRecorder``. Defaults to the
            process-wide singleton from ``get_session_recorder()``. Mainly
            useful for tests.
        db_path: Optional explicit SQLite path. Ignored when ``recorder``
            is supplied. Falls back to the env-configured default.
        load_messages: Whether to populate context from SQLite each turn.
            **Defaults to False** for PR #74 — see module docstring.
        store_inputs / store_outputs / store_context_messages /
            store_context_from: passed straight through to the framework's
            ``HistoryProvider`` base. Defaults match the audit-only mode.
    """

    def __init__(
        self,
        *,
        source_id: str = DEFAULT_SOURCE_ID,
        recorder: Optional[SessionRecorder] = None,
        db_path: Optional[Path] = None,
        load_messages: bool = False,
        store_inputs: bool = True,
        store_outputs: bool = True,
        store_context_messages: bool = False,
        store_context_from: Optional[set[str]] = None,
        set_title_from_first_user_message: bool = True,
        title_max_chars: int = 200,
    ) -> None:
        from core.persistence_policy import reject_local_path, require_cosmos_store, select_backend
        select_backend("SESSION_STORE_BACKEND")
        if db_path is not None:
            reject_local_path()
        require_cosmos_store(recorder, "SESSION_STORE_BACKEND")
        super().__init__(
            source_id,
            load_messages=load_messages,
            store_inputs=store_inputs,
            store_outputs=store_outputs,
            store_context_messages=store_context_messages,
            store_context_from=store_context_from,
        )
        if recorder is not None:
            self._recorder = recorder
        elif db_path is not None:
            self._recorder = SessionRecorder(db_path=db_path)
        else:
            self._recorder = get_session_recorder()
        self._set_title = set_title_from_first_user_message
        self._title_max_chars = max(20, int(title_max_chars))
        # Track which sessions we've already titled in this process so we
        # don't issue redundant UPDATEs on every turn.
        self._titled_sessions: set[str] = set()
        self._fallback_state: dict[str, Any] = {}

    # ------------------------------------------------------------------
    # Framework hooks
    # ------------------------------------------------------------------

    async def get_messages(
        self,
        session_id: str | None,
        **kwargs: Any,
    ) -> list[Message]:
        """Audit-only mode returns no history (framework skips this when
        ``load_messages=False``, but we implement it for completeness).
        """
        from core.persistence_policy import require_cosmos_store, select_backend
        select_backend("SESSION_STORE_BACKEND")
        require_cosmos_store(self._recorder, "SESSION_STORE_BACKEND")
        return []

    async def save_messages(
        self,
        session_id: str | None,
        messages: Sequence[Message],
        **kwargs: Any,
    ) -> None:
        """Persist each framework Message into SQLite via SessionRecorder.

        - Empty/whitespace-only content is skipped (matches recorder behaviour).
        - Title is set on the first user-role message of a session.
        - All exceptions are swallowed and logged — recording failures must
          never break an in-flight agent turn (matches the previous inline
          try/except pattern in agent_runner.py).
        """
        from core.persistence_policy import require_cosmos_store, select_backend
        from services.owner_context import current_owner_id, current_tenant_id
        from services.session_store_cosmos import CosmosSessionRecorder, SessionEventConflict
        select_backend("SESSION_STORE_BACKEND")
        require_cosmos_store(self._recorder, "SESSION_STORE_BACKEND")

        if not session_id:
            return
        state = kwargs.get("state")
        if not isinstance(state, dict):
            state = getattr(self, "_fallback_state", None)
            if state is None:
                state = self._fallback_state = {}
        owner_id, tenant_id = current_owner_id(), current_tenant_id()
        try:
            if isinstance(self._recorder, CosmosSessionRecorder):
                scope = (session_id, owner_id, tenant_id)
                recent = state.get(_RECENT_EVENT_KEY)
                if not isinstance(recent, _RecentEvents):
                    recent = state[_RECENT_EVENT_KEY] = _RecentEvents(scope)
                elif recent.scope != scope:
                    logger.warning("SQLiteHistoryProvider rejected mismatched history state")
                    return
                pending = state.get(_PENDING_EVENT_KEY)
                if isinstance(pending, _PendingEvent):
                    pending = state[_PENDING_EVENT_KEY] = _PendingEvents([pending])
                if pending is None:
                    pending = state[_PENDING_EVENT_KEY] = _PendingEvents([])
                if (not isinstance(pending, _PendingEvents)
                        or any((event.session_id, event.owner_id, event.tenant_id)
                               != (session_id, owner_id, tenant_id) for event in pending.events)):
                    logger.warning("SQLiteHistoryProvider rejected unavailable or mismatched pending state")
                    return
                if pending.blocked:
                    logger.warning("SQLiteHistoryProvider pending history is incomplete after queue overflow")
                    return
                replay: dict[int, tuple[str, str]] = {}
                for msg in messages:
                    props = getattr(msg, "additional_properties", None)
                    if isinstance(props, dict) and props.get(EPHEMERAL_KEY) is True:
                        continue
                    role, content = _extract_role(msg), _extract_text(msg)
                    if not role or not content:
                        continue
                    if role == "assistant":
                        previous = next((digest for reference, digest in recent.events if reference() is msg), None)
                        if previous is not None:
                            if previous != hashlib.sha256(content.encode("utf-8")).digest():
                                logger.warning("SQLiteHistoryProvider rejected a conflicting session event key")
                                return
                            continue
                    event_key = props.get(USER_EVENT_ID_KEY) if isinstance(props, dict) and role == "user" else None
                    message_id = getattr(msg, "message_id", None)
                    if role == "assistant" and isinstance(message_id, str) and message_id:
                        event_key = "haris-history:assistant:" + hashlib.sha256(message_id.encode("utf-8")).hexdigest()
                    if not isinstance(event_key, str) or not event_key:
                        event_key = None
                    key_digest = hashlib.sha256(event_key.encode("utf-8")).digest() if event_key else None
                    existing = next((event for event in pending.events if (
                        event_key and event.role == role and event.key_digest == key_digest
                    ) or (not event_key and event.message_ref is not None and event.message_ref() is msg)), None)
                    if existing is not None:
                        candidate_key = event_key or existing.event_id
                        if candidate_key is None or existing.digest != existing._digest(candidate_key, content):
                            logger.warning("SQLiteHistoryProvider rejected a conflicting session event key")
                            return
                        replay[id(existing)] = (candidate_key, content)
                        continue
                    event_id = event_key or f"haris-history:{uuid.uuid4().hex}"
                    event = _PendingEvent(session_id, owner_id, tenant_id, event_id, content, role, msg)
                    total = sum(len(item.content or "") for item in pending.events)
                    if (len(pending.events) >= _MAX_PENDING_EVENTS
                            or total + len(event.content or "") > _MAX_PENDING_TOTAL_CONTENT):
                        pending.blocked = True
                        logger.warning("SQLiteHistoryProvider pending history queue overflow; subsequent history blocked")
                        return
                    pending.events.append(event)
                    replay[id(event)] = (event_id, content)
                    if event.event_id is None or event.content is None:
                        logger.warning("SQLiteHistoryProvider oversized pending event requires exact replay after failure")
                while pending.events:
                    event = pending.events[0]
                    candidate = replay.get(id(event))
                    event_id = event.event_id or (candidate[0] if candidate else None)
                    content = event.content if event.content is not None else (candidate[1] if candidate else None)
                    if event_id is None or content is None:
                        logger.warning("SQLiteHistoryProvider pending event requires exact replay; history blocked")
                        return
                    seq = self._recorder.add_message(
                        session_id, event.role, content, event_id=event_id,
                        **({"segment_id": event.segment_id} if event.segment_id else {}),
                    )
                    note_message(session_id, event.role, event_id, seq, event.segment_id)
                    if seq is None:
                        logger.warning("SQLiteHistoryProvider could not persist a keyed %s message; retry pending", event.role)
                        return
                    pending.events.pop(0)
                    if event.role == "assistant" and event.message_ref is not None:
                        recent.events = [(reference, digest) for reference, digest in recent.events
                                         if reference() is not None]
                        recent.events.append((event.message_ref, hashlib.sha256(content.encode("utf-8")).digest()))
                        del recent.events[:-_MAX_PENDING_EVENTS]
                    if self._set_title and event.role == "user" and session_id not in self._titled_sessions:
                        try:
                            self._recorder.set_title(session_id, content[: self._title_max_chars])
                            self._titled_sessions.add(session_id)
                        except Exception:
                            logger.warning("SQLiteHistoryProvider could not update session title")
                state.pop(_PENDING_EVENT_KEY, None)
                return
            if _PENDING_EVENT_KEY in state:
                logger.warning("SQLiteHistoryProvider rejected unavailable pending state")
                return
            for msg in messages:
                props = getattr(msg, "additional_properties", None)
                if isinstance(props, dict) and props.get(EPHEMERAL_KEY) is True:
                    continue
                role = _extract_role(msg)
                content = _extract_text(msg)
                if not role or not content:
                    continue
                turn = current_turn.get()
                segment_id = turn.segment_id if turn and role in {"assistant", "user"} else None
                seq = self._recorder.add_message(
                    session_id, role, content, **({"segment_id": segment_id} if segment_id else {}),
                )
                event_id = props.get(USER_EVENT_ID_KEY) if isinstance(props, dict) else None
                note_message(session_id, role, event_id, seq, segment_id)
                if (
                    self._set_title
                    and role == "user"
                    and session_id not in self._titled_sessions
                ):
                    self._recorder.set_title(session_id, content[: self._title_max_chars])
                    self._titled_sessions.add(session_id)
        except SessionEventConflict:
            logger.warning("SQLiteHistoryProvider rejected a conflicting session event key")
        except Exception as exc:  # pragma: no cover — defensive
            logger.warning("SQLiteHistoryProvider could not persist session history (%s)", type(exc).__name__)

    # ------------------------------------------------------------------
    # Async context manager — mirrors CosmosHistoryProvider's shape so the
    # eventual swap is a one-line construction-site change.
    # ------------------------------------------------------------------

    async def __aenter__(self) -> "SQLiteHistoryProvider":
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        return None


# ----------------------------------------------------------------------
# Message extraction helpers
# ----------------------------------------------------------------------

# Roles that should be persisted. Tool/system messages can balloon the FTS
# index without aiding recall; keep the audit log focused.
_PERSISTED_ROLES = {"user", "assistant"}
# Model-only input (e.g. pinned report evidence) that must not be recorded as something the user typed.
EPHEMERAL_KEY = "haris_ephemeral"
USER_EVENT_ID_KEY = "haris_user_event_id"


def _extract_role(msg: Any) -> str:
    """Pull the role string from a framework Message in a version-tolerant way."""
    role = getattr(msg, "role", None)
    if role is None:
        return ""
    # Framework Message.role may be an enum or a string depending on version.
    value = getattr(role, "value", None)
    role_str = (value if isinstance(value, str) else str(role)).lower().strip()
    if role_str not in _PERSISTED_ROLES:
        return ""
    return role_str


def _extract_text(msg: Any) -> str:
    """Concatenate all text-bearing contents of a framework Message.

    Framework messages carry a ``contents`` list of typed Content objects
    (TextContent, FunctionCallContent, etc.). For the audit log we only
    care about user-visible text — function-call payloads are noise.
    """
    contents = getattr(msg, "contents", None) or []
    if not contents and not isinstance(msg, Message):
        content_type = getattr(msg, "type", None)
        if isinstance(content_type, str) and content_type not in {"text", "message"}:
            return ""
        text_attr = getattr(msg, "text", None)
        return text_attr.strip() if isinstance(text_attr, str) else ""
    parts: list[str] = []
    for item in contents:
        if getattr(item, "type", None) != "text":
            continue
        t = getattr(item, "text", None)
        if isinstance(t, str) and t.strip():
            parts.append(t.strip())
    return "\n".join(parts).strip()


__all__ = ["SQLiteHistoryProvider", "DEFAULT_SOURCE_ID"]
