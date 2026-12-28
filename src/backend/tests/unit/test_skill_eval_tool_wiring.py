"""
Regression test for the skill-eval / skills-leaderboard load tracking wiring.

Bug (issue #86 — "skills leaderboard never worked"): agent_runner.py recorded
skill loads only when a tool named ``skill_view`` completed. But the actual
tool exposed by ``agent_framework.SkillsProvider`` is named ``load_skill``
(see ``agent_framework._skills.SkillsProvider._create_tools``), invoked with a
``skill_name`` argument. Since no tool named ``skill_view`` was ever called by
the agent, ``SkillEvaluator.record_load`` was never invoked, the
``skill_loads`` table stayed empty, and the ``/api/skill-eval/scoreboard``
endpoint (the "skills leaderboard") always returned an empty list.

This test guards against the wiring regressing to the wrong tool name.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from services import owner_context, skill_eval, tool_steps
from services.harness import runner, sse


@pytest.mark.parametrize("tool,source,session,expected", [
    ("load_skill", "entra", "chat", True),
    ("load_skill", "password", "chat", True),
    ("skill_view", "entra", "chat", False),
    ("load_skill", "job", "chat", False),
    ("load_skill", "demo", "chat", False),
    ("load_skill", None, "chat", False),
    ("load_skill", "entra", "job-digest", False),
])
def test_agent_runner_tracks_successful_load_once_under_original_scope(
    monkeypatch, tool, source, session, expected,
):
    queued, observed = [], []

    def record_load(session_id, name):
        observed.append((session_id, name, owner_context.current_owner_id(),
                         owner_context.current_tenant_id(), owner_context.current_auth_source()))

    monkeypatch.setattr(tool_steps._writers, "submit", queued.append)
    monkeypatch.setattr(skill_eval, "get_skill_evaluator", lambda: SimpleNamespace(record_load=record_load))
    tenant = None if source == "password" else "tenant"
    with owner_context.owner_context("alice", tenant):
        owner_context.set_current_auth_source(source)
        resolved = owner_context.current_tenant_id()
        turn = tool_steps.ToolTurn(session)
        tracker = sse.ToolActivityTracker([])
        for call_id in ("one", "two"):
            args = {"skill_name": "finops-kpis"}
            tracker.start(call_id, tool, args)
            result = SimpleNamespace(call_id=call_id, result="skill body")
            runner._completed_tool(turn, tracker, result, tool, args, True)
        runner._flush_turn(turn, None, True, True)
    assert not observed
    with owner_context.owner_context("other", "other"):
        for write in queued:
            write()
    assert observed == ([(session, "finops-kpis", "alice", resolved, source)] if expected else [])
