"""Production factory boundaries: all fakes, no Azure data-plane calls."""

import importlib
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core import persistence_policy as policy

FACTORIES = [
    (
        "services.memory_store",
        "get_memory_store",
        "MEMORY_BACKEND",
        "services.memory_store_cosmos",
        "CosmosMemoryStore",
        "SQLiteMemoryStore",
        "_store",
    ),
    (
        "services.session_store",
        "get_session_recorder",
        "SESSION_STORE_BACKEND",
        "services.session_store_cosmos",
        "CosmosSessionRecorder",
        "SqliteSessionRecorder",
        "_recorder",
    ),
    (
        "services.mcp_server_store",
        "get_mcp_server_store",
        "MCP_STORE_BACKEND",
        "services.mcp_server_store_cosmos",
        "CosmosMcpServerStore",
        "SqliteMcpServerStore",
        "_store",
    ),
    (
        "services.skill_store",
        "get_skill_store",
        "SKILLS_BACKEND",
        "services.skill_store",
        "CosmosSkillStore",
        "SQLiteSkillStore",
        "_store",
    ),
    (
        "services.cost_store",
        "get_cost_store",
        "COST_BACKEND",
        "services.cost_store",
        "CosmosCostStore",
        "_NoOpCostStore",
        "_store",
    ),
    (
        "services.actions.store",
        "get_action_store",
        "ACTIONS_BACKEND",
        "services.actions.store",
        "CosmosActionStore",
        "JsonActionStore",
        "_store",
    ),
    (
        "services.scheduler.run_store",
        "get_job_run_store",
        "HARIS_JOB_RUNS_BACKEND",
        "services.scheduler.run_store",
        "CosmosJobRunStore",
        "JsonJobRunStore",
        None,
    ),
    (
        "services.scheduler.insights",
        "get_insight_store",
        "HARIS_INSIGHTS_BACKEND",
        "services.scheduler.insights",
        "CosmosInsightStore",
        "JsonInsightStore",
        None,
    ),
    (
        "services.preflight_hub.store",
        "get_preflight_store",
        "PREFLIGHT_BACKEND",
        "services.preflight_hub.store",
        "CosmosPreflightStore",
        "JsonPreflightStore",
        "_store",
    ),
]


class CosmosFake:
    def __init__(self):
        self._container = Mock()
        self.db_path = "cosmos://fake"


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    import dotenv

    monkeypatch.setattr(dotenv, "load_dotenv", lambda *args, **kwargs: False)
    for name in (
        "ENVIRONMENT",
        "APP_ENV",
        *policy._HOST_MARKERS,
        "MEMORY_BACKEND",
        "SKILL_EVAL_BACKEND",
        "SKILL_EVAL_DISABLE",
        *(case[2] for case in FACTORIES),
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setattr(policy, "_ready_containers", {})
    yield
    for module_name, getter, *_ in FACTORIES:
        module = importlib.import_module(module_name)
        function = getattr(module, getter)
        if hasattr(function, "cache_clear"):
            function.cache_clear()


@pytest.fixture
def wire(monkeypatch):
    def setup(case, *, fail=False):
        module_name, getter, selector, cosmos_module, cosmos_class, local_class, cache = case
        module = importlib.import_module(module_name)
        cosmos = importlib.import_module(cosmos_module)
        function = getattr(module, getter)
        if cache:
            monkeypatch.setattr(module, cache, None)
        else:
            function.cache_clear()
        fake = CosmosFake()
        builder = Mock(
            side_effect=RuntimeError("secret sentinel") if fail else None, return_value=fake
        )
        monkeypatch.setattr(cosmos, cosmos_class, builder)
        local = Mock(side_effect=AssertionError("local constructor reached"))
        monkeypatch.setattr(module, local_class, local)
        return module, function, fake, builder, local

    return setup


@pytest.mark.parametrize("case", FACTORIES, ids=lambda c: c[2])
@pytest.mark.parametrize("backend", ["sqlite", "json", "file", "memory", "noop", "unknown", ""])
def test_rejects_local_before_any_constructor(monkeypatch, wire, case, backend):
    _, factory, _, cosmos, local = wire(case)
    monkeypatch.setenv(case[2], backend)
    with pytest.raises(policy.PersistenceUnavailableError):
        factory()
    cosmos.assert_not_called()
    local.assert_not_called()


@pytest.mark.parametrize("case", FACTORIES, ids=lambda c: c[2])
@pytest.mark.parametrize("backend", [None, "cosmos", "cosmosdb", "azure-cosmos"])
def test_cosmos_selected_and_metadata_checked_once(monkeypatch, wire, case, backend):
    _, factory, fake, cosmos, local = wire(case)
    if backend:
        monkeypatch.setenv(case[2], backend)
    assert factory() is fake
    assert factory() is fake
    cosmos.assert_called_once()
    fake._container.read.assert_called_once_with(timeout=5, connection_timeout=5)
    local.assert_not_called()


@pytest.mark.parametrize("case", FACTORIES, ids=lambda c: c[2])
def test_init_failure_never_falls_back(wire, case):
    _, factory, _, _, local = wire(case, fail=True)
    with pytest.raises(policy.PersistenceUnavailableError) as exc:
        factory()
    assert "secret sentinel" not in str(exc.value)
    local.assert_not_called()


@pytest.mark.parametrize("case", FACTORIES, ids=lambda c: c[2])
def test_unreachable_no_local_fallback(wire, case):
    _, factory, fake, _, local = wire(case)
    fake._container.read.side_effect = RuntimeError("secret sentinel")
    with pytest.raises(policy.PersistenceUnavailableError) as exc:
        factory()
    assert "secret sentinel" not in str(exc.value)
    local.assert_not_called()


@pytest.mark.parametrize("case", FACTORIES, ids=lambda c: c[2])
def test_development_cache_cannot_bypass_production(monkeypatch, wire, case):
    module, factory, _, _, _ = wire(case)
    if case[6]:
        monkeypatch.setattr(module, case[6], object())
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv(case[2], "file" if case[2].startswith("HARIS_") else "sqlite")
    if case[6]:
        assert factory() is getattr(module, case[6])
    monkeypatch.setenv("ENVIRONMENT", "production")
    with pytest.raises(policy.PersistenceUnavailableError):
        factory()


@pytest.mark.parametrize("case", FACTORIES, ids=lambda c: c[2])
def test_local_defaults_preserved_with_cloud_endpoint(monkeypatch, wire, case):
    module, factory, _, cosmos, _ = wire(case)
    monkeypatch.setenv("ENVIRONMENT", "local")
    monkeypatch.setenv("COSMOS_ENDPOINT", "https://fake.invalid")
    local = Mock(return_value=object())
    monkeypatch.setattr(module, case[5], local)
    if case[2] == "ACTIONS_BACKEND":
        factory()  # historical endpoint-based local default
        cosmos.assert_called_once()
    else:
        assert factory() is local.return_value
        local.assert_called_once()
        cosmos.assert_not_called()


@pytest.mark.parametrize("backend", ["sqlite", "file", "json", "memory", "unknown"])
def test_evaluation_selector_rejected(monkeypatch, backend):
    from services.skill_eval import SkillEvaluator

    monkeypatch.setenv("SKILL_EVAL_BACKEND", backend)
    with pytest.raises(policy.PersistenceUnavailableError):
        SkillEvaluator()


@pytest.mark.parametrize("disabled", [True, False])
def test_optional_evaluation_never_opens_sqlite(monkeypatch, disabled, tmp_path):
    from services import skill_eval as evaluation
    from services import skill_eval_store_cosmos as cosmos

    monkeypatch.setattr(
        evaluation.SkillEvaluator, "_default_db_path", Mock(side_effect=AssertionError("local path reached"))
    )
    builder = Mock(side_effect=RuntimeError("unavailable"))
    monkeypatch.setattr(cosmos, "CosmosSkillEvalStore", builder)
    if disabled:
        monkeypatch.setenv("SKILL_EVAL_DISABLE", "1")
    evaluator = evaluation.SkillEvaluator()
    evaluator.record_load("session", "skill")
    assert evaluator.get_loaded_skills("session") == []
    with pytest.raises(policy.PersistenceUnavailableError):
        evaluator.get_scoreboard()
    if disabled:
        builder.assert_not_called()
    with pytest.raises(policy.PersistenceUnavailableError):
        evaluation.SkillEvaluator(db_path=tmp_path / "db")


def test_injected_evidence_and_history_local_rejected(tmp_path):
    from services.scheduler.evidence_store import get_evidence_store
    from services.sqlite_history_provider import SQLiteHistoryProvider

    with pytest.raises(policy.PersistenceUnavailableError):
        get_evidence_store(SimpleNamespace(path=tmp_path / "runs.json"))
    with pytest.raises(policy.PersistenceUnavailableError):
        SQLiteHistoryProvider(db_path=tmp_path / "history.sqlite")
    with pytest.raises(policy.PersistenceUnavailableError):
        SQLiteHistoryProvider(recorder=object())


@pytest.mark.parametrize(
    "case",
    [case for case in FACTORIES if case[6] and case[2] != "ACTIONS_BACKEND"],
    ids=lambda c: c[2],
)
def test_local_cosmos_initialization_fallback_unchanged(monkeypatch, wire, case):
    module, factory, _, _, _ = wire(case, fail=True)
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv(case[2], "cosmos")
    local = Mock(return_value=object())
    monkeypatch.setattr(module, case[5], local)
    assert factory() is local.return_value
    local.assert_called_once()


@pytest.mark.parametrize("case", [case for case in FACTORIES if case[6]], ids=lambda c: c[2])
def test_cached_local_rejected_even_with_strict_cosmos_selector(monkeypatch, wire, case):
    module, factory, _, cosmos, local = wire(case)
    monkeypatch.setattr(module, case[6], object())
    with pytest.raises(policy.PersistenceUnavailableError):
        factory()
    cosmos.assert_not_called()
    local.assert_not_called()


@pytest.mark.parametrize("backend", [None, "cosmos", "cosmosdb", "azure-cosmos"])
def test_evaluation_cosmos_selection(monkeypatch, backend):
    from services import skill_eval as evaluation
    from services import skill_eval_store_cosmos as cosmos

    fake = CosmosFake()
    constructor = Mock(return_value=fake)
    monkeypatch.setattr(cosmos, "CosmosSkillEvalStore", constructor)
    if backend:
        monkeypatch.setenv("SKILL_EVAL_BACKEND", backend)
    evaluator = evaluation.SkillEvaluator()
    assert evaluator._store is fake
    fake._container.read.assert_called_once()


def test_action_checks_both_containers():
    store = CosmosFake()
    del store._container
    store._ledger_container = Mock()
    store._audit_container = Mock()
    assert policy.require_cosmos_store(store, "ACTIONS_BACKEND") is store
    store._ledger_container.read.assert_called_once()
    store._audit_container.read.assert_called_once()
