"""
Unit tests for session_store.py — FTS-searchable conversation history.

Covers:
- add_message persists, returns row id
- add_message no-ops on empty/disabled
- Per-message truncation respects SESSION_STORE_MAX_CONTENT
- search() returns FTS-ranked top-N sessions with bookends + window
- search() dedupes by session
- search() role_filter excludes tool noise by default
- search() handles weird input safely (punctuation, empty, FTS5 operators)
- scroll() ±window with anchor flagged
- browse() recent sessions chronologically
- set_title overwrites the auto-generated title
- Kill switch (SESSION_STORE_DISABLE=1) no-ops everything
- Coexists with skill_eval + memory_store in the same SQLite
"""

import importlib

import pytest


def _fresh_recorder(monkeypatch, tmp_path):
    """Force a brand-new SessionRecorder pointed at a temp SQLite file."""
    db_path = tmp_path / "skill_eval.sqlite"
    monkeypatch.setenv("SKILL_EVAL_DB", str(db_path))
    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    import services.session_store as ss
    importlib.reload(ss)
    return ss


# ---------------------------------------------------------------------------
# add_message
# ---------------------------------------------------------------------------


def test_add_message_persists(tmp_path, monkeypatch):
    ss = _fresh_recorder(monkeypatch, tmp_path)
    rec = ss.get_session_recorder()
    mid = rec.add_message("sess-1", "user", "hello world")
    assert isinstance(mid, int) and mid > 0


def test_add_message_noop_on_empty(tmp_path, monkeypatch):
    ss = _fresh_recorder(monkeypatch, tmp_path)
    rec = ss.get_session_recorder()
    assert rec.add_message("", "user", "x") is None
    assert rec.add_message("s", "", "x") is None
    assert rec.add_message("s", "user", "   ") is None


def test_record_feedback_upserts_for_owned_session(tmp_path):
    from services.owner_context import owner_context
    from services.session_store import SqliteSessionRecorder

    rec = SqliteSessionRecorder(tmp_path / "feedback.sqlite")
    with owner_context("alice", "tenant"):
        seq = rec.add_message("session", "assistant", "Regional totals")
        rec.record_feedback("session", "message-1", 0, "down", "incomplete", "Missing region comparison")
        rec.record_feedback("session", "remounted", 0, "up")
    with rec._connect() as conn:
        row = conn.execute(
            "SELECT owner_id, tenant_id, message_index, rating, category, reason FROM message_feedback "
            "WHERE session_id = ? AND message_id = ?",
            ("session", f"reply:{seq}"),
        ).fetchone()
        assert conn.execute("SELECT COUNT(*) FROM message_feedback").fetchone()[0] == 1
    assert tuple(row) == ("alice", "tenant", 0, "up", None, None)


def test_record_feedback_rejects_another_owner_or_tenant(tmp_path):
    from services.owner_context import owner_context
    from services.session_store import SqliteSessionRecorder

    rec = SqliteSessionRecorder(tmp_path / "feedback-privacy.sqlite")
    with owner_context("alice", "tenant"):
        rec.claim_owner("session", "alice", "tenant")
    for owner, tenant in [("bob", "tenant"), ("alice", "other")]:
        with owner_context(owner, tenant), pytest.raises(PermissionError):
            rec.record_feedback("session", "message-1", 0, "up")
    with rec._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM message_feedback").fetchone()[0] == 0


def test_add_message_truncates_giant_content(tmp_path, monkeypatch):
    monkeypatch.setenv("SESSION_STORE_MAX_CONTENT", "100")
    ss = _fresh_recorder(monkeypatch, tmp_path)
    rec = ss.get_session_recorder()
    # Use real distinguishable words so FTS5 can tokenize. The leading word
    # 'searchable' is the FTS handle; the rest is padding to exceed cap.
    rec.add_message("sess-1", "user", "searchable " + ("padding " * 5000))
    hits = rec.search("searchable", limit=1)
    assert len(hits) == 1
    # Stored content respects the 100-char cap (+ truncation marker, ~30 chars slack)
    msg_content = hits[0].messages[0].content
    assert len(msg_content) <= 200
    assert "truncated" in msg_content.lower()


# ---------------------------------------------------------------------------
# search() basics
# ---------------------------------------------------------------------------


def test_search_finds_matching_session(tmp_path, monkeypatch):
    ss = _fresh_recorder(monkeypatch, tmp_path)
    rec = ss.get_session_recorder()
    rec.add_message("s1", "user", "How do I reduce my Azure storage costs?")
    rec.add_message("s1", "assistant", "Consider moving to cool tier blobs.")
    rec.add_message("s2", "user", "What's the weather like?")
    hits = rec.search("Azure storage", limit=3)
    assert len(hits) == 1
    assert hits[0].session_id == "s1"


def test_search_dedupes_by_session(tmp_path, monkeypatch):
    """Multiple FTS hits in one session collapse to one SearchHit."""
    ss = _fresh_recorder(monkeypatch, tmp_path)
    rec = ss.get_session_recorder()
    for i in range(5):
        rec.add_message("s1", "user", f"azure cost question {i}")
    hits = rec.search("azure cost", limit=10)
    assert len(hits) == 1
    assert hits[0].session_id == "s1"


def test_search_respects_limit(tmp_path, monkeypatch):
    ss = _fresh_recorder(monkeypatch, tmp_path)
    rec = ss.get_session_recorder()
    for sid in ["s1", "s2", "s3", "s4", "s5"]:
        rec.add_message(sid, "user", "common search term here")
    hits = rec.search("common search", limit=2)
    assert len(hits) == 2


def test_search_role_filter_excludes_tool_by_default(tmp_path, monkeypatch):
    """Default role_filter is user+assistant — tool messages don't surface."""
    ss = _fresh_recorder(monkeypatch, tmp_path)
    rec = ss.get_session_recorder()
    rec.add_message("s1", "tool", "some tool output mentioning widgets")
    rec.add_message("s2", "user", "tell me about widgets")
    hits = rec.search("widgets", limit=10)
    # Only s2 should surface; s1's tool message doesn't match the role filter
    assert {h.session_id for h in hits} == {"s2"}


def test_search_role_filter_can_include_tool(tmp_path, monkeypatch):
    ss = _fresh_recorder(monkeypatch, tmp_path)
    rec = ss.get_session_recorder()
    rec.add_message("s1", "tool", "tool output about widgets")
    hits = rec.search("widgets", limit=10, role_filter=["tool"])
    assert len(hits) == 1


def test_search_empty_query_returns_empty(tmp_path, monkeypatch):
    ss = _fresh_recorder(monkeypatch, tmp_path)
    assert ss.get_session_recorder().search("") == []
    assert ss.get_session_recorder().search("   ") == []


def test_search_literal_terms():
    from services.session_store import search_terms

    assert search_terms('Cost: OR "West US" NOT (VM*) NEAR cost') == ["cost", "west us", "vm"]
    assert search_terms('*** - () ""') == []


def test_sqlite_without_fts_module_keeps_history(tmp_path, monkeypatch, caplog):
    store = _fresh_recorder(monkeypatch, tmp_path)
    monkeypatch.setattr(store, "_FTS_SQL", "CREATE VIRTUAL TABLE messages_fts USING fts5_unavailable(content)")
    rec = store.get_session_recorder()
    assert rec.add_message("history", "user", "west us budget")
    assert [hit.session_id for hit in rec.search('"west us" budget')] == ["history"]
    assert "substring fallback" in caplog.text


def test_search_punctuation_safe(tmp_path, monkeypatch):
    """User typing 'cost: $100!' shouldn't crash FTS5."""
    ss = _fresh_recorder(monkeypatch, tmp_path)
    rec = ss.get_session_recorder()
    rec.add_message("s1", "user", "the cost is 100 dollars")
    # User input with punctuation that FTS5 would normally choke on
    hits = rec.search("cost: $100!", limit=3)
    assert len(hits) == 1


# ---------------------------------------------------------------------------
# Bookends + window
# ---------------------------------------------------------------------------


def test_search_includes_bookends(tmp_path, monkeypatch):
    """Hit results carry first-3 and last-3 user+assistant messages."""
    ss = _fresh_recorder(monkeypatch, tmp_path)
    rec = ss.get_session_recorder()
    # 10 messages in s1, target is in the middle
    msgs = [
        ("user", "starting work on parkme"),
        ("assistant", "got it"),
        ("user", "what about the legend?"),
        ("assistant", "let me check"),
        ("user", "look at the THE_SPECIFIC_TERM that's broken"),  # the hit
        ("assistant", "fixed it"),
        ("user", "great"),
        ("assistant", "anything else"),
        ("user", "wrapping up for today"),
        ("assistant", "done"),
    ]
    for role, content in msgs:
        rec.add_message("s1", role, content)
    hits = rec.search("THE_SPECIFIC_TERM", limit=1)
    assert len(hits) == 1
    h = hits[0]
    assert len(h.bookend_start) == 3
    assert h.bookend_start[0].content == "starting work on parkme"
    assert len(h.bookend_end) == 3
    assert h.bookend_end[-1].content == "done"
    # Anchor in window
    anchor_msgs = [m for m in h.messages if m.is_anchor]
    assert len(anchor_msgs) == 1
    assert "THE_SPECIFIC_TERM" in anchor_msgs[0].content


def test_search_window_messages_around_hit(tmp_path, monkeypatch):
    ss = _fresh_recorder(monkeypatch, tmp_path)
    rec = ss.get_session_recorder()
    for i in range(20):
        role = "user" if i % 2 == 0 else "assistant"
        content = f"message {i} payload"
        if i == 10:
            content = f"message {i} UNIQUE_TARGET"
        rec.add_message("s1", role, content)
    hits = rec.search("UNIQUE_TARGET", limit=1)
    h = hits[0]
    # Default window=5 → up to 5 before + anchor + up to 5 after
    assert 1 <= len(h.messages) <= 11
    # before+anchor+after = window members
    anchor_idx = next(i for i, m in enumerate(h.messages) if m.is_anchor)
    assert anchor_idx > 0  # has at least one before
    assert anchor_idx < len(h.messages) - 1  # has at least one after


# ---------------------------------------------------------------------------
# scroll()
# ---------------------------------------------------------------------------


def test_scroll_centered_on_anchor(tmp_path, monkeypatch):
    ss = _fresh_recorder(monkeypatch, tmp_path)
    rec = ss.get_session_recorder()
    ids = []
    for i in range(10):
        mid = rec.add_message("s1", "user", f"msg {i}")
        ids.append(mid)
    anchor = ids[5]
    result = rec.scroll("s1", around_message_id=anchor, window=2)
    msgs = result["messages"]
    # 2 before + anchor + 2 after = 5
    assert len(msgs) == 5
    anchors = [m for m in msgs if m["is_anchor"]]
    assert len(anchors) == 1
    assert anchors[0]["id"] == anchor


def test_scroll_at_start_of_session(tmp_path, monkeypatch):
    """Anchor on first message — no 'before' messages, marker = before==0."""
    ss = _fresh_recorder(monkeypatch, tmp_path)
    rec = ss.get_session_recorder()
    ids = []
    for i in range(5):
        ids.append(rec.add_message("s1", "user", f"msg {i}"))
    result = rec.scroll("s1", around_message_id=ids[0], window=5)
    assert result["messages_before"] == 0


def test_scroll_window_clamped(tmp_path, monkeypatch):
    monkeypatch.setenv("SESSION_SEARCH_WINDOW_MAX", "10")
    ss = _fresh_recorder(monkeypatch, tmp_path)
    rec = ss.get_session_recorder()
    ids = [rec.add_message("s1", "user", f"m{i}") for i in range(30)]
    # Ask for window=1000 — should be clamped to 10
    result = rec.scroll("s1", around_message_id=ids[15], window=1000)
    # Up to 10 before + anchor + up to 10 after = 21
    assert len(result["messages"]) <= 21


# ---------------------------------------------------------------------------
# browse()
# ---------------------------------------------------------------------------


def test_browse_returns_recent_sessions_with_preview(tmp_path, monkeypatch):
    ss = _fresh_recorder(monkeypatch, tmp_path)
    rec = ss.get_session_recorder()
    rec.add_message("s1", "user", "first session, first msg")
    rec.add_message("s1", "assistant", "first response")
    rec.add_message("s2", "user", "second session, only msg")
    sessions = rec.browse(limit=10)
    assert len(sessions) == 2
    by_id = {s["session_id"]: s for s in sessions}
    assert by_id["s1"]["message_count"] == 2
    assert "second session" in by_id["s2"]["preview"]


# ---------------------------------------------------------------------------
# set_title
# ---------------------------------------------------------------------------


def test_set_title_overwrites(tmp_path, monkeypatch):
    ss = _fresh_recorder(monkeypatch, tmp_path)
    rec = ss.get_session_recorder()
    rec.add_message("s1", "user", "anything")
    rec.set_title("s1", "My Custom Title")
    sessions = rec.browse(limit=1)
    assert sessions[0]["title"] == "My Custom Title"


# ---------------------------------------------------------------------------
# Kill switch
# ---------------------------------------------------------------------------


def test_disabled_short_circuits(tmp_path, monkeypatch):
    ss = _fresh_recorder(monkeypatch, tmp_path)
    monkeypatch.setenv("SESSION_STORE_DISABLE", "1")
    rec = ss.get_session_recorder()
    assert rec.add_message("s1", "user", "x") is None
    assert rec.search("anything") == []
    assert rec.scroll("s1", around_message_id=1)["messages"] == []
    assert rec.browse() == []


# ---------------------------------------------------------------------------
# Coexistence with skill_eval + memory_store
# ---------------------------------------------------------------------------


def test_coexists_with_other_modules(tmp_path, monkeypatch):
    """session_store, memory_store, skill_eval all use the same SQLite. Verify
    none of them step on each other's tables."""
    ss = _fresh_recorder(monkeypatch, tmp_path)
    import services.memory_store as ms
    import services.skill_eval as se
    from services.owner_context import owner_context
    importlib.reload(ms)
    importlib.reload(se)

    rec = ss.get_session_recorder()
    rec.add_message("s1", "user", "test message about widgets")

    mstore = ms.get_memory_store()
    mstore.add(ms.SCOPE_USER, "user fact")

    se_inst = se.get_skill_evaluator()
    with owner_context("owner-a", "tenant-a"):
        se_inst.record_load("s1", "skill-a")

    # All three should still work independently
    assert len(rec.search("widgets")) == 1
    assert len(mstore.list_entries(ms.SCOPE_USER)) == 1
    with owner_context("owner-a", "tenant-a"):
        assert se_inst.get_loaded_skills("s1") == ["skill-a"]
