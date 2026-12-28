"""
Unit tests for the swappable memory backend design.

These tests do NOT require Azure or the azure-cosmos SDK. They verify:

  1. The shared, backend-agnostic logic on ``_BaseMemoryStore``
     (``get``, ``find_similar``, ``add_deduped``) works through ANY backend
     that implements the storage primitives — proven via a tiny in-memory
     fake backend. This is exactly the logic ``CosmosMemoryStore`` inherits.

  2. The ``get_memory_store()`` factory selects SQLite by default and falls
     back to SQLite (gracefully, no crash) when ``MEMORY_BACKEND=cosmos`` is
     requested but Cosmos cannot initialise (e.g. COSMOS_ENDPOINT missing).
"""

import importlib
import itertools
from datetime import datetime, timezone

import pytest


def _reload_ms(monkeypatch, tmp_path):
    db_path = tmp_path / "skill_eval.sqlite"
    monkeypatch.setenv("SKILL_EVAL_DB", str(db_path))
    monkeypatch.delenv("MEMORY_STORE_DISABLE", raising=False)
    import services.memory_store as ms
    importlib.reload(ms)
    return ms


class _FakeBackend:
    """Minimal in-memory backend implementing only the storage primitives.

    Combined with ``_BaseMemoryStore`` it proves the shared logic is truly
    backend-agnostic — the same code path ``CosmosMemoryStore`` relies on.
    """

    def __init__(self, base_cls, valid_scopes):
        # Build a concrete class mixing the real base with this fake's storage.
        self._rows = {s: [] for s in valid_scopes}
        self._ids = itertools.count(1)
        self.db_path = "fake://memory"

    def list_entries(self, scope):
        from services.memory_store import MemoryEntry, VALID_SCOPES
        if scope not in VALID_SCOPES:
            return []
        # newest-first
        return [MemoryEntry(**r) for r in sorted(self._rows[scope], key=lambda r: r["id"], reverse=True)]

    def add(self, scope, content):
        from services.memory_store import MemoryEntry, VALID_SCOPES
        if scope not in VALID_SCOPES:
            raise ValueError("bad scope")
        content = (content or "").strip()
        if not content:
            return None
        now = datetime.now(timezone.utc).isoformat()
        row = {"id": next(self._ids), "scope": scope, "content": content,
               "created_at": now, "updated_at": now}
        self._rows[scope].append(row)
        return MemoryEntry(**row)


def _make_fake_store(ms):
    """Create a concrete store = real _BaseMemoryStore + fake storage methods."""
    Base = ms._BaseMemoryStore

    class FakeStore(Base):
        def __init__(self):
            self._rows = {s: [] for s in ms.VALID_SCOPES}
            self._counter = itertools.count(1)
            self.db_path = "fake://memory"

        def list_entries(self, scope):
            if scope not in ms.VALID_SCOPES:
                return []
            return [
                ms.MemoryEntry(**r)
                for r in sorted(self._rows[scope], key=lambda r: r["id"], reverse=True)
            ]

        def add(self, scope, content, *, kind=ms.KIND_FACT, verified_at=None, source_url=None):
            if scope not in ms.VALID_SCOPES:
                raise ValueError("bad scope")
            content = (content or "").strip()
            if not content:
                return None
            now = datetime.now(timezone.utc).isoformat()
            row = {"id": next(self._counter), "scope": scope, "content": content,
                   "created_at": now, "updated_at": now, "kind": kind,
                   "verified_at": verified_at, "source_url": source_url}
            self._rows[scope].append(row)
            return ms.MemoryEntry(**row)

        def replace(self, scope, old_text, new_content):
            for r in sorted(self._rows[scope], key=lambda r: r["id"], reverse=True):
                if old_text in r["content"]:
                    r["content"] = new_content
                    return ms.MemoryEntry(**r)
            return None

        def remove(self, scope, old_text):
            for r in sorted(self._rows[scope], key=lambda r: r["id"], reverse=True):
                if old_text in r["content"]:
                    self._rows[scope].remove(r)
                    return True
            return False

        def reset(self, scope):
            n = len(self._rows[scope])
            self._rows[scope] = []
            return n

        def stats(self):
            return {
                s: {"count": len(self._rows[s]), "total_chars": sum(len(r["content"]) for r in self._rows[s])}
                for s in ms.VALID_SCOPES
            }

    return FakeStore()


# ---------------------------------------------------------------------------
# Shared base logic works through an arbitrary backend
# ---------------------------------------------------------------------------


def test_base_get_composes_newest_first(tmp_path, monkeypatch):
    ms = _reload_ms(monkeypatch, tmp_path)
    store = _make_fake_store(ms)
    store.add(ms.SCOPE_AGENT, "first fact")
    store.add(ms.SCOPE_AGENT, "second fact")
    block = store.get(ms.SCOPE_AGENT)
    # newest-first composition
    assert block.index("second fact") < block.index("first fact")


def test_base_add_deduped_skips_near_duplicate(tmp_path, monkeypatch):
    ms = _reload_ms(monkeypatch, tmp_path)
    store = _make_fake_store(ms)
    e1, s1 = store.add_deduped(ms.SCOPE_AGENT, "User prefers costs in EUR")
    assert s1 == "added" and e1 is not None
    # near-duplicate (punctuation/case) should be skipped
    e2, s2 = store.add_deduped(ms.SCOPE_AGENT, "user prefers costs in eur.")
    assert s2 == "duplicate"
    assert len(store.list_entries(ms.SCOPE_AGENT)) == 1


def test_base_find_similar_containment(tmp_path, monkeypatch):
    ms = _reload_ms(monkeypatch, tmp_path)
    store = _make_fake_store(ms)
    store.add(ms.SCOPE_USER, "Default subscription is e9b4640d")
    hit = store.find_similar(ms.SCOPE_USER, "e9b4640d")
    assert hit is not None


def test_base_get_respects_disable_switch(tmp_path, monkeypatch):
    ms = _reload_ms(monkeypatch, tmp_path)
    store = _make_fake_store(ms)
    store.add(ms.SCOPE_AGENT, "something")
    monkeypatch.setenv("MEMORY_STORE_DISABLE", "1")
    assert store.get(ms.SCOPE_AGENT) == ""


# ---------------------------------------------------------------------------
# Factory backend selection + graceful fallback
# ---------------------------------------------------------------------------


def test_factory_defaults_to_sqlite(tmp_path, monkeypatch):
    ms = _reload_ms(monkeypatch, tmp_path)
    monkeypatch.delenv("MEMORY_BACKEND", raising=False)
    store = ms.get_memory_store()
    assert isinstance(store, ms.SQLiteMemoryStore)


def test_factory_cosmos_without_config_falls_back_to_sqlite(tmp_path, monkeypatch):
    ms = _reload_ms(monkeypatch, tmp_path)
    monkeypatch.setenv("MEMORY_BACKEND", "cosmos")
    monkeypatch.delenv("COSMOS_ENDPOINT", raising=False)
    # No endpoint -> CosmosMemoryStore.__init__ raises -> factory falls back.
    store = ms.get_memory_store()
    assert isinstance(store, ms.SQLiteMemoryStore)


def test_memory_store_alias_is_sqlite(tmp_path, monkeypatch):
    ms = _reload_ms(monkeypatch, tmp_path)
    assert ms.MemoryStore is ms.SQLiteMemoryStore


def test_cosmos_remove_scopes_newest_match_to_owner_and_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    from services.memory_store_cosmos import CosmosMemoryStore
    from services.owner_context import owner_context

    monkeypatch.delenv("MEMORY_STORE_DISABLE", raising=False)
    documents = [
        {"id": key, "ownerId": owner, "tenantId": tenant, "scope": scope,
         "content": f"shared {key}", "created_at": str(index)}
        for index, (key, owner, tenant, scope) in enumerate([
            ("older", "alice", "tenant", "user"),
            ("newer", "alice", "tenant", "user"),
            ("scope", "alice", "tenant", "agent"),
            ("owner", "bob", "tenant", "user"),
            ("tenant", "alice", "other", "user"),
        ])
    ]

    class Container:
        def query_items(self, query, parameters, partition_key):
            assert "c.tenantId" in query and "c.scope = @scope" in query
            assert "ORDER BY c.scope, c.created_at DESC" in query
            values = {parameter["name"]: parameter["value"] for parameter in parameters}
            matches = [
                doc for doc in documents
                if doc["ownerId"] == partition_key and doc["tenantId"] == values["@tenant"]
                and doc["scope"] == values["@scope"] and values["@needle"] in doc["content"].lower()
            ]
            return iter(sorted(matches, key=lambda doc: doc["created_at"], reverse=True)[:1])

        def delete_item(self, item: str, partition_key: str) -> None:
            documents.remove(next(
                doc for doc in documents if doc["id"] == item and doc["ownerId"] == partition_key
            ))

    store = object.__new__(CosmosMemoryStore)
    store._container = Container()
    with owner_context("alice", "tenant"):
        assert store.remove("user", "SHARED") is True
    assert {doc["id"] for doc in documents} == {"older", "scope", "owner", "tenant"}
