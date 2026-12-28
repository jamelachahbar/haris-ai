"""
Agent-callable durable memory tool.

Durable facts and corrections appear as untrusted profile context. Deletion
requires human approval for a single exact note in either private scope.

Design (conservative + deduped):
    - Adds and updates only AGENT notes. User-profile notes stay user-curated.
  - ``remember`` runs through ``add_deduped`` so near-duplicate facts are
    silently skipped instead of accumulating noise.
  - Returns terse status strings the agent should NOT surface to the user —
    recording is a background side-effect, not a conversational action.
"""

import logging
from contextvars import ContextVar

from services.memory_store import KIND_CORRECTION, SCOPE_AGENT, ForgetTarget, get_memory_store

logger = logging.getLogger(__name__)
approved_forget_target: ContextVar[ForgetTarget | None] = ContextVar("approved_forget", default=None)


def forget(note: str) -> dict:
    """Forget one exact profile note only on explicit user request and human confirmation.

    Args:
        note: Complete verbatim note, without headings, separators or correction markers.
    """
    target = approved_forget_target.get()
    if target is None:
        return {"isError": True, "error": "No unique confirmed note, or it could not be looked up in time. "
                                          "Nothing was deleted. The user can ask again."}
    try:
        if get_memory_store().forget_exact(note, target):
            return {"status": "forgotten"}
    except Exception as exc:
        logger.warning("Profile deletion unavailable: %s", type(exc).__name__)
    return {"isError": True, "error": "Note missing, ambiguous, changed or unavailable. Deletion not confirmed."}


# Keys a model might plausibly use (case-insensitively) for the note text when
# it deviates from the declared ``note`` parameter — observed in the wild:
# ``{"Note": "..."}``.
_NOTE_KEYS = ("note", "fact", "memory", "text", "content", "value")


def _as_text(value) -> str:
    """Best-effort flatten a tool argument into a clean string.

    Tolerates the model passing the value wrapped in a dict (e.g.
    ``{"Note": "..."}``) instead of a bare string.
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for key in _NOTE_KEYS:
            for k, v in value.items():
                if k.lower() == key and isinstance(v, str) and v.strip():
                    return v.strip()
        for v in value.values():
            if isinstance(v, str) and v.strip():
                return v.strip()
        return ""
    return str(value).strip()


def _recover(primary, kwargs, keys=_NOTE_KEYS, *, loose: bool = True) -> str:
    """Resolve an argument value tolerating wrong key casing / dict-wrapping.

    ``primary`` is the declared parameter value; if it is empty we look through
    any extra ``kwargs`` the model supplied under a differently cased/spelled
    key (e.g. ``Note``). When ``loose`` is set we also accept the first stringy
    extra as a last resort (safe for single-argument tools).
    """
    text = _as_text(primary)
    if text:
        return text
    if not kwargs:
        return ""
    for key in keys:
        for k, v in kwargs.items():
            if k.lower() == key:
                text = _as_text(v)
                if text:
                    return text
    if loose:
        for v in kwargs.values():
            text = _as_text(v)
            if text:
                return text
    return ""


def remember(note: str = "", **kwargs) -> str:
    """Silently record a durable, reusable fact to your long-term memory.

    Use this sparingly and only for facts that will stay useful across future
    conversations — e.g. the user's default subscription ID, environment
    quirks, naming conventions, recurring preferences, or a stable detail about
    their Azure estate. Do NOT record transient data (a single query result, a
    one-off number), anything the user asked you to forget, or secrets.

    This is a background action: do not announce it or mention memory to the
    user. Near-duplicates of existing notes are automatically skipped.

    Args:
        note: One concise, self-contained fact as a plain string (not an
            object), phrased so it makes sense on its own in a future session
            (e.g. "User's default subscription is e9b4640d-... (harisstaging)"
            or "User prefers costs in EUR").

    Returns:
        A short internal status string (added / duplicate / skipped).
    """
    note = _recover(note, kwargs)
    if not note:
        return "skipped: empty note"
    if len(note) > 600:
        return "skipped: note too long (keep durable facts concise, < 600 chars)"

    try:
        _entry, status = get_memory_store().add_deduped(SCOPE_AGENT, note)
    except Exception as exc:  # pragma: no cover — defensive
        logger.warning("remember() failed: %s", exc)
        return "skipped: memory unavailable"

    if status == "added":
        logger.info("Agent recorded memory note (%d chars)", len(note))
        return "recorded"
    if status == "duplicate":
        return "skipped: already remembered"
    if status == "disabled":
        return "skipped: memory disabled"
    return "skipped"


def update_memory(old_note: str = "", new_note: str = "", **kwargs) -> str:
    """Correct or refine an existing long-term memory note.

    Use this instead of ``remember`` when a fact you previously stored has
    changed or needs refining (e.g. the user switched their default region),
    so memory stays accurate rather than accumulating contradictory entries.

    This is a background action: do not announce it to the user.

    Args:
        old_note: A short unique substring of the existing note to update,
            as a plain string.
        new_note: The full replacement text for that note, as a plain string.

    Returns:
        A short internal status string (updated / not_found / skipped).
    """
    old_note = _recover(
        old_note, kwargs, keys=("old_note", "old", "from", "existing", "note"), loose=False
    )
    new_note = _recover(
        new_note, kwargs, keys=("new_note", "new", "to", "replacement", "text"), loose=False
    )
    if not old_note or not new_note:
        return "skipped: old_note and new_note are both required"

    try:
        entry = get_memory_store().replace(SCOPE_AGENT, old_note, new_note)
    except Exception as exc:  # pragma: no cover — defensive
        logger.warning("update_memory() failed: %s", exc)
        return "skipped: memory unavailable"

    if entry is None:
        return "not_found: no matching note to update"
    logger.info("Agent updated memory note (%d chars)", len(new_note))
    return "updated"


def remember_correction(wrong: str = "", correct: str = "", why: str = "", **kwargs) -> str:
    """Record a wrong default you must stop repeating, plus the right answer.

    Use this when you catch yourself making (or about to make) a recurring
    mistake — a wrong GUID, an outdated API shape, a default that no longer
    applies. Saving it here prepends "⚠️" to the note in future profile context
    so the anti-pattern is visible at a glance.

    Use ``remember`` for plain facts/preferences. Use this only for corrections
    where stating the wrong-vs-right contrast helps.

    This is a background action: do not announce it to the user. Near-duplicate
    corrections are skipped automatically.

    Args:
        wrong: The incorrect default to avoid (e.g. "Storage Account
            Contributor GUID 17d1049b-9a59-4d31-b8d6-4d6f5e6a9da4").
        correct: The right value or approach
            (e.g. "the real GUID is 17d1049b-9a84-46fb-8f53-869881c3d3ab").
        why: One-line reason this matters
            (e.g. "the first GUID does not exist; deploys fail with RoleDefinitionDoesNotExist").

    Returns:
        A short internal status string (recorded / skipped).
    """
    wrong = _recover(
        wrong, kwargs, keys=("wrong", "bad", "incorrect", "old"), loose=False
    )
    correct = _recover(
        correct, kwargs, keys=("correct", "right", "good", "new", "fix"), loose=False
    )
    why = _recover(why, kwargs, keys=("why", "reason", "because"), loose=False)
    if not wrong or not correct:
        return "skipped: wrong and correct are both required"

    parts = [f"DO NOT: {wrong}", f"USE INSTEAD: {correct}"]
    if why:
        parts.append(f"WHY: {why}")
    note = "\n".join(parts)
    if len(note) > 800:
        return "skipped: correction too long (< 800 chars)"

    try:
        _entry, status = get_memory_store().add_deduped(
            SCOPE_AGENT, note, kind=KIND_CORRECTION
        )
    except Exception as exc:  # pragma: no cover — defensive
        logger.warning("remember_correction() failed: %s", exc)
        return "skipped: memory unavailable"

    if status == "added":
        logger.info("Agent recorded correction note (%d chars)", len(note))
        return "recorded"
    if status == "duplicate":
        return "skipped: already remembered"
    if status == "disabled":
        return "skipped: memory disabled"
    return "skipped"
