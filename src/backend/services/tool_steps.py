"""Bounded, result-free records for completed calls in a chat turn."""

import contextvars
import json
import logging
import re
import threading
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from copy import copy
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote
from uuid import uuid4

from services.owner_context import (
    current_auth_source,
    current_identity_tenant_id,
    current_owner_id,
    current_tenant_id,
    has_current_owner_context,
    owner_context,
    set_current_auth_source,
)
from utils.secret_text import contains_secret

if TYPE_CHECKING:
    from services.session_store import Message

STEP_LIMIT = 20
_MAX_PENDING_BATCHES = 64
_MAX_BATCH_STEPS = 128
logger = logging.getLogger(__name__)
_writers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="tool-step")
_pending_lock = threading.Lock()
STEP_FIELDS = ("call_id", "user_seq", "reply_seq", "position", "timestamp", "tool_name",
               "arguments", "success", "error")
_MASK = "[redacted]"
_PRIVATE = re.compile(
    r"token|secret|password|passwd|passphrase|pwd|key|credential|authorization|cookie|"
    r"connectionstring|signature|sharedaccess|sas|bearer|privatecert|clientassertion|"
    r"headers|environment|config|error|exception|traceback|stacktrace|reasoning|"
    r"^(?:auth|sig|code|header|result|output)$"
)
_LONG_RUN = re.compile(r"[A-Za-z0-9+/=_-]{48,}")


def _random(part: str) -> bool:
    if len(part) >= 48:
        return bool(re.search(r"\d", part))
    return len(part) >= 24 and all(re.search(kind, part) for kind in ("[a-z]", "[A-Z]", r"\d"))


def _unsafe(text: str) -> bool:
    """A secret, or a long random string without a label. Resource IDs are long too, but not random."""
    return contains_secret(text) or any(
        _random(part) for run in _LONG_RUN.findall(text) for part in run.split("/"))


def _decoded(text: str) -> str:
    for _ in range(3):
        decoded = re.sub(r"\\u([0-9a-fA-F]{4})", lambda match: chr(int(match[1], 16)),
                         unquote(text)).replace('\\"', '"').replace("\\/", "/")
        if decoded == text:
            return decoded
        text = decoded
    raise ValueError("Too many encoding layers")


def _private(key: str) -> bool:
    return bool(_PRIVATE.search(re.sub(r"[^a-z0-9]", "", _decoded(key).lower())))


def _clean(value: object, secrets: set[str], depth: int = 0) -> object:
    if depth > 8:
        return _MASK
    if isinstance(value, dict):
        if any(isinstance(value.get(key), str) and _private(value[key]) for key in ("name", "key")):
            return _MASK
        clean = {}
        for key, item in value.items():
            decoded = _decoded(key)
            if _unsafe(decoded) or any(secret in decoded for secret in secrets):
                continue
            clean[key] = _MASK if _private(key) else _clean(item, secrets, depth + 1)
        return clean
    if isinstance(value, (list, tuple)):
        return [_clean(item, secrets, depth + 1) for item in value[:50]]
    if isinstance(value, str):
        decoded = _decoded(value).strip()
        if decoded.startswith(("{", "[")):
            try:
                return _clean(json.loads(decoded), secrets, depth + 1)
            except (ValueError, RecursionError):
                return _MASK
        if _unsafe(decoded) or any(secret in decoded for secret in secrets):
            return _MASK
        return value
    return value if value is None or isinstance(value, (int, float, bool)) else _MASK


def safe_arguments(arguments: object) -> str:
    try:
        from services.harness.sse import _activity_secrets

        secrets, complete = _activity_secrets(arguments)
        if not complete:
            return _MASK
        clean = _clean(arguments, secrets)
        return json.dumps(clean, ensure_ascii=False, separators=(",", ":"), allow_nan=False)[:1000]
    except Exception:
        return _MASK


def safe_review_text(value: str, limit: int = 4000) -> str:
    """Replace text that contains a secret, without truncating JSON strings."""
    try:
        text = value[:limit]
        return _MASK if _unsafe(_decoded(text)) else text
    except (TypeError, ValueError):
        return _MASK


def ordered_steps(rows: list[dict], pending: list[dict] | None = None) -> list[dict]:
    unique = {row["call_id"]: row for row in pending or ()}
    for row in rows:
        update = unique.get(row["call_id"])
        if (update and row["reply_seq"] is None and update["reply_seq"] is not None
            and all(row[key] == update[key] for key in STEP_FIELDS if key != "reply_seq")):
            row = {**row, "reply_seq": update["reply_seq"]}
        unique[row["call_id"]] = row
    latest = sorted(unique.values(), key=lambda row: row["timestamp"], reverse=True)[:STEP_LIMIT]
    steps = [{key: row[key] for key in STEP_FIELDS} for row in latest]
    for step in steps:
        step["success"] = bool(step["success"])
    return sorted(steps, key=lambda item: (item["user_seq"], item["position"], item["call_id"]))


@dataclass(slots=True)
class ToolStep:
    call_id: str
    user_seq: int
    position: int
    tool_name: str
    arguments: object
    success: bool
    timestamp: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    reply_seq: int | None = None
    segment_id: str | None = None

    def __post_init__(self) -> None:
        self.arguments = safe_arguments(self.arguments)

    @property
    def error(self) -> str | None:
        return None if self.success else "tool_failed"

    def fields(self) -> dict:
        return {key: getattr(self, key) for key in STEP_FIELDS}


@dataclass(slots=True)
class _Batch:
    recorder: Any
    steps: list[ToolStep]
    after_stored: Callable[[], None] | None
    loads: tuple[str, ...]
    final: tuple[int, str, int] | None


_pending: dict["ToolTurn", deque[_Batch]] = {}


def pending_steps(recorder: object, session_id: str, messages: list["Message"]) -> list[dict]:
    """Snapshot before the durable read so a concurrent commit cannot fall between reads."""
    roles = {message.id: message.role for message in messages if message.session_id == session_id}
    if not roles or not has_current_owner_context():
        return []
    with _pending_lock:
        steps = [step for turn, batches in _pending.items() if turn.matches(session_id)
                 for batch in batches if batch.recorder is recorder for step in batch.steps]
        return [step.fields() for step in steps
            if (step.user_seq in roles or step.reply_seq in roles)
            and roles.get(step.user_seq, "user") == "user"
            and roles.get(step.reply_seq, "assistant") == "assistant"]


class ToolTurn:
    """Carry call identity and order across pauses, never across user turns."""

    def __init__(self, session_id: str) -> None:
        self.scope = (session_id, current_owner_id(), current_tenant_id())
        self._verified = has_current_owner_context()
        self._identity_tenant = current_identity_tenant_id()
        self._auth_source = current_auth_source()
        self._failed = False
        self._unlinked: deque[ToolStep] = deque(maxlen=_MAX_BATCH_STEPS)
        self.event_id = uuid4().hex
        self.user_seq: int | None = None
        self.begin_segment()
        self.completed: set[str] = set()
        self.steps: list[ToolStep] = []
        self._tracked: set[str] = set()

    def begin_segment(self) -> None:
        self.segment_id = uuid4().hex
        self.candidate_seq: int | None = None
        self.reply_seq: int | None = None

    def confirm_reply(self) -> None:
        from services.session_store import get_session_recorder

        seq = self.candidate_seq
        if (not self.matches(self.scope[0]) or not self.user_seq or type(seq) is not int
                or not self.user_seq < seq < 2**53):
            return
        try:
            if get_session_recorder().confirm_reply(self.scope[0], seq, self.segment_id) is True:
                self.reply_seq = seq
        except Exception as exc:
            logger.warning("Reply confirmation unavailable: %s", type(exc).__name__)

    def matches(self, session_id: str) -> bool:
        return (self._verified and has_current_owner_context()
                and self.scope == (session_id, current_owner_id(), current_tenant_id())
                and self._identity_tenant == current_identity_tenant_id()
                and self._auth_source == current_auth_source())

    def flush(self, finalized: bool, *, after_stored: Callable[[], None] | None = None,
              track_loads: bool = False) -> None:
        """Queue a segment; a final callback runs only after this and prior writes succeed."""
        if not self.matches(self.scope[0]):
            return
        if not finalized:
            after_stored = None
            self._unlinked.clear()
        link_reply = finalized and self.reply_seq is not None and bool(self._unlinked)
        confirmed = finalized and self.reply_seq is not None and self.reply_seq == self.candidate_seq
        if not self.steps and not link_reply and not confirmed and after_stored is None:
            return
        steps, self.steps = self.steps, []
        try:
            from services.session_review import interactive_session, loaded_skill
            from services.session_store import get_session_recorder

            if len(steps) > _MAX_BATCH_STEPS:
                raise OverflowError("Too many tool steps")
            loads = ()
            if track_loads and interactive_session(self.scope[0]):
                loads = tuple(dict.fromkeys(name for step in steps
                                            if (name := loaded_skill(step.fields())) and name not in self._tracked))
            if type(self.user_seq) is not int or self.user_seq <= 0:
                if not loads:
                    return
                steps, after_stored, link_reply = [], None, False
            if finalized and self.reply_seq is not None and (
                type(self.reply_seq) is not int or self.reply_seq <= self.user_seq
            ):
                raise ValueError("Invalid tool reply sequence")
            if link_reply:
                steps = [copy(step) for step in self._unlinked] + steps
                self._unlinked.clear()
            final = None
            if finalized and self.reply_seq is not None and (confirmed or steps):
                final = (self.reply_seq, self.segment_id, self.user_seq)
                if not self.completed.issubset(step.call_id for step in steps):
                    self._failed = True
            for step in steps:
                step.user_seq = self.user_seq
                step.reply_seq = self.reply_seq if finalized else None
                step.segment_id = self.segment_id if final else None
            batch = _Batch(get_session_recorder() if steps or final else None, steps,
                           after_stored, loads, final)
            with _pending_lock:
                if sum(map(len, _pending.values())) >= _MAX_PENDING_BATCHES:
                    raise OverflowError("Tool step queue capacity exceeded")
                if finalized and self.reply_seq is None:
                    if len(self._unlinked) + len(steps) > _MAX_BATCH_STEPS:
                        self._failed = True
                    self._unlinked.extend(steps)
                self._tracked.update(loads)
                if self in _pending:
                    _pending[self].append(batch)
                    return
                _pending[self] = deque([batch])
        except Exception as exc:
            self._failed = True
            logger.warning("Could not queue tool steps: %s", type(exc).__name__)
            return
        try:
            future = _writers.submit(lambda: contextvars.Context().run(self._drain))
            if isinstance(future, Future):
                future.add_done_callback(self._writer_done)
        except Exception as exc:
            self._discard()
            logger.warning("Could not start tool step writer: %s", type(exc).__name__)

    def _discard(self) -> None:
        with _pending_lock:
            self._failed = True
            self._unlinked.clear()
            _pending.pop(self, None)

    def _writer_done(self, future: Future) -> None:
        if future.cancelled() or future.exception() is not None:
            self._discard()
            logger.warning("Tool step writer stopped before completion")

    def _drain(self) -> None:
        session_id, owner, _ = self.scope
        while True:
            with _pending_lock:
                batch = _pending[self][0]
            with owner_context(owner, self._identity_tenant):
                set_current_auth_source(self._auth_source)
                for step in batch.steps:
                    try:
                        if not self.matches(session_id) or not batch.recorder.record_tool_step(session_id, step):
                            self._failed = True
                    except Exception as exc:
                        self._failed = True
                        logger.warning("Tool step write failed: %s", type(exc).__name__)
                if batch.final and not self._failed:
                    try:
                        if not self.matches(session_id) or not batch.recorder.complete_reply(
                            session_id, *batch.final, {step.call_id for step in batch.steps},
                        ):
                            self._failed = True
                    except Exception as exc:
                        self._failed = True
                        logger.warning("Reply evidence unavailable: %s", type(exc).__name__)
                for name in batch.loads:
                    try:
                        from services.skill_eval import get_skill_evaluator

                        if self.matches(session_id):
                            get_skill_evaluator().record_load(session_id, name)
                    except Exception as exc:
                        logger.warning("Skill load tracking failed: %s", type(exc).__name__)
                with _pending_lock:
                    _pending[self].popleft()
                if (batch.after_stored is not None and not self._failed
                    and self.matches(session_id)):
                    try:
                        batch.after_stored()
                    except Exception as exc:
                        logger.warning("Tool step callback failed: %s", type(exc).__name__)
            with _pending_lock:
                if not _pending[self]:
                    del _pending[self]
                    return


current_turn: contextvars.ContextVar[ToolTurn | None] = contextvars.ContextVar("tool_turn", default=None)


def note_message(session_id: str, role: str, event_id: str | None, seq: int | None,
                 segment_id: str | None = None) -> None:
    turn = current_turn.get()
    if not turn or not turn.matches(session_id):
        return
    if role == "user" and event_id == turn.event_id and type(seq) is int:
        turn.user_seq = seq
    elif role == "assistant" and segment_id == turn.segment_id:
        turn.candidate_seq = seq
