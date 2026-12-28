"""
Unit tests for skill_eval.py — the skill evaluation loop.

Covers:
- record_load + idempotency (same skill loaded twice in a session = 1 row)
- record_outcome + upsert semantics
- get_loaded_skills returns ordered, deduped list
- get_scoreboard aggregates loads + grades correctly
- Heuristic grading produces sensible grades based on outcome_signal
- LLM grading parses JSON, falls back gracefully on bad input
- Status computation: untested / active / stale / underperforming
- Kill switch: SKILL_EVAL_DISABLE=1 no-ops everything
"""

import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def evaluation_owner():
    from services.owner_context import owner_context

    with owner_context("owner-a", "tenant-a"):
        yield


def _fresh_evaluator(monkeypatch, tmp_path):
    """Force a brand new evaluator pointed at a temp SQLite file."""
    db_path = tmp_path / "skill_eval.sqlite"
    monkeypatch.setenv("SKILL_EVAL_DB", str(db_path))
    monkeypatch.delenv("SKILL_EVAL_DISABLE", raising=False)
    # Reload the module to pick up the new env + reset singleton
    import importlib
    import services.skill_eval as se
    importlib.reload(se)
    return se


# ---------------------------------------------------------------------------
# record_load
# ---------------------------------------------------------------------------


def test_record_load_writes_row(tmp_path, monkeypatch):
    se = _fresh_evaluator(monkeypatch, tmp_path)
    ev = se.get_skill_evaluator()
    ev.record_load("s1", "skill-a")
    assert ev.get_loaded_skills("s1") == ["skill-a"]


def test_record_load_idempotent_per_session(tmp_path, monkeypatch):
    """Loading the same skill twice in one session = 1 row (PRIMARY KEY)."""
    se = _fresh_evaluator(monkeypatch, tmp_path)
    ev = se.get_skill_evaluator()
    ev.record_load("s1", "skill-a")
    ev.record_load("s1", "skill-a")
    ev.record_load("s1", "skill-a")
    assert ev.get_loaded_skills("s1") == ["skill-a"]


def test_record_load_distinct_sessions(tmp_path, monkeypatch):
    se = _fresh_evaluator(monkeypatch, tmp_path)
    ev = se.get_skill_evaluator()
    ev.record_load("s1", "skill-a")
    ev.record_load("s2", "skill-a")
    assert ev.get_loaded_skills("s1") == ["skill-a"]
    assert ev.get_loaded_skills("s2") == ["skill-a"]


def test_record_load_ignored_on_empty(tmp_path, monkeypatch):
    se = _fresh_evaluator(monkeypatch, tmp_path)
    ev = se.get_skill_evaluator()
    ev.record_load("", "skill-a")
    ev.record_load("s1", "")
    assert ev.get_loaded_skills("s1") == []


# ---------------------------------------------------------------------------
# record_outcome (upsert)
# ---------------------------------------------------------------------------


def test_record_outcome_upsert(tmp_path, monkeypatch):
    se = _fresh_evaluator(monkeypatch, tmp_path)
    ev = se.get_skill_evaluator()
    ev.record_outcome("s1", success_signal=0.4)
    ev.record_outcome("s1", success_signal=0.9)  # overwrites
    with ev._connect() as conn:
        row = conn.execute(
            "SELECT success_signal FROM session_outcomes_v2 WHERE session_id = ?",
            ("s1",),
        ).fetchone()
    assert row[0] == 0.9


# ---------------------------------------------------------------------------
# get_scoreboard
# ---------------------------------------------------------------------------


def test_scoreboard_empty(tmp_path, monkeypatch):
    se = _fresh_evaluator(monkeypatch, tmp_path)
    assert se.get_skill_evaluator().get_personal_scoreboard() == []


def test_scoreboard_aggregates_loads_and_grades(tmp_path, monkeypatch):
    se = _fresh_evaluator(monkeypatch, tmp_path)
    ev = se.get_skill_evaluator()
    ev.record_load("s1", "skill-a")
    ev.record_load("s2", "skill-a")
    ev.record_load("s3", "skill-a")
    # Grade two of them
    ev.grade_session("s1", transcript="agent did X using skill-a", outcome_signal=0.9, llm_caller=None)
    ev.grade_session("s2", transcript="ignored skill-a", outcome_signal=-0.5, llm_caller=None)
    board = ev.get_personal_scoreboard()
    assert len(board) == 1
    s = board[0]
    assert s.skill_name == "skill-a"
    assert s.usage_count == 3
    assert s.helpful_count == 1
    assert s.unhelpful_count == 1
    assert s.total_graded == 2
    assert 0.49 < s.helpful_rate < 0.51  # (1 helpful + 0*partial) / 2 = 0.5


# ---------------------------------------------------------------------------
# Heuristic grading
# ---------------------------------------------------------------------------


def test_heuristic_positive_signal_grades_helpful(tmp_path, monkeypatch):
    se = _fresh_evaluator(monkeypatch, tmp_path)
    ev = se.get_skill_evaluator()
    ev.record_load("s1", "skill-a")
    grades = ev.grade_session("s1", transcript="", outcome_signal=0.8, llm_caller=None)
    assert len(grades) == 1
    assert grades[0]["grade"] == se.GRADE_HELPFUL
    assert grades[0]["source"] == "heuristic"


def test_heuristic_negative_signal_grades_unhelpful(tmp_path, monkeypatch):
    se = _fresh_evaluator(monkeypatch, tmp_path)
    ev = se.get_skill_evaluator()
    ev.record_load("s1", "skill-a")
    grades = ev.grade_session("s1", transcript="", outcome_signal=-0.7, llm_caller=None)
    assert grades[0]["grade"] == se.GRADE_UNHELPFUL


def test_heuristic_neutral_signal_grades_partial(tmp_path, monkeypatch):
    se = _fresh_evaluator(monkeypatch, tmp_path)
    ev = se.get_skill_evaluator()
    ev.record_load("s1", "skill-a")
    grades = ev.grade_session("s1", transcript="", outcome_signal=0.0, llm_caller=None)
    assert grades[0]["grade"] == se.GRADE_PARTIAL


# ---------------------------------------------------------------------------
# LLM grading
# ---------------------------------------------------------------------------


def test_llm_grading_parses_clean_json(tmp_path, monkeypatch):
    se = _fresh_evaluator(monkeypatch, tmp_path)
    ev = se.get_skill_evaluator()
    ev.record_load("s1", "skill-a")
    ev.record_load("s1", "skill-b")

    def fake_llm(prompt):
        return json.dumps({
            "grades": [
                {"skill_name": "skill-a", "grade": "helpful", "reasoning": "Agent applied it"},
                {"skill_name": "skill-b", "grade": "not_used", "reasoning": "Never referenced"},
            ]
        })

    grades = ev.grade_session("s1", transcript="x", outcome_signal=0.5, llm_caller=fake_llm)
    assert len(grades) == 2
    by_name = {g["skill_name"]: g for g in grades}
    assert by_name["skill-a"]["grade"] == "helpful"
    assert by_name["skill-a"]["source"] == "llm"
    assert by_name["skill-b"]["grade"] == "not_used"


def test_llm_grading_strips_code_fences(tmp_path, monkeypatch):
    se = _fresh_evaluator(monkeypatch, tmp_path)
    ev = se.get_skill_evaluator()
    ev.record_load("s1", "skill-a")

    def fake_llm(prompt):
        return "```json\n" + json.dumps({"grades": [{"skill_name": "skill-a", "grade": "helpful"}]}) + "\n```"

    grades = ev.grade_session("s1", transcript="x", outcome_signal=0.0, llm_caller=fake_llm)
    assert grades[0]["grade"] == "helpful"


def test_llm_grading_falls_back_on_malformed_json(tmp_path, monkeypatch):
    se = _fresh_evaluator(monkeypatch, tmp_path)
    ev = se.get_skill_evaluator()
    ev.record_load("s1", "skill-a")

    def bad_llm(prompt):
        return "I think it was good but I'm not returning JSON because reasons"

    grades = ev.grade_session("s1", transcript="x", outcome_signal=0.9, llm_caller=bad_llm)
    # Falls back to heuristic -> outcome_signal=0.9 -> helpful
    assert grades[0]["grade"] == "helpful"
    assert grades[0]["source"] == "heuristic"


def test_llm_grading_falls_back_on_malformed_values(tmp_path, monkeypatch):
    se = _fresh_evaluator(monkeypatch, tmp_path)
    for response in (None, {}, json.dumps({"grades": [{"skill_name": [], "grade": "helpful"}]}),
                     json.dumps({"grades": [{"skill_name": "skill-a", "grade": "helpful", "reasoning": {}}]})):
        grades = se.SkillEvaluator._grade_with_llm(["skill-a"], "x", 0.9, lambda _: response)
        assert grades[0]["grade"] == "helpful"
        assert grades[0]["source"] == "heuristic"


def test_llm_grading_fills_in_missing_skills_as_not_used(tmp_path, monkeypatch):
    se = _fresh_evaluator(monkeypatch, tmp_path)
    ev = se.get_skill_evaluator()
    ev.record_load("s1", "skill-a")
    ev.record_load("s1", "skill-b")
    ev.record_load("s1", "skill-c")

    def partial_llm(prompt):
        # LLM only grades 1 of the 3
        return json.dumps({"grades": [{"skill_name": "skill-a", "grade": "helpful"}]})

    grades = ev.grade_session("s1", transcript="x", outcome_signal=0.0, llm_caller=partial_llm)
    assert len(grades) == 3
    by_name = {g["skill_name"]: g for g in grades}
    assert by_name["skill-a"]["grade"] == "helpful"
    assert by_name["skill-b"]["grade"] == "not_used"
    assert by_name["skill-c"]["grade"] == "not_used"


def test_llm_grading_rejects_unknown_skill_names(tmp_path, monkeypatch):
    """If LLM hallucinates a skill we didn't load, ignore it."""
    se = _fresh_evaluator(monkeypatch, tmp_path)
    ev = se.get_skill_evaluator()
    ev.record_load("s1", "skill-a")

    def hallucinating_llm(prompt):
        return json.dumps({
            "grades": [
                {"skill_name": "skill-a", "grade": "helpful"},
                {"skill_name": "skill-imaginary", "grade": "helpful"},  # not loaded
            ]
        })

    grades = ev.grade_session("s1", transcript="x", outcome_signal=0.0, llm_caller=hallucinating_llm)
    names = {g["skill_name"] for g in grades}
    assert names == {"skill-a"}


# ---------------------------------------------------------------------------
# Status computation
# ---------------------------------------------------------------------------


def test_status_untested_when_no_loads(tmp_path, monkeypatch):
    se = _fresh_evaluator(monkeypatch, tmp_path)
    ev = se.get_skill_evaluator()
    # Request a skill we never loaded
    board = ev.get_personal_scoreboard(skill_names=["never-loaded"], include_untested=True)
    assert len(board) == 1
    assert board[0].status == se.STATUS_UNTESTED


def test_status_active_after_recent_helpful_load(tmp_path, monkeypatch):
    se = _fresh_evaluator(monkeypatch, tmp_path)
    ev = se.get_skill_evaluator()
    ev.record_load("s1", "skill-a")
    ev.grade_session("s1", transcript="", outcome_signal=0.9, llm_caller=None)
    board = ev.get_personal_scoreboard()
    assert board[0].status == se.STATUS_ACTIVE


def test_status_underperforming_after_min_grades_at_low_rate(tmp_path, monkeypatch):
    """5+ grades, helpful_rate < 0.2 -> underperforming."""
    se = _fresh_evaluator(monkeypatch, tmp_path)
    ev = se.get_skill_evaluator()
    for i in range(6):
        sid = f"s{i}"
        ev.record_load(sid, "skill-bad")
        ev.grade_session(sid, transcript="", outcome_signal=-0.9, llm_caller=None)
    board = ev.get_personal_scoreboard()
    assert len(board) == 1
    assert board[0].status == se.STATUS_UNDERPERFORMING


# ---------------------------------------------------------------------------
# not_used is a relevance verdict, not a quality one
# ---------------------------------------------------------------------------


def test_not_used_is_excluded_from_helpful_rate(tmp_path, monkeypatch):
    """Used well once, merely loaded twice more: 100%, not 33%."""
    se = _fresh_evaluator(monkeypatch, tmp_path)
    score = se.PersonalSkillScore(skill_name="s", usage_count=3, helpful_count=1, not_used_count=2)
    assert score.quality_graded == 1
    assert score.total_graded == 3
    assert score.helpful_rate == 1.0


def test_helpful_rate_still_counts_partial_and_unhelpful(tmp_path, monkeypatch):
    se = _fresh_evaluator(monkeypatch, tmp_path)
    score = se.PersonalSkillScore(
        skill_name="s", usage_count=4, helpful_count=1, partial_count=1, unhelpful_count=2
    )
    assert score.quality_graded == 4
    assert score.helpful_rate == 0.375  # (1 + 0.5) / 4


def test_only_not_used_grades_never_mark_underperforming(tmp_path, monkeypatch):
    """Loaded and ignored repeatedly is a targeting problem, not a bad skill.

    Rewriting the body would not help, so it must stay out of the rewrite loop.
    """
    se = _fresh_evaluator(monkeypatch, tmp_path)
    ev = se.get_skill_evaluator()
    for i in range(6):
        sid = f"s{i}"
        ev.record_load(sid, "skill-ignored")
        ev.record_grade(sid, "skill-ignored", se.GRADE_NOT_USED, source="llm")
    board = ev.get_personal_scoreboard()
    assert len(board) == 1
    assert board[0].not_used_count == 6
    assert board[0].quality_graded == 0
    assert board[0].status == se.STATUS_ACTIVE


def test_not_used_does_not_dilute_a_good_skill(tmp_path, monkeypatch):
    """Five not_used plus one helpful used to read 8% and trip the threshold."""
    se = _fresh_evaluator(monkeypatch, tmp_path)
    ev = se.get_skill_evaluator()
    for i in range(5):
        sid = f"n{i}"
        ev.record_load(sid, "skill-mixed")
        ev.record_grade(sid, "skill-mixed", se.GRADE_NOT_USED, source="llm")
    ev.record_load("h1", "skill-mixed")
    ev.record_grade("h1", "skill-mixed", se.GRADE_HELPFUL, source="llm")

    board = ev.get_personal_scoreboard()
    assert board[0].helpful_rate == 1.0
    assert board[0].status == se.STATUS_ACTIVE


def test_scoreboard_payload_exposes_not_used_and_quality_graded(tmp_path, monkeypatch):
    se = _fresh_evaluator(monkeypatch, tmp_path)
    ev = se.get_skill_evaluator()
    ev.record_load("s1", "skill-a")
    ev.record_grade("s1", "skill-a", se.GRADE_NOT_USED, source="llm")
    payload = ev.get_personal_scoreboard()[0].to_dict()
    assert payload["not_used_count"] == 1
    assert payload["quality_graded"] == 0
    assert payload["helpful_rate"] == 0.0


def test_status_stale_when_last_load_older_than_threshold(tmp_path, monkeypatch):
    monkeypatch.setenv("SKILL_EVAL_STALE_DAYS", "30")
    se = _fresh_evaluator(monkeypatch, tmp_path)
    ev = se.get_skill_evaluator()
    ev.record_load("s1", "skill-old")
    # Backdate the load row to 90 days ago
    old_ts = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
    with ev._connect() as conn:
        conn.execute(
            "UPDATE skill_loads_v2 SET loaded_at = ? WHERE session_id = ? AND skill_name = ?",
            (old_ts, "s1", "skill-old"),
        )
    board = ev.get_personal_scoreboard()
    assert board[0].status == se.STATUS_STALE


# ---------------------------------------------------------------------------
# Kill switch
# ---------------------------------------------------------------------------


def test_disabled_short_circuits_everything(tmp_path, monkeypatch):
    se = _fresh_evaluator(monkeypatch, tmp_path)
    # Set the kill switch AFTER the fresh-evaluator helper (which clears it
    # for normal tests). The disabled state is checked at call time, not at
    # construction, so this still works.
    monkeypatch.setenv("SKILL_EVAL_DISABLE", "1")
    ev = se.get_skill_evaluator()
    ev.record_load("s1", "skill-a")
    ev.record_outcome("s1", success_signal=0.9)
    assert ev.get_loaded_skills("s1") == []
    assert ev.get_personal_scoreboard() == []
    grades = ev.grade_session("s1", transcript="x", outcome_signal=0.9, llm_caller=None)
    assert grades == []


def test_sqlite_owner_tenant_isolation_and_legacy_quarantine(tmp_path, monkeypatch):
    import sqlite3
    from services.owner_context import owner_context

    se = _fresh_evaluator(monkeypatch, tmp_path)
    monkeypatch.setenv("SKILL_EVAL_GRADE_MODE", "heuristic")
    ev = se.get_skill_evaluator()
    with sqlite3.connect(ev.db_path) as conn:
        conn.execute("CREATE TABLE skill_loads(session_id TEXT, skill_name TEXT, loaded_at TEXT)")
        conn.execute("INSERT INTO skill_loads VALUES ('legacy', 'legacy-skill', '2020')")
        conn.execute("CREATE TABLE skill_grades(session_id TEXT, skill_name TEXT, grade TEXT, reasoning TEXT)")
        conn.execute("INSERT INTO skill_grades VALUES ('legacy', 'legacy-skill', 'helpful', 'private')")
        conn.execute("CREATE TABLE session_outcomes(session_id TEXT, success_signal REAL)")
        conn.execute("INSERT INTO session_outcomes VALUES ('legacy', 1)")

    identities = [("owner-a", "tenant-a"), ("owner-b", "tenant-a"), ("owner-a", "tenant-b")]
    for index, (owner, tenant) in enumerate(identities):
        with owner_context(owner, tenant):
            assert ev.get_loaded_skills("same-session") == []
            assert ev.get_loaded_skills("legacy") == []
            assert ev.get_personal_scoreboard() == []
            ev.record_load("same-session", f"skill-{index}")
            ev.record_outcome("same-session", success_signal=index / 10)
            ev.grade_session("same-session", "private transcript", outcome_signal=0.8)
            ev.record_grade("same-session", f"skill-{index}", "partial", f"reason-{index}")
            with pytest.raises(ValueError):
                ev.record_grade("same-session", "legacy-skill", "helpful")

    for index, (owner, tenant) in enumerate(identities):
        with owner_context(owner, tenant):
            assert ev.get_loaded_skills("same-session") == [f"skill-{index}"]
            assert [score.skill_name for score in ev.get_personal_scoreboard()] == [f"skill-{index}"]
            assert ev.get_recent_grades(f"skill-{index}")[0]["reasoning"] == f"reason-{index}"
            assert ev.get_recent_grades(f"skill-{(index + 1) % 3}") == []
    with sqlite3.connect(ev.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM session_outcomes_v2").fetchone()[0] == 3
        assert conn.execute("SELECT * FROM skill_loads").fetchall() == [("legacy", "legacy-skill", "2020")]
        assert conn.execute("SELECT * FROM session_outcomes").fetchall() == [("legacy", 1.0)]


def test_identity_fails_closed_and_demo_is_explicit(monkeypatch, tmp_path):
    from core import config
    from services.owner_context import owner_context, set_current_auth_source
    from services.skill_eval import SkillEvaluator, evaluation_identity

    evaluator = SkillEvaluator(db_path=tmp_path / "eval.sqlite")
    monkeypatch.setattr(config, "AUTH_DISABLED", False)
    monkeypatch.setattr(config, "PASSWORD_AUTH_ENABLED", False)
    with owner_context("owner-a", None), pytest.raises(PermissionError):
        evaluator.get_personal_scoreboard()
    with owner_context("default", "tenant-a"), pytest.raises(PermissionError):
        evaluation_identity()
    with owner_context("owner-a", "__haris_local_demo__"), pytest.raises(PermissionError):
        evaluation_identity()
    monkeypatch.setattr(config, "AUTH_DISABLED", True)
    with owner_context("local-demo-user", None):
        with pytest.raises(PermissionError):
            evaluation_identity()
        set_current_auth_source("demo")
        evaluator.record_load("demo-session", "demo-skill")
        assert evaluator.get_loaded_skills("demo-session") == ["demo-skill"]
    with owner_context("another-user", None), pytest.raises(PermissionError):
        evaluation_identity()


def test_automatic_llm_grading_uses_only_current_identity(tmp_path, monkeypatch):
    from services.owner_context import owner_context

    se = _fresh_evaluator(monkeypatch, tmp_path)
    monkeypatch.setenv("SKILL_EVAL_GRADE_MODE", "llm")
    evaluator = se.get_skill_evaluator()
    with owner_context("owner-a", "tenant-a"):
        evaluator.record_load("same", "private-skill")
    with owner_context("owner-a", "tenant-b"):
        def unexpected_call(_prompt):
            raise AssertionError("Should not grade another tenant's loads")

        assert evaluator.grade_session("same", "private transcript", llm_caller=unexpected_call) == []
        evaluator.record_load("same", "own-skill")
        grades = evaluator.grade_session(
            "same", "own transcript", llm_caller=lambda prompt: json.dumps({
                "grades": [
                    {"skill_name": "private-skill", "grade": "helpful"},
                    {"skill_name": "own-skill", "grade": "helpful"},
                ]
            }),
        )
        assert [grade["skill_name"] for grade in grades] == ["own-skill"]
        assert evaluator.get_recent_grades("private-skill") == []


def test_scoreboard_uses_current_tenant_catalog(tmp_path, monkeypatch):
    from services import owner_context

    se = _fresh_evaluator(monkeypatch, tmp_path)
    evaluator = se.get_skill_evaluator()
    monkeypatch.setattr(
        evaluator, "_catalog_skill_names",
        lambda: {f"authored-{owner_context.current_identity_tenant_id()}"},
    )
    for owner, tenant, expected in [
        ("owner-a", "tenant-a", "authored-tenant-a"),
        ("owner-b", "tenant-a", "authored-tenant-a"),
        ("owner-a", "tenant-b", "authored-tenant-b"),
    ]:
        with owner_context.owner_context(owner, tenant):
            assert [score.skill_name for score in evaluator.get_personal_scoreboard(include_catalog=True)] == [expected]


def test_catalog_failure_is_strict_only_when_requested(tmp_path, monkeypatch, caplog):
    se = _fresh_evaluator(monkeypatch, tmp_path)
    evaluator = se.get_skill_evaluator()
    evaluator.record_load("session", "loaded-skill")

    def fail():
        raise RuntimeError("synthetic-secret-catalog")

    monkeypatch.setattr(evaluator, "_catalog_skill_names", fail)
    assert [score.skill_name for score in evaluator.get_personal_scoreboard(include_catalog=True)] == ["loaded-skill"]
    with pytest.raises(RuntimeError, match="synthetic-secret-catalog"):
        evaluator.get_personal_scoreboard(include_catalog=True, strict=True)
    assert "synthetic-secret-catalog" not in caplog.text
