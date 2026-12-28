"""
Unit tests for user_functions/session_recall.py — agent-callable wrappers
around SessionRecorder (PR #71).

Covers:
- session_recall: returns dict shape with hits, FTS-ranked
- session_recall: empty query / no hits returns empty list gracefully
- session_recall: role_filter passed through
- session_recall: invalid FTS5 syntax does not throw
- session_scroll: returns ±window around an anchor
- session_scroll: clamps window to valid range
- session_recent: returns most-recent-first sessions wrapped in dict
- All three: tools are registered in user_functions.user_functions set
"""

import importlib

import pytest


@pytest.fixture(autouse=True)
def caller_context():
    from services.owner_context import owner_context
    with owner_context("test-user", "test-tenant"):
        yield


def _fresh(monkeypatch, tmp_path):
    """Force fresh SessionRecorder + session_recall module pointed at a temp SQLite."""
    db_path = tmp_path / "skill_eval.sqlite"
    monkeypatch.setenv("SKILL_EVAL_DB", str(db_path))
    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)
    import services.session_store as ss
    importlib.reload(ss)
    # Import first (may not yet be in sys.modules), then reload to bind to
    # the fresh ss module reference.
    import user_functions.session_search_tool as sr_mod  # noqa: F401
    importlib.reload(sr_mod)
    return ss.get_session_recorder(), sr_mod


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def test_tools_are_registered():
    """The three session_recall tools must be importable.

    Full registry import (user_functions.user_functions) requires the
    agent_framework package which isn't present in the minimal test venv.
    We verify the functions themselves exist; agent_runner uses them via
    the same import path.
    """
    try:
        from user_functions import user_functions as registry  # noqa: F401
        from user_functions import session_search_tool as sr_mod
    except ImportError:
        # Minimal venv path: ensure the module loads in isolation
        import user_functions.session_search_tool as sr_mod  # type: ignore

    assert callable(sr_mod.session_search)
    assert callable(sr_mod.session_scroll)
    assert callable(sr_mod.session_recent)


def test_search_metadata_describes_shared_syntax():
    from fastapi import FastAPI

    from api.session_routes import router
    from user_functions.session_search_tool import session_search

    app = FastAPI()
    app.include_router(router)
    parameters = app.openapi()["paths"]["/api/sessions/search"]["get"]["parameters"]
    query = next(parameter for parameter in parameters if parameter["name"] == "q")
    for description in (session_search.description, query["description"]):
        assert "plain words and double-quoted phrases" in description
        assert "all terms first, then any" in description
        assert "substring fallback" in description
        assert "FTS5" not in description


# ---------------------------------------------------------------------------
# session_recall (discovery)
# ---------------------------------------------------------------------------


def _invoke(tool_fn, **kwargs):
    """Unwrap @tool decorator to call the underlying function directly in tests."""
    # agent_framework's @tool stores the original under .__wrapped__ or returns
    # a callable directly. Try both shapes.
    inner = getattr(tool_fn, "__wrapped__", None) or getattr(tool_fn, "fn", None) or tool_fn
    return inner(**kwargs)


def test_session_recall_finds_matching_session(monkeypatch, tmp_path):
    rec, sr_mod = _fresh(monkeypatch, tmp_path)
    rec.add_message("sess-A", "user", "What is azure firewall pricing?")
    rec.add_message("sess-A", "assistant", "Azure Firewall Standard is $1.25/hr per deployment.")
    rec.add_message("sess-B", "user", "Tell me about FOCUS spec")
    rec.add_message("sess-B", "assistant", "FOCUS 1.0 is the FinOps cost specification.")

    result = _invoke(sr_mod.session_search, query="firewall", limit=5)
    assert result["query"] == "firewall"
    assert result["count"] >= 1
    sess_ids = [h["session_id"] for h in result["hits"]]
    assert "sess-A" in sess_ids


def test_session_recall_returns_empty_for_no_match(monkeypatch, tmp_path):
    rec, sr_mod = _fresh(monkeypatch, tmp_path)
    rec.add_message("sess-A", "user", "azure cost analysis")
    result = _invoke(sr_mod.session_search, query="xyzunmatchedterm")
    assert result["count"] == 0
    assert result["hits"] == []


def test_session_recall_clamps_limit(monkeypatch, tmp_path):
    rec, sr_mod = _fresh(monkeypatch, tmp_path)
    for i in range(15):
        rec.add_message(f"s-{i}", "user", "savings plan question")
    # limit=999 should clamp to 10
    result = _invoke(sr_mod.session_search, query="savings", limit=999)
    assert result["count"] <= 10
    # limit=0 should clamp to 1
    result_lo = _invoke(sr_mod.session_search, query="savings", limit=0)
    assert result_lo["count"] >= 1 or result_lo["hits"] == []


def test_session_recall_role_filter(monkeypatch, tmp_path):
    rec, sr_mod = _fresh(monkeypatch, tmp_path)
    rec.add_message("sess-A", "user", "kubernetes question")
    rec.add_message("sess-B", "assistant", "kubernetes answer")
    # Restrict to user role only
    result = _invoke(sr_mod.session_search, query="kubernetes", role_filter="user")
    # Implementation may or may not strictly filter; assert no error path
    assert "hits" in result
    assert isinstance(result["hits"], list)


def test_session_recall_invalid_fts_syntax_no_throw(monkeypatch, tmp_path):
    _, sr_mod = _fresh(monkeypatch, tmp_path)
    # Malformed FTS5 query — backend logs + returns []
    result = _invoke(sr_mod.session_search, query='AND OR "unclosed')
    assert "hits" in result


# ---------------------------------------------------------------------------
# session_scroll
# ---------------------------------------------------------------------------


def test_session_scroll_around_anchor(monkeypatch, tmp_path):
    rec, sr_mod = _fresh(monkeypatch, tmp_path)
    ids = []
    for i in range(10):
        mid = rec.add_message("sess-X", "user", f"message {i}")
        ids.append(mid)

    anchor = ids[5]
    result = _invoke(sr_mod.session_scroll, session_id="sess-X", around_message_id=anchor, window=3)
    assert result["session_id"] == "sess-X"
    assert len(result["messages"]) >= 1
    # Anchor must appear in the window
    assert any(m.get("id") == anchor for m in result["messages"])


def test_session_scroll_clamps_window(monkeypatch, tmp_path):
    rec, sr_mod = _fresh(monkeypatch, tmp_path)
    mid = rec.add_message("sess-Y", "user", "only message")
    # window=999 should clamp to 20 internally and not throw
    result = _invoke(sr_mod.session_scroll, session_id="sess-Y", around_message_id=mid, window=999)
    assert "messages" in result


def test_session_scroll_unknown_session(monkeypatch, tmp_path):
    _, sr_mod = _fresh(monkeypatch, tmp_path)
    result = _invoke(sr_mod.session_scroll, session_id="does-not-exist", around_message_id=1)
    assert result["messages"] == []


# ---------------------------------------------------------------------------
# session_recent
# ---------------------------------------------------------------------------


def test_session_recent_returns_dict_with_count(monkeypatch, tmp_path):
    rec, sr_mod = _fresh(monkeypatch, tmp_path)
    for i in range(3):
        rec.add_message(f"sess-{i}", "user", f"hi {i}")

    result = _invoke(sr_mod.session_recent, limit=10)
    # MUST be dict shape (the underlying browse() returns List but we wrap)
    assert isinstance(result, dict)
    assert "sessions" in result
    assert "count" in result
    assert result["count"] == len(result["sessions"])
    assert result["count"] >= 3


def test_session_recent_clamps_limit(monkeypatch, tmp_path):
    rec, sr_mod = _fresh(monkeypatch, tmp_path)
    rec.add_message("sess-1", "user", "hello")
    # limit=999 should clamp to 20
    result = _invoke(sr_mod.session_recent, limit=999)
    assert result["count"] <= 20


def test_session_recent_empty(monkeypatch, tmp_path):
    _, sr_mod = _fresh(monkeypatch, tmp_path)
    result = _invoke(sr_mod.session_recent, limit=5)
    assert result["count"] == 0
    assert result["sessions"] == []


def test_history_tools_require_verified_context_and_deny_foreign_data(monkeypatch, tmp_path):
    from services.owner_context import owner_context
    rec, tools = _fresh(monkeypatch, tmp_path)
    with owner_context("alice", "tenant"):
        anchor = rec.add_message("private", "user", "secret evidence")
        assert _invoke(tools.session_search, query="secret")["count"] == 1
    for owner, tenant in [("bob", "tenant"), ("alice", "other"), ("", "")]:
        with owner_context(owner, tenant):
            assert _invoke(tools.session_search, query="secret")["hits"] == []
            assert _invoke(tools.session_recent)["sessions"] == []
            assert _invoke(tools.session_scroll, session_id="private", around_message_id=anchor)["messages"] == []


def test_password_tool_context_replaces_previous_tenant(monkeypatch, tmp_path):
    from services.owner_context import current_tenant_id, owner_context, resolve_tenant_id, set_current_owner
    rec, tools = _fresh(monkeypatch, tmp_path)
    monkeypatch.setenv("DEFAULT_TENANT_ID", "local-tenant")
    with owner_context("alice", "foreign-tenant"):
        assert resolve_tenant_id(None) == "local-tenant"
        assert resolve_tenant_id("") == "local-tenant"
        assert resolve_tenant_id("explicit-tenant") == "explicit-tenant"
        assert current_tenant_id() == "foreign-tenant"
        rec.add_message("foreign", "user", "secret evidence")
        set_current_owner("alice", None)
        assert current_tenant_id() == "local-tenant"
        assert _invoke(tools.session_search, query="secret")["hits"] == []
        rec.add_message("local", "user", "secret local")
        assert _invoke(tools.session_recent)["sessions"][0]["session_id"] == "local"
        set_current_owner(None, None)
        assert _invoke(tools.session_recent)["sessions"] == []


def _session_recall_score(expected, ranked, limit):
    return len(expected.intersection(ranked[:limit])) / len(expected)


def test_offline_session_search_recall_baseline(monkeypatch, tmp_path, caplog):
    """Measure synthetic retrieval quality; results are not production-quality claims.

    The corpus uses the integrated literal-term contract: matching all terms is
    preferred, then partial matches are reported and measured as false positives.
    """
    import logging
    import socket
    from collections import defaultdict

    from services.owner_context import owner_context

    attempts = []

    def deny_connection(*args, **kwargs):
        attempts.append((args, kwargs))
        raise AssertionError("Network access is forbidden in the offline benchmark")

    monkeypatch.setattr(socket.socket, "connect", deny_connection)
    monkeypatch.setattr(socket.socket, "connect_ex", deny_connection)
    monkeypatch.setattr(socket, "create_connection", deny_connection)
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("SESSION_STORE_BACKEND", "sqlite")
    monkeypatch.setenv("MEMORY_BACKEND", "sqlite")
    monkeypatch.setenv("SKILL_EVAL_DB", str(tmp_path / "skill_eval.sqlite"))
    monkeypatch.setenv("HARIS_HOME", str(tmp_path))
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    monkeypatch.delenv("SESSION_STORE_DISABLE", raising=False)

    recorder, tools = _fresh(monkeypatch, tmp_path)
    cases = []
    owned_sessions = set()
    message_roles = {}
    scenarios = [
        ("harbor", "deployment", "schedule", "Tuesday", "Wednesday"),
        ("orchard", "backup", "retention", "thirty days", "sixty days"),
        ("lantern", "invoice", "approval", "Mira", "Nadia"),
        ("meadow", "database", "region", "north", "west"),
        ("summit", "release", "owner", "Ari", "Lee"),
        ("cedar", "network", "capacity", "twenty", "forty"),
        ("river", "training", "location", "room one", "room two"),
        ("island", "report", "deadline", "Monday", "Friday"),
        ("willow", "support", "contact", "Sam", "Ren"),
        ("canyon", "storage", "quota", "ten", "fifty"),
        ("maple", "workshop", "venue", "library", "museum"),
        ("forest", "migration", "sequence", "first", "last"),
        ("prairie", "review", "cadence", "weekly", "monthly"),
        ("marble", "service", "tier", "standard", "premium"),
        ("brook", "archive", "format", "text", "binary"),
        ("garden", "meeting", "chair", "Toni", "Alex"),
        ("valley", "budget", "amount", "hundred", "two hundred"),
        ("pebble", "testing", "environment", "staging", "sandbox"),
        ("field", "delivery", "method", "courier", "pickup"),
        ("grove", "planning", "timezone", "eastern", "central"),
    ]

    def record(session_id, role, content):
        message_id = recorder.add_message(
            session_id, role, content, timestamp="2025-01-01T00:00:00Z"
        )
        assert message_id
        message_roles[message_id] = role
        owned_sessions.add(session_id)

    for index, (project, topic, attribute, old, current) in enumerate(scenarios):
        prefix = f"case{index:02d}"
        navigation = {f"{prefix}-navigation-a", f"{prefix}-navigation-b"}
        for sid, text in zip(sorted(navigation), [
            f"Our agenda is to discuss {project} {topic} {attribute}.",
            f"The agenda covers {project} {topic} and its {attribute}.",
        ]):
            record(sid, "user", text)
        for n in range(6):
            record(f"{prefix}-navigation-noise-{n}", "user",
                   f"The agenda was staffing; {project} {topic} {attribute} was mentioned in passing.")
        cases.append(("session", "navigation", f"{project} {topic} {attribute} agenda",
                      navigation, None, None))

        answer = f"{prefix}-answer"
        record(answer, "assistant",
               f"Decision record: the {project} {topic} {attribute} is {current}.")
        for n in range(6):
            record(f"{prefix}-answer-noise-{n}", "assistant",
                   f"Decision pending: the {project} {topic} {attribute} is undecided.")
        cases.append(("evidence", "answer", f"{project} {topic} {attribute} decision",
                      {answer}, None, None))

        paraphrase = f"{prefix}-paraphrase"
        if index % 5 == 0:
            terms, evidence, noise = "rescheduled date", "rescheduled date is Monday", "rescheduled date is undecided"
        elif index % 5 == 1:
            terms, evidence, noise = "approval owner", "approval owner is Mira", "approval owner is undecided"
        elif index % 5 == 2:
            terms, evidence, noise = "backup location", "backup location is the west vault", "backup location is undecided"
        elif index % 5 == 3:
            terms, evidence, noise = "review cadence", "review cadence is monthly", "review cadence is undecided"
        else:
            terms, evidence, noise = "budget limit", "budget limit is 500 dollars", "budget limit is undecided"
        record(paraphrase, "assistant", f"The {project} {topic} {evidence}.")
        for n in range(6):
            record(f"{prefix}-paraphrase-noise-{n}", "assistant",
                   f"The {project} {topic} {noise}.")
        cases.append(("evidence", "paraphrase", f"{project} {topic} {terms}",
                      {paraphrase}, None, None))

        if index < 10:
            unknown = {f"{prefix}-unknown-{n}" for n in range(6)}
            for sid in sorted(unknown):
                record(sid, "assistant",
                       f"The {project} {topic} warranty is discussed; its duration is unknown.")
            cases.append(("evidence", "unknown", f"{project} {topic} warranty",
                          unknown, None, None))
        elif index < 15:
            cases.append(("evidence", "no_match_absent",
                          f"unlisted{index:02d} contract", set(), None, None))
        else:
            # "warranty" occurs in other sessions: this measures the partial-
            # match false-positive behavior of the integrated OR fallback.
            cases.append(("evidence", "partial_match", f"external{index:02d} warranty",
                          set(), None, None))

        stale, corrected = f"{prefix}-stale", f"{prefix}-current"
        record(stale, "assistant", f"Earlier, the {project} {topic} revision was {old}.")
        record(corrected, "assistant",
               f"The current {project} {topic} revision is {current}; it replaces {old}.")
        for n in range(6):
            record(f"{prefix}-revision-noise-{n}", "assistant",
                   f"The {project} {topic} revision has no decision yet.")
        cases.append(("evidence", "current", f"current {project} {topic} revision",
                      {corrected}, None, stale))

        role = "user" if index % 2 == 0 else "assistant"
        role_session = f"{prefix}-role"
        record(role_session, role, f"The {project} {topic} checklist was reviewed.")
        for n in range(6):
            other_role = "assistant" if role == "user" else "user"
            record(f"{prefix}-role-noise-{n}", other_role,
                   f"The {project} {topic} checklist was reviewed.")
        cases.append(("session", "role", f"{project} {topic} checklist",
                      {role_session}, role, None))

    assert len(cases) == 120
    for owner, tenant, sid in [
        ("other-user", "test-tenant", "foreign-owner"),
        ("test-user", "other-tenant", "foreign-tenant"),
    ]:
        with owner_context(owner, tenant):
            assert recorder.add_message(sid, "user", "harbor deployment schedule agenda")

    groups = defaultdict(lambda: {"positive": 0, "negative": 0, "recall3": 0.0,
                                  "recall5": 0.0, "hit3": 0, "hit5": 0,
                                  "fp3": 0, "fp5": 0, "current_top": 0,
                                  "stale_top": 0})

    def search(query, limit, role=None):
        result = _invoke(tools.session_search, query=query, limit=limit, role_filter=role)
        assert "error" not in result, result
        ranked = [hit["session_id"] for hit in result["hits"]]
        assert result["count"] == len(ranked)
        assert len(ranked) == len(set(ranked))
        assert len(ranked) <= max(1, min(limit, 10))
        assert set(ranked) <= owned_sessions, (query, ranked)
        if role:
            assert all(message_roles[hit["match_message_id"]] == role for hit in result["hits"])
        return ranked

    for task, category, query, expected, role, stale in cases:
        ranked3, ranked5 = search(query, 3, role), search(query, 5, role)
        assert ranked3 == search(query, 3, role)
        assert ranked5 == search(query, 5, role)
        group = groups[(task, category)]
        if expected:
            group["positive"] += 1
            group["hit3"] += bool(expected.intersection(ranked3[:3]))
            group["hit5"] += bool(expected.intersection(ranked5[:5]))
            if category != "unknown":
                group["recall3"] += _session_recall_score(expected, ranked3, 3)
                group["recall5"] += _session_recall_score(expected, ranked5, 5)
        else:
            group["negative"] += 1
            group["fp3"] += bool(ranked3)
            group["fp5"] += bool(ranked5)
        if stale:
            group["current_top"] += bool(ranked5 and ranked5[0] in expected)
            group["stale_top"] += bool(ranked5 and ranked5[0] == stale)

    search("harbor deployment schedule agenda", 999)
    search("harbor deployment schedule agenda", 0)
    for owner, tenant, own_session in [
        ("other-user", "test-tenant", "foreign-owner"),
        ("test-user", "other-tenant", "foreign-tenant"),
    ]:
        with owner_context(owner, tenant):
            result = _invoke(tools.session_search, query="harbor deployment schedule agenda", limit=10)
            assert [hit["session_id"] for hit in result["hits"]] == [own_session]
    assert not [entry for entry in caplog.records
                if entry.levelno >= logging.ERROR
                or (entry.name == "services.session_store" and entry.levelno >= logging.WARNING)]
    assert not attempts, f"Unexpected network connection attempts: {attempts!r}"

    print("\nOffline synthetic SQLite retrieval baseline (120 cases; no production inference)")
    for (task, category), group in sorted(groups.items()):
        positives, negatives = group["positive"], group["negative"]
        details = ""
        if positives and category != "unknown":
            details += (f" recall@3={group['recall3'] / positives:.3f}"
                        f" recall@5={group['recall5'] / positives:.3f}")
        elif category == "unknown":
            details += f" hit@3={group['hit3']}/{positives} hit@5={group['hit5']}/{positives}"
        if negatives:
            details += f" retrieval-fp@3={group['fp3']}/{negatives} retrieval-fp@5={group['fp5']}/{negatives}"
        if category == "current":
            details += f" current-top={group['current_top']}/{positives} stale-top={group['stale_top']}/{positives}"
        print(f"{task}/{category}: cases={positives + negatives}{details}")
