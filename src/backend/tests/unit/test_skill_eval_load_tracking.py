"""Behavioural regression tests for skill-eval load tracking (issues #86 / #87).

The original bug had two independent halves, and PR #87 only fixed the first:

1. ``agent_runner`` matched a tool named ``skill_view``. The real SkillsProvider
   tool is ``load_skill``.
2. Arguments were read off the ``function_result`` content, which only carries
   ``call_id`` and ``result``. Arguments ride on ``function_call``, so
   ``tool_args`` was always ``{}`` and the skill name was always ``None`` —
   meaning ``record_load`` still never fired after fix 1.

The test that shipped with PR #87 greps agent_runner.py source, so it passed
while half 2 kept the leaderboard empty. These tests exercise the real logic.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from services.agent_runner import (
    _merge_tool_arguments,
    _parse_tool_arguments,
    skill_name_from_tool_call,
)


# ---------------------------------------------------------------------------
# Half 2: argument plumbing
# ---------------------------------------------------------------------------


def test_parses_json_string_arguments():
    """Agent Framework delivers function_call arguments as a JSON string."""
    assert _parse_tool_arguments('{"skill_name": "kql-authoring"}') == {"skill_name": "kql-authoring"}


def test_passes_through_dict_arguments():
    assert _parse_tool_arguments({"skill_name": "finops-kpis"}) == {"skill_name": "finops-kpis"}


@pytest.mark.parametrize("raw", [None, "", "   ", "not json", "[1, 2]", '"a string"', 42])
def test_unusable_arguments_degrade_to_empty_dict(raw):
    """Never raise into the agent loop; an unparsable payload yields no skill."""
    assert _parse_tool_arguments(raw) == {}


# ---------------------------------------------------------------------------
# Half 1: tool-name matching
# ---------------------------------------------------------------------------


def test_load_skill_yields_skill_name():
    assert skill_name_from_tool_call("load_skill", {"skill_name": "pareto-analysis"}) == "pareto-analysis"


def test_skill_view_is_not_the_real_tool():
    """Guards the original bug: 'skill_view' does not exist in agent_framework."""
    assert skill_name_from_tool_call("skill_view", {"skill_name": "pareto-analysis"}) is None


@pytest.mark.parametrize("tool_name", ["read_skill_resource", "search_adx", "tool", ""])
def test_other_tools_record_nothing(tool_name):
    assert skill_name_from_tool_call(tool_name, {"skill_name": "pareto-analysis"}) is None


def test_empty_arguments_record_nothing():
    """The exact shape PR #87 still produced: right tool, empty args."""
    assert skill_name_from_tool_call("load_skill", {}) is None


def test_skill_name_is_coerced_to_str():
    assert skill_name_from_tool_call("load_skill", {"skill_name": 123}) == "123"


# ---------------------------------------------------------------------------
# End to end: the two halves composed, as the stream loop composes them
# ---------------------------------------------------------------------------


def test_function_call_arguments_survive_to_record_load():
    """Simulate the stream: args arrive on function_call, keyed by call_id, and
    are looked up when the matching function_result lands."""
    active_args: dict[str, dict] = {}

    active_args["call-1"] = _parse_tool_arguments('{"skill_name": "azure-waste-compute"}')
    tool_args = active_args.pop("call-1", {})

    assert skill_name_from_tool_call("load_skill", tool_args) == "azure-waste-compute"
    assert active_args == {}


def test_reading_arguments_off_the_result_records_nothing():
    """Regression: this is precisely what main still does."""

    class FunctionResult:
        call_id = "call-1"
        result = "…skill body…"

    tool_args = _parse_tool_arguments(getattr(FunctionResult(), "arguments", None))
    assert skill_name_from_tool_call("load_skill", tool_args) is None


# ---------------------------------------------------------------------------
# Streamed argument fragments
# ---------------------------------------------------------------------------


def test_streamed_argument_fragments_are_concatenated():
    acc = None
    for fragment in ['{"skill', '_name": "kql-', 'authoring"}']:
        acc = _merge_tool_arguments(acc, fragment)
    assert skill_name_from_tool_call("load_skill", _parse_tool_arguments(acc)) == "kql-authoring"


def test_first_fragment_alone_is_not_enough():
    """Reproduces the observed production failure: partial JSON parses to {}."""
    first_only = _merge_tool_arguments(None, '{"skill')
    assert _parse_tool_arguments(first_only) == {}
    assert skill_name_from_tool_call("load_skill", _parse_tool_arguments(first_only)) is None


def test_empty_leading_fragment_is_ignored():
    acc = _merge_tool_arguments(None, "")
    acc = _merge_tool_arguments(acc, '{"skill_name": "finops-kpis"}')
    assert skill_name_from_tool_call("load_skill", _parse_tool_arguments(acc)) == "finops-kpis"


def test_mapping_fragments_merge():
    acc = _merge_tool_arguments(None, {"skill_name": "pareto-analysis"})
    acc = _merge_tool_arguments(acc, {"extra": 1})
    assert skill_name_from_tool_call("load_skill", _parse_tool_arguments(acc)) == "pareto-analysis"


def test_none_fragments_never_clobber_accumulated_arguments():
    acc = _merge_tool_arguments(None, '{"skill_name": "finops-kpis"}')
    acc = _merge_tool_arguments(acc, None)
    assert skill_name_from_tool_call("load_skill", _parse_tool_arguments(acc)) == "finops-kpis"


def test_full_streaming_sequence_end_to_end():
    """The whole loop: fragmented call deltas, then a result carrying no args."""
    active_args: dict[str, object] = {}
    call_id = "call-7"

    for fragment in ["", '{"skill_', 'name": "azure-waste-', 'compute"}']:
        active_args[call_id] = _merge_tool_arguments(active_args.get(call_id), fragment)

    tool_args = _parse_tool_arguments(active_args.pop(call_id, None))

    assert skill_name_from_tool_call("load_skill", tool_args) == "azure-waste-compute"
    assert active_args == {}