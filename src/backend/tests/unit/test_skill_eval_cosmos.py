"""Unit tests for Cosmos-backed skill-evaluation persistence."""

from __future__ import annotations

import pytest

from services.skill_eval_store_cosmos import CosmosSkillEvalStore


@pytest.fixture(autouse=True)
def evaluation_owner():
    from services.owner_context import owner_context

    with owner_context("owner-a", "tenant-a"):
        yield


class _Conflict(Exception):
    status_code = 409


class _NotFound(Exception):
    status_code = 404


class _FakeContainer:
    def __init__(self):
        self.items = {}
        self.partition_keys = []
        self.queries = []

    def create_item(self, *, body):
        key = (body["ownerId"], body["id"])
        if key in self.items:
            raise _Conflict()
        self.items[key] = {**body, "_etag": "version-1"}

    def read_item(self, *, item, partition_key):
        document = self.items.get((partition_key, item))
        if document is None:
            raise _NotFound()
        return dict(document)

    def replace_item(self, *, item, body, etag, match_condition):
        key = (body["ownerId"], item)
        assert self.items[key]["_etag"] == etag
        assert match_condition.name == "IfNotModified"
        self.items[key] = {**body, "_etag": etag + "-next"}

    def patch_item(self, *, item, partition_key, patch_operations, filter_predicate):
        doc = self.items[(partition_key, item)]
        doc["loaded_at"] = max(doc["loaded_at"], patch_operations[0]["value"])

    def query_items(self, *, query, parameters, partition_key):
        self.partition_keys.append(partition_key)
        self.queries.append((query, parameters, partition_key))
        params = {p["name"]: p["value"] for p in parameters}
        tenant = params.get("@tenant_id", params.get("@tenant"))
        assert tenant is not None and "c.tenantId" in query
        rows = [item.copy() for item in self.items.values()
                if item["ownerId"] == partition_key and item.get("tenantId") == tenant
                and item["type"] == params["@type"]]
        if "c.schemaVersion=2" in query:
            rows = [item for item in rows if item.get("schemaVersion") == 2]
        if "@session_id" in params:
            rows = [item for item in rows if item["session_id"] == params["@session_id"]]
        if "@skill_name" in params:
            rows = [item for item in rows if item["skill_name"] == params["@skill_name"]]
        if "ORDER BY c.graded_at DESC" in query:
            rows.sort(key=lambda item: item["graded_at"], reverse=True)
            rows = rows[:params["@limit"]]
        return rows


def _store(monkeypatch) -> tuple[CosmosSkillEvalStore, _FakeContainer]:
    store = CosmosSkillEvalStore.__new__(CosmosSkillEvalStore)
    container = _FakeContainer()
    store._container = container
    return store, container


def test_cosmos_loads_are_idempotent_and_owner_partitioned(monkeypatch):
    store, container = _store(monkeypatch)
    store.record_load("session-1", "skill-a")
    store.record_load("session-1", "skill-a")
    store.record_load("session-1", "skill-b")

    assert store.get_loaded_skills("session-1") == ["skill-a", "skill-b"]
    assert len(container.items) == 2
    assert container.partition_keys == ["owner-a"]


def test_cosmos_manual_grade_is_upserted_and_queryable(monkeypatch):
    store, _ = _store(monkeypatch)
    store.record_load("session-1", "skill-a")
    store.record_grade("session-1", "skill-a", "helpful", "Used correctly")
    store.record_grade("session-1", "skill-a", "partial", "Updated review")

    grades = store.get_recent_grades("skill-a")

    assert len(grades) == 1
    assert grades[0]["grade"] == "partial"
    assert grades[0]["grade_source"] == "manual"


def test_cosmos_ordered_queries_scope_filter_and_handle_timestamp_ties(monkeypatch):
    from services.owner_context import owner_context

    store, container = _store(monkeypatch)
    for skill in ("later", "tied-a", "tied-b", "earlier"):
        store.record_load("session", skill)
    store.record_load("other-session", "excluded")
    for session in ("newest", "tied-a", "tied-b", "oldest"):
        store.record_load(session, "target")
        store.record_grade(session, "target", "helpful")
    store.record_load("newest", "other-skill")
    store.record_grade("newest", "other-skill", "helpful")
    with owner_context("owner-b", "tenant-a"):
        store.record_load("session", "foreign-owner")
        store.record_load("foreign-owner", "target")
        store.record_grade("foreign-owner", "target", "helpful")
    with owner_context("owner-a", "tenant-b"):
        store.record_load("session", "foreign-tenant")
        store.record_load("foreign-tenant", "target")
        store.record_grade("foreign-tenant", "target", "helpful")

    load_times = {"earlier": "1", "tied-a": "2", "tied-b": "2", "later": "3"}
    grade_times = {"oldest": "1", "tied-a": "2", "tied-b": "2", "newest": "3"}
    for item in container.items.values():
        if item["ownerId"] != "owner-a" or item["tenantId"] != "tenant-a":
            continue
        if item["type"] == "skill_load" and item["session_id"] == "session":
            item["loaded_at"] = load_times[item["skill_name"]]
        if item["type"] == "skill_grade" and item["skill_name"] == "target":
            item["graded_at"] = grade_times[item["session_id"]]

    loaded = store.get_loaded_skills("session")
    assert loaded[0] == "earlier"
    assert set(loaded[1:3]) == {"tied-a", "tied-b"}
    assert loaded[3:] == ["later"]
    query, parameters, partition = container.queries[-1]
    assert partition == "owner-a" and "c.tenantId = @tenant_id" in query
    assert {item["name"]: item["value"] for item in parameters} == {
        "@type": "skill_load", "@session_id": "session", "@tenant_id": "tenant-a"
    }

    grades = store.get_recent_grades("target", limit=2)
    assert [item["graded_at"] for item in grades] == ["3", "2"]
    assert grades[0]["session_id"] == "newest"
    assert grades[1]["session_id"] in {"tied-a", "tied-b"}
    query, parameters, partition = container.queries[-1]
    assert partition == "owner-a" and "c.tenantId=@tenant" in query
    assert "c.schemaVersion=2" in query and "ORDER BY c.graded_at DESC" in query
    assert {item["name"]: item["value"] for item in parameters} == {
        "@type": "skill_grade", "@skill_name": "target", "@tenant": "tenant-a", "@limit": 2
    }


@pytest.mark.parametrize("method", ["get_loaded_skills", "get_recent_grades"])
@pytest.mark.parametrize("failure_stage", ["query", "iteration"])
def test_cosmos_ordered_queries_propagate_errors(monkeypatch, method, failure_stage):
    store, container = _store(monkeypatch)

    def failing_iterator():
        yield from ()
        raise RuntimeError("query failed")

    def failing_query(**kwargs):
        if failure_stage == "query":
            raise RuntimeError("query failed")
        return failing_iterator()

    monkeypatch.setattr(container, "query_items", failing_query)
    with pytest.raises(RuntimeError, match="query failed"):
        getattr(store, method)("name")


def test_cosmos_isolates_owners_tenants_legacy_and_automatic_grading(monkeypatch, tmp_path):
    from services.owner_context import owner_context
    from services.skill_eval import SkillEvaluator

    store, container = _store(monkeypatch)
    evaluator = SkillEvaluator(db_path=tmp_path / "unused.sqlite")
    evaluator._store = store
    monkeypatch.setattr(evaluator, "_marker", lambda *args: ("team", "marker"))
    monkeypatch.setattr(store, "update_counter", lambda *args, **kwargs: None)
    monkeypatch.setenv("SKILL_EVAL_GRADE_MODE", "heuristic")
    container.items[("owner-a", "legacy")] = {
        "id": "legacy", "ownerId": "owner-a", "type": "skill_load",
        "session_id": "same", "skill_name": "legacy-skill", "loaded_at": "2020",
    }
    identities = [("owner-a", "tenant-a"), ("owner-b", "tenant-a"), ("owner-a", "tenant-b")]
    for index, (owner, tenant) in enumerate(identities):
        with owner_context(owner, tenant):
            assert evaluator.get_loaded_skills("same") == []
            assert evaluator.get_personal_scoreboard() == []
            evaluator.record_load("same", f"skill-{index}")
            evaluator.record_outcome("same", index / 10)
            assert evaluator.grade_session("same", "private", 0.8)[0]["skill_name"] == f"skill-{index}"
            evaluator.record_grade("same", f"skill-{index}", "partial", f"secret-{index}")
            with pytest.raises(ValueError):
                evaluator.record_grade("same", "legacy-skill", "helpful")
    for index, (owner, tenant) in enumerate(identities):
        with owner_context(owner, tenant):
            assert evaluator.get_loaded_skills("same") == [f"skill-{index}"]
            assert [score.skill_name for score in evaluator.get_personal_scoreboard()] == [f"skill-{index}"]
            assert evaluator.get_recent_grades(f"skill-{index}")[0]["reasoning"] == f"secret-{index}"
            assert evaluator.get_recent_grades(f"skill-{(index + 1) % 3}") == []
    assert len([item for item in container.items.values() if item["type"] == "session_outcome"]) == 3
    assert container.items[("owner-a", "legacy")]["skill_name"] == "legacy-skill"


def test_cosmos_ids_are_unambiguous_and_conflicts_are_checked(monkeypatch):
    store, container = _store(monkeypatch)
    store.record_load("a\x1fb", "c")
    store.record_load("a", "b\x1fc")
    assert len(container.items) == 2
    document = next(iter(container.items.values()))
    document["tenantId"] = "foreign-tenant"
    with pytest.raises(ValueError, match="Conflicting private load"):
        store.record_load("a\x1fb", "c")
    assert document["tenantId"] == "foreign-tenant"


def test_cosmos_rejects_missing_identity(monkeypatch):
    from core import config
    from services.owner_context import owner_context

    store, container = _store(monkeypatch)
    monkeypatch.setattr(config, "AUTH_DISABLED", False)
    monkeypatch.setattr(config, "PASSWORD_AUTH_ENABLED", False)
    with owner_context("owner-a", None), pytest.raises(PermissionError):
        store.record_outcome("session", 0, 0, 0)
    assert container.items == {}
