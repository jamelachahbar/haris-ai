import sqlite3

import pytest
import yaml

from core.persistence_policy import PersistenceUnavailableError
from services import skill_catalog, skill_store
from services.harness.prompts import get_skills_provider
from services.owner_context import owner_context
from services.skill_factory import SkillFactory
from services.smart_skill_generator import SmartSkillGenerator, save_generated_draft
from user_functions.propose_skill import propose_new_skill, propose_skill_update


@pytest.fixture(autouse=True)
def local_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("SKILLS_BACKEND", "sqlite")
    monkeypatch.setenv("SKILL_EVAL_DB", str(tmp_path / "skills.db"))
    monkeypatch.setattr(skill_store, "_store", None)
    monkeypatch.setattr(skill_catalog, "_snapshots", {})
    with owner_context("test-owner", None):
        yield skill_store.get_skill_store()


@pytest.mark.parametrize(
    "description,tags",
    [
        ('Review "quoted" costs: \\ paths', ["cost", "analysis"]),
        ("First line\nstatus: active\n---\n# injected", ["a, b", "[brackets]", "# comment"]),
        ("true", ["true", "null", "123", "tag: value", "", "unicode-\u00e9"]),
    ],
)
def test_proposal_tool_round_trips_frontmatter_without_activating(
    tmp_path, monkeypatch, description, tags
):
    factory = SkillFactory(llm_caller=lambda prompt: "# Body")
    monkeypatch.setattr("services.skill_factory.get_skill_factory", lambda: factory)

    message = propose_new_skill("Cost Check", "cost-analysis", description, "Query costs", "Example", "|".join(tags))

    assert "proposed successfully" in message
    preview, = factory.list_proposed_skills()
    content = preview["content"]
    assert preview["size_bytes"] == len(content.encode())
    assert not skill_store.get_skill_store().list_by_status("active")
    frontmatter = content.split("\n---\n", 1)[0].removeprefix("---\n")
    metadata = yaml.safe_load(frontmatter)
    assert metadata["description"] == description
    assert metadata["tags"] == [tag for tag in tags if tag]
    assert metadata["status"] == "proposed"
    assert not (tmp_path / "cost-analysis" / "cost-check" / "SKILL.md").exists()


def _propose(store):
    draft = store.propose(name="example", category="cost", reason="Test",
                          content="---\nname: example\ndescription: Review costs\n---\n# Body")
    return dict(name="example", category="cost", proposal_id=draft["id"], etag=draft["etag"])


def test_manual_update_uses_original_base_and_never_activates(local_environment, monkeypatch):
    store = local_environment
    store.promote(**_propose(store))
    live, = store.list_by_status("active")
    prompts = []
    factory = SkillFactory(llm_caller=lambda prompt: prompts.append(prompt) or "# Corrected")
    monkeypatch.setattr("services.skill_factory.get_skill_factory", lambda: factory)
    message = propose_skill_update("example", "Use actual costs", "Wrong cost basis")
    assert "human approval" in message and len(prompts) == 1
    assert all(value in prompts[0] for value in (live["content"], "Use actual costs", "Wrong cost basis"))
    preview, = factory.list_proposed_skills()
    assert preview["reason"] == "Wrong cost basis" and preview["base_content"] == live["content"]
    assert "+# Corrected" in preview["diff"] and preview["action"] == "update"
    assert store.list_by_status("active") == [live]
    assert "Corrected" not in get_skills_provider()._load_skill("example")


def test_match_by_description_or_name_suggests_update_without_authoring(local_environment, monkeypatch):
    local_environment.promote(**_propose(local_environment))
    factory = SkillFactory(llm_caller=lambda prompt: pytest.fail("unnecessary authoring"))
    monkeypatch.setattr("services.skill_factory.get_skill_factory", lambda: factory)
    builtin = get_skills_provider()._skills["kql-authoring"]
    for name, summary, expected in (("review-bills", "REVIEW costs.", "example"),
                                    ("example", "Different description", "example"),
                                    ("query-helper", builtin.description, builtin.name)):
        message = propose_new_skill(name, "cost", summary, "Query", "Example")
        assert "propose_skill_update" in message and expected in message
    assert not factory.list_proposed_skills()


def test_generated_draft_bypasses_authoring_but_not_review(local_environment):
    store = local_environment
    fields = dict(name="example", category="cost", description="Review costs", reason="Correction",
                  change="Corrected workflow")
    assert not save_generated_draft(action="approve", **fields)["success"]
    created = save_generated_draft(action="create", **fields)
    assert created["status"] == "proposed" and not store.list_by_status("active")
    shared = store.share(name="example", category="cost", proposal_id=created["proposal_id"],
                         etag=created["etag"], confirm_share=True)
    store.promote(name="example", category="cost", proposal_id=shared["id"], etag=shared["etag"])
    base = store.update_base("example")
    fields["change"] = "A second correction"
    assert not save_generated_draft(action="update", **fields)["success"]
    assert save_generated_draft(action="update", base=base, **fields)["status"] == "proposed"
    assert store.list_by_status("active")[0]["content"] == base["base_content"]


def test_base_cannot_move_during_authoring(local_environment, monkeypatch):
    store = local_environment
    store.promote(**_propose(store))

    def revise(prompt):
        with sqlite3.connect(store.db_path) as writer:
            writer.execute("UPDATE runtime_skills SET version=version+1")
        return "A stale correction"

    factory = SkillFactory(llm_caller=revise)
    monkeypatch.setattr("services.skill_factory.get_skill_factory", lambda: factory)
    assert "Failed" in propose_skill_update("example", "Correct usage", "Wrong data")
    assert not factory.list_proposed_skills()


def test_authoring_failure_and_sensitive_text_never_escape(local_environment, monkeypatch, caplog):
    local_environment.promote(**_propose(local_environment))
    secret = "api_key=private-test-value"
    calls = []

    def fail(prompt):
        calls.append(prompt)
        raise RuntimeError(secret)

    factory = SkillFactory(llm_caller=fail)
    monkeypatch.setattr("services.skill_factory.get_skill_factory", lambda: factory)
    assert secret not in propose_skill_update("example", secret, "Correction")
    assert secret not in propose_new_skill("new-skill", "cost", "New task", "Query", "", reason=secret)
    assert not calls
    assert secret not in propose_skill_update("example", "Change basis", "Correction")
    assert len(calls) == 1 and secret not in caplog.text
    factory.smart_generator.llm_caller = lambda prompt: secret
    assert secret not in propose_skill_update("example", "Change basis", "Correction")
    assert not factory.list_proposed_skills()


def test_proposal_tools_registered_without_mutations_or_evidence_access(local_environment, monkeypatch):
    import queue
    from services.harness import runner

    monkeypatch.setattr(runner, "get_mcp_tool_functions_cached", lambda: ([], []))
    tools = runner._build_tools_list(queue.Queue(), {})
    for tool in (propose_new_skill, propose_skill_update):
        assert tools.count(tool) == 1
        with pytest.raises(ValueError, match="evidence"):
            runner._create_agent([tool], evidence_only=True)
    names = {getattr(tool, "name", getattr(tool, "__name__", "")) for tool in tools}
    assert not names.intersection({"promote_skill", "reject_proposed_skill", "retire_skill", "save_generated_draft"})
    assert not local_environment.list_by_status("proposed")


@pytest.mark.parametrize("location", ["active", "proposed"])
def test_remove_only_reviewed_version(local_environment, location):
    store = local_environment
    review = _propose(store)
    if location == "active":
        store.promote(**review)
        live, = store.list_by_status("active")
        store.retire(name="example", category="cost", etag=live["etag"])
    else:
        store.reject(**review)
    assert not store.list_by_status("active") and not store.list_by_status("proposed")


@pytest.mark.parametrize("environment", ["production", "staging"])
@pytest.mark.parametrize("backend", ["sqlite", "cosmos"])
def test_strict_retirement_preserves_live_on_durable_failure(
    local_environment, monkeypatch, environment, backend
):
    store = local_environment
    store.promote(**_propose(store))
    live, = store.list_by_status("active")
    with monkeypatch.context() as patch:
        patch.setenv("SKILLS_BACKEND", backend)
        patch.setenv("ENVIRONMENT", environment)
        with pytest.raises(PersistenceUnavailableError):
            SmartSkillGenerator().retire_skill(skill_name="example", category="cost", etag=live["etag"])
    assert store.list_by_status("active") == [live]


def test_strict_proposal_failure_never_writes_local_files(tmp_path, monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    generator = SmartSkillGenerator(tmp_path, llm_caller=lambda prompt: "# Body")
    result = generator.generate_proposed_skill(
        skill_name="example", category="cost", description="Review costs",
        workflow_steps=["Query costs"], examples=[], tags=["cost"],
    )
    assert not result["success"]
    assert not list(tmp_path.rglob("SKILL.md"))


def test_direct_proposal_preserves_dangerous_tag_values_in_durable_content(tmp_path, local_environment):
    tags = ["", "a\nb", '"quoted"', "\\path", "---\nstatus: active", "null"]
    generator = SmartSkillGenerator(tmp_path, llm_caller=lambda prompt: "# Body")
    result = generator.generate_proposed_skill(
        skill_name="example", category="true", description="x\r\ny",
        workflow_steps=["Query costs"], examples=[], tags=tags,
    )
    assert result["success"]
    content = generator.list_proposed()[0]["content"]
    assert local_environment.list_by_status("proposed")[0]["content"] == content
    metadata = yaml.safe_load(content.split("\n---\n", 1)[0].removeprefix("---\n"))
    assert metadata["category"] == "true"
    assert metadata["description"] == "x\r\ny"
    assert metadata["tags"] == tags
    assert metadata["status"] == "proposed"
    assert not (tmp_path / "true" / "example" / "SKILL.md").exists()


def test_strict_promotion_failure_keeps_proposal_inactive(tmp_path, monkeypatch, local_environment):
    review = _propose(local_environment)
    with monkeypatch.context() as patch:
        patch.setenv("ENVIRONMENT", "production")
        with pytest.raises(PersistenceUnavailableError):
            SmartSkillGenerator(tmp_path).promote_skill(skill_name="example", category="cost",
                proposal_id=review["proposal_id"], etag=review["etag"])
    assert local_environment.list_by_status("proposed")[0]["id"] == review["proposal_id"]
    assert not local_environment.list_by_status("active")
    assert not (tmp_path / "cost" / "example" / "SKILL.md").exists()


def test_generated_boundary_skill_is_discovered_only_after_promotion(tmp_path, monkeypatch):
    name = "a" * 64
    description = "d" * 1024
    generator = SmartSkillGenerator(tmp_path, llm_caller=lambda prompt: "# Body")

    result = generator.generate_proposed_skill(
        skill_name=name, category="cost", description=description,
        workflow_steps=["Query costs"], examples=[], tags=[],
    )

    assert result["success"]
    assert name not in get_skills_provider()._skills
    shared = generator.share_private_draft(skill_name=name, category="cost", proposal_id=result["proposal_id"],
                                           etag=result["etag"], confirm_share=True)
    assert generator.promote_skill(skill_name=name, category="cost", proposal_id=shared["proposal_id"],
                                   etag=shared["etag"])["success"]
    provider = get_skills_provider()
    assert provider._skills[name].description == description
    assert "# Body" in provider._load_skill(name)


@pytest.mark.parametrize(
    "name,description",
    [
        ("a" * 65, "Review costs"),
        ("!!!", "Review costs"),
        ("example", ""),
        ("example", "  \n "),
        ("example", "d" * 1025),
        ("example", "\\" * 1024),
    ],
)
def test_invalid_proposal_metadata_never_persists(tmp_path, monkeypatch, name, description):
    writes = []
    monkeypatch.setattr(skill_store.get_skill_store(), "propose", lambda **kwargs: writes.append(kwargs))
    catalog = tmp_path / "catalog"
    generator = SmartSkillGenerator(catalog, llm_caller=lambda prompt: "# Body")

    result = generator.generate_proposed_skill(
        skill_name=name, category="cost", description=description,
        workflow_steps=["Query costs"], examples=[], tags=[],
    )

    assert not result["success"]
    assert not writes
    assert not catalog.exists()


@pytest.mark.parametrize(
    "content",
    [
        "# No frontmatter",
        "---\nstatus: proposed\n---\n# Body\n",
        "---\nname: example\ndescription: [invalid\n---\n# Body\n",
        "---\nname: other\ndescription: Review costs\n---\n# Body\n",
        "---\nname: example\ndescription: ' '\n---\n# Body\n",
        "---\nname: example\ndescription: " + "d" * 1025 + "\n---\n# Body\n",
    ],
)
def test_promotion_rejects_invalid_frontmatter_before_writing(tmp_path, local_environment, content):
    store = local_environment
    _propose(store)
    with sqlite3.connect(store.db_path) as writer:
        writer.execute("UPDATE runtime_skills SET body=json_set(body, '$.content', ?), version=version+1", (content,))
    draft, = store.list_by_status("proposed")
    result = SmartSkillGenerator(tmp_path).promote_skill(skill_name="example", category="cost",
                proposal_id=draft["id"], etag=draft["etag"])
    assert not result["success"]
    assert store.list_by_status("proposed") == [draft] and draft["content"] == content
    assert not store.list_by_status("active")
    assert not (tmp_path / "cost" / "example" / "SKILL.md").exists()


def test_existing_active_skill_is_not_overwritten(tmp_path, monkeypatch, local_environment):
    review = _propose(local_environment)
    draft, = local_environment.list_by_status("proposed")
    builtin = skill_catalog.Skill(name="example", description="Builtin", content="built-in content")
    monkeypatch.setattr(skill_catalog, "packaged_skills", lambda: [builtin])
    generator = SmartSkillGenerator(tmp_path, llm_caller=lambda prompt: "# Body")

    result = generator.generate_proposed_skill(
        skill_name="example", category="cost", description="Review costs",
        workflow_steps=["Query costs"], examples=[], tags=[],
    )
    assert not result["success"]
    assert not generator.promote_skill(skill_name="example", category="cost",
        proposal_id=review["proposal_id"], etag=review["etag"])["success"]
    assert not local_environment.list_by_status("active")
    assert builtin.content == "built-in content"
    assert local_environment.list_by_status("proposed") == [draft]
