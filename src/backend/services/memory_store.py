"""
Memory Store — durable agent + user notes that survive across sessions.

Companion to skill_eval.py. Where skill_eval measures behavior, memory_store
gives the agent a place to *remember*:

  user scope:   who they are, preferences, recurring corrections
  agent scope:  notes the agent makes for its future self — lessons learned,
                facts about the environment, conventions discovered

The runner sends profile changes as untrusted user context, capped per scope.

Architecture:

  MemoryStore (singleton)
    ├── get(scope) -> str                         # full text for prompt injection
    ├── list_entries(scope) -> list[Entry]        # structured view for UI
    ├── add(scope, content, *, kind, verified_at, source_url)  # append a new fact
    ├── replace(scope, old_text, new_content, *, kind=..., verified_at=..., source_url=...)
    ├── remove(scope, old_text)                   # fuzzy substring delete
    ├── reset(scope)                              # wipe + reseed (rare)
    └── stats() -> dict                           # size, entries, last_modified

  Stored in the same skill_eval.sqlite (SKILL_EVAL_DB) for ops simplicity.
  Tables:
    memory_entries(id, scope, content, created_at, updated_at,
                   kind, verified_at, source_url)
    -- one row per "fact". Composed into a single prompt-ready string via get().

Entry metadata (added 2026-06-14):
  - ``kind``: 'fact' | 'rule' | 'correction' | 'preference' (defaults to 'fact').
    Entries with ``kind='correction'`` are rendered with a leading "⚠️ " in the
    prompt so the agent treats them as anti-patterns (do-not-repeat rules) — the
    primary use case is recording wrong defaults you keep making (a bad GUID,
    a deprecated API shape). Wire from the agent via ``remember_correction``.
  - ``verified_at`` / ``source_url``: optional audit metadata exposed through
    ``to_dict()`` and the REST API for UI display. **Not** rendered into the
    prompt itself (keeps the byte cap honest); write them into ``content`` if
    you want the model to see them.

Schema is migrated in place on first connect (PRAGMA table_info + ALTER) so
older databases without these columns auto-upgrade with no manual step. Cosmos
is schemaless — old documents without the fields read back with defaults.

Storage design notes (why SQLite, why not file):
  - Concurrent safety: multiple gateway workers can read concurrently
  - Atomic add/replace/remove without temp-file dance
  - Cheap to extend with metadata (importance, last_referenced, etc.) later
  - Backups: one DB to dump

All operations resolve owner and tenant from request context. Legacy unowned
rows migrate to the reserved default/default standalone identity.

Configuration:
  SKILL_EVAL_DB             - SQLite path. Default: ~/.haris/skill_eval.sqlite
  MEMORY_STORE_DISABLE      - '1' = no-op everything (kill switch)
  MEMORY_USER_MAX_CHARS     - cap for user scope (default 2000)
  MEMORY_AGENT_MAX_CHARS    - cap for agent scope (default 2000)
  MEMORY_ENTRY_SEPARATOR    - between-entry separator in get() (default '\n§\n')
"""

from __future__ import annotations

import difflib
import logging
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from core.persistence_policy import initialization_failed, require_cosmos_store, select_backend
from services.store_identity import store_identity

logger = logging.getLogger(__name__)


# Scope constants
SCOPE_USER = "user"
SCOPE_AGENT = "agent"
VALID_SCOPES = {SCOPE_USER, SCOPE_AGENT}


# Entry kinds — coarse classification of *what* a note is, so the agent and the
# UI can treat it differently. Stored as a single string column (not an enum)
# so future kinds don't require a schema change.
#
#   fact        - a piece of context (default; e.g. "User's default sub is X")
#   rule        - a standing instruction the agent should follow
#   correction  - an anti-pattern: a wrong default the agent must not repeat
#                 (rendered with a ⚠️ prefix so it stands out in the prompt)
#   preference  - a user preference (e.g. "prefers terse responses")
KIND_FACT = "fact"
KIND_RULE = "rule"
KIND_CORRECTION = "correction"
KIND_PREFERENCE = "preference"
VALID_KINDS = {KIND_FACT, KIND_RULE, KIND_CORRECTION, KIND_PREFERENCE}


# Default entry separator chosen to be:
# - visually unobtrusive in markdown rendering
# - extremely unlikely in user content (so split/join is safe)
# - identical to what Hermes uses in memory injection
DEFAULT_SEPARATOR = "\n§\n"


# ============================================================================
# Configuration
# ============================================================================


def _is_disabled() -> bool:
    return os.environ.get("MEMORY_STORE_DISABLE", "").strip() in {"1", "true", "yes"}


def _default_db_path() -> Path:
    # Reuse the skill_eval DB so we have one connection pool / one backup target.
    override = os.environ.get("SKILL_EVAL_DB")
    if override:
        return Path(override)
    home = Path(os.environ.get("HARIS_HOME") or Path.home() / ".haris")
    home.mkdir(parents=True, exist_ok=True)
    return home / "skill_eval.sqlite"


def _max_chars_for(scope: str) -> int:
    if scope == SCOPE_USER:
        env_key = "MEMORY_USER_MAX_CHARS"
        default = 2000
    elif scope == SCOPE_AGENT:
        env_key = "MEMORY_AGENT_MAX_CHARS"
        default = 2000
    else:
        return 2000
    try:
        return int(os.environ.get(env_key, str(default)))
    except ValueError:
        return default


def _separator() -> str:
    return os.environ.get("MEMORY_ENTRY_SEPARATOR", DEFAULT_SEPARATOR)


def _dedupe_threshold() -> float:
    """Similarity ratio at/above which a new note is treated as a duplicate."""
    try:
        return float(os.environ.get("MEMORY_DEDUPE_THRESHOLD", "0.86"))
    except ValueError:
        return 0.86


def _normalize_for_dedup(text: str) -> str:
    """Lowercase, strip punctuation, and collapse whitespace for fuzzy compare."""
    text = (text or "").lower()
    text = re.sub(r"[^\w\s]", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


# ============================================================================
# Read cache
# ============================================================================
#
# Memory is read on EVERY agent turn (render_memory_block -> get -> list_entries)
# and polled by the UI memory tab (/stats, /{scope}). With the Cosmos backend
# each read is a network round-trip, so an active chat hammers Cosmos and the
# UI's reads queue behind it ("memory keeps loading"). A tiny per-(owner, scope)
# TTL cache collapses those repeated reads to one round-trip per TTL window.
#
# Correctness: every write (add/replace/remove/reset) calls
# ``invalidate_memory_cache()``, so a note added in one tab is visible to the
# agent's next turn in the same replica immediately. Across replicas staleness
# is bounded by the TTL (default 10s). Set MEMORY_CACHE_TTL=0 to disable.
_READ_CACHE: Dict[tuple, Tuple[float, List["MemoryEntry"]]] = {}
_READ_CACHE_LOCK = threading.Lock()


def _memory_cache_ttl() -> float:
    try:
        return float(os.environ.get("MEMORY_CACHE_TTL", "10"))
    except ValueError:
        return 10.0


@dataclass(eq=False)
class ProfileSnapshot:
    """A write detaches this generation, including any read still in flight."""

    value: str | None = None
    expires: float = 0

    def cached(self) -> str | None:
        return self.value if time.monotonic() < self.expires else None

    def load(self) -> str:
        value = render_memory_block()
        self.value = value
        self.expires = time.monotonic() + _memory_cache_ttl()
        return value


_PROFILES: dict[tuple, ProfileSnapshot] = {}


def profile_snapshot() -> ProfileSnapshot:
    from services.owner_context import current_auth_source, current_identity_tenant_id

    key = (*store_identity(), current_identity_tenant_id(), current_auth_source(), _is_disabled())
    with _READ_CACHE_LOCK:
        if key not in _PROFILES:
            if len(_PROFILES) >= 256:
                _PROFILES.pop(next(iter(_PROFILES)))
            _PROFILES[key] = ProfileSnapshot()
        return _PROFILES[key]


def invalidate_memory_cache() -> None:
    """Invalidate this identity's snapshots, including reads started before the write."""
    identity = store_identity()
    with _READ_CACHE_LOCK:
        _READ_CACHE.clear()
        for key in list(_PROFILES):
            if key[:2] == identity:
                del _PROFILES[key]


# ============================================================================
# SQLite schema (extends skill_eval.sqlite)
# ============================================================================


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS memory_entries (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    scope       TEXT NOT NULL,
    content     TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    kind        TEXT NOT NULL DEFAULT 'fact',
    verified_at TEXT,
    source_url  TEXT
);
CREATE INDEX IF NOT EXISTS idx_memory_scope_id ON memory_entries(scope, id);
"""

# Columns added after v1. Older DBs may not have them; ``_ensure_schema`` ALTERs
# them in on first connect. Keep the type/default in sync with ``_SCHEMA_SQL``.
_LATE_COLUMNS: Tuple[Tuple[str, str], ...] = (
    ("owner_id", "TEXT NOT NULL DEFAULT 'default'"),
    ("tenant_id", "TEXT NOT NULL DEFAULT 'default'"),
    ("kind", "TEXT NOT NULL DEFAULT 'fact'"),
    ("verified_at", "TEXT"),
    ("source_url", "TEXT"),
)


# ============================================================================
# Data class
# ============================================================================


@dataclass(frozen=True)
class ForgetTarget:
    identity: tuple[str, str]
    scope: str
    entry_id: int | str
    revision: str


@dataclass
class MemoryEntry:
    # id is int for the SQLite backend (AUTOINCREMENT) and str for the Cosmos
    # backend (document id). Callers treat it as an opaque handle.
    id: object
    scope: str
    content: str
    created_at: str
    updated_at: str
    # Metadata added after v1 — all optional, sensible defaults so existing
    # callers and old rows continue to work unchanged.
    kind: str = KIND_FACT
    verified_at: Optional[str] = None
    source_url: Optional[str] = None

    def to_dict(self) -> Dict[str, object]:
        return {
            "id": self.id,
            "scope": self.scope,
            "content": self.content,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "kind": self.kind,
            "verified_at": self.verified_at,
            "source_url": self.source_url,
        }


# ============================================================================
# Store
# ============================================================================


class _BaseMemoryStore:
    """Backend-agnostic memory store.

    Holds the logic that does NOT depend on the storage engine — prompt
    composition (``get``), fuzzy de-duplication (``find_similar``) and the
    deduped insert (``add_deduped``). Concrete backends (SQLite, Cosmos DB)
    subclass this and implement the storage primitives:

        list_entries, add, replace, remove, reset, stats, and the
        ``db_path`` attribute/property (used by the /health probe).

    Because every consumer goes through ``get_memory_store()`` and this public
    surface, backends are swappable via the ``MEMORY_BACKEND`` env var with no
    changes to the agent, tools, or REST routes.
    """

    # ---- Storage primitives (implemented by concrete backends) ----
    #
    # Concrete backends also expose ``db_path`` — a Path (SQLite) or a
    # descriptive URI (Cosmos) — used by the /health probe.

    def list_entries(self, scope: str, *, strict: bool = False) -> List[MemoryEntry]:
        """Structured list of entries, newest-first, with a short TTL cache.

        Backends implement the raw read in ``_query_entries``; this wrapper adds
        per-(owner, scope) caching so repeated reads on the agent hot path and
        the UI polling loop don't each hit the backend (a network round-trip on
        Cosmos). Writes call ``invalidate_memory_cache()`` to keep it fresh.
        """
        if _is_disabled() or scope not in VALID_SCOPES:
            return []
        ttl = _memory_cache_ttl()
        if ttl <= 0:
            return self._query_entries(scope)
        key = (id(self), str(self.db_path), *store_identity(), scope)
        now = time.monotonic()
        with _READ_CACHE_LOCK:
            hit = _READ_CACHE.get(key)
            if hit is not None and hit[0] > now:
                return hit[1]
        entries = self._query_entries(scope)
        with _READ_CACHE_LOCK:
            if len(_READ_CACHE) >= 256:
                _READ_CACHE.pop(next(iter(_READ_CACHE)))
            _READ_CACHE[key] = (now + ttl, entries)
        return entries

    def _query_entries(self, scope: str) -> List[MemoryEntry]:  # pragma: no cover
        raise NotImplementedError

    def add(
        self,
        scope: str,
        content: str,
        *,
        kind: str = KIND_FACT,
        verified_at: Optional[str] = None,
        source_url: Optional[str] = None,
    ) -> Optional[MemoryEntry]:  # pragma: no cover
        raise NotImplementedError

    def replace(
        self,
        scope: str,
        old_text: str,
        new_content: str,
        *,
        kind: Optional[str] = None,
        verified_at: Optional[str] = None,
        source_url: Optional[str] = None,
    ) -> Optional[MemoryEntry]:  # pragma: no cover
        raise NotImplementedError

    def remove(self, scope: str, old_text: str) -> bool:  # pragma: no cover
        raise NotImplementedError

    def forget_target(self, note: str) -> ForgetTarget | None:
        """Resolve one exact note across both private scopes, bypassing the read cache."""
        raise NotImplementedError

    def replace_exact(self, note: str, replacement: str) -> bool:
        """Change only a unique, exact profile note without fuzzy matching."""
        raise NotImplementedError

    def forget_exact(self, note: str, target: ForgetTarget | None) -> bool:
        """Delete only the unique, unchanged note reviewed by this caller."""
        raise NotImplementedError

    def reset(self, scope: str) -> int:  # pragma: no cover
        raise NotImplementedError

    def stats(self) -> Dict[str, Dict[str, object]]:  # pragma: no cover
        raise NotImplementedError

    # ---- Shared, backend-agnostic logic ----

    def get(self, scope: str, *, strict: bool = False) -> str:
        """Return the full prompt-ready string for a scope.

        Composed by joining all entries newest-first with the configured separator.
        Truncates to the scope's max_chars budget so prompt size stays bounded.
        Newest entries take priority; oldest get truncated if we exceed cap.

        Entries with ``kind == 'correction'`` are prefixed with "⚠️ " so the
        agent treats them as anti-patterns (do-not-repeat rules) rather than
        ordinary facts. Other kinds render unchanged.
        """
        if _is_disabled() or scope not in VALID_SCOPES:
            return ""
        entries = self.list_entries(scope, strict=True) if strict else self.list_entries(scope)
        if not entries:
            return ""

        sep = _separator()
        max_chars = _max_chars_for(scope)
        # Greedy: keep newest entries that fit (list_entries is newest-first)
        kept: List[str] = []
        total = 0
        for entry in entries:
            chunk = (entry.content or "").strip()
            if not chunk:
                continue
            if getattr(entry, "kind", KIND_FACT) == KIND_CORRECTION:
                chunk = "⚠️ " + chunk
            cost = len(chunk) + (len(sep) if kept else 0)
            if total + cost > max_chars:
                # Try to fit a truncation marker so the agent knows there's more
                remaining = max_chars - total - len(sep) - 20
                if remaining > 50:
                    kept.append(chunk[:remaining] + "…[truncated]")
                break
            kept.append(chunk)
            total += cost
        return sep.join(kept)

    def find_similar(
        self, scope: str, content: str, threshold: Optional[float] = None
    ) -> Optional[MemoryEntry]:
        """Return an existing entry that is a near-duplicate of ``content``.

        Matching is fuzzy: content is normalized (lowercased, punctuation
        stripped, whitespace collapsed) and compared with difflib's ratio.
        A containment check also catches the case where the new note is a
        subset/superset of an existing one. Returns the first match, or None.
        """
        if scope not in VALID_SCOPES:
            return None
        norm_new = _normalize_for_dedup(content)
        if not norm_new:
            return None
        thr = _dedupe_threshold() if threshold is None else threshold
        for entry in self.list_entries(scope):
            norm_old = _normalize_for_dedup(entry.content)
            if not norm_old:
                continue
            if norm_new == norm_old:
                return entry
            # Containment — one fully contains the other (e.g. added detail)
            if norm_new in norm_old or norm_old in norm_new:
                return entry
            if difflib.SequenceMatcher(None, norm_new, norm_old).ratio() >= thr:
                return entry
        return None

    def add_deduped(
        self,
        scope: str,
        content: str,
        threshold: Optional[float] = None,
        *,
        kind: str = KIND_FACT,
        verified_at: Optional[str] = None,
        source_url: Optional[str] = None,
    ) -> Tuple[Optional[MemoryEntry], str]:
        """Add an entry only if no near-duplicate already exists.

        Returns ``(entry, status)`` where status is one of:
          - ``"added"``     — a new entry was written
          - ``"duplicate"`` — a near-duplicate already exists (no write)
          - ``"empty"``     — content was blank
          - ``"disabled"``  — the store is disabled

        ``kind`` / ``verified_at`` / ``source_url`` are passed through to
        ``add`` so the new metadata fields are persisted on insert. They are
        NOT used for the dedup check itself — dedup is content-only — so a
        "correction" entry whose text matches an existing "fact" will still be
        treated as a duplicate. This is intentional: we don't want the same
        sentence written twice under two different kinds.
        """
        if _is_disabled():
            return None, "disabled"
        content = (content or "").strip()
        if not content:
            return None, "empty"
        existing = self.find_similar(scope, content, threshold)
        if existing is not None:
            return existing, "duplicate"
        entry = self.add(
            scope,
            content,
            kind=kind,
            verified_at=verified_at,
            source_url=source_url,
        )
        return entry, ("added" if entry is not None else "empty")


class SQLiteMemoryStore(_BaseMemoryStore):
    """Persistent agent + user memory backed by SQLite.

    Default backend. Suitable for local dev and single-replica deployments.
    Note: SQLite over a network share (e.g. Azure Files/SMB) has unreliable
    file locking — for multi-replica Azure deployments prefer the Cosmos DB
    backend (``MEMORY_BACKEND=cosmos``).
    """

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path: Path = db_path or _default_db_path()
        self._init_lock = threading.Lock()
        self._initialized = False

    # ---- Public API ----

    def list_entries(self, scope: str, *, strict: bool = False) -> List[MemoryEntry]:
        """Structured list of entries for UI display / API responses."""
        if _is_disabled() or scope not in VALID_SCOPES:
            return []
        try:
            self._ensure_schema()
            with self._connect() as conn:
                rows = conn.execute(
                    """
                    SELECT id, scope, content, created_at, updated_at,
                           COALESCE(kind, 'fact') AS kind, verified_at, source_url
                    FROM memory_entries
                    WHERE scope = ? AND owner_id = ? AND tenant_id = ?
                    ORDER BY id DESC
                    """,
                    (scope, *store_identity()),
                ).fetchall()
        except Exception as exc:
            if strict:
                raise
            logger.warning("memory_store.list_entries(%s) failed: %s", scope, type(exc).__name__)
            return []
        return [
            MemoryEntry(
                id=r[0],
                scope=r[1],
                content=r[2],
                created_at=r[3],
                updated_at=r[4],
                kind=r[5] or KIND_FACT,
                verified_at=r[6],
                source_url=r[7],
            )
            for r in rows
        ]

    def add(
        self,
        scope: str,
        content: str,
        *,
        kind: str = KIND_FACT,
        verified_at: Optional[str] = None,
        source_url: Optional[str] = None,
    ) -> Optional[MemoryEntry]:
        """Append a new entry. Returns the row, or None on no-op."""
        if _is_disabled():
            return None
        if scope not in VALID_SCOPES:
            raise ValueError(f"scope must be one of {sorted(VALID_SCOPES)}, got {scope!r}")
        content = (content or "").strip()
        if not content:
            return None
        if kind not in VALID_KINDS:
            # Tolerate unknown kinds by falling back to 'fact' rather than
            # raising — memory writes should never crash the agent.
            kind = KIND_FACT
        try:
            self._ensure_schema()
            now = datetime.now(timezone.utc).isoformat()
            with self._connect() as conn:
                cur = conn.execute(
                    """
                    INSERT INTO memory_entries
                        (scope, content, created_at, updated_at, kind, verified_at, source_url, owner_id, tenant_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (scope, content, now, now, kind, verified_at, source_url, *store_identity()),
                )
                row_id = cur.lastrowid
            invalidate_memory_cache()
            return MemoryEntry(
                id=row_id,
                scope=scope,
                content=content,
                created_at=now,
                updated_at=now,
                kind=kind,
                verified_at=verified_at,
                source_url=source_url,
            )
        except Exception as exc:
            logger.warning("memory_store.add failed: %s", type(exc).__name__)
            return None

    def replace(
        self,
        scope: str,
        old_text: str,
        new_content: str,
        *,
        kind: Optional[str] = None,
        verified_at: Optional[str] = None,
        source_url: Optional[str] = None,
    ) -> Optional[MemoryEntry]:
        """Replace the first entry whose content contains old_text (fuzzy substring).

        Mirrors Hermes's memory(action='replace', old_text='...') semantics:
        the old_text is a short unique substring identifying the entry, the
        new_content replaces the entire entry (NOT just the matched substring).

        Metadata fields (``kind``/``verified_at``/``source_url``) are preserved
        from the existing row unless explicitly overridden by the caller.

        Returns the updated row, or None if no match or no-op.
        """
        if _is_disabled():
            return None
        if scope not in VALID_SCOPES:
            raise ValueError(f"scope must be one of {sorted(VALID_SCOPES)}, got {scope!r}")
        old_text = (old_text or "").strip()
        new_content = (new_content or "").strip()
        if not old_text or not new_content:
            return None
        try:
            self._ensure_schema()
            now = datetime.now(timezone.utc).isoformat()
            with self._connect() as conn:
                row = conn.execute(
                    """
                    SELECT id, created_at,
                           COALESCE(kind, 'fact') AS kind, verified_at, source_url
                    FROM memory_entries
                    WHERE scope = ? AND owner_id = ? AND tenant_id = ? AND content LIKE ?
                    ORDER BY id DESC LIMIT 1
                    """,
                    (scope, *store_identity(), f"%{old_text}%"),
                ).fetchone()
                if not row:
                    return None
                row_id, created_at, existing_kind, existing_verified, existing_source = row
                new_kind = kind if kind is not None else (existing_kind or KIND_FACT)
                if new_kind not in VALID_KINDS:
                    new_kind = KIND_FACT
                new_verified = verified_at if verified_at is not None else existing_verified
                new_source = source_url if source_url is not None else existing_source
                conn.execute(
                    """
                    UPDATE memory_entries
                    SET content = ?, updated_at = ?, kind = ?, verified_at = ?, source_url = ?
                    WHERE id = ? AND owner_id = ? AND tenant_id = ?
                    """,
                    (new_content, now, new_kind, new_verified, new_source, row_id, *store_identity()),
                )
            invalidate_memory_cache()
            return MemoryEntry(
                id=row_id,
                scope=scope,
                content=new_content,
                created_at=created_at,
                updated_at=now,
                kind=new_kind,
                verified_at=new_verified,
                source_url=new_source,
            )
        except Exception as exc:
            logger.warning("memory_store.replace failed: %s", type(exc).__name__)
            return None

    def forget_target(self, note: str) -> ForgetTarget | None:
        if _is_disabled() or not note.strip():
            return None
        self._ensure_schema()
        identity = store_identity()
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT scope, id, updated_at FROM memory_entries
                   WHERE owner_id = ? AND tenant_id = ? AND content = ?
                     AND scope IN ('user', 'agent') LIMIT 2""",
                (*identity, note),
            ).fetchall()
        return ForgetTarget(identity, *rows[0]) if len(rows) == 1 else None

    def replace_exact(self, note: str, replacement: str) -> bool:
        if _is_disabled() or not note.strip() or not replacement.strip():
            return False
        self._ensure_schema()
        identity = store_identity()
        with self._connect() as conn:
            changed = conn.execute(
                """UPDATE memory_entries SET content = ?, updated_at = ?
                   WHERE owner_id = ? AND tenant_id = ? AND content = ?
                     AND scope IN ('user', 'agent')
                     AND 1 = (SELECT COUNT(*) FROM memory_entries
                              WHERE owner_id = ? AND tenant_id = ? AND content = ?
                                AND scope IN ('user', 'agent'))""",
                (replacement, datetime.now(UTC).isoformat(), *identity, note, *identity, note),
            ).rowcount
        if changed:
            invalidate_memory_cache()
        return changed == 1

    def forget_exact(self, note: str, target: ForgetTarget | None) -> bool:
        if target is None or _is_disabled() or not note.strip() or target.identity != store_identity():
            return False
        self._ensure_schema()
        with self._connect() as conn:
            deleted = conn.execute(
                """DELETE FROM memory_entries
                   WHERE owner_id = ? AND tenant_id = ? AND content = ?
                     AND scope = ? AND id = ? AND updated_at = ?
                     AND 1 = (SELECT COUNT(*) FROM memory_entries
                              WHERE owner_id = ? AND tenant_id = ? AND content = ?
                                AND scope IN ('user', 'agent'))""",
                (*target.identity, note, target.scope, target.entry_id, target.revision,
                 *target.identity, note),
            ).rowcount
        if deleted:
            invalidate_memory_cache()
        return deleted == 1

    def remove(self, scope: str, old_text: str) -> bool:
        """Delete the first entry whose content contains old_text. Returns True if deleted."""
        if _is_disabled():
            return False
        if scope not in VALID_SCOPES:
            raise ValueError(f"scope must be one of {sorted(VALID_SCOPES)}, got {scope!r}")
        old_text = (old_text or "").strip()
        if not old_text:
            return False
        try:
            self._ensure_schema()
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT id FROM memory_entries WHERE scope = ? AND owner_id = ? AND tenant_id = ? AND content LIKE ? ORDER BY id DESC LIMIT 1",
                    (scope, *store_identity(), f"%{old_text}%"),
                ).fetchone()
                if not row:
                    return False
                conn.execute("DELETE FROM memory_entries WHERE id = ? AND owner_id = ? AND tenant_id = ?", (row[0], *store_identity()))
            invalidate_memory_cache()
            return True
        except Exception as exc:
            logger.warning("memory_store.remove failed: %s", type(exc).__name__)
            return False

    def reset(self, scope: str) -> int:
        """Wipe all entries in a scope. Returns rows deleted. Rare op — use carefully."""
        if _is_disabled():
            return 0
        if scope not in VALID_SCOPES:
            raise ValueError(f"scope must be one of {sorted(VALID_SCOPES)}, got {scope!r}")
        try:
            self._ensure_schema()
            with self._connect() as conn:
                cur = conn.execute("DELETE FROM memory_entries WHERE scope = ? AND owner_id = ? AND tenant_id = ?", (scope, *store_identity()))
            invalidate_memory_cache()
            return cur.rowcount or 0
        except Exception as exc:
            logger.warning("memory_store.reset failed: %s", type(exc).__name__)
            return 0

    def stats(self) -> Dict[str, Dict[str, object]]:
        """Per-scope stats for the UI: count, total_chars, last_modified."""
        out: Dict[str, Dict[str, object]] = {}
        if _is_disabled():
            return out
        try:
            self._ensure_schema()
            with self._connect() as conn:
                for scope in VALID_SCOPES:
                    row = conn.execute(
                        "SELECT COUNT(*), COALESCE(SUM(LENGTH(content)), 0), MAX(updated_at) FROM memory_entries WHERE scope = ? AND owner_id = ? AND tenant_id = ?",
                        (scope, *store_identity()),
                    ).fetchone()
                    count, total_chars, last_modified = row or (0, 0, None)
                    out[scope] = {
                        "count": count,
                        "total_chars": total_chars,
                        "max_chars": _max_chars_for(scope),
                        "last_modified": last_modified,
                    }
        except Exception as exc:
            logger.warning("memory_store.stats failed: %s", exc)
        return out

    # ---- Internal ----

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
                # ALTER in any late-added columns missing from older DBs.
                # PRAGMA table_info returns: (cid, name, type, notnull, dflt_value, pk)
                existing = {
                    row[1] for row in conn.execute("PRAGMA table_info(memory_entries)")
                }
                for col_name, col_decl in _LATE_COLUMNS:
                    if col_name not in existing:
                        try:
                            conn.execute(
                                f"ALTER TABLE memory_entries ADD COLUMN {col_name} {col_decl}"
                            )
                        except sqlite3.OperationalError as exc:  # pragma: no cover
                            # Another worker may have raced us; ignore "duplicate column".
                            if "duplicate column" not in str(exc).lower():
                                raise
                conn.execute("CREATE INDEX IF NOT EXISTS idx_memory_identity ON memory_entries(owner_id, tenant_id, scope, id)")
            self._initialized = True


# ============================================================================
# Singleton + prompt injection helper
# ============================================================================

# Backward-compatible alias. Historically the SQLite store was the only store
# and was named ``MemoryStore``; keep the name working for existing imports.
MemoryStore = SQLiteMemoryStore


_store: Optional[_BaseMemoryStore] = None
_store_lock = threading.Lock()


def _build_store() -> _BaseMemoryStore:
    """Construct the configured memory backend.

    Selected by ``MEMORY_BACKEND`` (default ``sqlite``):
      - ``sqlite`` — local file store (default; great for dev / single replica)
      - ``cosmos`` — Azure Cosmos DB (durable, multi-replica, multi-tenant ready)

    Development retains SQLite fallback on Cosmos initialization failure.
    Production/staging require Cosmos and fail explicitly instead.
    """
    backend = select_backend("MEMORY_BACKEND")
    if backend in {"cosmos", "cosmosdb", "azure-cosmos"}:
        try:
            # Lazy import so azure-cosmos is only required when actually used.
            from services.memory_store_cosmos import CosmosMemoryStore

            store = CosmosMemoryStore()
            logger.info("Memory backend: Cosmos DB (%s)", store.db_path)
            return store
        except Exception as exc:
            initialization_failed("MEMORY_BACKEND")
            logger.error(
                "MEMORY_BACKEND=cosmos requested but Cosmos init failed (%s); "
                "falling back to SQLite. Notes will NOT persist across replicas.",
                type(exc).__name__,
            )
    return SQLiteMemoryStore()


def get_memory_store() -> _BaseMemoryStore:
    global _store
    select_backend("MEMORY_BACKEND")
    require_cosmos_store(_store, "MEMORY_BACKEND")
    if _store is None:
        with _store_lock:
            if _store is None:
                _store = _build_store()
    return require_cosmos_store(_store, "MEMORY_BACKEND")


def render_memory_block() -> str:
    """Read a complete profile. An unavailable scope must not look like a deletion."""
    if _is_disabled():
        return ""
    store = get_memory_store()
    agent_text = store.get(SCOPE_AGENT, strict=True)
    user_text = store.get(SCOPE_USER, strict=True)
    if not agent_text and not user_text:
        return ""

    bar = "═" * 46
    parts: List[str] = []
    if agent_text:
        used = len(agent_text)
        cap = _max_chars_for(SCOPE_AGENT)
        pct = int(round(100 * used / cap)) if cap else 0
        parts.append(f"\n{bar}\nMEMORY (your personal notes) [{pct}% — {used}/{cap} chars]\n{bar}\n{agent_text}")
    if user_text:
        used = len(user_text)
        cap = _max_chars_for(SCOPE_USER)
        pct = int(round(100 * used / cap)) if cap else 0
        parts.append(f"\n{bar}\nUSER PROFILE (who the user is) [{pct}% — {used}/{cap} chars]\n{bar}\n{user_text}")
    return "\n".join(parts)


__all__ = [
    "MemoryStore",
    "SQLiteMemoryStore",
    "_BaseMemoryStore",
    "MemoryEntry",
    "get_memory_store",
    "render_memory_block",
    "SCOPE_USER",
    "SCOPE_AGENT",
    "VALID_SCOPES",
    "KIND_FACT",
    "KIND_RULE",
    "KIND_CORRECTION",
    "KIND_PREFERENCE",
    "VALID_KINDS",
]
