"""
Unit tests for memory_store.py — durable agent + user notes.

Covers:
- add/list/replace/remove round-trip
- scope validation
- Fuzzy substring matching for replace/remove
- get() composes entries newest-first with separator
- get() truncates to scope's max_chars budget
- render_memory_block() produces a Hermes-style formatted block
- stats() reports counts + sizes
- Kill switch (MEMORY_STORE_DISABLE=1) no-ops every public method
- SKILL_EVAL_DB shared with skill_eval (extends, doesn't collide)
"""

import importlib
from pathlib import Path

import pytest


def _fresh_store(monkeypatch, tmp_path):
    """Force a brand-new MemoryStore pointed at a temp SQLite file.

    Note: deliberately does NOT delete MEMORY_USER_MAX_CHARS /
    MEMORY_AGENT_MAX_CHARS / MEMORY_ENTRY_SEPARATOR — tests that set those
    rely on them surviving the helper call. Only the kill switch is cleared
    because no test wants the disabled state by default.
    """
    db_path = tmp_path / "skill_eval.sqlite"
    monkeypatch.setenv("SKILL_EVAL_DB", str(db_path))
    monkeypatch.delenv("MEMORY_STORE_DISABLE", raising=False)
    import services.memory_store as ms
    importlib.reload(ms)
    return ms


# ---------------------------------------------------------------------------
# add / list round-trip
# ---------------------------------------------------------------------------


def test_add_and_list(tmp_path, monkeypatch):
    ms = _fresh_store(monkeypatch, tmp_path)
    store = ms.get_memory_store()
    e1 = store.add(ms.SCOPE_USER, "User prefers concise responses")
    e2 = store.add(ms.SCOPE_USER, "User is Jamel")
    assert e1 is not None and e2 is not None
    entries = store.list_entries(ms.SCOPE_USER)
    assert len(entries) == 2
    # Newest first
    assert entries[0].content == "User is Jamel"
    assert entries[1].content == "User prefers concise responses"


def test_add_trims_whitespace(tmp_path, monkeypatch):
    ms = _fresh_store(monkeypatch, tmp_path)
    e = ms.get_memory_store().add(ms.SCOPE_AGENT, "  notes about thing  \n")
    assert e.content == "notes about thing"


def test_add_empty_is_noop(tmp_path, monkeypatch):
    ms = _fresh_store(monkeypatch, tmp_path)
    assert ms.get_memory_store().add(ms.SCOPE_AGENT, "") is None
    assert ms.get_memory_store().add(ms.SCOPE_AGENT, "   ") is None
    assert ms.get_memory_store().list_entries(ms.SCOPE_AGENT) == []


def test_invalid_scope_raises(tmp_path, monkeypatch):
    ms = _fresh_store(monkeypatch, tmp_path)
    with pytest.raises(ValueError):
        ms.get_memory_store().add("invalid", "foo")


# ---------------------------------------------------------------------------
# replace / remove
# ---------------------------------------------------------------------------


def test_replace_by_fuzzy_substring(tmp_path, monkeypatch):
    ms = _fresh_store(monkeypatch, tmp_path)
    store = ms.get_memory_store()
    store.add(ms.SCOPE_USER, "User prefers concise responses")
    store.add(ms.SCOPE_USER, "User lives in Antwerp, Belgium")
    updated = store.replace(ms.SCOPE_USER, "concise", "User prefers SHORT responses")
    assert updated is not None
    assert updated.content == "User prefers SHORT responses"
    # Other entries untouched
    other = [e for e in store.list_entries(ms.SCOPE_USER) if "Antwerp" in e.content]
    assert len(other) == 1


def test_replace_no_match_returns_none(tmp_path, monkeypatch):
    ms = _fresh_store(monkeypatch, tmp_path)
    store = ms.get_memory_store()
    store.add(ms.SCOPE_USER, "User likes coffee")
    assert store.replace(ms.SCOPE_USER, "tea", "tea") is None


def test_replace_picks_newest_when_multiple_match(tmp_path, monkeypatch):
    ms = _fresh_store(monkeypatch, tmp_path)
    store = ms.get_memory_store()
    store.add(ms.SCOPE_AGENT, "Project X uses Python")
    store.add(ms.SCOPE_AGENT, "Project X uses TypeScript")
    updated = store.replace(ms.SCOPE_AGENT, "Project X", "Project X uses Rust now")
    # Should target the newer entry (TypeScript line) — leaves Python line intact
    assert updated is not None
    contents = {e.content for e in store.list_entries(ms.SCOPE_AGENT)}
    assert "Project X uses Python" in contents
    assert "Project X uses Rust now" in contents
    assert "Project X uses TypeScript" not in contents


def test_remove_by_fuzzy_substring(tmp_path, monkeypatch):
    ms = _fresh_store(monkeypatch, tmp_path)
    store = ms.get_memory_store()
    store.add(ms.SCOPE_USER, "User likes coffee")
    store.add(ms.SCOPE_USER, "User dislikes early meetings")
    assert store.remove(ms.SCOPE_USER, "coffee") is True
    remaining = [e.content for e in store.list_entries(ms.SCOPE_USER)]
    assert remaining == ["User dislikes early meetings"]


def test_remove_no_match_returns_false(tmp_path, monkeypatch):
    ms = _fresh_store(monkeypatch, tmp_path)
    assert ms.get_memory_store().remove(ms.SCOPE_USER, "nothing") is False


def test_remove_newest_note_preserves_other_identity_scope_and_history(tmp_path, monkeypatch):
    from services.memory_store import SCOPE_AGENT, SCOPE_USER, SQLiteMemoryStore
    from services.owner_context import owner_context
    from services.session_store import SqliteSessionRecorder

    monkeypatch.delenv("MEMORY_STORE_DISABLE", raising=False)
    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    db_path = tmp_path / "shared.sqlite"
    store = SQLiteMemoryStore(db_path)
    recorder = SqliteSessionRecorder(db_path)
    with owner_context("alice", "tenant"):
        store.add(SCOPE_USER, "shared older")
        store.add(SCOPE_USER, "shared newer")
        store.add(SCOPE_AGENT, "shared agent")
        recorder.add_message("session", "user", "shared session history")
        recorder.add_message("session", "assistant", "Recorded")
        recorder.record_feedback("session", "message", 0, "up")
    for owner, tenant in [("bob", "tenant"), ("alice", "other")]:
        with owner_context(owner, tenant):
            store.add(SCOPE_USER, "shared foreign")
    with owner_context("alice", "tenant"):
        assert store.remove(SCOPE_USER, "shared") is True
        assert [entry.content for entry in store.list_entries(SCOPE_USER)] == ["shared older"]
        assert [entry.content for entry in store.list_entries(SCOPE_AGENT)] == ["shared agent"]
        assert [hit.session_id for hit in recorder.search("history")] == ["session"]
    for owner, tenant in [("bob", "tenant"), ("alice", "other")]:
        with owner_context(owner, tenant):
            assert [entry.content for entry in store.list_entries(SCOPE_USER)] == ["shared foreign"]
    with recorder._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM message_feedback").fetchone()[0] == 1


# ---------------------------------------------------------------------------
# get() composition + truncation
# ---------------------------------------------------------------------------


def test_get_composes_newest_first(tmp_path, monkeypatch):
    ms = _fresh_store(monkeypatch, tmp_path)
    store = ms.get_memory_store()
    store.add(ms.SCOPE_USER, "oldest")
    store.add(ms.SCOPE_USER, "middle")
    store.add(ms.SCOPE_USER, "newest")
    text = store.get(ms.SCOPE_USER)
    # Newest first, separated by §
    assert text.index("newest") < text.index("middle") < text.index("oldest")
    assert "§" in text


def test_get_truncates_to_cap_keeping_newest(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_USER_MAX_CHARS", "100")
    ms = _fresh_store(monkeypatch, tmp_path)
    store = ms.get_memory_store()
    # 5 entries of 50 chars each → 250 chars, cap is 100 → only newest few fit
    for i in range(5):
        store.add(ms.SCOPE_USER, f"entry_{i} " + ("x" * 40))
    text = store.get(ms.SCOPE_USER)
    assert "entry_4" in text  # newest must be kept
    assert "entry_0" not in text  # oldest dropped
    assert len(text) <= 100 + 30  # some slack for truncation marker


def test_get_empty_scope_returns_empty(tmp_path, monkeypatch):
    ms = _fresh_store(monkeypatch, tmp_path)
    assert ms.get_memory_store().get(ms.SCOPE_AGENT) == ""


# ---------------------------------------------------------------------------
# render_memory_block (prompt injection)
# ---------------------------------------------------------------------------


def test_render_memory_block_empty_when_both_scopes_empty(tmp_path, monkeypatch):
    ms = _fresh_store(monkeypatch, tmp_path)
    assert ms.render_memory_block() == ""


def test_render_memory_block_includes_both_scopes(tmp_path, monkeypatch):
    ms = _fresh_store(monkeypatch, tmp_path)
    store = ms.get_memory_store()
    store.add(ms.SCOPE_USER, "user fact")
    store.add(ms.SCOPE_AGENT, "agent note")
    block = ms.render_memory_block()
    assert "MEMORY (your personal notes)" in block
    assert "USER PROFILE (who the user is)" in block
    assert "agent note" in block
    assert "user fact" in block


def test_render_memory_block_only_populated_scope(tmp_path, monkeypatch):
    ms = _fresh_store(monkeypatch, tmp_path)
    store = ms.get_memory_store()
    store.add(ms.SCOPE_AGENT, "lonely note")
    block = ms.render_memory_block()
    assert "MEMORY (your personal notes)" in block
    assert "USER PROFILE" not in block
    assert "lonely note" in block


def test_render_memory_block_size_pct_label(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_AGENT_MAX_CHARS", "100")
    ms = _fresh_store(monkeypatch, tmp_path)
    ms.get_memory_store().add(ms.SCOPE_AGENT, "x" * 50)
    block = ms.render_memory_block()
    # Should include "50%" or similar (50 chars used of 100 cap)
    assert "50/100" in block or "50%" in block


# ---------------------------------------------------------------------------
# stats
# ---------------------------------------------------------------------------


def test_stats_reports_counts_and_sizes(tmp_path, monkeypatch):
    ms = _fresh_store(monkeypatch, tmp_path)
    store = ms.get_memory_store()
    store.add(ms.SCOPE_USER, "u1")
    store.add(ms.SCOPE_USER, "u2 longer")
    store.add(ms.SCOPE_AGENT, "agent note")
    s = store.stats()
    assert s[ms.SCOPE_USER]["count"] == 2
    assert s[ms.SCOPE_USER]["total_chars"] == len("u1") + len("u2 longer")
    assert s[ms.SCOPE_AGENT]["count"] == 1
    assert s[ms.SCOPE_USER]["last_modified"] is not None


# ---------------------------------------------------------------------------
# reset
# ---------------------------------------------------------------------------


def test_reset_wipes_scope_only(tmp_path, monkeypatch):
    ms = _fresh_store(monkeypatch, tmp_path)
    store = ms.get_memory_store()
    store.add(ms.SCOPE_USER, "u")
    store.add(ms.SCOPE_AGENT, "a")
    n = store.reset(ms.SCOPE_USER)
    assert n == 1
    assert store.list_entries(ms.SCOPE_USER) == []
    assert len(store.list_entries(ms.SCOPE_AGENT)) == 1


# ---------------------------------------------------------------------------
# Kill switch
# ---------------------------------------------------------------------------


def test_disabled_short_circuits_all_methods(tmp_path, monkeypatch):
    ms = _fresh_store(monkeypatch, tmp_path)
    monkeypatch.setenv("MEMORY_STORE_DISABLE", "1")
    store = ms.get_memory_store()
    assert store.add(ms.SCOPE_USER, "x") is None
    assert store.replace(ms.SCOPE_USER, "x", "y") is None
    assert store.remove(ms.SCOPE_USER, "x") is False
    assert store.reset(ms.SCOPE_USER) == 0
    assert store.list_entries(ms.SCOPE_USER) == []
    assert store.get(ms.SCOPE_USER) == ""
    assert store.stats() == {}
    assert ms.render_memory_block() == ""


# ---------------------------------------------------------------------------
# Coexists with skill_eval in the same SQLite file
# ---------------------------------------------------------------------------


def test_shares_sqlite_with_skill_eval_no_collision(tmp_path, monkeypatch):
    """Both modules point at the same SKILL_EVAL_DB; verify their tables
    don't conflict."""
    ms = _fresh_store(monkeypatch, tmp_path)
    # Also init skill_eval against the same file
    import services.skill_eval as se
    importlib.reload(se)
    se_instance = se.get_skill_evaluator()
    se_instance.record_load("s1", "skill-a")

    # Now use memory_store
    ms_store = ms.get_memory_store()
    ms_store.add(ms.SCOPE_USER, "the user")

    # Both should have working data, both tables exist
    assert se_instance.get_loaded_skills("s1") == ["skill-a"]
    assert [e.content for e in ms_store.list_entries(ms.SCOPE_USER)] == ["the user"]


# ---------------------------------------------------------------------------
# Metadata fields (kind, verified_at, source_url) round-trip + render behavior
# ---------------------------------------------------------------------------


def test_add_default_kind_is_fact(tmp_path, monkeypatch):
    ms = _fresh_store(monkeypatch, tmp_path)
    e = ms.get_memory_store().add(ms.SCOPE_AGENT, "a fact")
    assert e is not None
    assert e.kind == ms.KIND_FACT
    assert e.verified_at is None
    assert e.source_url is None


def test_add_persists_metadata_round_trip(tmp_path, monkeypatch):
    ms = _fresh_store(monkeypatch, tmp_path)
    store = ms.get_memory_store()
    store.add(
        ms.SCOPE_AGENT,
        "Storage Account Contributor is 17d1049b-9a84-46fb-8f53-869881c3d3ab",
        kind=ms.KIND_CORRECTION,
        verified_at="2026-06-04",
        source_url="https://learn.microsoft.com/azure/role-based-access-control/built-in-roles/storage",
    )
    entries = store.list_entries(ms.SCOPE_AGENT)
    assert len(entries) == 1
    e = entries[0]
    assert e.kind == ms.KIND_CORRECTION
    assert e.verified_at == "2026-06-04"
    assert e.source_url and "learn.microsoft.com" in e.source_url


def test_add_unknown_kind_falls_back_to_fact(tmp_path, monkeypatch):
    ms = _fresh_store(monkeypatch, tmp_path)
    e = ms.get_memory_store().add(ms.SCOPE_AGENT, "x", kind="bogus")
    assert e is not None
    assert e.kind == ms.KIND_FACT


def test_to_dict_includes_metadata(tmp_path, monkeypatch):
    ms = _fresh_store(monkeypatch, tmp_path)
    e = ms.get_memory_store().add(
        ms.SCOPE_USER, "u", kind=ms.KIND_PREFERENCE, verified_at="2026-01-01"
    )
    d = e.to_dict()
    assert d["kind"] == ms.KIND_PREFERENCE
    assert d["verified_at"] == "2026-01-01"
    assert d["source_url"] is None


def test_replace_preserves_metadata_when_not_overridden(tmp_path, monkeypatch):
    ms = _fresh_store(monkeypatch, tmp_path)
    store = ms.get_memory_store()
    store.add(
        ms.SCOPE_AGENT,
        "Wrong GUID is foo",
        kind=ms.KIND_CORRECTION,
        verified_at="2026-06-04",
        source_url="https://example.com",
    )
    updated = store.replace(ms.SCOPE_AGENT, "Wrong GUID", "Wrong GUID is foo (clarified)")
    assert updated is not None
    assert updated.kind == ms.KIND_CORRECTION
    assert updated.verified_at == "2026-06-04"
    assert updated.source_url == "https://example.com"


def test_replace_overrides_metadata_when_provided(tmp_path, monkeypatch):
    ms = _fresh_store(monkeypatch, tmp_path)
    store = ms.get_memory_store()
    store.add(ms.SCOPE_AGENT, "old", kind=ms.KIND_FACT)
    updated = store.replace(
        ms.SCOPE_AGENT, "old", "old (re-verified)",
        kind=ms.KIND_CORRECTION, verified_at="2026-06-14"
    )
    assert updated is not None
    assert updated.kind == ms.KIND_CORRECTION
    assert updated.verified_at == "2026-06-14"


def test_get_prefixes_corrections_with_warning_glyph(tmp_path, monkeypatch):
    ms = _fresh_store(monkeypatch, tmp_path)
    store = ms.get_memory_store()
    store.add(ms.SCOPE_AGENT, "ordinary fact")
    store.add(ms.SCOPE_AGENT, "wrong default", kind=ms.KIND_CORRECTION)
    text = store.get(ms.SCOPE_AGENT)
    # Correction line carries the warning glyph; the plain fact does not.
    assert "⚠️ wrong default" in text
    assert "ordinary fact" in text
    assert "⚠️ ordinary fact" not in text


def test_add_deduped_passes_kind_through(tmp_path, monkeypatch):
    ms = _fresh_store(monkeypatch, tmp_path)
    store = ms.get_memory_store()
    entry, status = store.add_deduped(
        ms.SCOPE_AGENT, "new correction", kind=ms.KIND_CORRECTION
    )
    assert status == "added"
    assert entry is not None
    assert entry.kind == ms.KIND_CORRECTION


def test_schema_migration_adds_columns_to_pre_v1_db(tmp_path, monkeypatch):
    """An older DB without the metadata columns must be ALTERed in place,
    not error out on next read/write."""
    import sqlite3
    db_path = tmp_path / "skill_eval.sqlite"
    # Simulate an old DB: just the v1 columns, no kind / verified_at / source_url.
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE memory_entries (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            scope       TEXT NOT NULL,
            content     TEXT NOT NULL,
            created_at  TEXT NOT NULL,
            updated_at  TEXT NOT NULL
        );
        INSERT INTO memory_entries(scope, content, created_at, updated_at)
        VALUES ('agent', 'pre-migration note', '2025-01-01', '2025-01-01');
        """
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("SKILL_EVAL_DB", str(db_path))
    monkeypatch.delenv("MEMORY_STORE_DISABLE", raising=False)
    import services.memory_store as ms
    importlib.reload(ms)
    store = ms.get_memory_store()

    # Reading should succeed and default the migrated cols.
    entries = store.list_entries(ms.SCOPE_AGENT)
    assert len(entries) == 1
    assert entries[0].kind == ms.KIND_FACT
    assert entries[0].verified_at is None

    # New writes can set the new fields.
    store.add(ms.SCOPE_AGENT, "new note", kind=ms.KIND_CORRECTION)
    kinds = sorted(e.kind for e in store.list_entries(ms.SCOPE_AGENT))
    assert kinds == [ms.KIND_CORRECTION, ms.KIND_FACT]


# ---------------------------------------------------------------------------
# remember_correction tool
# ---------------------------------------------------------------------------


def test_remember_correction_writes_kind_correction(tmp_path, monkeypatch):
    ms = _fresh_store(monkeypatch, tmp_path)
    from user_functions.memory_tool import remember_correction
    status = remember_correction(
        wrong="Storage Account Contributor GUID 17d1049b-9a59-4d31-b8d6-4d6f5e6a9da4",
        correct="real GUID is 17d1049b-9a84-46fb-8f53-869881c3d3ab",
        why="the first GUID does not exist; deploy fails with RoleDefinitionDoesNotExist",
    )
    assert status == "recorded"
    entries = ms.get_memory_store().list_entries(ms.SCOPE_AGENT)
    assert len(entries) == 1
    e = entries[0]
    assert e.kind == ms.KIND_CORRECTION
    assert "DO NOT:" in e.content
    assert "USE INSTEAD:" in e.content
    assert "WHY:" in e.content


def test_remember_correction_requires_both_sides(tmp_path, monkeypatch):
    _fresh_store(monkeypatch, tmp_path)
    from user_functions.memory_tool import remember_correction
    assert "skipped" in remember_correction(wrong="just bad", correct="")
    assert "skipped" in remember_correction(wrong="", correct="good")


def test_remember_correction_dedupes(tmp_path, monkeypatch):
    _fresh_store(monkeypatch, tmp_path)
    from user_functions.memory_tool import remember_correction
    assert remember_correction(wrong="bad", correct="good", why="reason") == "recorded"
    second = remember_correction(wrong="bad", correct="good", why="reason")
    assert "already remembered" in second


def test_remember_correction_skips_oversize(tmp_path, monkeypatch):
    _fresh_store(monkeypatch, tmp_path)
    from user_functions.memory_tool import remember_correction
    huge = "x" * 1000
    status = remember_correction(wrong=huge, correct="ok")
    assert "too long" in status

