from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core import persistence_policy as policy
from core import persistence_readiness as readiness


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    import dotenv

    monkeypatch.setattr(dotenv, "load_dotenv", lambda *args, **kwargs: False)
    monkeypatch.setenv("ENVIRONMENT", "production")
    # run_once sets these directly; pre-register them for monkeypatch restoration.
    monkeypatch.setenv("HARIS_INDEPENDENT_FINOPS_ENABLED", "false")
    monkeypatch.setenv("HARIS_ACTIONS_EXECUTE", "false")
    monkeypatch.setenv("HARIS_EXECUTION_IDENTITY", "managed_identity")
    monkeypatch.delenv("APP_ENV", raising=False)
    for name in (
        "MEMORY_BACKEND",
        "SESSION_STORE_BACKEND",
        "MCP_STORE_BACKEND",
        "SKILLS_BACKEND",
        "COST_BACKEND",
        "SKILL_EVAL_BACKEND",
        "ACTIONS_BACKEND",
        "HARIS_JOB_RUNS_BACKEND",
        "HARIS_INSIGHTS_BACKEND",
        "PREFLIGHT_BACKEND",
    ):
        monkeypatch.delenv(name, raising=False)
    for name in (
        "ACTION_CENTER_MODE",
        "SAVINGS_LEDGER_MODE",
        "WEEKLY_INSIGHTS_MODE",
        "PREFLIGHT_MODE",
        "HARIS_SCHEDULER_ENABLED",
        "PREFLIGHT_VERIFY_ENABLED",
        "WEEKLY_INSIGHTS_GENERATION_ENABLED",
        "MEMORY_STORE_DISABLE",
    ):
        monkeypatch.setenv(name, "off")


@pytest.mark.parametrize("features", [False, True])
def test_startup_enabled_dependencies_only(monkeypatch, features):
    from services import cost_store, mcp_server_store, memory_store, session_store, skill_store
    from services.actions import store as actions
    from services.preflight_hub import store as preflight

    mocks = []
    for module, getter in [
        (memory_store, "get_memory_store"),
        (session_store, "get_session_recorder"),
        (mcp_server_store, "get_mcp_server_store"),
        (cost_store, "get_cost_store"),
        (skill_store, "get_skill_store"),
        (actions, "get_action_store"),
        (preflight, "get_preflight_store"),
    ]:
        mock = Mock()
        monkeypatch.setattr(module, getter, mock)
        mocks.append(mock)
    jobs = Mock()
    monkeypatch.setattr(readiness, "validate_job_persistence", jobs)
    if features:
        for name in ("ACTION_CENTER_MODE", "PREFLIGHT_MODE", "WEEKLY_INSIGHTS_MODE"):
            monkeypatch.setenv(name, "preview")
        monkeypatch.setenv("WEEKLY_INSIGHTS_GENERATION_ENABLED", "true")
    readiness.validate_app_persistence()
    for mock in mocks[:5]:
        mock.assert_called_once()
    for mock in [*mocks[5:], jobs]:
        assert mock.called is features


def test_disabled_memory_not_initialized(monkeypatch):
    from services import cost_store, mcp_server_store, memory_store, session_store, skill_store

    monkeypatch.setenv("MEMORY_STORE_DISABLE", "true")
    memory = Mock(side_effect=AssertionError("disabled memory"))
    monkeypatch.setattr(memory_store, "get_memory_store", memory)
    monkeypatch.setattr(session_store, "get_session_recorder", Mock())
    monkeypatch.setattr(mcp_server_store, "get_mcp_server_store", Mock())
    monkeypatch.setattr(cost_store, "get_cost_store", Mock())
    monkeypatch.setattr(skill_store, "get_skill_store", Mock())
    readiness.validate_app_persistence()
    memory.assert_not_called()


def test_worker_disabled_and_enabled_readiness_failure(monkeypatch):
    from services.scheduler import runner

    check = Mock(side_effect=policy.PersistenceUnavailableError("unavailable"))
    monkeypatch.setattr(runner, "validate_job_persistence", check)
    create = Mock(side_effect=AssertionError("worker created before readiness"))
    monkeypatch.setattr(runner.asyncio, "create_task", create)
    assert runner.start_job_worker() == []
    check.assert_not_called()
    monkeypatch.setenv("HARIS_SCHEDULER_ENABLED", "true")
    with pytest.raises(policy.PersistenceUnavailableError):
        runner.start_job_worker()
    create.assert_not_called()


@pytest.mark.asyncio
async def test_lifespan_failure_precedes_worker_and_serving(monkeypatch):
    import main
    from services.scheduler import runner

    monkeypatch.setattr(
        readiness,
        "validate_app_persistence",
        Mock(side_effect=policy.PersistenceUnavailableError("unavailable")),
    )
    worker = Mock(side_effect=AssertionError("worker started"))
    monkeypatch.setattr(runner, "start_job_worker", worker)
    with pytest.raises(policy.PersistenceUnavailableError):
        async with main.lifespan(main.app):
            pytest.fail("API served")
    assert main.app.state.persistence_ready is False
    worker.assert_not_called()


@pytest.mark.asyncio
async def test_health_requires_readiness():
    from fastapi import HTTPException

    from api.routes import health_check

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(persistence_ready=False)))
    with pytest.raises(HTTPException) as exc:
        await health_check(request)
    assert exc.value.status_code == 503
    request.app.state.persistence_ready = True
    assert (await health_check(request))["status"] == "healthy"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    ["weekly-digest", "daily-cost-collection", "daily-anomaly-scan", "weekly-vm-rightsizing"],
)
async def test_one_shot_rejects_injected_local_before_dispatch(monkeypatch, name):
    from services.scheduler import runner, weekly_digest

    dispatch = Mock(side_effect=AssertionError("job dispatched"))
    monkeypatch.setattr(runner, "dispatch_job", dispatch)
    with pytest.raises(policy.PersistenceUnavailableError):
        await weekly_digest.run_once(store=object(), job_name=name)
    dispatch.assert_not_called()


@pytest.mark.parametrize("operation", ["generate", "promote", "reject", "retire"])
def test_skill_failure_has_no_file_only_success(monkeypatch, tmp_path, operation):
    from services import skill_store
    from services.smart_skill_generator import SmartSkillGenerator

    store = Mock()
    store.exists.return_value = False
    store.matching_skill.return_value = None
    expected_method = "propose_private" if operation == "generate" else operation
    getattr(store, expected_method).side_effect = policy.PersistenceUnavailableError("storage failed")
    monkeypatch.setattr(skill_store, "get_skill_store", lambda: store)
    generator = SmartSkillGenerator(skills_catalog_dir=tmp_path, llm_caller=lambda prompt: "# Body")
    src = tmp_path / "_proposed" / "cat" / "skill" / "SKILL.md"
    if operation in {"promote", "reject", "retire"}:
        src.parent.mkdir(parents=True)
        src.write_text("---\nname: skill\ndescription: test\nstatus: proposed\n---\nbody")
        with pytest.raises(policy.PersistenceUnavailableError):
            if operation == "retire":
                generator.retire_skill(skill_name="skill", category="cat", etag="active")
            else:
                method = generator.promote_skill if operation == "promote" else generator.reject_proposed
                method(skill_name="skill", category="cat", proposal_id="draft", etag="reviewed")
        assert src.exists()
        assert not (tmp_path / "cat" / "skill" / "SKILL.md").exists()
    elif operation == "generate":
        result = generator.generate_proposed_skill(
            skill_name="skill",
            category="cat",
            description="test",
            workflow_steps=["step"],
            examples=[],
            tags=[],
        )
        assert not result["success"]
        assert not src.exists()
    getattr(store, expected_method).assert_called_once()


@pytest.mark.parametrize("partial", [True, False])
def test_dataset_failure_does_not_advertise_persistence(monkeypatch, partial):
    from services.cost_store import CosmosCostStore

    store = object.__new__(CosmosCostStore)
    store._container = Mock()
    monkeypatch.setattr(store, "_upsert_chunk", lambda *args: 0 if partial else 1)
    store._container.upsert_item.side_effect = RuntimeError("secret sentinel")
    with pytest.raises(policy.PersistenceUnavailableError) as exc:
        store.ingest([{"id": "row"}], dataset_id="dataset", manifest={})
    assert "secret sentinel" not in str(exc.value)
    if partial:
        store._container.upsert_item.assert_not_called()


def test_enabled_worker_checks_before_creating_task(monkeypatch):
    from services.scheduler import runner

    monkeypatch.setenv("HARIS_SCHEDULER_ENABLED", "true")
    check = Mock()
    monkeypatch.setattr(runner, "validate_job_persistence", check)
    task = object()

    def create(coroutine, **kwargs):
        check.assert_called_once()
        coroutine.close()
        return task

    monkeypatch.setattr(runner.asyncio, "create_task", create)
    assert runner.start_job_worker() == [task]


@pytest.mark.asyncio
@pytest.mark.parametrize("core", ["cost", "skill"])
async def test_unavailable_core_container_blocks_startup(monkeypatch, core):
    import main
    from fastapi import HTTPException
    from api.routes import health_check
    from services import cost_store, skill_store
    from services.scheduler import runner

    monkeypatch.setattr(policy, "_ready_containers", {})
    modules = {"cost": cost_store, "skill": skill_store}
    for name, module in modules.items():
        monkeypatch.setattr(module, "_store", None)
        fake = type("CosmosFake", (), {})()
        fake._container = Mock()
        fake.db_path = "cosmos://fake"
        if name == core:
            fake._container.read.side_effect = RuntimeError("secret sentinel missing container")
            unavailable = fake._container
        monkeypatch.setattr(module, f"Cosmos{name.title()}Store", Mock(return_value=fake))
        monkeypatch.setattr(
            module, "SQLiteSkillStore" if name == "skill" else "_NoOpCostStore",
            Mock(side_effect=AssertionError("local fallback"))
        )
    worker = Mock(side_effect=AssertionError("worker started before readiness"))
    background = Mock(side_effect=AssertionError("background started before readiness"))
    monkeypatch.setattr(runner, "start_job_worker", worker)
    monkeypatch.setattr(main.asyncio, "create_task", background)
    with pytest.raises(policy.PersistenceUnavailableError) as exc:
        async with main.lifespan(main.app):
            pytest.fail("API served without core persistence")
    assert "secret sentinel" not in str(exc.value)
    unavailable.read.assert_called_once_with(timeout=5, connection_timeout=5)
    assert main.app.state.persistence_ready is False
    with pytest.raises(HTTPException) as health:
        await health_check(SimpleNamespace(app=main.app))
    assert health.value.status_code == 503
    worker.assert_not_called()
    background.assert_not_called()
    assert id(unavailable) not in policy._ready_containers
