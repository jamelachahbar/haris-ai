"""
Session Store — durable, FTS-searchable conversation history.

Today's Haris holds conversation history in-memory via agent_framework's
AgentSession. When the process restarts, that history is gone. This module
adds the persistence + retrieval layer Hermes calls `session_search`:

  - SessionRecorder.add_message(session_id, role, content)
    Persisted as agent_runner streams. SQLite + FTS5 index built lazily.

  - SessionRecorder.search(query, limit=3)
    Discovery shape (Hermes terminology):
      FTS5 hit dedupe by session, returns top N sessions with:
        - session_id, when, snippet (FTS5 highlight)
        - bookend_start: first 3 user+assistant messages
        - messages: ±5 messages around the hit (anchor flagged)
        - bookend_end:   last 3 user+assistant messages
        - match_message_id, messages_before, messages_after

  - SessionRecorder.scroll(session_id, around_message_id, window=5)
    Scroll shape: ±N messages around an anchor. Anchor included as
    orientation marker on both windows.

  - SessionRecorder.browse(limit=10)
    Most recent sessions chronologically.

Storage:
    Same SKILL_EVAL_DB SQLite (one file to back up). History and FTS5:
    sessions_log(session_id, started_at, title)
    messages_log(id, session_id, role, content, timestamp)
    tool_step: completed calls linked to user and reply message IDs, outside FTS
    messages_fts: VIRTUAL FTS5(content, role, content='messages_log',
                  content_rowid='id', tokenize='unicode61 remove_diacritics 2')

  Sync triggers keep FTS in sync without manual indexing.

Why FTS5 not LIKE: ranked relevance, snippet highlighting, ~100x faster on
multi-KB transcripts. SQLite ships FTS5 in stdlib (Python 3.x) so no extra
deps.

Configuration:
  HARIS_HOME or SKILL_EVAL_DB  - SQLite path (shared with ~/.haris default)
  SESSION_STORE_DISABLE         - '1' = no-op everything
  SESSION_STORE_MAX_CONTENT     - per-message truncation (default 8000 chars)
  SESSION_SEARCH_WINDOW_DEFAULT - default ±N around hits (default 5)
  SESSION_SEARCH_WINDOW_MAX     - clamp upper bound (default 20)
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

from core.persistence_policy import initialization_failed, require_cosmos_store, select_backend
from services.session_review import (
    MESSAGE_LIMIT,
    REPLY_LIMIT,
    STEP_BATCH,
    TURN_LIMIT,
    ReviewRecorder,
    feedback_target,
    interactive_session,
    loaded_skill,
)
from services.tool_steps import STEP_FIELDS, STEP_LIMIT, ToolStep, ordered_steps, pending_steps

logger = logging.getLogger(__name__)

SEARCH_DESCRIPTION = (
    "Use plain words and double-quoted phrases only. Match all terms first, then any term "
    "if none match. Full-text search has a substring fallback."
)


# ============================================================================
# Config
# ============================================================================


def _is_disabled() -> bool:
    return os.environ.get("SESSION_STORE_DISABLE", "").strip() in {"1", "true", "yes"}


def _default_db_path() -> Path:
    override = os.environ.get("SKILL_EVAL_DB")
    if override:
        return Path(override)
    home = Path(os.environ.get("HARIS_HOME") or Path.home() / ".haris")
    home.mkdir(parents=True, exist_ok=True)
    return home / "skill_eval.sqlite"


def _max_content_chars() -> int:
    try:
        return int(os.environ.get("SESSION_STORE_MAX_CONTENT", "8000"))
    except ValueError:
        return 8000


def _default_window() -> int:
    try:
        return int(os.environ.get("SESSION_SEARCH_WINDOW_DEFAULT", "5"))
    except ValueError:
        return 5


def _max_window() -> int:
    try:
        return int(os.environ.get("SESSION_SEARCH_WINDOW_MAX", "20"))
    except ValueError:
        return 20


def _iso_to_epoch(iso: Optional[str]) -> Optional[int]:
    """Convert an ISO-8601 timestamp to Unix epoch seconds (for UI rendering).

    The frontend SessionsPanel expects ``last_active`` as epoch seconds
    (``new Date(last_active * 1000)``). Returns None on missing/invalid input.
    """
    if not iso:
        return None
    try:
        return int(datetime.fromisoformat(iso).timestamp())
    except Exception:
        return None


# ============================================================================
# Schema
# ============================================================================


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sessions_log (
    session_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    title      TEXT
);

CREATE TABLE IF NOT EXISTS session_owners (
    session_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS message_feedback (
    session_id  TEXT NOT NULL,
    message_id  TEXT NOT NULL,
    message_index INTEGER NOT NULL,
    owner_id    TEXT NOT NULL,
    tenant_id   TEXT NOT NULL,
    rating      TEXT NOT NULL,
    category    TEXT,
    reason      TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (session_id, message_id, owner_id, tenant_id)
);

CREATE TABLE IF NOT EXISTS messages_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  TEXT NOT NULL,
    role        TEXT NOT NULL,
    content     TEXT NOT NULL,
    timestamp   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages_log(session_id, id);
CREATE INDEX IF NOT EXISTS idx_messages_timestamp ON messages_log(timestamp);

CREATE TABLE IF NOT EXISTS tool_step (
    session_id TEXT NOT NULL, owner_id TEXT NOT NULL, tenant_id TEXT NOT NULL,
    call_id TEXT NOT NULL, user_seq INTEGER NOT NULL, reply_seq INTEGER,
    position INTEGER NOT NULL, timestamp TEXT NOT NULL, tool_name TEXT NOT NULL,
    arguments TEXT NOT NULL, success INTEGER NOT NULL, error TEXT,
    PRIMARY KEY (session_id, owner_id, tenant_id, call_id)
);
CREATE INDEX IF NOT EXISTS idx_review_messages ON messages_log(session_id, role, id);
CREATE INDEX IF NOT EXISTS idx_review_steps ON tool_step(session_id, reply_seq, tool_name, success);
CREATE TABLE IF NOT EXISTS session_review (
    session_id TEXT PRIMARY KEY, state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS review_reply (
    session_id TEXT NOT NULL, seq INTEGER PRIMARY KEY, ordinal INTEGER NOT NULL,
    reply_id TEXT,
    rating TEXT, has_skill INTEGER NOT NULL DEFAULT 0, done INTEGER NOT NULL DEFAULT 0,
    UNIQUE(session_id, ordinal)
);
CREATE INDEX IF NOT EXISTS idx_review_pending ON review_reply(session_id, seq)
    WHERE rating = 'down' AND has_skill = 1 AND done = 0;
"""

_FTS_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    content,
    role UNINDEXED,
    session_id UNINDEXED,
    content='messages_log',
    content_rowid='id',
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS messages_log_ai AFTER INSERT ON messages_log BEGIN
    INSERT INTO messages_fts(rowid, content, role, session_id)
    VALUES (new.id, new.content, new.role, new.session_id);
END;

CREATE TRIGGER IF NOT EXISTS messages_log_ad AFTER DELETE ON messages_log BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, content, role, session_id)
    VALUES ('delete', old.id, old.content, old.role, old.session_id);
END;

CREATE TRIGGER IF NOT EXISTS messages_log_au AFTER UPDATE ON messages_log BEGIN
    INSERT INTO messages_fts(messages_fts, rowid, content, role, session_id)
    VALUES ('delete', old.id, old.content, old.role, old.session_id);
    INSERT INTO messages_fts(rowid, content, role, session_id)
    VALUES (new.id, new.content, new.role, new.session_id);
END;
"""


# ============================================================================
# Data classes
# ============================================================================


@dataclass
class Message:
    id: int
    session_id: str
    role: str
    content: str
    timestamp: str
    is_anchor: bool = False  # True for the FTS-matched message in result windows

    def to_dict(self) -> Dict[str, object]:
        return {
            "id": self.id,
            "session_id": self.session_id,
            "role": self.role,
            "content": self.content,
            "timestamp": self.timestamp,
            "is_anchor": self.is_anchor,
        }


@dataclass
class SearchHit:
    session_id: str
    title: Optional[str]
    when: str
    snippet: str
    bookend_start: List[Message] = field(default_factory=list)
    messages: List[Message] = field(default_factory=list)
    bookend_end: List[Message] = field(default_factory=list)
    match_message_id: Optional[int] = None
    messages_before: int = 0
    messages_after: int = 0
    tool_steps: list[dict] = field(default_factory=list)

    def to_dict(self) -> Dict[str, object]:
        return {
            "session_id": self.session_id,
            "title": self.title,
            "when": self.when,
            "snippet": self.snippet,
            "bookend_start": [m.to_dict() for m in self.bookend_start],
            "messages": [m.to_dict() for m in self.messages],
            "bookend_end": [m.to_dict() for m in self.bookend_end],
            "match_message_id": self.match_message_id,
            "messages_before": self.messages_before,
            "messages_after": self.messages_after,
            "tool_steps": self.tool_steps,
        }


# ============================================================================
# Recorder + Search
# ============================================================================


class _SqliteReview:
    done: int | None = None
    valid_until: float | None = None

    def __init__(self, conn: sqlite3.Connection, session_id: str):
        from services.owner_context import current_owner_id, current_tenant_id

        self.conn = conn
        self.sid = session_id
        self.scope = (session_id, current_owner_id(), current_tenant_id())
        row = conn.execute("SELECT state FROM session_review WHERE session_id = ?", (session_id,)).fetchone()
        self.state = json.loads(row[0]) if row else {}

    def messages(self, after: int, *, ids: set[int] | None = None) -> list[dict]:
        query = ("SELECT id AS seq, role, substr(content,1,4000) AS content FROM messages_log "
                 "WHERE session_id = ? AND role IN ('user','assistant') AND id > ? "
                 "AND NOT EXISTS (SELECT 1 FROM review_reply r WHERE r.seq = messages_log.id "
                 "AND r.reply_id LIKE 'pending:%') ")
        if ids:
            query += f"AND id IN ({','.join('?' for _ in ids)}) "
        else:
            query += ("AND review_managed = 0 AND NOT EXISTS (SELECT 1 FROM review_reply r "
                      "WHERE r.seq = messages_log.id AND r.completion IS NOT NULL) ")
        cursor = self.conn.execute(query + "ORDER BY id LIMIT ?", (
            self.sid, after, *(ids or ()), len(ids) if ids else MESSAGE_LIMIT + 1,
        ))
        return [dict(zip(("seq", "role", "content"), row)) for row in cursor]

    def users_due(self, after: int, needed: int) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM messages_log WHERE session_id = ? AND role = 'user' AND review_managed = 0 "
            "AND id > ? LIMIT 1 OFFSET ?", (self.sid, after, needed - 1),
        ).fetchone() is not None

    def turns(self, after: int) -> list[dict]:
        fields = ("seq", "user_seq", "completion", "step_count")
        rows = self.conn.execute(
            "SELECT seq, user_seq, completion, step_count FROM review_reply "
            "WHERE session_id = ? AND completion > ? ORDER BY completion LIMIT ?",
            (self.sid, after, TURN_LIMIT + 1),
        )
        return [dict(zip(fields, row)) for row in rows]

    def steps(self, after: int, *, reply: int | None = None, loads: bool = False) -> list[dict]:
        fields = ("seq", *STEP_FIELDS)
        query = (f"SELECT {', '.join(fields)} FROM tool_step WHERE session_id = ? "
                 "AND owner_id = ? AND tenant_id = ? AND reply_seq IS NOT NULL ")
        if reply is not None:
            query += "AND reply_seq = ? "
        else:
            query += "AND seq > ? "
        if loads:
            query += "AND tool_name = 'load_skill' AND success = 1 "
        limit = REPLY_LIMIT + 1 if reply else STEP_BATCH + 1
        rows = self.conn.execute(query + "ORDER BY seq LIMIT ?", (
            *self.scope, reply if reply is not None else after, limit,
        ))
        return [dict(zip(fields, row)) for row in rows]

    def reply(self, index: int | None) -> dict | None:
        fields = ("seq", "rating", "reply_id", "completion", "user_seq", "step_count", "rating_version")
        query = f"SELECT {', '.join(fields)} FROM review_reply WHERE session_id = ? AND "
        if index is None:
            query += ("rating = 'down' AND has_skill = 1 AND done = 0 AND completion IS NOT 0 "
                      "ORDER BY seq LIMIT 1")
            row = self.conn.execute(query, (self.sid,)).fetchone()
        else:
            row = self.conn.execute(query + "ordinal = ?", (self.sid, index)).fetchone()
        return dict(zip(fields, row)) if row else None

    def reply_by_seq(self, seq: int) -> dict | None:
        row = self.conn.execute(
            "SELECT r.ordinal, r.reply_id, r.completion, r.has_skill, r.rating, r.user_seq, r.step_count "
            "FROM review_reply r JOIN messages_log m "
            "ON m.id = r.seq AND m.session_id = r.session_id WHERE r.session_id = ? "
            "AND r.seq = ? AND m.role = 'assistant' AND trim(m.content) != ''",
            (self.sid, seq),
        ).fetchone()
        return dict(zip(("ordinal", "reply_id", "completion", "has_skill", "rating", "user_seq", "step_count"),
                        row)) if row else None

    def confirm(self, seq: int, reply_id: str) -> None:
        self.conn.execute("UPDATE review_reply SET reply_id = ?, completion = 0 WHERE session_id = ? AND seq = ?",
                          (reply_id, self.sid, seq))

    def publish(self, seq: int, user: int, completion: int, count: int, has_skill: bool) -> None:
        self.conn.execute(
            "UPDATE review_reply SET user_seq = ?, completion = ?, step_count = ?, has_skill = ? "
            "WHERE session_id = ? AND seq = ?", (user, completion, count, has_skill, self.sid, seq),
        )

    def save(self) -> None:
        self.conn.execute("INSERT OR REPLACE INTO session_review VALUES (?, ?)",
                          (self.sid, json.dumps(self.state)))
        if self.done:
            self.conn.execute("UPDATE review_reply SET done = 1 WHERE session_id = ? AND seq = ?",
                              (self.sid, self.done))


class SqliteSessionRecorder(ReviewRecorder):
    """Records conversation messages and provides FTS-backed search (SQLite).

    Default backend. For durable, multi-replica chat history on Azure prefer the
    Cosmos backend (``MEMORY_BACKEND=cosmos`` / ``SESSION_STORE_BACKEND=cosmos``);
    SQLite on /tmp is ephemeral and per-replica.
    """

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = db_path or _default_db_path()
        self._init_lock = threading.Lock()
        self._initialized = False

    # ---- Recording ----

    def _review_transaction(self, session_id: str, operation: Callable):
        from services import session_review

        self._ensure_schema()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not self._owns_session(conn, session_id):
                return None
            view = _SqliteReview(conn, session_id)
            before = json.dumps(view.state)
            result = operation(view)
            if view.valid_until is not None and session_review.time() >= view.valid_until:
                return None
            if json.dumps(view.state) != before:
                view.save()
            return result

    def claim_owner(self, session_id: str, owner_id: str, tenant_id: str) -> None:
        self._ensure_schema()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            binding = conn.execute(
                "SELECT owner_id, tenant_id FROM session_owners WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if binding is not None:
                if tuple(binding) != (owner_id, tenant_id):
                    raise PermissionError("Session not found.")
                return
            if conn.execute("SELECT 1 FROM sessions_log WHERE session_id = ?", (session_id,)).fetchone():
                raise PermissionError("Legacy session has no verified owner. Start a new chat.")
            conn.execute(
                "INSERT INTO session_owners(session_id, owner_id, tenant_id) VALUES (?, ?, ?)",
                (session_id, owner_id, tenant_id),
            )

    def owns_existing_session(self, session_id: str) -> bool:
        self._ensure_schema()
        with self._connect() as conn:
            return self._owns_session(conn, session_id)

    def add_message(
        self,
        session_id: str,
        role: str,
        content: str,
        timestamp: Optional[str] = None,
        *,
        segment_id: str | None = None,
    ) -> Optional[int]:
        """Persist a message. Returns the row id, or None on no-op.

        Idempotency: callers may call this multiple times for streamed
        assistant messages — we DO NOT dedupe automatically. Caller is
        expected to flush only once per logical message (e.g. when the
        assistant's turn closes).
        """
        if _is_disabled() or not session_id or not role:
            return None
        content = (content or "").strip()
        if not content:
            return None
        # Truncate gigantic tool outputs so the FTS index doesn't bloat
        max_chars = _max_content_chars()
        if len(content) > max_chars:
            content = content[:max_chars] + "\n…[truncated by session_store]"

        try:
            self._ensure_schema()
            ts = timestamp or datetime.now(timezone.utc).isoformat()
            from services.owner_context import current_owner_id, current_tenant_id
            self.claim_owner(session_id, current_owner_id(), current_tenant_id())
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                # Upsert session row (first message creates it)
                conn.execute(
                    "INSERT OR IGNORE INTO sessions_log(session_id, started_at) VALUES (?, ?)",
                    (session_id, ts),
                )
                cur = conn.execute(
                    "INSERT INTO messages_log(session_id, role, content, timestamp, review_managed) "
                    "VALUES (?, ?, ?, ?, ?)", (session_id, role, content, ts, bool(segment_id)),
                )
                if role == "assistant":
                    conn.execute(
                        "INSERT INTO review_reply(session_id, seq, reply_id, completion, ordinal) "
                        "SELECT ?, ?, ?, ?, COALESCE(MAX(ordinal) + 1, 0) FROM review_reply WHERE session_id = ?",
                        (session_id, cur.lastrowid, f"pending:{segment_id}" if segment_id else None,
                         0 if segment_id else None, session_id),
                    )
                    if not segment_id and interactive_session(session_id):
                        view = _SqliteReview(conn, session_id)
                        view.state["pending"] = True
                        view.save()
                return cur.lastrowid
        except Exception as exc:
            logger.warning("session_store.add_message failed: %s", exc)
            return None

    def record_tool_step(self, session_id: str, step: ToolStep) -> bool:
        from services.owner_context import (
            current_owner_id,
            current_tenant_id,
            has_current_owner_context,
        )

        if _is_disabled() or not has_current_owner_context():
            return False
        try:
            self._ensure_schema()
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                view = _SqliteReview(conn, session_id)
                needs_confirmation = False
                rated_ordinal = None
                reply = None
                if step.reply_seq:
                    reply = view.reply_by_seq(step.reply_seq)
                    if not reply or reply["completion"]:
                        return False
                    if reply["reply_id"] and reply["reply_id"] != f"reply:{step.segment_id}":
                        return False
                    needs_confirmation = not reply["reply_id"]
                cursor = conn.execute(
                    "INSERT INTO tool_step "
                    f"(session_id, owner_id, tenant_id, seq, {', '.join(STEP_FIELDS)}) "
                    "SELECT o.session_id, o.owner_id, o.tenant_id, "
                    "CASE WHEN ? THEN (SELECT COALESCE(MAX(seq), 0) + 1 FROM tool_step "
                    "WHERE session_id = o.session_id) END, "
                    f"{', '.join('?' for key in STEP_FIELDS)} "
                    "FROM session_owners o JOIN messages_log m ON m.session_id = o.session_id "
                    "WHERE o.session_id = ? AND o.owner_id = ? AND o.tenant_id = ? "
                    "AND m.id = ? AND m.role = 'user' AND (? IS NULL OR EXISTS ("
                    "SELECT 1 FROM messages_log r WHERE r.session_id = o.session_id "
                    "AND r.id = ? AND r.role = 'assistant' AND r.id > m.id)) "
                    "ON CONFLICT(session_id, owner_id, tenant_id, call_id) DO UPDATE "
                    "SET reply_seq = excluded.reply_seq, seq = excluded.seq "
                    "WHERE tool_step.reply_seq IS NULL AND excluded.reply_seq IS NOT NULL "
                    "AND tool_step.user_seq = excluded.user_seq "
                    "AND tool_step.position = excluded.position AND tool_step.timestamp = excluded.timestamp "
                    "AND tool_step.tool_name = excluded.tool_name AND tool_step.arguments = excluded.arguments "
                    "AND tool_step.success = excluded.success AND tool_step.error IS excluded.error",
                    (bool(step.reply_seq and not step.segment_id), *step.fields().values(),
                     session_id, current_owner_id(), current_tenant_id(),
                     step.user_seq, step.reply_seq, step.reply_seq),
                )
                if cursor.rowcount == 1 and (not step.reply_seq or step.segment_id):
                    conn.execute("UPDATE messages_log SET review_managed = 1 "
                                 "WHERE id = ? AND review_managed = 0", (step.user_seq,))
                if cursor.rowcount == 1 and step.reply_seq:
                    if step.segment_id:
                        if needs_confirmation:
                            view.confirm(step.reply_seq, f"reply:{step.segment_id}")
                        return True
                    if loaded_skill(step.fields()):
                        conn.execute("UPDATE review_reply SET has_skill = 1 WHERE session_id = ? AND seq = ?",
                                     (session_id, step.reply_seq))
                        if reply and reply.get("rating"):
                            rated_ordinal = reply["ordinal"]
                    if interactive_session(session_id):
                        if not view.state.get("pending"):
                            view.state["pending"] = True
                            view.save()
                stored: bool = cursor.rowcount == 1
            if rated_ordinal is not None:
                self._rating_stored(session_id, rated_ordinal)
            return stored
        except Exception as exc:
            logger.warning("Could not record tool step: %s", type(exc).__name__)
            return False

    def _tool_steps(self, conn, session_id: str, messages: list[Message]) -> list[dict]:
        from services.owner_context import (
            current_owner_id,
            current_tenant_id,
            has_current_owner_context,
        )

        if not messages or not has_current_owner_context():
            return []
        ids = {message.id for message in messages}
        slots = ",".join("?" for mid in ids)
        pending = pending_steps(self, session_id, messages)
        try:
            rows = conn.execute(
                f"SELECT {', '.join(STEP_FIELDS)} FROM tool_step "
                "WHERE session_id = ? AND owner_id = ? AND tenant_id = ? "
                f"AND (user_seq IN ({slots}) OR reply_seq IN ({slots})) "
                "ORDER BY timestamp DESC LIMIT ?",
                (session_id, current_owner_id(), current_tenant_id(), *ids, *ids, STEP_LIMIT),
            )
            return ordered_steps([dict(zip(STEP_FIELDS, row)) for row in rows], pending)
        except Exception as exc:
            logger.warning("Could not read tool steps: %s", type(exc).__name__)
            return ordered_steps([], pending)

    def record_feedback(
        self,
        session_id: str,
        message_id: str,
        message_index: int | None,
        rating: str,
        category: Optional[str] = None,
        reason: Optional[str] = None,
        *,
        reply_seq: int | None = None,
    ) -> int:
        """Upsert feedback for one message after verifying session ownership."""
        if _is_disabled():
            raise RuntimeError("Feedback storage is disabled.")
        if not session_id or rating not in {"up", "down"}:
            raise ValueError("Invalid message feedback.")

        from services.owner_context import (
            current_owner_id,
            current_tenant_id,
            has_current_owner_context,
        )

        if not has_current_owner_context():
            raise PermissionError("Session not found.")
        owner_id = current_owner_id()
        tenant_id = current_tenant_id()
        now = datetime.now(timezone.utc).isoformat()
        self._ensure_schema()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            binding = conn.execute(
                "SELECT owner_id, tenant_id FROM session_owners WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if binding is None or tuple(binding) != (owner_id, tenant_id):
                raise PermissionError("Session not found.")
            view = _SqliteReview(conn, session_id)
            seq, ordinal, has_skill = feedback_target(view, message_id, message_index, reply_seq)
            conn.execute(
                """
                INSERT INTO message_feedback(
                    session_id, message_id, message_index, owner_id, tenant_id,
                    rating, category, reason, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id, message_id, owner_id, tenant_id) DO UPDATE SET
                    message_index = excluded.message_index,
                    rating = excluded.rating,
                    category = excluded.category,
                    reason = excluded.reason,
                    updated_at = excluded.updated_at
                """,
                (session_id, f"reply:{seq}", ordinal, owner_id, tenant_id,
                 rating, category, reason, now, now),
            )
            conn.execute("UPDATE review_reply SET rating = ?, has_skill = ?, rating_version = rating_version + 1 "
                         "WHERE session_id = ? AND seq = ?", (rating, has_skill, session_id, seq))
            lease = view.state.get("lease", {})
            if rating == "up" and lease.get("reply") == seq:
                lease["cancelled"] = True
                view.save()
            elif rating == "down" and interactive_session(session_id):
                view.state["pending"] = True
                view.save()
        if has_skill:
            self._rating_stored(session_id, ordinal)
        return ordinal

    def set_title(self, session_id: str, title: str) -> None:
        """Optional: tag a session with a human-readable title (first prompt, etc.)."""
        if _is_disabled() or not session_id or not title:
            return
        try:
            self._ensure_schema()
            with self._connect() as conn:
                if not self._owns_session(conn, session_id):
                    return
                conn.execute(
                    "UPDATE sessions_log SET title = ? WHERE session_id = ?",
                    (title.strip()[:200], session_id),
                )
        except Exception as exc:
            logger.warning("session_store.set_title failed: %s", exc)

    # ---- Discovery shape ----

    def search(
        self,
        query: str,
        limit: int = 3,
        role_filter: Optional[Iterable[str]] = None,
    ) -> List[SearchHit]:
        """Top-N session hits with bookends + per-hit window.

        Hermes's discovery shape:
          - FTS5 ranked, deduped by session
          - For each session: first-3 messages, ±5 around match, last-3 messages
          - Returns ranked list capped at `limit`

        role_filter: defaults to {'user', 'assistant'} (skip noisy tool output).
        """
        if _is_disabled() or not query.strip():
            return []
        try:
            self._ensure_schema()
        except Exception as exc:
            logger.warning("session_store.search: schema init failed: %s", exc)
            return []

        # Default to user+assistant only (tool output is usually noise)
        roles = set(role_filter) if role_filter else {"user", "assistant"}
        roles_sql_in = ",".join("?" for _ in roles)

        terms = search_terms(query)
        if not terms:
            return []

        window = _default_window()

        out: List[SearchHit] = []
        seen_sessions: set = set()
        from services.owner_context import current_owner_id, current_tenant_id
        try:
            with self._connect() as conn:
                def fetch(joiner: str, full_text: bool) -> list[dict]:
                    if full_text:
                        source = "messages_fts JOIN messages_log m ON m.id = messages_fts.rowid"
                        snippet = "snippet(messages_fts, 0, '[', ']', '…', 16)"
                        predicate, order = "messages_fts MATCH ?", "rank"
                        values = [joiner.join(f'"{term}"' for term in terms)]
                    else:
                        source, snippet = "messages_log m", "substr(m.content, 1, 160)"
                        predicate = joiner.join("instr(lower(m.content), ?) > 0" for term in terms)
                        order, values = "m.timestamp DESC", terms
                    cursor = conn.cursor()
                    cursor.row_factory = sqlite3.Row
                    rows = cursor.execute(
                        f"SELECT m.id, m.session_id, m.content, m.timestamp, {snippet} AS snippet "
                        f"FROM {source} JOIN session_owners o ON o.session_id = m.session_id "
                        f"WHERE ({predicate}) AND o.owner_id = ? AND o.tenant_id = ? "
                        f"AND m.role IN ({roles_sql_in}) ORDER BY {order} LIMIT ?",
                        (*values, current_owner_id(), current_tenant_id(), *roles, max(50, limit * 5)),
                    )
                    return [dict(row) for row in rows]

                for row in search_candidates(terms, fetch):
                    mid, sid = row["id"], row["session_id"]
                    if sid in seen_sessions:
                        continue
                    seen_sessions.add(sid)
                    if len(out) >= limit:
                        break

                    # Pull bookends + window
                    bookend_start = self._fetch_bookend(conn, sid, "start", n=3, roles=roles)
                    bookend_end = self._fetch_bookend(conn, sid, "end", n=3, roles=roles)
                    window_msgs, before, after = self._fetch_window(conn, sid, mid, window)

                    # Title
                    title_row = conn.execute(
                        "SELECT title FROM sessions_log WHERE session_id = ?",
                        (sid,),
                    ).fetchone()
                    title = title_row[0] if title_row else None

                    out.append(
                        SearchHit(
                            session_id=sid,
                            title=title,
                            when=row["timestamp"],
                            snippet=row["snippet"] or "",
                            bookend_start=bookend_start,
                            messages=window_msgs,
                            bookend_end=bookend_end,
                            match_message_id=mid,
                            messages_before=before,
                            messages_after=after,
                            tool_steps=self._tool_steps(conn, sid, bookend_start + window_msgs + bookend_end),
                        )
                    )
        except sqlite3.OperationalError as exc:
            logger.warning("session_store.search failed: %s", type(exc).__name__)
            return []
        return out

    # ---- Scroll shape ----

    def scroll(
        self,
        session_id: str,
        around_message_id: int,
        window: Optional[int] = None,
    ) -> Dict[str, object]:
        """Return ±window messages centered on an anchor. Anchor included once."""
        if _is_disabled() or not session_id:
            return empty_window(session_id)
        w = self._clamp_window(window)
        try:
            self._ensure_schema()
            with self._connect() as conn:
                if not self._owns_session(conn, session_id):
                    return empty_window(session_id)
                msgs, before, after = self._fetch_window(conn, session_id, around_message_id, w)
                steps = self._tool_steps(conn, session_id, msgs)
            return {
                "session_id": session_id,
                "tool_steps": steps,
                "messages": [m.to_dict() for m in msgs],
                "messages_before": before,
                "messages_after": after,
                "anchor_id": around_message_id,
            }
        except Exception as exc:
            logger.warning("session_store.scroll failed: %s", exc)
            return empty_window(session_id)

    # ---- Browse shape ----

    def browse(self, limit: int = 10) -> List[Dict[str, object]]:
        """Most recent sessions chronologically, with preview of last message."""
        if _is_disabled():
            return []
        from services.owner_context import current_owner_id, current_tenant_id
        try:
            self._ensure_schema()
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT s.session_id, s.started_at, s.title,
                           (SELECT content FROM messages_log
                            WHERE session_id = s.session_id
                            ORDER BY id DESC LIMIT 1) AS last_content,
                           (SELECT COUNT(*) FROM messages_log
                            WHERE session_id = s.session_id) AS msg_count
                    FROM sessions_log s
                    JOIN session_owners o ON o.session_id = s.session_id
                    WHERE o.owner_id = ? AND o.tenant_id = ?
                    ORDER BY s.started_at DESC
                    LIMIT ?
                    """,
                    (current_owner_id(), current_tenant_id(), limit),
                ).fetchall()
        except Exception as exc:
            logger.warning("session_store.browse failed: %s", exc)
            return []
        out = []
        for sid, started, title, last, count in rows:
            preview = (last or "")[:200]
            out.append(
                {
                    "session_id": sid,
                    "started_at": started,
                    "last_active": _iso_to_epoch(started),
                    "source": "session_store",
                    "title": title,
                    "preview": preview,
                    "message_count": count,
                }
            )
        return out

    # ---- Internal helpers ----

    @staticmethod
    def _owns_session(conn, session_id: str) -> bool:
        from services.owner_context import current_owner_id, current_tenant_id
        return conn.execute(
            "SELECT 1 FROM session_owners WHERE session_id = ? AND owner_id = ? AND tenant_id = ?",
            (session_id, current_owner_id(), current_tenant_id()),
        ).fetchone() is not None

    def _fetch_bookend(self, conn, sid: str, end: str, n: int, roles: set) -> List[Message]:
        """First-N or last-N messages of a session, role-filtered."""
        roles_in = ",".join("?" for _ in roles)
        order = "ASC" if end == "start" else "DESC"
        rows = conn.execute(
            f"""
            SELECT id, session_id, role, content, timestamp
            FROM messages_log
            WHERE session_id = ? AND role IN ({roles_in})
            ORDER BY id {order}
            LIMIT ?
            """,
            (sid, *roles, n),
        ).fetchall()
        msgs = [Message(*r) for r in rows]
        if end == "end":
            msgs.reverse()
        return msgs

    def _fetch_window(self, conn, sid: str, anchor_id: int, window: int):
        """±window messages around anchor_id. Returns (messages, before_count, after_count)."""
        anchor_row = conn.execute(
            "SELECT id, session_id, role, content, timestamp FROM messages_log WHERE session_id = ? AND id = ?",
            (sid, anchor_id),
        ).fetchone()
        if anchor_row is None:
            return [], 0, 0
        before_rows = conn.execute(
            """
            SELECT id, session_id, role, content, timestamp
            FROM messages_log
            WHERE session_id = ? AND id < ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (sid, anchor_id, window),
        ).fetchall()
        before_count_row = conn.execute(
            "SELECT COUNT(*) FROM messages_log WHERE session_id = ? AND id < ?",
            (sid, anchor_id),
        ).fetchone()

        after_rows = conn.execute(
            """
            SELECT id, session_id, role, content, timestamp
            FROM messages_log
            WHERE session_id = ? AND id > ?
            ORDER BY id ASC
            LIMIT ?
            """,
            (sid, anchor_id, window),
        ).fetchall()
        after_count_row = conn.execute(
            "SELECT COUNT(*) FROM messages_log WHERE session_id = ? AND id > ?",
            (sid, anchor_id),
        ).fetchone()

        msgs: List[Message] = []
        for r in reversed(before_rows):
            msgs.append(Message(*r))
        if anchor_row:
            anchor_msg = Message(*anchor_row)
            anchor_msg.is_anchor = True
            msgs.append(anchor_msg)
        for r in after_rows:
            msgs.append(Message(*r))

        before_count = before_count_row[0] if before_count_row else 0
        after_count = after_count_row[0] if after_count_row else 0
        return msgs, before_count, after_count

    def _clamp_window(self, w: Optional[int]) -> int:
        if w is None:
            w = _default_window()
        return max(1, min(int(w), _max_window()))

    # ---- SQLite ----

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _ensure_schema(self) -> None:
        if self._initialized:
            return
        with self._init_lock:
            if self._initialized:
                return
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            with self._connect() as conn:
                conn.executescript(_SCHEMA_SQL)
                conn.execute("BEGIN IMMEDIATE")
                if not any(row[1] == "review_managed" for row in conn.execute("PRAGMA table_info(messages_log)")):
                    conn.execute("ALTER TABLE messages_log ADD COLUMN review_managed INTEGER NOT NULL DEFAULT 0")
                if not any(row[1] == "reply_id" for row in conn.execute("PRAGMA table_info(review_reply)")):
                    conn.execute("ALTER TABLE review_reply ADD COLUMN reply_id TEXT")
                if not any(row[1] == "rating_version" for row in conn.execute("PRAGMA table_info(review_reply)")):
                    conn.execute("ALTER TABLE review_reply ADD COLUMN rating_version INTEGER NOT NULL DEFAULT 0")
                if not any(row[1] == "completion" for row in conn.execute("PRAGMA table_info(review_reply)")):
                    conn.execute("ALTER TABLE review_reply ADD COLUMN completion INTEGER")
                    conn.execute("ALTER TABLE review_reply ADD COLUMN user_seq INTEGER")
                    conn.execute("ALTER TABLE review_reply ADD COLUMN step_count INTEGER")
                    conn.execute("CREATE UNIQUE INDEX idx_review_completion ON review_reply(session_id, completion) "
                                 "WHERE completion > 0")
                if not any(row[1] == "seq" for row in conn.execute("PRAGMA table_info(tool_step)")):
                    conn.execute("ALTER TABLE tool_step ADD COLUMN seq INTEGER")
                    conn.execute("UPDATE tool_step SET seq = rowid")
                    conn.execute("CREATE UNIQUE INDEX idx_step_sequence ON tool_step(session_id, seq)")
                    conn.execute(
                        "INSERT INTO review_reply(session_id, seq, ordinal) "
                        "SELECT session_id, id, ROW_NUMBER() OVER (PARTITION BY session_id ORDER BY id) - 1 "
                        "FROM messages_log WHERE role = 'assistant'"
                    )
                conn.commit()
                try:
                    conn.executescript(_FTS_SQL)
                except sqlite3.OperationalError as exc:
                    if "no such module: fts5" not in str(exc).lower():
                        raise
                    logger.warning("SQLite full-text index unavailable; substring fallback")
            self._initialized = True


def empty_window(session_id: str) -> dict:
    return {"session_id": session_id, "messages": [], "tool_steps": [],
            "messages_before": 0, "messages_after": 0}


def search_terms(query: str) -> list[str]:
    """Keep literal words and double-quoted phrases, never query syntax."""
    terms = []
    for phrase, word in re.findall(r'"([^"]*)"|([^\W_]+)', query[:1000].lower()):
        term = " ".join(re.findall(r"[^\W_]+", phrase)) if phrase else word
        if term and word not in {"and", "or", "not", "near"} and term not in terms:
            terms.append(term)
    return terms[:16]


def search_candidates(terms: list[str], fetch: Callable[[str, bool], list[dict]]) -> list[dict]:
    """Prefer all terms. On partial matches favor more literal coverage, then native rank."""
    def coverage(row: dict) -> int:
        text = " " + " ".join(re.findall(r"[^\W_]+", row["content"].lower())) + " "
        return sum(len(term) for term in terms if f" {term} " in text)

    for full_text in (True, False):
        try:
            rows = fetch(" AND ", full_text)
            if rows or len(terms) == 1:
                return rows
            return sorted(fetch(" OR ", full_text), key=coverage, reverse=True)
        except Exception as exc:
            if full_text:
                logger.warning("Session full-text search failed (%s); substring fallback", type(exc).__name__)
            else:
                logger.warning("Session substring search failed: %s", type(exc).__name__)
    return []


# ============================================================================
# Singleton
# ============================================================================

# Backward-compatible alias: historically the SQLite recorder was the only one
# and was named ``SessionRecorder``. Keep the name working for existing imports.
SessionRecorder = SqliteSessionRecorder


_recorder = None
_recorder_lock = threading.Lock()


def _session_backend() -> str:
    return select_backend("SESSION_STORE_BACKEND", default="sqlite")


def _build_recorder():
    """Construct the configured session recorder backend.

    Development retains SQLite fallback; production/staging fail explicitly.
    """
    if _session_backend() in {"cosmos", "cosmosdb", "azure-cosmos"}:
        try:
            from services.session_store_cosmos import CosmosSessionRecorder

            rec = CosmosSessionRecorder()
            logger.info("Session store backend: Cosmos DB (%s)", rec.db_path)
            return rec
        except Exception as exc:
            initialization_failed("SESSION_STORE_BACKEND")
            logger.error(
                "SESSION_STORE_BACKEND=cosmos requested but Cosmos init failed (%s); "
                "falling back to SQLite. Chat history will NOT persist across "
                "replicas/restarts.",
                exc,
            )
    return SqliteSessionRecorder()


def get_session_recorder():
    global _recorder
    select_backend("SESSION_STORE_BACKEND")
    require_cosmos_store(_recorder, "SESSION_STORE_BACKEND")
    if _recorder is None:
        with _recorder_lock:
            if _recorder is None:
                _recorder = _build_recorder()
    return require_cosmos_store(_recorder, "SESSION_STORE_BACKEND")


__all__ = [
    "SessionRecorder",
    "SqliteSessionRecorder",
    "Message",
    "SearchHit",
    "get_session_recorder",
]
