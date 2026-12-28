"""Unit tests for utils/llm_caller_factory.py + the get_skill_factory wiring."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

BACKEND = Path(__file__).resolve().parents[2]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


# ----------------------------------------------------------------------
# build_azure_openai_llm_caller
# ----------------------------------------------------------------------

def _patch_config(endpoint: str, deployment: str):
    """Helper: patch core.config attributes regardless of import order."""
    import core.config as _config
    return [
        patch.object(_config, "AZURE_OPENAI_ENDPOINT", endpoint, create=True),
        patch.object(_config, "AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME", deployment, create=True),
    ]


def test_returns_none_when_config_missing(monkeypatch):
    from utils import llm_caller_factory
    patches = _patch_config("", "")
    for p in patches: p.start()
    try:
        result = llm_caller_factory.build_azure_openai_llm_caller()
    finally:
        for p in patches: p.stop()
    assert result is None


def test_returns_callable_when_config_present(monkeypatch):
    from utils import llm_caller_factory

    fake_client = MagicMock()
    fake_client.chat.completions.create.return_value = MagicMock(
        choices=[MagicMock(message=MagicMock(content="hello world"))]
    )

    patches = _patch_config("https://x.openai.azure.com", "gpt-4o")
    for p in patches: p.start()
    try:
        with patch("utils.cached_clients.get_azure_credential", return_value=MagicMock()), \
             patch("openai.OpenAI", return_value=fake_client), \
             patch("azure.identity.get_bearer_token_provider", return_value=lambda: "token"):
            caller = llm_caller_factory.build_azure_openai_llm_caller()
        assert callable(caller)
        out = caller("hi")
        assert out == "hello world"
        fake_client.chat.completions.create.assert_called_once()
        assert fake_client.chat.completions.create.call_args.kwargs["temperature"] == 0.3
    finally:
        for p in patches: p.stop()


@pytest.mark.parametrize("finish", ["length", "content_filter"])
def test_incomplete_skill_authoring_never_persists(monkeypatch, tmp_path, finish):
    from services import skill_store
    from services.owner_context import owner_context
    from services.skill_factory import SkillFactory
    from utils import llm_caller_factory

    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("SKILLS_BACKEND", "sqlite")
    store = skill_store.SQLiteSkillStore(tmp_path / "authoring.db")
    monkeypatch.setattr(skill_store, "_store", store)
    client = MagicMock()
    choice = MagicMock(finish_reason=finish, message=MagicMock(content="# Plausible but incomplete"))
    client.chat.completions.create.return_value.choices = [choice]
    endpoint, deployment = _patch_config("https://fake.invalid", "gpt-4o")
    with (
        endpoint, deployment,
        patch("utils.cached_clients.get_azure_credential"),
        patch("openai.OpenAI", return_value=client),
        patch("azure.identity.get_bearer_token_provider"),
    ):
        caller = llm_caller_factory.build_azure_openai_llm_caller()
    assert caller is not None
    factory = SkillFactory(llm_caller=caller)
    with owner_context("author", "alpha"), patch.object(store, "propose", wraps=store.propose) as save:
        created = factory.propose_skill(skill_name="review-costs", category="cost", description="Review costs",
                                        workflow_steps=["Query"], examples=[], tags=[])
        updated = factory.propose_skill_update(skill_name="kql-authoring", change="Clarify steps", reason="Correction")
        assert client.chat.completions.create.call_count == 2
        assert not created["success"] and not updated["success"]
        save.assert_not_called()
        assert not store.list_by_status("proposed") and not store.list_by_status("active")


@pytest.fixture
def authoring_model(monkeypatch, tmp_path):
    """The real skill factory on an empty store. The test decides how the model answers."""
    from services import skill_factory, skill_store
    from services.owner_context import owner_context

    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("SKILLS_BACKEND", "sqlite")
    monkeypatch.setattr(skill_store, "_store", skill_store.SQLiteSkillStore(tmp_path / "authoring.db"))
    skill_factory.reset_skill_factory()
    endpoint, deployment = _patch_config("https://fake.invalid", "gpt-6.1-sol")
    with (
        endpoint, deployment,
        patch("utils.cached_clients.get_azure_credential"),
        patch("openai.OpenAI") as client,
        patch("azure.identity.get_bearer_token_provider"),
        owner_context("author", "alpha"),
    ):
        yield client
    skill_factory.reset_skill_factory()


def _request():
    import httpx
    return httpx.Request("POST", "https://fake.invalid")


def test_every_packaged_skill_can_be_updated(authoring_model):
    from openai import APITimeoutError

    from services import skill_catalog, skill_store
    from user_functions.propose_skill import propose_skill_update

    def rewrite(**kwargs):
        body = kwargs["messages"][1]["content"].split("Current SKILL.md:\n", 1)[1].split("\n---\n", 1)[1]
        tokens = len(body) // 4 + 2000  # reasoning counts toward the limit
        if tokens / 50 > authoring_model.call_args.kwargs["timeout"]:
            raise APITimeoutError(request=_request())
        cut = tokens > kwargs["max_completion_tokens"]
        return MagicMock(choices=[MagicMock(finish_reason="length" if cut else "stop",
                                            message=MagicMock(content=body[:100] if cut else body))])

    authoring_model.return_value.chat.completions.create.side_effect = rewrite
    names = {skill.name for skill in skill_catalog.packaged_skills()}
    failures = {name: message for name in names
                if "proposed successfully" not in (message := propose_skill_update(name, "Clarify steps", "Correction"))}
    assert not failures
    assert {row["name"] for row in skill_store.get_skill_store().list_by_status("proposed")} == names


@pytest.mark.parametrize("outcome,message", [
    ("length", "The model's reply was cut off because it was too long."),
    ("content_filter", "The model stopped before finishing its reply."),
    ("timeout", "The model took too long to reply."),
    ("busy", "The model is busy. Try again in a minute."),
    ("other", "The model call failed."),
])
def test_failed_authoring_says_why_and_shows_as_failed(authoring_model, caplog, outcome, message):
    import httpx
    from openai import APITimeoutError, RateLimitError

    from services import skill_store
    from services.harness.sse import tool_result_error
    from user_functions.propose_skill import propose_skill_update

    create = authoring_model.return_value.chat.completions.create
    create.side_effect = {
        "timeout": APITimeoutError(request=_request()),
        "busy": RateLimitError("PRIVATE_CANARY", response=httpx.Response(429, request=_request()), body=None),
        "other": RuntimeError("PRIVATE_CANARY"),
    }.get(outcome)
    create.return_value.choices = [MagicMock(finish_reason=outcome, message=MagicMock(content="# Half a skill"))]
    result = propose_skill_update("kql-authoring", "Clarify steps", "Correction")
    assert result == f"Failed to propose skill: {message} No draft was saved."
    assert tool_result_error("propose_skill_update", result)
    assert "PRIVATE_CANARY" not in caplog.text
    create.assert_called_once()
    assert not skill_store.get_skill_store().list_by_status("proposed")


def test_caller_returns_empty_on_exception(monkeypatch):
    from utils import llm_caller_factory

    fake_client = MagicMock()
    fake_client.chat.completions.create.side_effect = RuntimeError("rate limit")

    patches = _patch_config("https://x.openai.azure.com", "gpt-4o")
    for p in patches: p.start()
    try:
        with patch("utils.cached_clients.get_azure_credential", return_value=MagicMock()), \
             patch("openai.OpenAI", return_value=fake_client), \
             patch("azure.identity.get_bearer_token_provider", return_value=lambda: "token"):
            caller = llm_caller_factory.build_azure_openai_llm_caller()
        assert callable(caller)
        out = caller("anything")
        assert out == ""
    finally:
        for p in patches: p.stop()


def test_review_single_attempt_disables_sdk_and_parameter_retries():
    from utils import llm_caller_factory

    endpoint, deployment = _patch_config("https://fake.invalid", "gpt-4o")
    with (
        endpoint, deployment,
        patch("utils.cached_clients.get_azure_credential"),
        patch("openai.OpenAI") as client,
        patch("azure.identity.get_bearer_token_provider"),
    ):
        create = client.return_value.chat.completions.create
        create.side_effect = TypeError("unsupported parameter")
        caller = llm_caller_factory.build_azure_openai_llm_caller(single_attempt=True)
        assert caller("review") == ""
        assert client.call_args.kwargs["max_retries"] == 0
        create.assert_called_once()
        assert "tools" not in create.call_args.kwargs


def test_caller_falls_back_to_max_tokens_on_typeerror(monkeypatch):
    from utils import llm_caller_factory

    call_count = {"n": 0}
    def fake_create(**kwargs):
        call_count["n"] += 1
        if "max_completion_tokens" in kwargs:
            raise TypeError("unexpected keyword argument 'max_completion_tokens'")
        return MagicMock(choices=[MagicMock(message=MagicMock(content="fallback ok"))])

    fake_client = MagicMock()
    fake_client.chat.completions.create.side_effect = fake_create

    patches = _patch_config("https://x.openai.azure.com", "gpt-4o")
    for p in patches: p.start()
    try:
        with patch("utils.cached_clients.get_azure_credential", return_value=MagicMock()), \
             patch("openai.OpenAI", return_value=fake_client), \
             patch("azure.identity.get_bearer_token_provider", return_value=lambda: "token"):
            caller = llm_caller_factory.build_azure_openai_llm_caller()
        out = caller("hi")
        assert out == "fallback ok"
        assert call_count["n"] == 2
    finally:
        for p in patches: p.stop()


@pytest.mark.parametrize("deployment", ["o3-mini", "gpt-5.6-luna", "gpt-6.1-sol", "gpt-6.1-terra", "gpt-6.2-astra", "GPT-6.2-SOL", "gpt-7-preview", "model-router", "auto", "custom-deployment"])
def test_reasoning_model_drops_temperature(monkeypatch, deployment):
    from utils import llm_caller_factory

    captured = {}
    def fake_create(**kwargs):
        captured.update(kwargs)
        return MagicMock(choices=[MagicMock(message=MagicMock(content="ok"))])

    fake_client = MagicMock()
    fake_client.chat.completions.create.side_effect = fake_create

    patches = _patch_config("https://x.openai.azure.com", deployment)
    for p in patches: p.start()
    try:
        with patch("utils.cached_clients.get_azure_credential", return_value=MagicMock()), \
             patch("openai.OpenAI", return_value=fake_client), \
             patch("azure.identity.get_bearer_token_provider", return_value=lambda: "token"):
            caller = llm_caller_factory.build_azure_openai_llm_caller()
        caller("hi")
        assert captured["model"] == deployment
        assert "temperature" not in captured
        assert "top_p" not in captured
        assert captured["max_completion_tokens"] == 1500
    finally:
        for p in patches: p.stop()


# ----------------------------------------------------------------------
# get_skill_factory wiring
# ----------------------------------------------------------------------

@pytest.fixture
def skill_factory_owner_context():
    from services.owner_context import owner_context

    with owner_context("owner-a", "tenant-a"):
        yield


def test_get_skill_factory_rejects_absent_identity():
    from services.owner_context import owner_context
    from services.skill_factory import get_skill_factory

    with owner_context("", None), pytest.raises(
        PermissionError, match="Authenticated owner and tenant are required"
    ):
        get_skill_factory()


def test_workflow_patterns_are_owner_scoped_and_do_not_retain_arguments():
    from services import owner_context, skill_factory

    skill_factory.reset_skill_factory()
    with owner_context.owner_context("alice", "tenant"):
        owner_context.set_current_auth_source("entra")
        factory = skill_factory.get_skill_factory(llm_caller=lambda _: "body")
        for session in ("first", "second"):
            for name in ("fetch_cost", "analyze_usage", "summarize"):
                factory.record_tool_call(name, {"private": "synthetic-private"}, session_id=session)
        assert factory.should_propose()
        proposal = factory.generate_proposal()
        assert proposal and proposal.pattern.occurrences == 2
        assert "synthetic-private" not in repr(factory.tracker.events)
        for owner, tenant in (("other", "tenant"), ("alice", "other")):
            with owner_context.owner_context(owner, tenant):
                owner_context.set_current_auth_source("entra")
                other = skill_factory.get_skill_factory(llm_caller=lambda _: "body")
                assert other is not factory and not other.should_propose()
        factory.clear_session()
        assert not factory.should_propose()
    skill_factory.reset_skill_factory()


def test_workflow_thresholds_and_event_bound(monkeypatch):
    from services import skill_factory

    monkeypatch.setattr(skill_factory, "_MAX_TRACKER_EVENTS", 6)
    monkeypatch.setenv("SKILL_FACTORY_MIN_STEPS", "2")
    monkeypatch.setenv("SKILL_FACTORY_MIN_OCCURRENCES", "2")
    factory = skill_factory.SkillFactory()
    for session in ("one", "two"):
        factory.record_tool_call("first", {}, session_id=session)
        factory.record_tool_call("second", {}, session_id=session)
    assert factory.should_propose()
    for name in ("third", "fourth", "fifth"):
        factory.record_tool_call(name, {}, session_id="three")
    assert len(factory.tracker.events) == 6 and not factory.should_propose()


def test_failed_workflow_is_excluded_without_affecting_other_session():
    from services.skill_factory import SkillFactory

    factory = SkillFactory()
    for tool in ("query", "analyze", "report"):
        for session in ("first", "second"):
            factory.record_tool_call(tool, {}, session_id=session)
    assert factory.should_propose()
    factory.record_error("tool_failure", "private detail", session_id="first")
    assert not factory.should_propose()
    assert factory.detector.detected_patterns["query_analyze_report"].occurrences == 1
    assert "private detail" not in repr(factory.tracker.events)


def test_uncertain_workflow_save_remains_queued_and_visible(monkeypatch):
    from services.skill_factory import SkillFactory

    factory = SkillFactory()
    factory.detector.min_occurrences = 1
    for tool in ("query", "analyze", "report"):
        factory.record_tool_call(tool, {}, session_id="first")
    proposal = factory.generate_proposal()
    monkeypatch.setattr(factory.smart_generator, "generate_proposed_skill", lambda **kwargs: {
        "success": False, "outcome": "unknown", "error": "check draft",
    })
    assert factory.save_skill_smart(proposal=proposal)["outcome"] == "unknown"
    assert factory.get_status()["workflow_status"] == "unknown"
    assert factory.get_status()["proposals_queued"] == 1


def test_auto_author_continues_after_one_pattern_fails(monkeypatch):
    from services.skill_factory import SkillFactory, WorkflowPattern

    factory = SkillFactory()
    patterns = [WorkflowPattern(name, name, "cost", "description", ["step"])
                for name in ("first", "second")]
    monkeypatch.setattr(factory, "_patterns", lambda: patterns)
    monkeypatch.setattr(factory, "_skill_already_exists", lambda *args: False)
    save = MagicMock(side_effect=[RuntimeError("private detail"),
                                 {"success": True, "skill_name": "second"}])
    monkeypatch.setattr(factory, "save_skill_smart", save)
    summary = factory.auto_author_proposals()
    assert summary["authored"] == [{"success": True, "skill_name": "second"}]
    assert summary["errors"] == [{"skill_name": "first", "error": "Skill authoring failed",
                                  "outcome": "unavailable"}]
    assert factory.get_status()["workflow_status"] == "error"


def test_auto_author_unknown_outcome_is_not_erased_by_later_success(monkeypatch):
    from services.skill_factory import SkillFactory, WorkflowPattern

    factory = SkillFactory()
    patterns = [WorkflowPattern(name, name, "cost", "description", ["step"])
                for name in ("first", "second")]
    monkeypatch.setattr(factory, "_patterns", lambda: patterns)
    monkeypatch.setattr(factory, "_skill_already_exists", lambda *args: False)
    monkeypatch.setattr(factory.smart_generator, "generate_proposed_skill",
                        MagicMock(side_effect=[{"success": False, "outcome": "unknown"},
                                               {"success": True, "skill_name": "second"}]))
    summary = factory.auto_author_proposals()
    assert summary["errors"][0]["outcome"] == "unknown"
    assert len(summary["authored"]) == 1
    assert factory.get_status()["workflow_status"] == "unknown"


def test_auto_author_reports_ambiguous_store_outcome(monkeypatch):
    from services.skill_factory import SkillFactory, WorkflowPattern
    from services.skill_store import SkillOutcomeUnknown

    factory = SkillFactory()
    pattern = WorkflowPattern("one", "one", "cost", "description", ["step"])
    monkeypatch.setattr(factory, "_patterns", lambda: [pattern])
    monkeypatch.setattr(factory, "_skill_already_exists", lambda *args: False)
    monkeypatch.setattr(factory.smart_generator, "generate_proposed_skill",
                        MagicMock(side_effect=SkillOutcomeUnknown()))
    result = factory.auto_author_proposals()
    assert result["errors"][0]["outcome"] == "unknown"
    assert factory.get_status()["workflow_status"] == "unknown"


def test_rewrite_selection_is_owner_scoped_and_bounded(monkeypatch):
    from services import owner_context, skill_eval, skill_store
    from services.skill_factory import SkillFactory

    active = [
        {"name": "other", "category": "cost", "owner": "bob"},
        {"name": "drafted", "category": "cost", "owner": "alice"},
        {"name": "owned", "category": "cost", "owner": "alice"},
        {"name": "later", "category": "cost", "owner": "alice"},
    ]
    store = MagicMock()
    store.list_by_status.return_value = active
    scores = [MagicMock(skill_name=name, status="underperforming", total_graded=3)
              for name in ("builtin", "other", "drafted", "owned", "later")]
    scores.append(MagicMock(skill_name="few", status="underperforming", total_graded=1))
    evaluator = MagicMock()
    evaluator.get_personal_scoreboard.return_value = scores
    monkeypatch.setattr(skill_store, "get_skill_store", lambda: store)
    monkeypatch.setattr(skill_eval, "get_skill_evaluator", lambda: evaluator)
    factory = SkillFactory()
    monkeypatch.setattr(factory, "list_proposed_skills", lambda: [{"skill_name": "drafted"}])
    rewrite = MagicMock(return_value={"success": True, "private_draft": True})
    monkeypatch.setattr(factory.smart_generator, "rewrite_underperforming_skill", rewrite)

    with owner_context.owner_context("alice", "tenant"):
        result = factory.rewrite_underperforming_skills(max_rewrites=1, min_grades=2)

    assert result["considered"] == 5
    assert [item["skill_name"] for item in result["skipped"]] == ["builtin", "other", "drafted"]
    assert result["rewritten"] == [{"success": True, "private_draft": True}]
    assert rewrite.call_count == 1
    assert rewrite.call_args.kwargs["skill_name"] == "owned"
    evaluator.get_personal_scoreboard.assert_called_once_with(include_untested=False, strict=True)


def test_rewrite_does_not_hide_unavailable_evaluations(monkeypatch):
    from services import skill_eval, skill_store
    from services.skill_factory import SkillFactory

    store = MagicMock()
    store.list_by_status.return_value = []
    evaluator = MagicMock()
    evaluator.get_personal_scoreboard.side_effect = RuntimeError("evaluation unavailable")
    monkeypatch.setattr(skill_store, "get_skill_store", lambda: store)
    monkeypatch.setattr(skill_eval, "get_skill_evaluator", lambda: evaluator)
    with pytest.raises(RuntimeError, match="evaluation unavailable"):
        SkillFactory().rewrite_underperforming_skills()


def test_rewrite_limits_failed_attempts_and_reports_unknown(monkeypatch):
    from services import owner_context, skill_eval, skill_store
    from services.skill_factory import SkillFactory

    names = [f"skill-{index}" for index in range(6)]
    store = MagicMock()
    store.list_by_status.return_value = [{"name": name, "category": "cost", "owner": "alice"} for name in names]
    evaluator = MagicMock()
    evaluator.get_personal_scoreboard.return_value = [
        MagicMock(skill_name=name, status="underperforming", total_graded=3) for name in names
    ]
    monkeypatch.setattr(skill_store, "get_skill_store", lambda: store)
    monkeypatch.setattr(skill_eval, "get_skill_evaluator", lambda: evaluator)
    factory = SkillFactory()
    monkeypatch.setattr(factory, "list_proposed_skills", lambda: [])
    rewrite = MagicMock(side_effect=[skill_store.SkillOutcomeUnknown(), RuntimeError("private detail")])
    monkeypatch.setattr(factory.smart_generator, "rewrite_underperforming_skill", rewrite)
    with owner_context.owner_context("alice", "tenant"):
        result = factory.rewrite_underperforming_skills(max_rewrites=2)
    assert rewrite.call_count == 2
    assert [error["outcome"] for error in result["errors"]] == ["unknown", "unavailable"]
    assert "private detail" not in repr(result)


@pytest.mark.parametrize(("owner", "source"), [
    ("password-user", "password"),
    ("local-demo-user", "demo"),
])
def test_get_skill_factory_accepts_bound_tenantless_identity(monkeypatch, owner, source):
    from services.owner_context import owner_context, set_current_auth_source
    from services.skill_factory import get_skill_factory

    monkeypatch.setenv("SKILLS_BACKEND", "sqlite")
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.delenv("APP_ENV", raising=False)
    with owner_context(owner, None):
        set_current_auth_source(source)
        assert get_skill_factory(llm_caller=lambda _: "") is not None


@pytest.mark.usefixtures("skill_factory_owner_context")
def test_get_skill_factory_uses_explicit_llm_caller():
    import services.skill_factory as sf
    sf.reset_skill_factory()
    fake_caller = MagicMock(return_value="from-mock")
    factory = sf.get_skill_factory(llm_caller=fake_caller)
    assert factory.smart_generator.llm_caller is fake_caller
    sf.reset_skill_factory()


@pytest.mark.usefixtures("skill_factory_owner_context")
def test_get_skill_factory_default_falls_back_to_none_when_no_config(monkeypatch):
    """When AZURE_OPENAI_ENDPOINT isn't set, default wiring resolves to None
    and the factory initializes without an authoring caller."""
    import services.skill_factory as sf
    sf.reset_skill_factory()
    # Force build_azure_openai_llm_caller to return None (simulate missing config)
    with patch("utils.llm_caller_factory.build_azure_openai_llm_caller", return_value=None):
        factory = sf.get_skill_factory()
    assert factory.smart_generator.llm_caller is None
    sf.reset_skill_factory()


@pytest.mark.usefixtures("skill_factory_owner_context")
def test_get_skill_factory_default_uses_built_caller():
    """When build_azure_openai_llm_caller returns a callable, it gets wired through."""
    import services.skill_factory as sf
    sf.reset_skill_factory()
    fake_caller = MagicMock(return_value="real-output")
    with patch("utils.llm_caller_factory.build_azure_openai_llm_caller", return_value=fake_caller):
        factory = sf.get_skill_factory()
    assert factory.smart_generator.llm_caller is fake_caller
    sf.reset_skill_factory()


@pytest.mark.usefixtures("skill_factory_owner_context")
def test_get_skill_factory_swallows_default_build_exception(monkeypatch):
    """If default llm_caller construction raises, factory still initializes with None caller."""
    import services.skill_factory as sf
    sf.reset_skill_factory()
    with patch(
        "utils.llm_caller_factory.build_azure_openai_llm_caller",
        side_effect=RuntimeError("azure-identity broken"),
    ):
        factory = sf.get_skill_factory()
    assert factory.smart_generator.llm_caller is None
    sf.reset_skill_factory()
