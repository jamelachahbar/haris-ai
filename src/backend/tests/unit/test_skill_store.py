"""Durable skills, conditional review, tenant boundaries and catalog refresh."""

import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier
from unittest.mock import Mock
from uuid import UUID

import pytest
from azure.cosmos import CosmosList
from azure.cosmos.exceptions import CosmosBatchOperationError

from core.persistence_policy import PersistenceUnavailableError
from services import skill_catalog, skill_store
from services.harness.prompts import get_skills_provider
from services.owner_context import owner_context
from services.skill_factory import SkillFactory
from services.skill_store import CosmosSkillStore, SkillConflict, SQLiteSkillStore
from services.smart_skill_generator import SmartSkillGenerator, save_generated_draft
from user_functions.propose_skill import propose_new_skill, propose_skill_update


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.delenv("APP_ENV", raising=False)
    for key in ("SKILLS_BACKEND", "MEMORY_BACKEND", "COSMOS_ENDPOINT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SKILL_EVAL_DB", str(tmp_path / "shared.db"))
    monkeypatch.setattr(skill_store, "_store", None)
    monkeypatch.setattr(skill_store, "SKILLS_OWNER", "default")
    monkeypatch.setattr(skill_catalog, "_snapshots", {})
    with owner_context("default", "default"):
        yield


def test_second_writer_changes_reviewed_proposal(tmp_path):
    path = tmp_path / "shared.db"
    store = SQLiteSkillStore(path)
    content = "---\nname: review-costs\ndescription: Review costs\n---\nReviewed steps"
    draft = store.propose(category="cost", name="review-costs", content=content, reason="Useful")
    reviewed = store.list_by_status("proposed")[0]
    assert reviewed["id"] == draft["id"] and reviewed["content"] == content
    with sqlite3.connect(path) as writer:
        writer.execute(
            "UPDATE runtime_skills SET body=json_set(body, '$.content', ?), version=version+1 "
            "WHERE id=?",
            (content.replace("Reviewed", "Changed"), reviewed["id"]),
        )
    with pytest.raises(SkillConflict):
        store.promote(category="cost", name="review-costs", proposal_id=reviewed["id"],
                      etag=reviewed["etag"])
    assert store.list_by_status("active") == []
    assert SQLiteSkillStore(path).list_by_status("proposed")[0]["content"].endswith("Changed steps")


def _content(name="review-costs"):
    return f"---\nname: {name}\ndescription: Review costs\n---\nReviewed steps"


def _propose(store, category="cost", name="review-costs"):
    return store.propose(category=category, name=name, content=_content(name), reason="Useful")


def _review(draft):
    return dict(name=draft["name"], category=draft["category"], proposal_id=draft["id"], etag=draft["etag"])


@pytest.mark.parametrize("selector", [None, "SKILLS_BACKEND", "MEMORY_BACKEND"])
def test_development_store_is_durable_in_shared_database(monkeypatch, tmp_path, selector):
    if selector:
        monkeypatch.setenv(selector, "cosmos")
    path = tmp_path / "shared.db"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE unrelated(value INTEGER)")
        connection.execute("INSERT INTO unrelated VALUES (42)")
    store = skill_store.get_skill_store()
    assert store.enabled and store.db_path == path
    draft = _propose(store)
    assert SQLiteSkillStore().list_by_status("proposed") == [draft]
    assert not SQLiteSkillStore().list_by_status("active")
    SQLiteSkillStore().promote(**_review(draft))
    assert SQLiteSkillStore().list_by_status("active")[0]["content"] == draft["content"]
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT value FROM unrelated").fetchone() == (42,)
    assert not list(tmp_path.rglob("SKILL.md"))


def test_sqlite_migration_preserves_reviewed_rows_and_revisions(tmp_path):
    path = tmp_path / "original.db"
    source = SQLiteSkillStore()
    draft = _propose(source)
    source.promote(**_review(draft))
    pending = _propose(source, name="another-review")
    live, = source.list_by_status("active")
    with sqlite3.connect(path) as connection:
        connection.execute("""CREATE TABLE runtime_skills (
            tenant TEXT NOT NULL, name TEXT NOT NULL, id TEXT NOT NULL, body TEXT NOT NULL,
            version INTEGER NOT NULL, PRIMARY KEY(tenant,name), UNIQUE(tenant,id))""")
        connection.execute("ATTACH DATABASE ? AS source", (str(source.db_path),))
        connection.execute("INSERT INTO runtime_skills SELECT * FROM source.runtime_skills")
    for _ in range(2):
        migrated = SQLiteSkillStore(path)
        assert migrated.list_by_status("active") == [live]
        assert migrated.list_by_status("proposed") == [pending]
    with sqlite3.connect(path) as connection:
        keys = [row[1] for row in connection.execute("PRAGMA table_info(runtime_skills)") if row[5]]
        assert keys == ["tenant", "id"]
    migrated.promote(**_review(pending))
    migrated.retire(category="cost", name=live["name"], etag=live["etag"])


def test_concurrent_sqlite_proposals_share_name_across_categories():
    barrier = Barrier(2)

    def submit(category):
        store = SQLiteSkillStore()
        with owner_context(category, "same-team"):
            barrier.wait(timeout=10)
            try:
                return _propose(store, category)
            except SkillConflict:
                return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, ("compute", "storage")))
    with owner_context("reviewer", "same-team"):
        winner, = [result for result in results if result]
        assert SQLiteSkillStore().list_by_status("proposed") == [winner]


class BatchError(Exception):
    def __init__(self, status):
        self.status_code = status


class FakeCosmos:
    def __init__(self):
        self.items = {}
        self.batches = []
        self.before_batch = None
        self.version = 0

    def seed(self, **doc):
        self.version += 1
        doc["_etag"] = f'"opaque-{self.version}"'
        self.items[doc["ownerId"], doc["id"]] = doc
        return doc

    def read_item(self, *, item, partition_key):
        if (partition_key, item) not in self.items:
            raise BatchError(404)
        return deepcopy(self.items[partition_key, item])

    def query_items(self, *, query, parameters, partition_key):
        params = {item["name"]: item["value"] for item in parameters}
        team = skill_store.team()
        expected = skill_store.legacy_tenant(team) if partition_key == skill_store.SKILLS_OWNER else team
        assert "c.tenantId = @tenant" in query and params["@tenant"] == expected
        assert partition_key in (skill_store.SKILLS_OWNER, skill_store._partition(team))
        if query.startswith("SELECT VALUE COUNT(1)"):
            assert partition_key == skill_store._partition(params["@tenant"])
            return [sum(1 for (owner, _), doc in self.items.items()
                        if owner == partition_key and doc.get("tenantId") == params["@tenant"]
                        and ((doc.get("status") == "tenant_active" and doc.get("docType") == "tenant-skill-v1")
                             or ("c.status = 'active'" in query and doc.get("status") == "active")))]
        return [deepcopy(doc) for (owner, _), doc in self.items.items() if owner == partition_key
                and doc.get("status") and doc.get("status") == params.get("@status", doc["status"])]

    def execute_item_batch(self, *, batch_operations, partition_key, retry_write):
        assert retry_write == 0
        self.batches.append((partition_key, deepcopy(batch_operations)))
        if self.before_batch:
            callback, self.before_batch = self.before_batch, None
            callback()
        pending = deepcopy(self.items)
        results: list[dict] = []
        for operation, args, *options in batch_operations:
            item_id = args[0]["id"] if operation in ("create", "upsert") else args[0]
            key = partition_key, item_id
            if operation in ("create", "upsert"):
                conflict = operation == "create" and key in pending
            else:
                condition = options[0].pop("if_match_etag")
                conflict = key not in pending or condition != pending[key]["_etag"]
            if conflict:
                raise CosmosBatchOperationError(error_index=len(results), headers={},
                                                status_code=409 if operation == "create" else 412,
                                                message="Conflict", operation_responses=[])
            if operation == "delete":
                del pending[key]
                results.append({"statusCode": 204})
            else:
                self.version += 1
                assert args[-1]["ownerId"] == partition_key and args[-1]["id"] == item_id
                status = 200 if key in pending else 201
                pending[key] = dict(args[-1], _etag=f'"opaque-{self.version}"')
                results.append({"statusCode": status, "resourceBody": deepcopy(pending[key])})
        self.items = pending
        return CosmosList(results, response_headers={})


@pytest.fixture
def cosmos(monkeypatch):
    container = FakeCosmos()
    monkeypatch.setattr("utils.cached_clients.get_cosmos_container", lambda *args, **kwargs: container)
    store = CosmosSkillStore(endpoint="https://fake.invalid")
    monkeypatch.setattr(skill_store, "_store", store)
    return store


@pytest.fixture(params=["sqlite", "cosmos"])
def store(request):
    return request.getfixturevalue("cosmos") if request.param == "cosmos" else skill_store.get_skill_store()


def test_exact_review_and_name_uniqueness_across_tenants(store):
    with owner_context("author", "alpha"):
        draft = _propose(store)
        assert draft["id"].startswith("proposal::") and UUID(draft["id"].split("::")[1]).version == 4
        assert draft["base_hash"] is None and draft["action"] == "create"
        assert draft["proposer"] == "author" and draft["created_at"] == draft["updated_at"]
        assert draft["ownerId"] == "skill-tenant-" + hashlib.sha256(b"alpha").hexdigest()
        with pytest.raises(SkillConflict):
            _propose(store, "other")
        with pytest.raises(SkillConflict):
            _propose(store, "other", "kql-authoring")
        assert not store.list_by_status("active")
    with owner_context("author", "beta"):
        assert not store.list_by_status("proposed")
        other = _propose(store)
        for operation in (store.promote, store.reject):
            with pytest.raises(SkillConflict):
                operation(**_review(draft))
        assert store.list_by_status("proposed")[0]["id"] == other["id"]
    with owner_context("reviewer", "alpha"):
        review = _review(draft)
        for operation in (store.promote, store.reject):
            for mismatch in (dict(etag="old"), dict(etag="*"), dict(proposal_id=other["id"]), dict(category="other")):
                with pytest.raises(SkillConflict):
                    operation(**(review | mismatch))
        assert draft["name"] not in get_skills_provider()._skills
        store.promote(**review)
        live, = store.list_by_status("active")
        expected = hashlib.sha256(json.dumps(["active", draft["name"]]).encode()).hexdigest()
        assert live["id"] == "tenant-skill-active-" + expected
        assert live["content"] == draft["content"] and live["etag"] != draft["etag"]
        assert not store.list_by_status("proposed")
        assert "Reviewed steps" in get_skills_provider()._load_skill(draft["name"])
        with pytest.raises(SkillConflict):
            _propose(store, "other")
        with pytest.raises(SkillConflict):
            store.promote(**review)
        with pytest.raises(SkillConflict):
            store.retire(name=live["name"], category="cost", etag=draft["etag"])
    with owner_context("reviewer", "beta"):
        assert not store.list_by_status("active")
        assert live["name"] not in get_skills_provider()._skills
        store.reject(**_review(other))
        assert not store.list_by_status("proposed")
    with owner_context("reviewer", "alpha"):
        store.retire(name=live["name"], category="cost", etag=live["etag"])
        assert live["name"] not in get_skills_provider()._skills
        fresh = _propose(store)
        assert fresh["id"] != draft["id"]
        with pytest.raises(SkillConflict):
            store.reject(**review)
        store.reject(**_review(fresh))


def _update(store, suffix="Corrected steps", name="review-costs"):
    return store.propose_update(name=name, content=_content(name) + "\n" + suffix, reason="Correction")


def test_catalog_preserves_all_valid_skills_even_over_capacity(monkeypatch):
    assert skill_catalog.MAX_TENANT_SKILLS == 256
    records = []
    for index in reversed(range(257)):
        name = f"tenant-{index:03}"
        records.append(dict(tenantId="alpha", name=name, category="cost", status="active",
                            etag="revision", content=_content(name)))
    records.append(dict(records[0], name="bad", content="invalid"))
    records.extend([dict(records[0], name="dup", content=_content("dup"))] * 2)
    store = Mock()
    store.list_by_status.return_value = records
    monkeypatch.setattr(skill_store, "get_skill_store", lambda: store)
    with owner_context("reader", "alpha"):
        first = skill_catalog.snapshot("{skills}", require_current=True)
        records.reverse()
        second = skill_catalog.snapshot("{skills}", require_current=True, refresh=True)
    expected = {f"tenant-{index:03}" for index in range(257)}
    assert {name for name, version in first.versions.items() if not version.builtin} == expected
    assert first.versions == second.versions and first.entries == second.entries
    assert set(first.provider._skills) == set(first.versions) == {entry["name"] for entry in first.entries}
    assert "kql-authoring" in first.provider._skills


def test_capacity_preserves_pending_and_allows_replacement(store, monkeypatch):
    monkeypatch.setattr(skill_catalog, "MAX_TENANT_SKILLS", 1)
    replica = (SQLiteSkillStore() if isinstance(store, SQLiteSkillStore)
               else CosmosSkillStore(endpoint="https://fake.invalid"))
    with owner_context("writer", "alpha"):
        store.promote(**_review(_propose(store)))
        pending = _update(store, name="kql-authoring")
        with pytest.raises(SkillConflict, match="capacity"):
            replica.promote(**_review(pending))
        assert _review(store.list_by_status("proposed")[0]) == _review(pending)
        store.promote(**_review(_update(store)))
        live, = store.list_by_status("active")
        assert live["approved_updates"] == 1
        store.retire(name=live["name"], category="cost", etag=live["etag"])
        store.promote(**_review(pending))
        assert store.list_by_status("active")[0]["name"] == "kql-authoring"
    with owner_context("writer", "beta"):
        store.promote(**_review(_propose(store)))


def _seed_counter(container, **changes):
    body = dict(id="tenant-skill-counter-v1", docType="tenant-skill-counter-v1",
                ownerId=skill_store._partition("alpha"), tenantId="alpha", state="ready", count=255)
    return container.seed(**(body | changes))


@pytest.mark.parametrize("state", ["absent", "initializing", "ready"])
def test_cosmos_last_slot_is_atomic_across_replicas(cosmos, monkeypatch, state):
    replica = CosmosSkillStore(endpoint="https://fake.invalid")
    container = cosmos._container
    partition = skill_store._partition("alpha")
    for index in range(255):
        name = f"live-{index:03}"
        container.seed(id=skill_store._tenant_doc_id("active", "cost", name), ownerId=partition,
                       tenantId="alpha", owner="writer", status="tenant_active", docType="tenant-skill-v1",
                       category="cost", name=name, content=_content(name), approvedEtag="reviewed",
                       approvedDraftId=skill_store._tenant_doc_id("draft", "cost", name, "writer"))
    if state != "absent":
        _seed_counter(container, state=state, count=255 if state == "ready" else None)
    counter_key = partition, "tenant-skill-counter-v1"
    query = Mock(wraps=container.query_items)
    monkeypatch.setattr(container, "query_items", query)
    with owner_context("reviewer", "alpha"):
        losing = _propose(cosmos, name="other-skill")
        winning = _propose(replica)
        container.before_batch = lambda: replica.promote(**_review(winning))
        with pytest.raises(SkillConflict, match="capacity"):
            cosmos.promote(**_review(losing))
        assert container.items[counter_key]["count"] == 256
        assert container.items[counter_key]["state"] == "ready"
        assert len(cosmos.list_by_status("active")) == 256
        pending, = cosmos.list_by_status("proposed")
        assert _review(pending) == _review(losing)
        assert len(container.batches) == 4
        for owner, operations in container.batches[-2:]:
            assert owner == partition
            assert operations[-1][0] == ("create" if state == "absent" else "replace")
            assert operations[-1][1][-1]["id"] == counter_key[1]
        winner = next(row for row in replica.list_by_status("active") if row["name"] == winning["name"])
        replica.retire(category="cost", name=winner["name"], etag=winner["etag"])
        assert container.items[counter_key]["count"] == 255
        cosmos.promote(**_review(losing))
        assert container.items[counter_key]["count"] == 256
        assert not cosmos.list_by_status("proposed")
    counts = [call.kwargs for call in query.call_args_list if "COUNT(1)" in call.kwargs["query"]]
    assert len(counts) == 5
    assert all(request["partition_key"] == partition for request in counts)


@pytest.mark.parametrize("same_partition", [False, True])
def test_legacy_capacity_includes_both_partitions(cosmos, monkeypatch, same_partition):
    monkeypatch.setattr(skill_catalog, "MAX_TENANT_SKILLS", 1)
    partition = skill_store._partition("alpha")
    legacy = partition if same_partition else "default"
    monkeypatch.setattr(skill_store, "SKILLS_OWNER", legacy)
    container = cosmos._container
    existing = container.seed(id="cost::older", ownerId=legacy, tenantId="alpha", name="older",
                              category="cost", status="active", content=_content("older"))
    with owner_context("reviewer", "alpha"):
        draft = _propose(cosmos)
        with pytest.raises(SkillConflict, match="capacity"):
            cosmos.promote(**_review(draft))
        assert _review(cosmos.list_by_status("proposed")[0]) == _review(draft)
        cosmos.retire(name="older", category="cost", etag=existing["_etag"])
        cosmos.promote(**_review(draft))
        assert container.items[partition, "tenant-skill-counter-v1"]["count"] == 1
        live, = cosmos.list_by_status("active")
        assert live["approvedDraftId"] == draft["id"]


@pytest.mark.parametrize("release", ["reject", "retire"])
def test_legacy_names_reserve_capacity_until_last_record_removed(cosmos, monkeypatch, release):
    monkeypatch.setattr(skill_catalog, "MAX_TENANT_SKILLS", 2)
    container = cosmos._container
    partition = skill_store._partition("alpha")
    for category, tenant in (("cost", "alpha"), ("other", "alpha"), ("foreign", "beta")):
        name = "legacy" if tenant == "alpha" else "foreign"
        container.seed(id=f"{category}::{name}", tenantId=tenant, ownerId="default", name=name,
                       category=category, status="proposed", content=_content(name))
    with owner_context("reviewer", "alpha"):
        first, second = cosmos.list_by_status("proposed")
        cosmos.promote(**_review(_propose(cosmos)))
        counter = container.items[partition, "tenant-skill-counter-v1"]
        assert counter["count"] == 2 and counter["legacyReserved"] == 1
        cosmos.reject(**_review(second))
        pending = _propose(cosmos, name="new-skill")
        with pytest.raises(SkillConflict, match="1 legacy slots reserved"):
            cosmos.promote(**_review(pending))
        if release == "reject":
            cosmos.reject(**_review(first))
        else:
            cosmos.promote(**_review(first))
            live = next(row for row in cosmos.list_by_status("active") if row["name"] == "legacy")
            with pytest.raises(SkillConflict, match="capacity"):
                cosmos.promote(**_review(pending))
            cosmos.retire(category="cost", name="legacy", etag=live["etag"])
        cosmos.promote(**_review(pending))
        assert container.items[partition, "tenant-skill-counter-v1"]["legacyReserved"] == 0
        assert len(cosmos.list_by_status("active")) == 2


def test_split_legacy_approval_racing_tenant_uses_only_reserved_slot(cosmos, monkeypatch):
    monkeypatch.setattr(skill_catalog, "MAX_TENANT_SKILLS", 2)
    container = cosmos._container
    container.seed(id="cost::legacy", ownerId="default", tenantId="alpha", name="legacy",
                   category="cost", status="proposed", content=_content("legacy"))
    with owner_context("reviewer", "alpha"):
        old, = cosmos.list_by_status("proposed")
        draft = _propose(cosmos)
        container.before_batch = lambda: cosmos.promote(**_review(old))
        cosmos.promote(**_review(draft))
        with pytest.raises(SkillConflict, match="capacity"):
            cosmos.promote(**_review(_propose(cosmos, name="other-skill")))
        assert {row["name"] for row in cosmos.list_by_status("active")} == {"legacy", "review-costs"}


@pytest.mark.parametrize("count", [0, 2])
def test_ready_counter_divergence_does_not_grant_capacity(cosmos, count):
    with owner_context("reviewer", "alpha"):
        cosmos.promote(**_review(_propose(cosmos)))
        pending = _propose(cosmos, name="other-skill")
        _seed_counter(cosmos._container, count=count)
        before = deepcopy(cosmos._container.items)
        with pytest.raises(SkillConflict, match="differs from storage"):
            cosmos.promote(**_review(pending))
        assert cosmos._container.items == before


@pytest.mark.parametrize("failure", ["offline", "count", "legacy", "missing-etag", "foreign", "boolean", "bad-state"])
def test_strict_counter_failure_preserves_pending_and_verified_loads(cosmos, monkeypatch, tmp_path, failure):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setattr("core.persistence_policy._ready_containers", {})
    container = cosmos._container
    monkeypatch.setattr(container, "read", Mock(), raising=False)
    with owner_context("reviewer", "alpha"):
        store = skill_store.get_skill_store()
        store.promote(**_review(_propose(store)))
        draft = _propose(store, name="another-review")
        counter = container.items[draft["ownerId"], "tenant-skill-counter-v1"]
        if failure == "offline":
            read = container.read_item

            def fail_counter(**kwargs):
                if kwargs["item"] == counter["id"]:
                    raise OSError("private details")
                return read(**kwargs)

            monkeypatch.setattr(container, "read_item", fail_counter)
        elif failure in ("count", "legacy"):
            counter["state"] = "initializing"
            query = container.query_items
            target = "COUNT(1)" if failure == "count" else "SELECT c.tenantId"

            def fail_count(**kwargs):
                if target in kwargs["query"]:
                    raise OSError("private details")
                return query(**kwargs)

            monkeypatch.setattr(container, "query_items", fail_count)
        elif failure == "missing-etag":
            del counter["_etag"]
        elif failure == "foreign":
            counter["tenantId"] = "beta"
        elif failure == "boolean":
            counter["count"] = True
        else:
            counter["state"] = "private details"
        before = deepcopy(container.items)
        with pytest.raises(PersistenceUnavailableError) as error:
            store.promote(**_review(draft))
        assert "private" not in str(error.value) and container.items == before
        assert len(container.batches) == 3
        snapshot = skill_catalog.snapshot("{skills}", require_current=True, refresh=True)
        assert "review-costs" in snapshot.versions and "another-review" not in snapshot.versions
        assert not (tmp_path / "shared.db").exists() and not list(tmp_path.rglob("SKILL.md"))


@pytest.mark.parametrize("name", ["review-costs", "kql-authoring"])
def test_recreate_never_reuses_review_or_live_revision(store, name):
    def propose():
        return _propose(store) if name == "review-costs" else _update(store, name=name)

    rejected = propose()
    store.reject(**_review(rejected))
    original = propose()
    with pytest.raises(SkillConflict):
        store.promote(**_review(rejected))
    store.promote(**_review(original))
    update = _update(store, "Revised", name)
    store.promote(**_review(update))
    live, = store.list_by_status("active")
    retirement = dict(name=name, category=live["category"], etag=live["etag"])
    assert live["claimProposalId"] == original["id"] and live["approvedDraftId"] == update["id"]
    if isinstance(store, CosmosSkillStore):
        container = store._container
        claim_id = skill_store._tenant_doc_id("claim", live["category"], name)
        claim = container.items[live["ownerId"], claim_id]
        assert claim["proposal_id"] == original["id"]
        container.items[live["ownerId"], live["id"]]["base_id"] = live["id"]
    store.retire(**retirement)
    assert not store.list_by_status("active") and not store.list_by_status("proposed")
    if isinstance(store, CosmosSkillStore):
        assert ("delete", (claim_id,), {"if_match_etag": claim["_etag"]}) in container.batches[-1][1]
        assert container.items[live["ownerId"], "tenant-skill-counter-v1"]["count"] == 0
        assert {item["docType"] for item in container.items.values()} == {
            "tenant-skill-counter-v1", "tenant-skill-removal-v1"}
    fresh = propose()
    for stale in (original, update):
        with pytest.raises(SkillConflict):
            store.promote(**_review(stale))
    store.promote(**_review(fresh))
    with pytest.raises(SkillConflict):
        store.retire(**retirement)
    replacement = _update(store, "Revised", name)
    with pytest.raises(SkillConflict):
        store.promote(**_review(update))
    assert store.list_by_status("proposed")[0]["id"] == replacement["id"]
    assert store.list_by_status("active")[0]["approvedDraftId"] == fresh["id"]


def test_updates_are_separate_and_only_reviewed_changes_count(store):
    store.promote(**_review(_propose(store)))
    original, = store.list_by_status("active")
    for count in (1, 2):
        before, = store.list_by_status("active")
        draft = _update(store, str(count))
        assert draft["action"] == "update" and draft["id"].startswith("proposal::")
        assert draft["base_content"] == before["content"]
        assert draft["base_hash"] == hashlib.sha256(before["content"].encode()).hexdigest()
        assert draft["base_etag"] == before["etag"] and draft["base_id"] == original["id"]
        assert draft["ownerId"] == original["ownerId"]
        for operation in (store.promote, store.reject):
            for mismatch in ({"etag": before["etag"]}, {"proposal_id": before["id"]}, {"etag": "*"}):
                with pytest.raises(SkillConflict):
                    operation(**(_review(draft) | mismatch))
        assert store.list_by_status("active") == [before]
        store.promote(**_review(draft))
        live, = store.list_by_status("active")
        assert live["id"] == original["id"] and live["content"] == draft["content"]
        assert live["approved_updates"] == count and live["etag"] != before["etag"]
        assert store.list_by_status("proposed") == []
    store.reject(**_review(_update(store)))
    assert store.list_by_status("active") == [live]
    store.retire(category="cost", name=live["name"], etag=live["etag"])
    assert not store.list_by_status("active")
    assert _propose(store)["action"] == "create"


@pytest.mark.parametrize("change", ["content", "revision", "delete"])
def test_stale_update_never_recreates_or_overwrites_live(store, change):
    store.promote(**_review(_propose(store)))
    live, = store.list_by_status("active")
    draft = _update(store)
    if isinstance(store, SQLiteSkillStore):
        with sqlite3.connect(store.db_path) as writer:
            if change == "delete":
                writer.execute("DELETE FROM runtime_skills WHERE id=?", (live["id"],))
            elif change == "revision":
                writer.execute("UPDATE runtime_skills SET version=version+1 WHERE id=?", (live["id"],))
            else:
                writer.execute("UPDATE runtime_skills SET body=json_set(body,'$.content',?),version=version+1 WHERE id=?",
                               (_content() + " edited", live["id"]))
    else:
        container = store._container
        key = live["ownerId"], live["id"]
        if change == "delete":
            container.before_batch = lambda: container.items.pop(key)
        elif change == "revision":
            container.before_batch = lambda: container.seed(**container.items[key])
        else:
            container.items[key]["content"] += " edited"
    with pytest.raises(SkillConflict):
        store.promote(**_review(draft))
    assert store.list_by_status("proposed")[0]["id"] == draft["id"]
    active = store.list_by_status("active")
    assert not active if change == "delete" else active[0]["content"] != draft["content"]
    store.reject(**_review(draft))


def test_split_legacy_update_requires_migration_but_existing_review_still_works(cosmos):
    container = cosmos._container
    container.seed(id="cost::review-costs", tenantId="alpha", ownerId="default", status="active",
                   name="review-costs", category="cost", content=_content())
    with owner_context("author", "alpha"):
        with pytest.raises(SkillConflict, match="Migrate"):
            _update(cosmos)
        assert not container.batches
        prior = skill_store._draft("cost", "review-costs", _content() + " corrected", "Correction",
                                   cosmos.update_base("review-costs"))
        container.seed(**dict(prior, status="proposed"))
        container.seed(id=cosmos._claim_id(prior), ownerId="default", tenantId="alpha", proposal_id=prior["id"])
        draft, = cosmos.list_by_status("proposed")
    with owner_context("reader", "beta"):
        assert not cosmos.list_by_status("proposed") and not cosmos.list_by_status("active")
        with pytest.raises(SkillConflict):
            cosmos.promote(**_review(draft))
    with owner_context("reviewer", "alpha"):
        cosmos.promote(**_review(draft))
        live, = cosmos.list_by_status("active")
        assert live["id"] == "cost::review-costs" and live["content"] == draft["content"]
        assert container.batches[-1][0] == "default" and live["approved_updates"] == 1
        cosmos.retire(category="cost", name=live["name"], etag=live["etag"])
        receipt, = container.items.values()
        assert receipt["removedId"] == live["id"] and receipt["removedEtag"] == live["etag"]


@pytest.mark.parametrize("race", ["changed", "competing-live", "reject", "retire"])
def test_cosmos_competing_writer_rolls_back_whole_batch(cosmos, race):
    draft = _propose(cosmos)
    container = cosmos._container
    partition = draft["ownerId"]
    key = partition, draft["id"]
    if race == "retire":
        cosmos.promote(**_review(draft))
        live, = cosmos.list_by_status("active")
        key = partition, live["id"]

    def intervene():
        doc = container.items[key]
        if race == "competing-live":
            doc = dict(doc, id=skill_store._tenant_doc_id("active", "storage", draft["name"]),
                       category="storage", status="tenant_active", approvedDraftId=draft["id"],
                       approvedEtag=draft["etag"])
        container.seed(**dict(doc, content="Competing content"))

    container.before_batch = intervene
    with pytest.raises(SkillConflict):
        if race == "retire":
            cosmos.retire(name=live["name"], category="cost", etag=live["etag"])
        elif race == "reject":
            cosmos.reject(**_review(draft))
        else:
            cosmos.promote(**_review(draft))
    assert key in container.items
    if race == "competing-live":
        assert container.items[key]["content"] == draft["content"]
        assert cosmos.list_by_status("active")[0]["category"] == "storage"
    else:
        assert container.items[key]["content"] == "Competing content"
        assert bool(cosmos.list_by_status("active")) == (race == "retire")


@pytest.mark.parametrize("name", ["review-costs", "kql-authoring"])
@pytest.mark.parametrize("before_batch", [False, True])
@pytest.mark.parametrize("reassign", [False, True])
def test_first_publish_requires_original_claim(cosmos, name, before_batch, reassign):
    draft = _propose(cosmos) if name == "review-costs" else _update(cosmos, name=name)
    container = cosmos._container
    key = draft["ownerId"], skill_store._tenant_doc_id("claim", draft["category"], name)

    def change_claim():
        original = container.items.pop(key)
        if reassign:
            container.seed(**dict(original, proposal_id="proposal::00000000-0000-4000-8000-000000000001"))

    if before_batch:
        container.before_batch = change_claim
    else:
        change_claim()
    with pytest.raises(SkillConflict):
        cosmos.promote(**_review(draft))
    assert len(container.batches) == 1 + int(before_batch)
    assert not cosmos.list_by_status("active")
    pending, = cosmos.list_by_status("proposed")
    assert _review(pending) == _review(draft)
    assert (key in container.items) == reassign
    if reassign:
        assert container.items[key]["proposal_id"] != draft["id"]


def test_cosmos_concurrent_category_claim_aborts_draft(cosmos):
    container = cosmos._container
    container.before_batch = lambda: _propose(cosmos, "storage")
    with pytest.raises(SkillConflict):
        _propose(cosmos, "compute")
    winner, = cosmos.list_by_status("proposed")
    assert winner["category"] == "storage"


@pytest.mark.parametrize("owner", ["local-demo-user", "password-user"])
def test_tenantless_local_skills_cannot_select_cosmos(tmp_path, monkeypatch, cosmos, owner):
    monkeypatch.setenv("SKILLS_BACKEND", "sqlite")
    monkeypatch.setenv("DEFAULT_TENANT_ID", "unrelated")
    local = skill_store.SQLiteSkillStore(tmp_path / "local.db")
    with owner_context(owner, None):
        draft = _propose(local)
        assert draft["tenantId"] == "default"
        local.promote(**_review(draft))
        assert len(local.list_by_status("active")) == 1
        with pytest.raises(PermissionError):
            cosmos.list_by_status("active")
    with owner_context(owner, "unrelated"):
        assert local.list_by_status("active") == []


def test_strict_password_team_requires_bound_source(cosmos, monkeypatch):
    from services import owner_context as identity

    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("DEFAULT_TENANT_ID", "alpha")
    with owner_context("writer", None):
        for source in (None, "demo", "job", "entra"):
            identity.set_current_auth_source(source)
            with pytest.raises(PermissionError):
                cosmos.list_by_status("active")
        identity.set_current_auth_source("password")
        draft = _propose(cosmos)
        assert draft["tenantId"] == skill_store.PASSWORD_TEAM
        assert identity.current_identity_tenant_id() is None
        with owner_context("reviewer", None):
            with pytest.raises(PermissionError):
                cosmos.list_by_status("proposed")
            identity.set_current_auth_source("password")
            cosmos.promote(**_review(draft))
        assert len(cosmos.list_by_status("active")) == 1
    with owner_context("writer", "alpha"):
        identity.set_current_auth_source("password")
        with pytest.raises(PermissionError):
            cosmos.list_by_status("active")
        identity.set_current_auth_source("entra")
        assert not cosmos.list_by_status("active")
    with owner_context("writer", skill_store.PASSWORD_TEAM):
        identity.set_current_auth_source("entra")
        with pytest.raises(PermissionError):
            cosmos.list_by_status("active")


def test_password_team_keeps_skills_from_before_teams_existed(cosmos, monkeypatch):
    from services import owner_context as identity

    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setattr(skill_store, "get_skill_store", lambda: cosmos)
    for name, status, scope in (("old-live", "active", {"tenantId": "default"}),
                                ("old-draft", "proposed", {"tenantId": "default"}),
                                ("untagged", "active", {}), ("entra-live", "active", {"tenantId": "alpha"})):
        cosmos._container.seed(id=f"cost::{name}", ownerId="default", name=name, category="cost",
                               status=status, content=_content(name), **scope)
    with owner_context("reviewer", "alpha"):
        identity.set_current_auth_source("entra")
        assert [row["name"] for row in cosmos.list_by_status("active")] == ["entra-live"]
        assert "old-live" not in skill_catalog.snapshot("{skills}").provider._skills
    with owner_context("admin", None):
        identity.set_current_auth_source("password")
        live, = cosmos.list_by_status("active")
        assert live["name"] == "old-live"
        loaded = skill_catalog.snapshot("{skills}").provider._skills
        assert "old-live" in loaded and not {"untagged", "entra-live"} & set(loaded)
        draft, = cosmos.list_by_status("proposed")
        cosmos.promote(**_review(draft))
        assert {row["name"] for row in cosmos.list_by_status("active")} == {"old-live", "old-draft"}
        cosmos.promote(**_review(_propose(cosmos)))
        with pytest.raises(skill_store.SkillConflict, match="Migrate the legacy skill"):
            cosmos.propose(category="cost", name="old-live", content=_content("old-live") + " again",
                           reason="Useful", base=cosmos.update_base("old-live"))
        cosmos.retire(category="cost", name="old-live", etag=live["etag"])
        assert {row["name"] for row in cosmos.list_by_status("active")} == {"old-draft", "review-costs"}
        cosmos.promote(**_review(_propose(cosmos, name="old-live")))
        assert "old-live" in {row["name"] for row in cosmos.list_by_status("active")}


def test_existing_hardened_live_skill_needs_no_new_claim_to_retire(cosmos):
    name = "review-costs"
    source = skill_store._tenant_doc_id("draft", "cost", name, "writer")
    identity = skill_store._tenant_doc_id("active", "cost", name)
    cosmos._container.seed(id=identity, tenantId="alpha", ownerId=skill_store._partition("alpha"),
                           owner="writer", docType="tenant-skill-v1", status="tenant_active",
                           category="cost", name=name, content=_content(), approvedDraftId=source,
                           approvedEtag="prior-revision")
    with owner_context("reviewer", "alpha"):
        live, = cosmos.list_by_status("active")
        assert live["id"] == identity and live["approvedDraftId"] == source
        cosmos.retire(name=name, category="cost", etag=live["etag"])
        counter, = cosmos._container.items.values()
        assert counter["id"] == "tenant-skill-counter-v1" and counter["count"] == 0


def _private_draft(store, **changes):
    doc = dict(id=skill_store._tenant_doc_id("draft", "cost", "review-costs", "writer"),
               tenantId="alpha", ownerId=skill_store._partition("alpha"), owner="writer",
               docType="tenant-skill-v1", status="tenant_draft", category="cost",
               name="review-costs", content=_content(), reason="Private notes", authored_by="llm")
    doc.update(changes)
    if isinstance(store, CosmosSkillStore):
        store._container.seed(**doc)
    else:
        with sqlite3.connect(store.db_path) as connection:
            connection.execute("INSERT INTO runtime_skills VALUES(?,?,?,?,1)",
                               ("alpha", doc["name"], doc["id"], json.dumps(doc)))
    draft, = store.list_by_status("proposed")
    return draft


@pytest.mark.parametrize("action", ["create", "update"])
@pytest.mark.parametrize("review", [False, True])
def test_generated_draft_is_private_until_author_shares(store, action, review):
    with owner_context("writer", "alpha"):
        if action == "update":
            store.promote(**_review(_propose(store)))
            base = store.update_base("review-costs")
        else:
            base = None
        result = save_generated_draft(
            action=action, name="review-costs", category="cost",
            description="Review costs", change="Revised guidance",
            reason="Correction", base=base, review=review,
        )
        assert result["success"]
        private, = store.list_by_status("proposed")
        assert skill_store.is_private_draft(private)
        assert skill_store.can_share_private_draft(private)
        with pytest.raises(SkillConflict):
            store.promote(**_review(private))
    with owner_context("reviewer", "alpha"):
        assert store.list_by_status("proposed") == []
        with pytest.raises(SkillConflict):
            store.share(**_review(private), confirm_share=True)
    with owner_context("writer", "alpha"):
        shared = store.share(**_review(private), confirm_share=True)
    with owner_context("reviewer", "alpha"):
        assert store.list_by_status("proposed")[0]["id"] == shared["id"]
        store.promote(**_review(shared))
        assert "Revised guidance" in store.list_by_status("active")[0]["content"]


def test_private_update_cannot_share_after_live_revision_changes(store):
    with owner_context("writer", "alpha"):
        store.promote(**_review(_propose(store)))
        base = store.update_base("review-costs")
        result = save_generated_draft(
            action="update", name="review-costs", category="cost",
            description="Review costs", change="Revised guidance",
            reason="Correction", base=base,
        )
        assert result["success"]
        private, = store.list_by_status("proposed")
        if isinstance(store, CosmosSkillStore):
            live = store._container.items[base["ownerId"], base["base_id"]]
            store._container.seed(**dict(live, content=_content() + " changed"))
        else:
            with sqlite3.connect(store.db_path) as connection:
                connection.execute("UPDATE runtime_skills SET version=version+1 WHERE id=?", (base["base_id"],))
        with pytest.raises(SkillConflict):
            store.share(**_review(private), confirm_share=True)
        assert store.list_by_status("proposed")[0]["id"] == private["id"]


def test_legacy_rewrite_authors_owner_private_reviewed_update(store, monkeypatch):
    monkeypatch.setattr(skill_store, "get_skill_store", lambda: store)
    caller = Mock(return_value="## Workflow\n\nReview the updated cost guidance.")
    generator = SmartSkillGenerator(llm_caller=caller)
    with owner_context("writer", "alpha"):
        store.promote(**_review(_propose(store)))
        live, = store.list_by_status("active")
        result = generator.rewrite_underperforming_skill(
            skill_name="review-costs", category="cost", helpful_rate=0.1,
            helpful_count=1, total_graded=10, status="underperforming")
        assert result["success"]
        private, = store.list_by_status("proposed")
        assert skill_store.is_private_draft(private)
        assert private["base_etag"] == live["etag"]
        assert generator.list_proposed_rewrites()[0]["observed_active_etag"] == live["etag"]
        assert "10%" in caller.call_args.args[0]
        with pytest.raises(SkillConflict):
            store.promote(**_review(private))
        arguments = dict(skill_name="review-costs", category="cost", etag=private["etag"],
                         observed_active_etag=live["etag"])
        assert not generator.promote_rewrite(**arguments)["success"]
        assert not generator.promote_rewrite(**arguments, proposal_id=private["id"])["success"]
        shared = store.share(**_review(private), confirm_share=True)
    with owner_context("other", "alpha"):
        assert [row["id"] for row in store.list_by_status("proposed")] == [shared["id"]]
        denied = generator.rewrite_underperforming_skill(
            skill_name="review-costs", category="cost", helpful_rate=0.1,
            helpful_count=1, total_graded=10, status="underperforming")
        assert not denied["success"] and denied["denied"]
        assert caller.call_count == 1
        review = dict(skill_name="review-costs", category="cost", etag=shared["etag"],
                      proposal_id=shared["id"])
        assert not generator.promote_rewrite(**review, observed_active_etag="stale")["success"]
        assert generator.promote_rewrite(**review, observed_active_etag=live["etag"])["success"]


def test_legacy_rewrite_reject_requires_exact_private_revision(store, monkeypatch):
    monkeypatch.setattr(skill_store, "get_skill_store", lambda: store)
    generator = SmartSkillGenerator(llm_caller=lambda _: "## Workflow\n\nRevised guidance.")
    with owner_context("writer", "alpha"):
        store.promote(**_review(_propose(store)))
        live, = store.list_by_status("active")
        result = generator.rewrite_underperforming_skill(
            skill_name="review-costs", category="cost", helpful_rate=0.1,
            helpful_count=1, total_graded=10, status="underperforming")
        assert result["success"]
        draft, = store.list_by_status("proposed")
        args = dict(skill_name="review-costs", category="cost", etag=draft["etag"])
        assert not generator.reject_rewrite(**args)["success"]
        assert generator.reject_rewrite(**args, proposal_id=draft["id"])["success"]
        assert store.list_by_status("active") == [live]
        assert store.list_by_status("proposed") == []


def test_rewrite_rejects_packaged_skills_and_invalid_metrics(store, monkeypatch):
    monkeypatch.setattr(skill_store, "get_skill_store", lambda: store)
    caller = Mock()
    generator = SmartSkillGenerator(llm_caller=caller)
    with owner_context("writer", "alpha"):
        for name, rate in (("kql-authoring", 0.1), ("review-costs", float("nan"))):
            result = generator.rewrite_underperforming_skill(
                skill_name=name, category="cost", helpful_rate=rate,
                helpful_count=1, total_graded=10, status="underperforming")
            assert not result["success"]
    caller.assert_not_called()


def test_same_named_private_drafts_are_owner_scoped_and_share_once(store):
    with owner_context("writer", "alpha"):
        first = store.propose_private(category="cost", name="review-costs",
                                      content=_content(), reason="First draft")
    with owner_context("other", "alpha"):
        assert not store.exists("review-costs")
        second = store.propose_private(category="cost", name="review-costs",
                                       content=_content(), reason="Second draft")
        assert [row["id"] for row in store.list_by_status("proposed")] == [second["id"]]
    with owner_context("writer", "alpha"):
        shared = store.share(**_review(first), confirm_share=True)
    with owner_context("other", "alpha"):
        rows = store.list_by_status("proposed")
        assert {row["id"] for row in rows} == {second["id"], shared["id"]}
        with pytest.raises(SkillConflict):
            store.share(**_review(second), confirm_share=True)
        assert second["id"] in {row["id"] for row in store.list_by_status("proposed")}
    with owner_context("third", "alpha"), pytest.raises(SkillConflict):
        store.propose_private(category="cost", name="review-costs",
                              content=_content(), reason="Third draft")


def test_sqlite_private_draft_index_migration_preserves_existing_draft(tmp_path):
    path = tmp_path / "skills.sqlite"
    original = SQLiteSkillStore(path)
    with owner_context("writer", "alpha"):
        first = original.propose_private(category="cost", name="review-costs",
                                         content=_content(), reason="First draft")
    with sqlite3.connect(path) as connection:
        connection.execute("DROP INDEX runtime_skill_slot")
        connection.execute("""CREATE UNIQUE INDEX runtime_skill_slot
            ON runtime_skills(tenant, name, json_extract(body, '$.status'))""")
    reopened = SQLiteSkillStore(path)
    with owner_context("writer", "alpha"):
        assert reopened.list_by_status("proposed")[0]["id"] == first["id"]
    with owner_context("other", "alpha"):
        second = reopened.propose_private(category="cost", name="review-costs",
                                          content=_content(), reason="Second draft")
        assert reopened.list_by_status("proposed")[0]["id"] == second["id"]


@pytest.mark.parametrize(("owner", "source"), [("password-user", "password"), ("local-demo-user", "demo")])
def test_private_generated_draft_supports_tenantless_local_identity(monkeypatch, owner, source):
    from services.owner_context import set_current_auth_source

    monkeypatch.setenv("SKILLS_BACKEND", "sqlite")
    store = skill_store.get_skill_store()
    with owner_context(owner, None):
        set_current_auth_source(source)
        result = save_generated_draft(action="create", name="private-costs", category="cost",
                                      description="Review costs", change="Review costs",
                                      reason="Correction")
        assert result["success"]
        private, = store.list_by_status("proposed")
        assert skill_store.is_private_draft(private) and skill_store.can_share_private_draft(private)
    with owner_context("other-user", None):
        set_current_auth_source(source)
        assert not store.list_by_status("proposed")
    with owner_context(owner, None):
        set_current_auth_source(source)
        shared = store.share(**_review(private), confirm_share=True)
    with owner_context("other-user", None):
        set_current_auth_source(source)
        assert store.list_by_status("proposed")[0]["id"] == shared["id"]


@pytest.fixture
def skill_client(monkeypatch):
    from fastapi import FastAPI
    from starlette.testclient import TestClient

    from api import skill_eval_routes, skill_factory_routes, skills_routes
    from auth.dependencies import get_current_user
    from services.owner_context import current_owner_id

    app = FastAPI()
    for routes in (skill_factory_routes, skill_eval_routes, skills_routes):
        app.include_router(routes.router)
    app.dependency_overrides[get_current_user] = lambda: {"user_id": current_owner_id()}
    monkeypatch.setenv("SKILL_ADMINS", "admin")
    factory = SkillFactory(llm_caller=lambda prompt: "Reviewed steps")
    monkeypatch.setattr(skill_factory_routes, "get_skill_factory", lambda: factory)
    monkeypatch.setattr(skill_eval_routes, "get_skill_factory", lambda: factory)
    monkeypatch.setattr("services.skill_factory.get_skill_factory", lambda: factory)
    return TestClient(app)


@pytest.mark.parametrize("has_live", [False, True])
def test_owner_withdraws_private_rewrite_without_touching_live(store, skill_client, has_live):
    url = "/api/skill-factory"
    with owner_context("writer", "alpha"):
        if has_live:
            store.promote(**_review(_propose(store)))
        before = store.list_by_status("active")
        draft = _private_draft(store, authored_by="llm-rewrite", observedActiveEtag="obsolete")
        preview, = skill_client.get(f"{url}/proposed").json()["proposed"]
        assert preview["can_withdraw"] and not preview["can_share"]
        fields = {key: preview[key] for key in ("skill_name", "category", "proposal_id", "etag")}
        payload = dict(fields, confirm_withdraw=True)
        with pytest.raises(ValueError):
            store.withdraw(**_review(draft), confirm_withdraw=False)
        with pytest.raises(SkillConflict):
            store.reject(**_review(draft))
        assert skill_client.post(f"{url}/reject", json=fields).status_code == 403
        for mismatch in (dict(etag="stale"), dict(etag="*"), dict(proposal_id="other"),
                         dict(category="other"), dict(skill_name="Review Costs")):
            assert skill_client.post(f"{url}/withdraw", json=payload | mismatch).status_code == 409
    for owner, tenant in (("admin", "alpha"), ("writer", "beta")):
        with owner_context(owner, tenant):
            response = skill_client.post(f"{url}/withdraw", json=payload)
            assert response.status_code == 409 and "Private notes" not in response.text
    with owner_context("writer", "alpha"):
        assert store.list_by_status("proposed") == [draft]
        response = skill_client.post(f"{url}/withdraw", json=payload)
        assert response.status_code == 200 and response.json()["status"] == "withdrawn"
        assert store.list_by_status("active") == before and not store.list_by_status("proposed")
        assert skill_client.post(f"{url}/withdraw", json=payload).status_code == 409
        fresh = _update(store) if has_live else _propose(store)
        shared = dict(payload, proposal_id=fresh["id"], etag=fresh["etag"])
        assert skill_client.post(f"{url}/withdraw", json=shared).status_code == 409
        assert _review(store.list_by_status("proposed")[0]) == _review(fresh)
        assert store.list_by_status("active") == before


def test_withdrawal_is_conditional_at_commit(cosmos):
    with owner_context("writer", "alpha"):
        draft = _private_draft(cosmos, action="update")
        container = cosmos._container
        original = container.items[draft["ownerId"], draft["id"]]
        container.before_batch = lambda: container.seed(**dict(original, reason="Revised"))
        with pytest.raises(SkillConflict):
            cosmos.withdraw(**_review(draft), confirm_withdraw=True)
        assert cosmos.list_by_status("proposed")[0]["reason"] == "Revised"
        assert container.batches[0][1][0] == ("delete", (draft["id"],), {"if_match_etag": draft["etag"]})


def test_only_author_can_convert_private_draft_to_new_shared_review(store):
    with owner_context("writer", "alpha"):
        draft = _private_draft(store)
        review = _review(draft)
        with pytest.raises(SkillConflict):
            store.promote(**review)
        with pytest.raises(ValueError):
            store.share(**review, confirm_share=False)
        for mismatch in (dict(etag="*"), dict(etag="old"), dict(proposal_id="other"),
                         dict(name="other"), dict(category="other")):
            with pytest.raises(SkillConflict):
                store.share(**(review | mismatch), confirm_share=True)
    for owner, tenant in (("reviewer", "alpha"), ("writer", "beta")):
        with owner_context(owner, tenant):
            assert not store.list_by_status("proposed")
            with pytest.raises(SkillConflict):
                store.share(**review, confirm_share=True)
            for operation in (store.promote, store.reject):
                with pytest.raises(SkillConflict):
                    operation(**review)
    with owner_context("reviewer", "alpha"), pytest.raises(SkillConflict):
        _propose(store, "other")
    with owner_context("writer", "alpha"):
        assert store.list_by_status("proposed") == [draft]
        shared = store.share(**review, confirm_share=True)
        assert shared["id"].startswith("proposal::") and UUID(shared["id"].split("::")[1]).version == 4
        assert shared["etag"] != draft["etag"] and shared["proposer"] == "writer"
        assert not store.list_by_status("active")
        for old in (review, _review(shared)):
            with pytest.raises(SkillConflict):
                store.share(**old, confirm_share=True)
        if isinstance(store, CosmosSkillStore):
            container = store._container
            (partition, operations), = container.batches
            assert partition == draft["ownerId"]
            assert operations[0] == ("delete", (draft["id"],), {"if_match_etag": draft["etag"]})
            assert [operation[0] for operation in operations] == ["delete", "create", "create"]
            assert operations[-1][1][0]["proposal_id"] == shared["id"]
    with owner_context("reviewer", "alpha"):
        pending, = store.list_by_status("proposed")
        assert _review(pending) == _review(shared) and pending["content"] == draft["content"]
        with pytest.raises(SkillConflict):
            store.promote(**review)
        store.promote(**_review(shared))
        live, = store.list_by_status("active")
        assert live["approvedDraftId"] == shared["id"] and live["approvedEtag"] == shared["etag"]
        store.retire(name=live["name"], category="cost", etag=live["etag"])
        assert not store.list_by_status("active")


@pytest.mark.parametrize("environment", ["production", "staging"])
def test_strict_share_refuses_cached_sqlite(monkeypatch, environment):
    store = skill_store.get_skill_store()
    with owner_context("writer", "alpha"):
        draft = _private_draft(store)
        with monkeypatch.context() as patch:
            patch.setenv("ENVIRONMENT", environment)
            patch.setenv("SKILLS_BACKEND", "cosmos")
            with pytest.raises(PersistenceUnavailableError):
                SkillFactory().share_private_draft(skill_name=draft["name"], category=draft["category"],
                    proposal_id=draft["id"], etag=draft["etag"], confirm_share=True)
        assert store.list_by_status("proposed") == [draft]


@pytest.mark.parametrize("environment", ["production", "staging"])
def test_private_review_screen_requires_author_then_admin(cosmos, monkeypatch, environment):
    from fastapi import FastAPI
    from starlette.testclient import TestClient

    from api.skill_factory_routes import router
    from auth.dependencies import get_current_user
    from services.owner_context import current_owner_id

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: {"user_id": current_owner_id()}
    monkeypatch.setenv("ENVIRONMENT", environment)
    monkeypatch.setenv("SKILL_ADMINS", "admin")
    monkeypatch.setattr("core.persistence_policy._ready_containers", {})
    readiness = Mock(side_effect=RuntimeError("private storage details"))
    monkeypatch.setattr(cosmos._container, "read", readiness, raising=False)
    factory = SkillFactory(llm_caller=lambda prompt: pytest.fail("unexpected model call"))
    monkeypatch.setattr("api.skill_factory_routes.get_skill_factory", lambda: factory)
    client = TestClient(app)
    url = "/api/skill-factory"
    fields = ("proposal_id", "skill_name", "category", "etag")
    with owner_context("writer", "alpha"):
        draft = _private_draft(cosmos)
        request = dict(skill_name=draft["name"], category=draft["category"], proposal_id=draft["id"],
                       etag=draft["etag"], confirm_share=True)
        unavailable = client.post(f"{url}/share", json=request)
        assert unavailable.status_code == 503 and "private storage details" not in unavailable.text
        assert not cosmos._container.batches and cosmos.list_by_status("proposed") == [draft]
        readiness.assert_called_once_with(timeout=5, connection_timeout=5)
        readiness.side_effect = None
        listing = client.get(f"{url}/proposed").json()
        preview, = listing["proposed"]
        assert not listing["can_manage"] and preview["private_draft"] is True
        assert preview["can_share"] and preview["can_withdraw"]
        assert preview["content"] == draft["content"] and preview["reason"] == draft["reason"]
        payload = {key: preview[key] for key in fields}
        confirmed = dict(payload, confirm_share=True)
        for action in ("promote", "reject", "retire"):
            assert client.post(f"{url}/{action}", json=payload).status_code == 403
        assert client.post(f"{url}/share", json=dict(confirmed, etag="stale")).status_code == 409
    with owner_context("admin", "alpha"):
        assert client.get(f"{url}/proposed").json()["proposed"] == []
        for action in ("share", "promote", "reject"):
            response = client.post(f"{url}/{action}", json=confirmed)
            assert response.status_code == 409
            assert "Reviewed steps" not in response.text and "Private notes" not in response.text
        assert not cosmos._container.batches
    with owner_context("writer", "alpha"):
        result = client.post(f"{url}/share", json=confirmed)
        assert result.status_code == 200 and result.json()["status"] == "proposed"
        assert result.json()["proposal_id"] != payload["proposal_id"]
        assert client.post(f"{url}/share", json=confirmed).status_code == 409
        shared = {key: result.json()[key] for key in fields}
        for action in ("promote", "reject", "retire"):
            assert client.post(f"{url}/{action}", json=shared).status_code == 403
    with owner_context("admin", "beta"):
        assert not client.get(f"{url}/proposed").json()["proposed"]
    with owner_context("admin", "alpha"):
        listing = client.get(f"{url}/proposed").json()
        pending, = listing["proposed"]
        assert listing["can_manage"] and not listing["active"]
        assert pending["private_draft"] is False and pending["content"] == draft["content"]
        assert not pending["can_share"] and not pending["can_withdraw"]
        assert {key: pending[key] for key in fields} == shared
        assert client.post(f"{url}/promote", json=shared).status_code == 200
        assert readiness.call_count == 2


@pytest.mark.parametrize("changes", [dict(action="update"), dict(observedActiveEtag="old"),
    dict(base_hash="old"), dict(authored_by="llm-rewrite"),
    dict(content=_content().replace("name:", "status: proposed-rewrite\nname:"))])
def test_legacy_rewrite_never_shared_as_create(cosmos, changes):
    with owner_context("writer", "alpha"):
        draft = _private_draft(cosmos, **changes)
        assert not SkillFactory().list_proposed_skills()[0]["can_share"]
        with pytest.raises(SkillConflict):
            cosmos.share(**_review(draft), confirm_share=True)
        assert cosmos.list_by_status("proposed") == [draft] and not cosmos._container.batches


@pytest.mark.parametrize("race", ["revision", "claim"])
def test_private_conversion_rolls_back_on_competing_write(cosmos, race):
    with owner_context("writer", "alpha"):
        draft = _private_draft(cosmos)
        container = cosmos._container
        key = draft["ownerId"], draft["id"]

        def intervene():
            if race == "revision":
                container.seed(**dict(container.items[key], content=_content() + " changed"))
            else:
                container.seed(id=skill_store._tenant_doc_id("claim", "cost", draft["name"]),
                               ownerId=draft["ownerId"], tenantId="alpha", proposal_id="other")

        container.before_batch = intervene
        with pytest.raises(SkillConflict):
            cosmos.share(**_review(draft), confirm_share=True)
        assert key in container.items and not cosmos.list_by_status("active")
        assert len(container.items) == (1 if race == "revision" else 2)
    with owner_context("reviewer", "alpha"):
        assert not cosmos.list_by_status("proposed")


def test_shared_partition_legacy_records_require_verified_matching_tenant(cosmos):
    container = cosmos._container
    for name, scope in (("alpha-cost", {"tenantId": "alpha"}), ("beta-cost", {"tenantId": "beta"}),
                        ("old-cost", {}), ("empty-cost", {"tenantId": ""})):
        container.seed(id=f"cost::{name}", ownerId="default", name=name, category="cost",
                       status="proposed", content=_content(name), **scope)
    assert [row["name"] for row in cosmos.list_by_status("proposed")] == ["old-cost"]
    with owner_context("owner", None), pytest.raises(PermissionError):
        cosmos.list_by_status("proposed")
    with owner_context("author", "alpha"):
        draft, = cosmos.list_by_status("proposed")
        assert draft["name"] == "alpha-cost"
        cosmos.promote(**_review(draft))
        live, = cosmos.list_by_status("active")
        assert live["id"] == "cost::alpha-cost" and live["ownerId"] == "default"
        assert len(container.batches[-1][1]) == 1
        assert container.batches[-1][1][0][2] == {"if_match_etag": draft["etag"]}
        with pytest.raises(SkillConflict):
            _propose(cosmos, "other", "alpha-cost")
    with owner_context("author", "beta"):
        assert not cosmos.list_by_status("active")
        with pytest.raises(SkillConflict):
            cosmos.retire(name=live["name"], category="cost", etag=live["etag"])
    with owner_context("other", "alpha"):
        cosmos.retire(name=live["name"], category="cost", etag=live["etag"])
        assert not cosmos.list_by_status("active")


def test_legacy_duplicates_require_resolution_before_approval(cosmos):
    for category in ("cost", "other"):
        cosmos._container.seed(id=f"{category}::review-costs", ownerId="default", name="review-costs",
                               category=category, status="proposed", content=_content())
    first, second = cosmos.list_by_status("proposed")
    with pytest.raises(SkillConflict):
        cosmos.promote(**_review(first))
    cosmos.reject(**_review(second))
    cosmos.promote(**_review(first))
    assert len(cosmos.list_by_status("active")) == 1


@pytest.mark.asyncio
async def test_packaged_update_preserves_resources_refreshes_replicas_and_retires(store, monkeypatch):
    name = "kql-authoring"
    clock = [10.0]
    monkeypatch.setattr(skill_catalog, "time", type("Clock", (), {"monotonic": lambda: clock[0]}))
    first = get_skills_provider()
    replica = skill_catalog._snapshots.copy()
    builtin = first._skills[name]
    draft = _update(store, name=name)
    assert draft["base_content"] == builtin.content and not draft["base_id"]
    assert get_skills_provider() is first
    store.promote(**_review(draft))
    current = get_skills_provider()
    assert len(current._skills) == len(first._skills)
    assert "Corrected steps" in current._load_skill(name)
    assert current._skills[name].path == builtin.path
    reference = "references/costs-schema.md"
    assert await current._read_skill_resource(name, reference) == await first._read_skill_resource(name, reference)
    entries = skill_catalog.snapshot("{skills}").entries
    live, = store.list_by_status("active")
    assert SkillFactory().list_active_skills()[0]["builtin_override"] is True
    assert next(row for row in entries if row["name"] == name)["builtin_override"] is True
    assert [row.get("etag") for row in entries if row["name"] == name] == [live["etag"]]
    assert live["approved_updates"] == 1
    with monkeypatch.context() as patch:
        patch.setattr(skill_catalog, "_snapshots", replica)
        clock[0] = 69.99
        assert get_skills_provider() is first
        clock[0] = 70
        assert "Corrected steps" in get_skills_provider()._load_skill(name)
    pending = _update(store, "Another edit", name)
    store.retire(name=name, category=live["category"], etag=live["etag"])
    assert get_skills_provider()._skills[name].content == builtin.content
    with pytest.raises(SkillConflict):
        store.promote(**_review(pending))
    store.reject(**_review(pending))
    assert _update(store, name=name)["base_content"] == builtin.content


def test_invalidated_snapshot_keeps_last_good_and_retries_immediately(cosmos, monkeypatch):
    cosmos.promote(**_review(_propose(cosmos)))
    good = get_skills_provider()
    cosmos.promote(**_review(_update(cosmos)))
    with monkeypatch.context() as patch:
        def offline(**kwargs):
            raise RuntimeError("offline")
        patch.setattr(cosmos._container, "query_items", offline)
        assert get_skills_provider() is good
    assert "Corrected steps" in get_skills_provider()._load_skill("review-costs")


def test_strict_current_snapshot_rejects_partial_query_without_losing_verified_skills(cosmos, monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "staging")
    monkeypatch.setattr("core.persistence_policy._ready_containers", {})
    monkeypatch.setattr(cosmos._container, "read", Mock(), raising=False)
    with owner_context("reviewer", "alpha"):
        cosmos.promote(**_review(_propose(cosmos)))
        verified = skill_catalog.snapshot("{skills}", require_current=True)
        query = cosmos._container.query_items

        def interrupted(**kwargs):
            yield from query(**kwargs)
            raise OSError("private details")

        monkeypatch.setattr(cosmos._container, "query_items", interrupted)
        with pytest.raises(PersistenceUnavailableError, match="Skill records unavailable") as error:
            skill_catalog.snapshot("{skills}", refresh=True, require_current=True)
        assert "private" not in str(error.value)
        assert skill_catalog.snapshot("{skills}", refresh=True) is verified
        assert "Reviewed steps" in verified.provider._load_skill("review-costs")
        assert "kql-authoring" in verified.provider._skills


def test_packaged_base_is_rechecked_without_using_snapshot(store, monkeypatch):
    draft = _update(store, name="kql-authoring")
    packaged = get_skills_provider()._skills["kql-authoring"]
    changed = skill_catalog.Skill(name=packaged.name, description=packaged.description,
                                  content=packaged.content + "\nNew release", path=packaged.path)
    monkeypatch.setattr(skill_catalog, "packaged_skills", lambda: [changed])
    with pytest.raises(SkillConflict):
        store.promote(**_review(draft))
    assert not store.list_by_status("active")


def test_snapshot_ttl_failure_and_cross_tenant_isolation(cosmos, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(skill_catalog, "time", type("Clock", (), {"monotonic": lambda: clock[0]}))
    with owner_context("reader", "alpha"):
        initial = get_skills_provider()
        cosmos._container.seed(id="cost::review-costs", ownerId="default", tenantId="alpha", name="review-costs",
                               category="cost", status="active", content=_content())
        clock[0] = 59.99
        assert get_skills_provider() is initial
        clock[0] = 60
        approved = get_skills_provider()
        assert "review-costs" in approved._skills
        def offline(**kwargs):
            raise RuntimeError("offline")
        monkeypatch.setattr(cosmos._container, "query_items", offline)
        clock[0] = 121
        assert get_skills_provider() is approved
        with pytest.raises(RuntimeError):
            cosmos.list_by_status("proposed")
    with owner_context("reader", "beta"):
        assert "review-costs" not in get_skills_provider()._skills


@pytest.mark.parametrize("result", [None, [], [{"statusCode": 412}], [{"statusCode": 204}]])
def test_unconfirmed_cosmos_batch_never_reports_success(cosmos, monkeypatch, result):
    draft = _propose(cosmos)
    monkeypatch.setattr(cosmos._container, "execute_item_batch", lambda **kwargs: result)
    with pytest.raises(PersistenceUnavailableError):
        cosmos.promote(**_review(draft))
    assert not cosmos.list_by_status("active")
    assert cosmos.list_by_status("proposed")[0]["id"] == draft["id"]


@pytest.mark.parametrize("problem", ["entry", "status", "delete", "body", "etag", "header", "claim", "counter"])
@pytest.mark.parametrize("committed", [False, True])
def test_malformed_success_requires_exact_point_confirmation(cosmos, monkeypatch, problem, committed):
    draft = _propose(cosmos)
    container = cosmos._container
    execute = container.execute_item_batch if committed else deepcopy(container).execute_item_batch

    def malformed(**kwargs):
        results = execute(**kwargs)
        if problem == "entry":
            results[1] = "private response"
        elif problem == "status":
            results[1]["statusCode"] = 200
        elif problem == "delete":
            results[0]["resourceBody"] = {"unexpected": "private response"}
        elif problem == "body":
            results[1]["resourceBody"]["content"] = "private response"
        elif problem == "etag":
            results[1]["eTag"] = results[1]["resourceBody"].pop("_etag")
        elif problem == "header":
            results[1]["eTag"] = "private response"
        elif problem == "claim":
            results[2]["resourceBody"]["proposal_id"] = "private response"
        else:
            results[-1]["resourceBody"]["count"] = True
        return results

    batch = Mock(side_effect=malformed)
    read = Mock(wraps=container.read_item)
    monkeypatch.setattr(container, "execute_item_batch", batch)
    monkeypatch.setattr(container, "read_item", read)
    if committed:
        cosmos.promote(**_review(draft))
        live, = cosmos.list_by_status("active")
        assert live["content"] == draft["content"] and not cosmos.list_by_status("proposed")
    else:
        with pytest.raises(PersistenceUnavailableError, match="outcome unknown") as error:
            cosmos.promote(**_review(draft))
        assert "private" not in str(error.value) and not cosmos.list_by_status("active")
    batch.assert_called_once()
    read.assert_called_with(item=skill_store._tenant_doc_id("active", "cost", draft["name"]),
                            partition_key=draft["ownerId"])


@pytest.mark.parametrize("action", ["propose", "share", "withdraw", "promote", "update", "retire", "reject"])
@pytest.mark.parametrize("committed", [False, True])
def test_lost_batch_reply_is_never_replayed(cosmos, monkeypatch, action, committed):
    container = cosmos._container
    execute = container.execute_item_batch

    def lose_reply(**kwargs):
        if committed:
            execute(**kwargs)
        raise TimeoutError("private transport details")

    with owner_context("writer", "alpha"):
        if action in ("share", "withdraw"):
            draft = _private_draft(cosmos)
        elif action in ("promote", "reject"):
            draft = _propose(cosmos)
        elif action == "retire":
            cosmos.promote(**_review(_propose(cosmos)))
            draft, = cosmos.list_by_status("active")
        elif action == "update":
            cosmos.promote(**_review(_propose(cosmos)))
            draft = _update(cosmos)

        def submit():
            if action == "propose":
                return _propose(cosmos)
            if action == "share":
                return cosmos.share(**_review(draft), confirm_share=True)
            if action == "withdraw":
                return cosmos.withdraw(**_review(draft), confirm_withdraw=True)
            if action == "retire":
                return cosmos.retire(name=draft["name"], category="cost", etag=draft["etag"])
            if action == "reject":
                return cosmos.reject(**_review(draft))
            return cosmos.promote(**_review(draft))

        batch = Mock(side_effect=lose_reply)
        monkeypatch.setattr(container, "execute_item_batch", batch)
        before = deepcopy(container.items)
        if not committed:
            with pytest.raises(skill_store.SkillOutcomeUnknown, match="outcome unknown") as error:
                submit()
            assert "private" not in str(error.value) and container.items == before
        elif action in ("share", "propose"):
            recovered = submit()
            pending, = cosmos.list_by_status("proposed")
            assert _review(recovered) == _review(pending) and pending["content"] == _content()
        elif action in ("retire", "reject", "withdraw"):
            submit()
            proof, = container.items.values()
            assert proof["operationId"] and "content" not in proof
            assert not cosmos.list_by_status("active") and not cosmos.list_by_status("proposed")
        else:
            submit()
            live, = cosmos.list_by_status("active")
            assert live["approvedDraftId"] == draft["id"] and live["approvedEtag"] == draft["etag"]
            assert live["operationId"] != draft["operationId"]
            assert live["approved_updates"] == int(action == "update")
            with pytest.raises(SkillConflict):
                submit()
        batch.assert_called_once()


@pytest.mark.parametrize("action", ["promote", "retire", "reject", "withdraw", "share", "improve",
                                    "create-tool", "update-tool"])
def test_unknown_commit_is_sanitized_and_reconciled_without_replay(cosmos, skill_client, monkeypatch, action):
    container = cosmos._container
    execute = container.execute_item_batch

    def lose_confirmation(**kwargs):
        execute(**kwargs)
        monkeypatch.setattr(container, "read_item", Mock(side_effect=OSError("private read details")))
        raise TimeoutError("private write details")

    owner = "writer" if action in ("share", "withdraw") else "admin"
    with owner_context(owner, "alpha"):
        url = f"/api/skill-factory/{action}"
        if action in ("withdraw", "share"):
            draft = _private_draft(cosmos)
        elif action in ("promote", "reject"):
            draft = _propose(cosmos)
        elif action in ("retire", "improve", "update-tool"):
            cosmos.promote(**_review(_propose(cosmos)))
            draft, = cosmos.list_by_status("active")
        get_skills_provider()
        assert skill_catalog._snapshots["alpha"].expires > 0
        batch = Mock(side_effect=lose_confirmation)
        monkeypatch.setattr(container, "execute_item_batch", batch)
        if action == "create-tool":
            message = propose_new_skill("review-costs", "cost", "Review costs", "Query", "Example")
        elif action == "update-tool":
            message = propose_skill_update("review-costs", "Validate totals", "Correction")
        else:
            payload = dict(skill_name=draft["name"], category="cost", etag=draft["etag"])
            if action == "improve":
                url = "/api/skill-eval/improve"
                payload = dict(skill_name="review-costs", change="Validate totals", reason="Correction")
            elif action != "retire":
                payload["proposal_id"] = draft["id"]
                if action in ("withdraw", "share"):
                    payload[f"confirm_{action}"] = True
            response = skill_client.post(url, json=payload)
            assert response.status_code == 503 and "private" not in response.text
            detail = response.json()["detail"]
            assert detail["code"] == "outcome_unknown"
            message = detail["message"]
        assert "outcome unknown" in message and "before retrying" in message
        assert not any(word in message.lower() for word in ("private", "failed", "success"))
        assert skill_catalog._snapshots["alpha"].expires == 0
        batch.assert_called_once()
        listing = skill_client.get("/api/skill-factory/proposed").json()
        assert bool(listing["proposed"]) == (action in ("improve", "share", "create-tool", "update-tool"))
        assert all(row["private_draft"] == (action in ("improve", "create-tool", "update-tool"))
                   for row in listing["proposed"])
        assert ("review-costs" in get_skills_provider()._skills) == (action in ("promote", "improve", "update-tool"))
        assert skill_client.get("/api/skills/health").json()["status"] == "ok"


@pytest.mark.parametrize("failure", ["readiness", "rejected"])
def test_definitive_storage_error_is_not_unknown(cosmos, skill_client, monkeypatch, failure):
    with owner_context("admin", "alpha"):
        draft = _propose(cosmos)
        monkeypatch.setenv("ENVIRONMENT", "production")
        monkeypatch.setattr("core.persistence_policy._ready_containers", {})
        readiness = Mock(side_effect=OSError("private storage details") if failure == "readiness" else None)
        monkeypatch.setattr(cosmos._container, "read", readiness, raising=False)
        batch = Mock(side_effect=BatchError(403))
        monkeypatch.setattr(cosmos._container, "execute_item_batch", batch)
        payload = dict(skill_name=draft["name"], category="cost", proposal_id=draft["id"], etag=draft["etag"])
        response = skill_client.post("/api/skill-factory/promote", json=payload)
        assert response.status_code == 503 and response.json() == {"detail": "Skill persistence unavailable"}
        assert batch.call_count == int(failure == "rejected")
        assert skill_client.get("/api/skills/health").json()["status"] == "ok"
        assert not cosmos.list_by_status("active") and cosmos.list_by_status("proposed")


@pytest.mark.parametrize("field", ["approvedDraftId", "approvedEtag", "content", "operationId",
                                   "tenantId", "ownerId", "_etag", "offline"])
def test_uncertain_publication_needs_exact_live_write(cosmos, monkeypatch, field):
    draft = _propose(cosmos)
    container = cosmos._container
    read_item = container.read_item
    execute = container.execute_item_batch

    def stale_read(**kwargs):
        if field == "offline":
            raise OSError("private read details")
        return dict(read_item(**kwargs), **{field: "*" if field == "_etag" else "unrelated"})

    def timeout(**kwargs):
        execute(**kwargs)
        monkeypatch.setattr(container, "read_item", stale_read)
        raise TimeoutError("private write details")

    batch = Mock(side_effect=timeout)
    monkeypatch.setattr(container, "execute_item_batch", batch)
    with pytest.raises(PersistenceUnavailableError, match="outcome unknown") as error:
        cosmos.promote(**_review(draft))
    assert "private" not in str(error.value)
    batch.assert_called_once()


@pytest.mark.parametrize("category", ["../outside", "..\\outside", ".", "..", "_proposed", "_PROPOSED", "C:escape", "CON", "name.", "name/child", "name\\child"])
def test_generator_rejects_unsafe_categories_without_side_effects(tmp_path, monkeypatch, category):
    monkeypatch.setattr(skill_store, "get_skill_store", lambda: pytest.fail("store accessed"))
    generator = SmartSkillGenerator(tmp_path / "catalog", llm_caller=lambda prompt: pytest.fail("LLM called"))
    args = dict(skill_name="example", category=category)
    result = generator.generate_proposed_skill(**args, description="desc", workflow_steps=[], examples=[], tags=[])
    assert not result["success"]
    assert not generator.promote_skill(**args, proposal_id="one", etag="v1")["success"]
    assert not generator.reject_proposed(**args, proposal_id="one", etag="v1")["success"]
    assert not generator.retire_skill(**args, etag="v1")["success"]
    assert not (tmp_path / "catalog").exists()


@pytest.fixture
def bound_skill_author():
    with owner_context("author", "alpha"):
        yield


def test_manual_proposal_records_authoring_and_factory_delegates(tmp_path, monkeypatch, bound_skill_author):
    prompts = []
    factory = SkillFactory(llm_caller=lambda prompt: prompts.append(prompt) or "# Body")
    monkeypatch.setattr("services.skill_factory.get_skill_factory", lambda: factory)
    args = ("Cost Check", "cost-analysis", "Review costs", " Query costs | Analyze drivers ",
            " Show costs | Explain changes ", "cost|analysis")
    message = propose_new_skill(*args)
    assert "proposed successfully" in message and "authored by llm" in message
    assert all(value in prompts[0] for value in ("cost-check", "Review costs", "1. Query costs",
              "2. Analyze drivers", "- Show costs", "- Explain changes"))
    assert "already exists" in propose_new_skill(*args)
    assert len(prompts) == 1
    assert "workflow_steps must contain at least one step" in propose_new_skill("Another", "cost", "Review", " | ", "")
    draft, = factory.list_proposed_skills()
    assert draft["skill_name"] == "cost-check" and "status: proposed" in draft["content"]
    assert factory.skill_already_exists("cost-check", "other")
    shared = factory.share_private_draft(skill_name=draft["skill_name"], category="cost-analysis",
                                        proposal_id=draft["proposal_id"], etag=draft["etag"], confirm_share=True)
    assert factory.promote_skill("Cost Check", "cost-analysis", proposal_id=shared["proposal_id"], etag=shared["etag"])["status"] == "active"
    assert factory.list_proposed_skills() == []
    live, = skill_store.get_skill_store().list_by_status("active")
    assert live["content"] == draft["content"] and live["status"] == "active"
    assert "already exists" in propose_new_skill(*args)
    assert factory.retire_skill("Cost Check", "cost-analysis", etag=live["etag"])["success"]
    assert "proposed successfully" in propose_new_skill(*args)
    next_draft, = factory.list_proposed_skills()
    shared = factory.share_private_draft(skill_name=next_draft["skill_name"], category="cost-analysis",
                                        proposal_id=next_draft["proposal_id"], etag=next_draft["etag"], confirm_share=True)
    assert factory.reject_proposed_skill("Cost Check", "cost-analysis", proposal_id=shared["proposal_id"], etag=shared["etag"])["success"]
    assert not factory.list_proposed_skills() and not list(tmp_path.rglob("SKILL.md"))


@pytest.mark.parametrize("caller", [None, lambda prompt: "", lambda prompt: (_ for _ in ()).throw(RuntimeError("offline"))])
def test_manual_proposal_requires_successful_authoring(tmp_path, caller):
    generator = SmartSkillGenerator(tmp_path, llm_caller=caller)
    result = generator.generate_proposed_skill(skill_name="example", category="cost-analysis",
                                               description="desc", workflow_steps=[], examples=[], tags=[])
    assert not result["success"] and not generator.list_proposed()
    assert not list(tmp_path.rglob("SKILL.md"))


@pytest.mark.asyncio
async def test_manifest_is_complete_and_packaged_resources_are_loadable():
    from pathlib import PurePosixPath

    provider = get_skills_provider()
    manifest = json.loads(skill_catalog._MANIFEST.read_text(encoding="utf-8"))
    docker = (skill_catalog._BACKEND / ".dockerignore").read_text().splitlines()
    assert "skills_catalog/**" in docker
    allowed = {entry.removeprefix("!skills_catalog/") for entry in docker if entry.startswith("!skills_catalog/")}
    parents = {
        parent.as_posix() for path in manifest for parent in PurePosixPath(path).parents if parent.parts
    }
    assert allowed == set(manifest) | parents
    for path in manifest:
        if path.endswith("/SKILL.md"):
            skill = provider._skills[path.split("/")[-2]]
            assert skill.path == (skill_catalog._CATALOG / path).parent
    reference = "references/costs-schema.md"
    expected = (skill_catalog._CATALOG / "kql-authoring" / reference).read_text(encoding="utf-8")
    resource = await provider._read_skill_resource("kql-authoring", reference)
    assert expected.strip() in resource


@pytest.mark.parametrize("problem", ["duplicate-metadata", "wrong-name", "digest", "resource", "duplicate-root"])
def test_bad_packaged_skill_does_not_discard_verified_sibling(tmp_path, monkeypatch, caplog, problem):
    catalog = tmp_path / "catalog"
    manifest = tmp_path / "manifest.json"
    bad = _content("bad-skill")
    if problem == "duplicate-metadata":
        bad = bad.replace("description:", "description: Duplicate\ndescription:")
    if problem == "wrong-name":
        bad = _content("other-name")
    files = {"bad-skill/SKILL.md": bad, "nested/good-skill/SKILL.md": _content("good-skill"),
             "nested/good-skill/references/steps.md": "Verified steps"}
    if problem == "duplicate-root":
        files["nested/bad-skill/SKILL.md"] = bad
    if problem == "resource":
        files["bad-skill/references/steps.md"] = "Original steps"
    for relative, content in files.items():
        path = catalog / relative
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(content.encode())
    manifest.write_text(json.dumps({key: hashlib.sha256(value.encode()).hexdigest()
                                    for key, value in files.items()}), encoding="utf-8")
    if problem in ("digest", "resource"):
        relative = "SKILL.md" if problem == "digest" else "references/steps.md"
        (catalog / "bad-skill" / relative).write_text("Unverified text")
    monkeypatch.setattr(skill_catalog, "_CATALOG", catalog)
    monkeypatch.setattr(skill_catalog, "_MANIFEST", manifest)
    verified, = skill_catalog.packaged_skills()
    assert verified.name == "good-skill" and verified.resources[0].content == "Verified steps"
    assert "Skipping invalid or duplicate packaged skill: bad-skill" in caplog.text
    assert "Unverified text" not in caplog.text


def test_packaged_read_error_retains_only_same_tenant_snapshot_and_retries(cosmos, monkeypatch):
    with owner_context("author", "alpha"):
        cosmos.promote(**_review(_propose(cosmos)))
        previous = get_skills_provider()
        skill_catalog.invalidate("alpha")
        with monkeypatch.context() as patch:
            def offline(relative, digest):
                raise OSError("offline")

            patch.setattr(skill_catalog, "_read_packaged_file", offline)
            assert get_skills_provider() is previous
            assert "review-costs" in previous._skills
            with owner_context("reader", "beta"):
                assert not get_skills_provider()._skills
        refreshed = get_skills_provider()
        assert refreshed is not previous and "review-costs" in refreshed._skills


def test_ignore_unlisted_files_and_reject_linked_or_tampered_files(tmp_path, monkeypatch):
    catalog = tmp_path / "catalog"
    skill = catalog / "review-costs" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(_content(), encoding="utf-8")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"review-costs/SKILL.md": hashlib.sha256(_content().encode()).hexdigest()}))
    monkeypatch.setattr(skill_catalog, "_CATALOG", catalog)
    monkeypatch.setattr(skill_catalog, "_MANIFEST", manifest)
    for category in ("good-category", "bad.category", "linked"):
        unlisted = catalog / "_proposed" / category / "example" / "SKILL.md"
        unlisted.parent.mkdir(parents=True)
        unlisted.write_text(_content("example"))
    assert [item.name for item in skill_catalog.packaged_skills()] == ["review-costs"]
    assert SmartSkillGenerator(catalog).list_proposed() == []
    with monkeypatch.context() as patch:
        patch.setattr(type(skill), "is_symlink", lambda path: path == skill.parent)
        with pytest.raises(ValueError):
            skill_catalog.packaged_skills()
    skill.write_text("edited")
    with pytest.raises(ValueError):
        skill_catalog.packaged_skills()
    assert unlisted.read_text() == _content("example")
