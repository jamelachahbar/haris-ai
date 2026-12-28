"""Tests for SkillEvaluator auto-build of default llm_caller via the shared factory."""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest

from services.skill_eval import SkillEvaluator


@pytest.fixture(autouse=True)
def evaluation_owner():
    from services.owner_context import owner_context

    with owner_context("owner-a", "tenant-a"):
        yield


@pytest.fixture
def evaluator(tmp_path, monkeypatch):
    """Fresh evaluator with isolated SQLite file and grade_mode=llm."""
    monkeypatch.setenv("SKILL_EVAL_GRADE_MODE", "llm")
    monkeypatch.delenv("SKILL_EVAL_DISABLE", raising=False)
    e = SkillEvaluator(db_path=tmp_path / "se.sqlite")
    e.record_load("sess-a", "skill.alpha")
    return e


def _stub_caller(_prompt: str) -> str:
    # Return one grade per skill in the prompt; here we know only skill.alpha
    return '[{"skill_name": "skill.alpha", "grade": "helpful", "reasoning": "ok"}]'


def test_builds_default_llm_caller_when_none_passed(evaluator):
    """grade_session() with no llm_caller should call the factory."""
    with patch(
        "utils.llm_caller_factory.build_azure_openai_llm_caller",
        return_value=_stub_caller,
    ) as builder:
        grades = evaluator.grade_session("sess-a", transcript="x", outcome_signal=0.5)

    assert builder.called, "expected factory to be invoked when llm_caller is None"
    assert len(grades) == 1
    assert grades[0]["skill_name"] == "skill.alpha"
    assert grades[0]["grade"] == "helpful"


def test_caches_built_caller_across_calls(evaluator):
    """Built caller is cached on the evaluator so factory is only called once."""
    with patch(
        "utils.llm_caller_factory.build_azure_openai_llm_caller",
        return_value=_stub_caller,
    ) as builder:
        evaluator.grade_session("sess-a", transcript="x", outcome_signal=0.5)
        evaluator.record_load("sess-b", "skill.alpha")
        evaluator.grade_session("sess-b", transcript="y", outcome_signal=0.5)

    assert builder.call_count == 1, "factory should be called exactly once"


def test_factory_returning_none_falls_back_to_heuristic(evaluator):
    """If factory returns None (no Azure config), evaluator must not crash and uses heuristic."""
    with patch(
        "utils.llm_caller_factory.build_azure_openai_llm_caller",
        return_value=None,
    ):
        grades = evaluator.grade_session("sess-a", transcript="x", outcome_signal=0.8)

    assert len(grades) == 1
    assert grades[0]["skill_name"] == "skill.alpha"
    # Heuristic grader marks source != "llm"
    assert grades[0].get("source") != "llm"


def test_factory_raising_exception_falls_back_to_heuristic(evaluator):
    """If factory raises, evaluator should swallow and fall back; sentinel prevents retry."""
    with patch(
        "utils.llm_caller_factory.build_azure_openai_llm_caller",
        side_effect=RuntimeError("boom"),
    ) as builder:
        grades1 = evaluator.grade_session("sess-a", transcript="x", outcome_signal=0.0)
        evaluator.record_load("sess-b", "skill.alpha")
        grades2 = evaluator.grade_session("sess-b", transcript="y", outcome_signal=0.0)

    assert len(grades1) == 1 and len(grades2) == 1
    # Sentinel: factory called once, second call short-circuits to heuristic
    assert builder.call_count == 1


def test_explicit_llm_caller_bypasses_factory(evaluator):
    """When caller passes llm_caller explicitly, factory is never invoked."""
    with patch(
        "utils.llm_caller_factory.build_azure_openai_llm_caller",
    ) as builder:
        grades = evaluator.grade_session(
            "sess-a",
            transcript="x",
            outcome_signal=0.5,
            llm_caller=_stub_caller,
        )

    builder.assert_not_called()
    assert len(grades) == 1


def test_heuristic_mode_does_not_call_factory(evaluator, monkeypatch):
    """SKILL_EVAL_GRADE_MODE=heuristic should skip the factory entirely."""
    monkeypatch.setenv("SKILL_EVAL_GRADE_MODE", "heuristic")
    with patch(
        "utils.llm_caller_factory.build_azure_openai_llm_caller",
    ) as builder:
        grades = evaluator.grade_session("sess-a", transcript="x", outcome_signal=0.0)

    builder.assert_not_called()
    assert len(grades) == 1
