"""Identity isolation against real stores, with local SQLite and fake Cosmos I/O."""

import copy
import json
import sqlite3

import pytest

from services import mcp_server_store, memory_store
from services.mcp_server_store_cosmos import CosmosMcpServerStore
from services.memory_store_cosmos import CosmosMemoryStore
from services.owner_context import owner_context


class FakeContainer:
    def __init__(self):
        self.docs = {}

    def create_item(self, body):
        key = (body["ownerId"], body["id"])
        if key in self.docs:
            raise ValueError("conflict")
        self.docs[key] = {**copy.deepcopy(body), "_etag": "1"}
        return body

    def upsert_item(self, body):
        self.docs[(body["ownerId"], body["id"])] = copy.deepcopy(body)
        return body

    def read_item(self, item, partition_key):
        if (partition_key, item) not in self.docs and item == "mcp-admin-policy":
            from azure.cosmos.exceptions import CosmosResourceNotFoundError

            raise CosmosResourceNotFoundError(status_code=404)
        return copy.deepcopy(self.docs[(partition_key, item)])

    def replace_item(self, item, body, **kwargs):
        assert (body["ownerId"], item) in self.docs
        if kwargs:
            assert kwargs["etag"] == self.docs[(body["ownerId"], item)]["_etag"]
        self.docs[(body["ownerId"], item)] = {**copy.deepcopy(body), "_etag": "2"}

    def delete_item(self, item, partition_key, **kwargs):
        if kwargs:
            from azure.core import MatchConditions

            assert kwargs["match_condition"] == MatchConditions.IfNotModified
            if self.docs[(partition_key, item)]["_etag"] != kwargs["etag"]:
                raise RuntimeError("precondition failed")
        del self.docs[(partition_key, item)]

    def query_items(self, query, parameters, partition_key):
        params = {p["name"]: p["value"] for p in parameters}
        assert "@tenant" in params and "c.tenantId = @tenant" in query
        docs = [
            copy.deepcopy(d)
            for (owner, _), d in self.docs.items()
            if owner == partition_key and d.get("tenantId", "default") == params["@tenant"]
        ]
        for param, field in (("@scope", "scope"), ("@t", "docType")):
            if param in params:
                docs = [d for d in docs if d.get(field) == params[param]]
        if "@needle" in params:
            docs = [d for d in docs if params["@needle"] in d.get("content", "").lower()]
        if "@note" in params:
            assert "c.content = @note" in query and "TOP 2" in query
            return [doc for doc in docs if doc.get("content") == params["@note"]][:2]
        docs.sort(key=lambda d: d.get("created_at", ""), reverse="DESC" in query)
        return docs[:1] if "LIMIT 1" in query else docs


@pytest.fixture(params=["sqlite", "cosmos"])
def stores(request, tmp_path, monkeypatch):
    from core import config

    monkeypatch.setattr(config, "ENTRA_TENANT_ID", "")
    monkeypatch.delenv("MEMORY_STORE_DISABLE", raising=False)
    monkeypatch.delenv("MCP_SERVER_STORE_DISABLE", raising=False)
    if request.param == "sqlite":
        return (
            memory_store.SQLiteMemoryStore(tmp_path / "store.sqlite"),
            mcp_server_store.SqliteMcpServerStore(tmp_path / "store.sqlite"),
        )
    memory = CosmosMemoryStore.__new__(CosmosMemoryStore)
    memory._container = FakeContainer()
    catalog = CosmosMcpServerStore.__new__(CosmosMcpServerStore)
    catalog._container = FakeContainer()
    return memory, catalog


@pytest.mark.parametrize("scope", ["user", "agent"])
def test_forget_requires_one_exact_current_revision(stores, scope):
    memory, _ = stores
    note = "Default 100%_EUR"
    with owner_context("alice", "tenant"):
        memory.add(scope, note)
        memory.add(scope, note + " extra")
        for invalid in ("", "EUR", "%", note.lower(), " " + note, "missing"):
            assert memory.forget_target(invalid) is None
        target = memory.forget_target(note)
        assert target and target.scope == scope
    for identity in (("bob", "tenant"), ("alice", "other")):
        with owner_context(*identity):
            assert memory.forget_target(note) is None
            memory.add(scope, note)
            assert not memory.forget_exact(note, target)
    with owner_context("alice", "tenant"):
        assert not memory.forget_exact(note + " extra", target)
        assert memory.forget_exact(note, target)
        assert [entry.content for entry in memory.list_entries(scope)] == [note + " extra"]
        assert not memory.forget_exact(note, None)
        assert memory.reset(scope) == 1
        memory.add(scope, note)
        assert not memory.forget_exact(note, target)
        current = memory.forget_target(note)
        assert current is not None
        assert memory.replace(scope, note, note, kind="correction") is not None
        assert not memory.forget_exact(note, current)
        current = memory.forget_target(note)
        assert current is not None
        memory.add("user" if scope == "agent" else "agent", note)
        assert memory.forget_target(note) is None
        assert not memory.forget_exact(note, current)
        memory.add(scope, note)
        assert memory.forget_target(note) is None
    for identity in (("bob", "tenant"), ("alice", "other")):
        with owner_context(*identity):
            assert memory.forget_target(note) is not None


def test_cosmos_forget_refuses_race_at_delete(monkeypatch):
    memory = CosmosMemoryStore.__new__(CosmosMemoryStore)
    container = memory._container = FakeContainer()
    delete = container.delete_item

    def race(item, partition_key, **kwargs):
        container.docs[(partition_key, item)]["_etag"] = "changed"
        delete(item, partition_key, **kwargs)

    monkeypatch.delenv("MEMORY_STORE_DISABLE", raising=False)
    monkeypatch.setattr(container, "delete_item", race)
    with owner_context("alice", "tenant"):
        memory.add("user", "exact")
        target = memory.forget_target("exact")
        assert not memory.forget_exact("exact", target)
        assert memory.forget_target("exact").revision == "changed"


def test_profile_read_failure_is_not_a_clear(stores, monkeypatch):
    memory, _ = stores
    monkeypatch.setattr(memory_store, "get_memory_store", lambda: memory)

    def unavailable(*args, **kwargs):
        raise RuntimeError("storage unavailable")

    if isinstance(memory, CosmosMemoryStore):
        monkeypatch.setattr(memory._container, "query_items", unavailable)
    else:
        monkeypatch.setattr(memory, "_connect", unavailable)
    assert memory.list_entries("agent") == []
    with pytest.raises(RuntimeError, match="storage unavailable"):
        memory_store.render_memory_block()


@pytest.mark.parametrize("foreign", [("bob", "tenant1"), ("alice", "tenant2")])
def test_all_operations_are_owner_and_tenant_scoped(stores, foreign):
    memory, catalog = stores
    with owner_context("alice", "tenant1"):
        entry = memory.add(
            "user",
            "Preferred subscription alpha",
            kind="preference",
            source_url="https://example.com",
        )
        assert entry is not None
        memory.add("agent", "Avoid guessing")
        server = catalog.add("Same Name", "https://one.example/mcp", bearer_token="synthetic-one")
        assert catalog.set_builtin_enabled("builtin", False)
    with owner_context(*foreign):
        assert memory.list_entries("user") == []
        assert memory.stats()["agent"]["count"] == 0
        assert memory.find_similar("user", "Preferred subscription alpha") is None
        assert memory.replace("user", "subscription", "foreign") is None
        assert not memory.remove("user", "subscription")
        assert memory.reset("agent") == 0
        assert catalog.list_custom() == []
        assert catalog.get_custom(server.key) is None
        assert catalog.update(server.key, bearer_token="foreign") is None
        assert catalog.set_enabled(server.key, False) is None
        assert not catalog.remove(server.key)
        assert catalog.builtin_overrides() == {}
        own, status = memory.add_deduped("user", "Preferred subscription alpha")
        assert status == "added"
        same = catalog.add("Same Name", "https://two.example/mcp", bearer_token="synthetic-two")
        assert same.key == server.key
        other = catalog.add("Same Name", "https://three.example/mcp")
        assert other.key != same.key
        assert catalog.set_builtin_enabled("builtin", True)
        assert catalog.set_enabled(same.key, False).enabled is False
        assert catalog.set_auth_connection(same.key, True, "foreign-principal").auth_connected
        assert catalog.update(same.key, name="Updated").name == "Updated"
        assert catalog.remove(other.key)
        assert memory.remove("user", "subscription")
    with owner_context("alice", "tenant1"):
        assert memory.stats()["user"]["count"] == 1
        assert memory.stats()["agent"]["count"] == 1
        assert memory.add_deduped("user", "Preferred subscription alpha")[1] == "duplicate"
        changed = memory.replace("user", "alpha", "Preferred subscription beta")
        assert changed.kind == "preference" and changed.source_url == "https://example.com"
        assert catalog.get_custom(server.key).bearer_token == "synthetic-one"
        assert catalog.get_custom(server.key).enabled
        assert catalog.builtin_overrides()["builtin"] is False
        assert memory.reset("user") == 1
        assert catalog.remove(server.key)


def test_admin_policy_shared_only_within_explicit_scope(stores):
    _, catalog = stores
    record = {"status": "approved", "url": "https://example.test/mcp", "allowed_tools": ["search"]}
    with owner_context("alice", "tenant1"):
        assert catalog.connection_approvals("tenant1-project1") == {}
        catalog.save_connection_approval("tenant1-project1", "connection", record)
    with owner_context("bob", "tenant1"):
        assert catalog.connection_approvals("tenant1-project1") == {"connection": record}
        catalog.save_connection_approval("tenant1-project1", "connection", {"status": "revoked"})
        assert catalog.connection_approvals("tenant1-project1")["connection"]["status"] == "revoked"
        assert catalog.connection_approvals("tenant2-project1") == {}
        assert catalog.connection_approvals("tenant1-project2") == {}


def test_admin_policy_storage_errors_are_not_empty_policy(stores, monkeypatch):
    _, catalog = stores
    monkeypatch.setenv("MCP_SERVER_STORE_DISABLE", "true")
    with pytest.raises(RuntimeError):
        catalog.connection_approvals("scope")
    with pytest.raises(RuntimeError):
        catalog.save_connection_approval("scope", "connection", {})


def legacy_database(path):
    with sqlite3.connect(path) as conn:
        conn.executescript("""
        CREATE TABLE memory_entries(id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL,
            content TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            kind TEXT, verified_at TEXT, source_url TEXT);
        INSERT INTO memory_entries VALUES(17, 'user', 'Legacy memory', 'created', 'updated',
            'correction', 'verified', 'source');
        CREATE TABLE mcp_servers(key TEXT PRIMARY KEY, name TEXT NOT NULL, url TEXT NOT NULL,
            transport TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, approval_mode TEXT,
            bearer_token TEXT, timeout_seconds INTEGER, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        INSERT INTO mcp_servers VALUES('legacy', 'Legacy', 'https://example.com/mcp', 'sse', 0,
            'always', 'synthetic-legacy-token', 13, 'created', 'updated');
        CREATE TABLE mcp_builtin_overrides(key TEXT PRIMARY KEY, enabled INTEGER NOT NULL, updated_at TEXT NOT NULL);
        INSERT INTO mcp_builtin_overrides VALUES('builtin', 0, 'updated');
        """)


def test_migration_reserved_identity_idempotent_and_standalone(tmp_path):
    path = tmp_path / "legacy.sqlite"
    legacy_database(path)
    for _ in range(2):
        memory = memory_store.SQLiteMemoryStore(path)
        catalog = mcp_server_store.SqliteMcpServerStore(path)
        with owner_context("first-login", "first-tenant"):
            assert memory.list_entries("user") == []
            assert catalog.list_custom() == []
            assert catalog.builtin_overrides() == {}
        with owner_context("default", "default"):
            entry = memory.list_entries("user")[0]
            assert entry.id == 17 and entry.kind == "correction" and entry.verified_at == "verified"
            server = catalog.get_custom("legacy")
            assert server.bearer_token == "synthetic-legacy-token" and server.timeout_seconds == 13
            assert server.created_at == "created" and not server.enabled
            assert server.execution_mode == "local" and server.allowed_tools == []
            assert server.project_connection_id is None and server.static_headers == {}
            assert catalog.builtin_overrides() == {"builtin": False}
    with sqlite3.connect(path) as conn:
        pk = {r[1] for r in conn.execute("PRAGMA table_info(mcp_servers)") if r[5]}
        assert pk == {"owner_id", "tenant_id", "key"}


def test_catalog_migration_rolls_back_on_failure(tmp_path, monkeypatch):
    path = tmp_path / "legacy.sqlite"
    legacy_database(path)
    real_migration = mcp_server_store.migrate_catalog_table

    def fail_after_rebuild(*args):
        real_migration(*args)
        raise RuntimeError("synthetic migration interruption")

    monkeypatch.setattr(mcp_server_store, "migrate_catalog_table", fail_after_rebuild)
    with pytest.raises(RuntimeError):
        mcp_server_store.SqliteMcpServerStore(path)._ensure_schema()
    with sqlite3.connect(path) as conn:
        assert (
            conn.execute("SELECT bearer_token FROM mcp_servers").fetchone()[0]
            == "synthetic-legacy-token"
        )
        assert not any(r[1] == "owner_id" for r in conn.execute("PRAGMA table_info(mcp_servers)"))


def test_cosmos_legacy_catalog_point_reads_are_tenant_checked():
    catalog = CosmosMcpServerStore.__new__(CosmosMcpServerStore)
    catalog._container = FakeContainer()
    catalog._container.create_item(
        {
            "id": "server::legacy",
            "ownerId": "alice",
            "tenantId": "tenant1",
            "key": "legacy",
            "name": "Legacy",
        }
    )
    with owner_context("alice", "tenant2"):
        assert catalog.get_custom("legacy") is None
        assert not catalog.remove("legacy")
    with owner_context("alice", "tenant1"):
        assert catalog.get_custom("legacy").name == "Legacy"
        assert catalog.update("legacy", url="https://example.com/mcp").name == "Legacy"
        assert catalog.remove("legacy")


def test_factories_keep_isolated_sqlite_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("MEMORY_BACKEND", "cosmos")
    monkeypatch.setenv("MCP_STORE_BACKEND", "cosmos")
    monkeypatch.setenv("SKILL_EVAL_DB", str(tmp_path / "fallback.sqlite"))
    monkeypatch.delenv("COSMOS_ENDPOINT", raising=False)
    memory = memory_store._build_store()
    catalog = mcp_server_store._build_store()
    assert isinstance(memory, memory_store.SQLiteMemoryStore)
    assert isinstance(catalog, mcp_server_store.SqliteMcpServerStore)
    with owner_context("default", "default"):
        assert memory.add("user", "Standalone note")
        assert catalog.add("Standalone", "https://example.com")
    with owner_context("logged-in", "tenant"):
        assert memory.list_entries("user") == []
        assert catalog.list_custom() == []


@pytest.mark.parametrize("foreign", [("bob", "tenant1"), ("alice", "tenant2")])
def test_native_catalog_roundtrip_update_and_identity_parity(stores, monkeypatch, foreign):
    _, catalog = stores
    url = "https://mcp.management.azure.com/"
    monkeypatch.setenv("HARIS_FOUNDRY_MCP_CONNECTIONS", json.dumps({"arm": {"url": url}}))
    with owner_context("alice", "tenant1"):
        created = catalog.add("ARM", url, execution_mode="foundry", project_connection_id="arm",
                              allowed_tools=["cost_query"], headers={"x-mcp-toolset": "CostManagement"})
        assert catalog.get_custom(created.key).to_dict() == created.to_dict()
        updated = catalog.update(created.key, name="Costs", allowed_tools=["get_budgets"])
        assert updated.name == "Costs" and updated.allowed_tools == ["get_budgets"]
        assert updated.static_headers == {"x-mcp-toolset": "CostManagement"}
        assert updated.approval_mode == "always" and not updated.to_dict()["has_token"]
        for fields in ({"headers": {"Authorization": "secret"}}, {"allowed_tools": ["create_budget"]},
                       {"bearer_token": "secret"}, {"project_connection_id": None}):
            with pytest.raises(ValueError):
                catalog.update(created.key, **fields)
    with owner_context(*foreign):
        assert catalog.get_custom(created.key) is None
        assert catalog.list_custom() == []
        assert catalog.update(created.key, name="foreign") is None
        assert not catalog.remove(created.key)
    with owner_context("alice", "tenant1"):
        assert catalog.get_custom(created.key).name == "Costs"
        monkeypatch.setenv("HARIS_FOUNDRY_MCP_CONNECTIONS", "{}")
        with pytest.raises(ValueError):
            catalog.update(created.key, enabled=True)
        assert catalog.remove(created.key)
