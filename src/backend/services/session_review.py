"""Scoped, synchronous storage contract for one bounded review at a time."""

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from time import time
from typing import Protocol, TypeVar
from uuid import uuid4

from core import config
from services import owner_context
from services.owner_context import has_current_owner_context
from services.tool_steps import STEP_FIELDS, safe_review_text

THRESHOLD = 10
MESSAGE_LIMIT = 64
TURN_LIMIT = MESSAGE_LIMIT // 2
STEP_BATCH = 128
REPLY_LIMIT = 256
_Result = TypeVar("_Result")


def interactive_session(session_id: str) -> bool:
    source = owner_context.current_auth_source()
    tenant = owner_context.current_identity_tenant_id()
    return bool(session_id and has_current_owner_context() and source in {"entra", "password"}
                and owner_context.current_owner_id() not in {"default", "local-demo-user"}
                 and ((source == "password" and tenant is None)
                     or (source == "entra" and tenant and tenant != "default"))
                and not (config.AUTH_DISABLED or config.DEMO_MODE or config.DEMO_CHAT_MODE)
                and not session_id.casefold().startswith(
                    ("digest-", "legacy-digest-", "evidence-", "scheduled-", "job-")))


@dataclass(frozen=True, slots=True)
class ReplySkills:
    reply_seq: int
    skill_names: tuple[str, ...]
    rating: str | None
    evidence_ready: bool = True
    rating_version: int = 0


@dataclass(frozen=True, slots=True)
class ReviewLease:
    token: str
    messages: list[dict]
    steps: list[dict]
    feedback_reply_seq: int | None
    repeated_steps: list[str] = field(default_factory=list)


_TOOL_NAME = re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b")


def mentioned_tools(text: str) -> set[str]:
    """Tool-like names in skill text or a check reason."""
    return set(_TOOL_NAME.findall(text))


def public_tool(name: str) -> str:
    """The tool's own name. The prefix Haris generates for a connection looks like a secret and helps nobody."""
    return re.sub(r"\Anative_[0-9a-f]{64}_{2,}", "", name)


def tool_aliases(name: str) -> set[str]:
    """Names a skill can use for a recorded call. MCP calls can be stored as ``server___tool``."""
    parts = re.split(r"_{2,}", name)
    return {name, parts[-1], "_".join(parts)}


def loaded_skill(step: dict) -> str | None:
    if step["tool_name"] != "load_skill" or not step["success"]:
        return None
    try:
        args = json.loads(step["arguments"])
    except (TypeError, ValueError):
        return None
    if isinstance(args, dict):
        name = args.get("skill_name") or args.get("name")
        if isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", name):
            return name
    return None


def _message(row: dict) -> dict:
    return {"id": row["seq"], "role": row["role"], "content": safe_review_text(row["content"])}


class ReviewView(Protocol):
    state: dict
    done: int | None
    valid_until: float | None

    def messages(self, after: int, *, ids: set[int] | None = None) -> list[dict]: ...
    def users_due(self, after: int, needed: int) -> bool: ...
    def turns(self, after: int) -> list[dict]: ...
    def steps(self, after: int, *, reply: int | None = None, loads: bool = False) -> list[dict]: ...
    def reply(self, index: int | None) -> dict | None: ...
    def reply_by_seq(self, seq: int) -> dict | None: ...
    def confirm(self, seq: int, reply_id: str) -> None: ...
    def publish(self, seq: int, user: int, completion: int, count: int, has_skill: bool) -> None: ...


def feedback_target(view: ReviewView, message_id: str, index: int | None,
                    reply_seq: int | None) -> tuple[int, int, bool]:
    if (not isinstance(message_id, str) or not message_id.strip()
            or (index is not None and (type(index) is not int or not 0 <= index < 2**53))
            or (reply_seq is not None and (type(reply_seq) is not int or not 0 < reply_seq < 2**53))
            or (index is None and reply_seq is None)):
        raise ValueError("Invalid assistant reply.")
    require_id = reply_seq is not None or message_id.startswith("reply:")
    if reply_seq is None:
        row = view.reply(index)
        if not row:
            raise ValueError("Invalid assistant reply.")
        reply_seq = row["seq"]
    reply = view.reply_by_seq(reply_seq)
    if (not reply or (index is not None and reply["ordinal"] != index)
            or (reply.get("reply_id") or "").startswith("pending:")
            or (require_id and message_id != reply.get("reply_id"))):
        raise ValueError("Invalid assistant reply.")
    has_skill = reply.get("has_skill", False)
    if reply.get("completion") is None:
        has_skill = any(loaded_skill(row) for row in view.steps(0, reply=reply_seq, loads=True))
    return reply_seq, reply["ordinal"], bool(has_skill and reply.get("completion") != 0)


def _reply_steps(view: ReviewView, reply: dict) -> list[dict]:
    rows = view.steps(0, reply=reply["seq"])
    if reply.get("completion") is not None and (
        not reply["completion"] or len(rows) != reply["step_count"]
        or any(row["user_seq"] != reply["user_seq"] for row in rows)
    ):
        raise ValueError("Incomplete review evidence")
    return rows


def _acquire(view: ReviewView, seconds: int) -> ReviewLease | None:
    state = view.state
    if state.get("lease", {}).get("expires", 0) > time():
        return None
    pending = view.reply(None)
    reply = pending["seq"] if pending else None
    after_message = state.get("message", 0)
    after_step = state.get("step", 0)
    after_turn = state.get("turn", 0)
    turns = view.turns(after_turn)
    expected = min(TURN_LIMIT + 1, state.get("published", 0) - after_turn)
    if len(turns) != expected or any(
        turn["completion"] != position for position, turn in enumerate(turns, after_turn + 1)
    ):
        return None
    steps = view.steps(after_step)
    repeated = state.get("repeated") if turns else None
    if not (reply or repeated or state.get("more") or len(turns) >= THRESHOLD
            or len(steps) + sum(turn["step_count"] for turn in turns) >= THRESHOLD
            or view.users_due(after_message, THRESHOLD - len(turns))):
        state.pop("pending", None)
        state.pop("repeated", None)
        state.pop("lease", None)
        return None

    messages = view.messages(after_message)
    completed: list[dict] = []
    count = 0
    for turn in turns[:TURN_LIMIT]:
        if completed and count + turn["step_count"] > STEP_BATCH:
            break
        completed.append(turn)
        count += turn["step_count"]
    message_slots = MESSAGE_LIMIT - 2 * len(completed)
    step_slots = max(0, STEP_BATCH - count)
    more = len(turns) > len(completed) or len(messages) > message_slots or len(steps) > step_slots
    messages, steps = messages[:message_slots], steps[:step_slots]
    upper_message = messages[-1]["seq"] if messages else after_message
    upper_step = steps[-1]["seq"] if steps else after_step
    upper_turn = completed[-1]["completion"] if completed else after_turn
    related: set[int] = set()
    for turn in completed:
        related.update((turn["user_seq"], turn["seq"]))
        if turn["step_count"]:
            steps.extend(_reply_steps(view, turn))
    if pending and reply is not None and reply not in related:
        steps.extend(_reply_steps(view, pending))
        related.add(reply)
    calls = {row["call_id"]: {key: row[key] for key in STEP_FIELDS} for row in steps}
    for step in calls.values():
        step["success"] = bool(step["success"])
        step["error"] = None if step["success"] else "tool_failed"
        step["tool_name"] = public_tool(step["tool_name"])
        for key in ("call_id", "tool_name", "timestamp"):
            step[key] = safe_review_text(step[key], 256)
        related.add(step["user_seq"])
        if step["reply_seq"]:
            related.add(step["reply_seq"])
    related.difference_update(row["seq"] for row in messages)
    if related:
        messages.extend(view.messages(0, ids=related))
    if not related.issubset(row["seq"] for row in messages):
        raise ValueError("Missing review turn")
    evidence = [_message(row) for row in sorted(messages, key=lambda item: item["seq"])]
    ordered = sorted(calls.values(), key=lambda row: (row["user_seq"], row["position"], row["call_id"]))
    token = uuid4().hex
    state["pending"] = True
    state["lease"] = {"token": token, "expires": time() + seconds, "reply": reply,
                      "message": upper_message, "step": upper_step, "turn": upper_turn, "more": more,
                      "repeated": repeated}
    return ReviewLease(token, evidence, ordered, reply, repeated or [])


def _duration(seconds: int) -> int:
    if type(seconds) is not int or not 1 <= seconds <= 3600:
        raise ValueError("Invalid review lease duration")
    return seconds


def _enabled(session_id: str) -> bool:
    from services.session_store import _is_disabled

    return bool(session_id and has_current_owner_context() and not _is_disabled())


class ReviewRecorder:
    def _rating_stored(self, session_id: str, ordinal: int) -> None:
        try:
            from services.skill_eval import schedule_rating

            schedule_rating(self, session_id, ordinal)
        except Exception as exc:
            logging.getLogger(__name__).warning("Rating submission unavailable: %s", type(exc).__name__)

    def _review_transaction(
        self, session_id: str, operation: Callable[[ReviewView], _Result]
    ) -> _Result | None:
        raise NotImplementedError

    def confirm_reply(self, session_id: str, seq: int, segment_id: str) -> bool:
        def confirm(view: ReviewView) -> bool:
            reply = view.reply_by_seq(seq)
            if not reply or reply.get("reply_id") != f"pending:{segment_id}":
                return False
            view.confirm(seq, f"reply:{segment_id}")
            if interactive_session(session_id):
                view.state["pending"] = True
            return True

        return bool(_enabled(session_id) and self._review_transaction(session_id, confirm))

    def complete_reply(self, session_id: str, seq: int, segment_id: str, user: int,
                       calls: set[str]) -> bool:
        """Publish the exact final call set and advance the completion clock together."""
        def complete(view: ReviewView) -> tuple[int, bool] | None:
            reply = view.reply_by_seq(seq)
            if (not reply or reply.get("reply_id") != f"reply:{segment_id}"
                    or reply.get("completion") != 0 or not 0 < user < seq or len(calls) > REPLY_LIMIT):
                return None
            messages = view.messages(0, ids={user})
            if not messages or messages[0]["role"] != "user":
                return None
            rows = view.steps(0, reply=seq)
            if (len(rows) != len(calls) or {row["call_id"] for row in rows} != calls
                    or any(row["user_seq"] != user or row.get("seq") is not None for row in rows)):
                return None
            completion = view.state.get("published", 0) + 1
            has_skill = any(loaded_skill(row) for row in rows)
            view.publish(seq, user, completion, len(rows), has_skill)
            view.state["published"] = completion
            if interactive_session(session_id):
                view.state["pending"] = True
            return reply["ordinal"], bool(has_skill and reply.get("rating"))

        result = self._review_transaction(session_id, complete) if _enabled(session_id) else None
        if result and result[1]:
            self._rating_stored(session_id, result[0])
        return result is not None

    def get_reply_skills(self, session_id: str, message_index: int) -> ReplySkills | None:
        """Resolve a zero-based assistant ordinal, never a client message ID."""
        if not _enabled(session_id) or type(message_index) is not int or not 0 <= message_index < 2**53:
            return None

        def lookup(view: ReviewView) -> ReplySkills | None:
            reply = view.reply(message_index)
            if not reply or (reply.get("reply_id") or "").startswith("pending:"):
                return None
            version = reply.get("rating_version", 0)
            if reply.get("completion") == 0:
                return ReplySkills(reply["seq"], (), reply.get("rating"), False, version)
            if reply.get("completion"):
                rows = _reply_steps(view, reply)
            else:
                rows = view.steps(0, reply=reply["seq"], loads=True)
            names = {name for row in rows if (name := loaded_skill(row))}
            return ReplySkills(reply["seq"], tuple(sorted(names)), reply.get("rating"),
                               rating_version=version)

        return self._review_transaction(session_id, lookup)

    def acquire_review(self, session_id: str, *, lease_seconds: int = 120,
                       pending_only: bool = False, repeated: list[str] | None = None) -> ReviewLease | None:
        def acquire(view: ReviewView) -> ReviewLease | None:
            if repeated:  # stored, so a failed review is tried again with the next signal
                view.state["repeated"] = repeated
            if pending_only and not any(view.state.get(key) for key in ("pending", "more", "lease")):
                return None
            return _acquire(view, _duration(lease_seconds))

        if _enabled(session_id):
            return self._review_transaction(session_id, acquire)
        return None

    def renew_review(self, session_id: str, token: str, *, lease_seconds: int = 120) -> str | None:
        """Rotate the fence. Discard results unless renewal succeeds before side effects."""
        def renew(view: ReviewView) -> str | None:
            lease = view.state.get("lease")
            if (not lease or lease["token"] != token or lease["expires"] <= time()
                    or lease.get("cancelled")):
                return None
            view.valid_until = lease["expires"]
            renewed = uuid4().hex
            lease.update(token=renewed, expires=time() + _duration(lease_seconds), renewed=True)
            return renewed

        return self._review_transaction(session_id, renew) if _enabled(session_id) else None

    def finish_review(self, session_id: str, token: str, *, success: bool) -> bool:
        """Release the current fence. Only a renewed token can commit the captured bounds."""
        def finish(view: ReviewView) -> bool:
            lease = view.state.get("lease")
            if not lease or lease["token"] != token or lease["expires"] <= time():
                return False
            if success and not (lease.get("renewed") or lease.get("cancelled")):
                return False
            view.valid_until = lease["expires"]
            del view.state["lease"]
            if success:
                if lease.get("cancelled"):
                    return False
                view.state.update({key: lease[key] for key in ("message", "step", "turn", "more") if key in lease})
                # A repeat seen while this review ran still needs its own.
                if view.state.get("repeated") == lease.get("repeated"):
                    view.state.pop("repeated", None)
                view.done = lease["reply"]
            return True

        return bool(_enabled(session_id) and self._review_transaction(session_id, finish))
