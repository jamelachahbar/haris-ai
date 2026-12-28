"""
Unit tests for the swappable MCP server store backend selection.

No Azure / azure-cosmos required. Verifies:
  1. The factory selects SQLite by default.
  2. ``MCP_STORE_BACKEND=cosmos`` (or shared ``MEMORY_BACKEND=cosmos``) without
     COSMOS_ENDPOINT falls back to SQLite gracefully (no crash).
  3. The ``McpServerStore`` alias points at the SQLite implementation.
  4. The SQLite backend still round-trips custom servers after the refactor.
"""

import importlib
import json

import pytest


def _reload(monkeypatch, tmp_path):
    db_path = tmp_path / "skill_eval.sqlite"
    monkeypatch.setenv("SKILL_EVAL_DB", str(db_path))
    monkeypatch.delenv("MCP_SERVER_STORE_DISABLE", raising=False)
    import services.mcp_server_store as mss
    importlib.reload(mss)
    return mss


def test_factory_defaults_to_sqlite(tmp_path, monkeypatch):
    mss = _reload(monkeypatch, tmp_path)
    monkeypatch.delenv("MCP_STORE_BACKEND", raising=False)
    monkeypatch.delenv("MEMORY_BACKEND", raising=False)
    store = mss.get_mcp_server_store()
    assert isinstance(store, mss.SqliteMcpServerStore)


def test_alias_is_sqlite(tmp_path, monkeypatch):
    mss = _reload(monkeypatch, tmp_path)
    assert mss.McpServerStore is mss.SqliteMcpServerStore


def test_cosmos_without_config_falls_back_to_sqlite(tmp_path, monkeypatch):
    mss = _reload(monkeypatch, tmp_path)
    monkeypatch.setenv("MCP_STORE_BACKEND", "cosmos")
    monkeypatch.delenv("COSMOS_ENDPOINT", raising=False)
    store = mss.get_mcp_server_store()
    assert isinstance(store, mss.SqliteMcpServerStore)


def test_shared_memory_backend_flag_also_selects_cosmos(tmp_path, monkeypatch):
    mss = _reload(monkeypatch, tmp_path)
    monkeypatch.delenv("MCP_STORE_BACKEND", raising=False)
    monkeypatch.setenv("MEMORY_BACKEND", "cosmos")
    monkeypatch.delenv("COSMOS_ENDPOINT", raising=False)
    # Cosmos can't init (no endpoint) -> graceful fallback to SQLite.
    store = mss.get_mcp_server_store()
    assert isinstance(store, mss.SqliteMcpServerStore)


def test_sqlite_add_list_roundtrip_after_refactor(tmp_path, monkeypatch):
    mss = _reload(monkeypatch, tmp_path)
    store = mss.get_mcp_server_store()
    created = store.add("My Server", "https://example.com/mcp", "streamable-http",
                        bearer_token="secret123")
    assert created.key
    listed = store.list_custom()
    assert any(s.url == "https://example.com/mcp" for s in listed)
    # Token is redacted by default in API serialization
    d = created.to_dict()
    assert d["has_token"] is True
    assert d["bearer_token"] is None


def test_sqlite_builtin_override_roundtrip(tmp_path, monkeypatch):
    mss = _reload(monkeypatch, tmp_path)
    store = mss.get_mcp_server_store()
    assert store.set_builtin_enabled("microsoft_learn", False) is True
    assert store.builtin_overrides().get("microsoft_learn") is False


def test_sqlite_native_roundtrip_and_local_defaults(tmp_path, monkeypatch):
    from core import config

    monkeypatch.setattr(config, "ENTRA_TENANT_ID", "")
    mss = _reload(monkeypatch, tmp_path)
    store = mss.SqliteMcpServerStore(tmp_path / "native.sqlite")
    local = store.add("local", "https://example.com/mcp")
    assert local.execution_mode == "local"
    assert local.to_dict()["headers"] == {}
    url = "https://mcp.management.azure.com/"
    monkeypatch.setenv("HARIS_FOUNDRY_MCP_CONNECTIONS", json.dumps({"arm": {"url": url}}))
    created = store.add("ARM", url, execution_mode="foundry", project_connection_id="arm",
                        allowed_tools=["cost_query"], headers={"x-mcp-toolset": "CostManagement"})
    loaded = store.get_custom(created.key)
    assert loaded.to_dict() == created.to_dict()
    assert loaded.approval_mode == "always"
    with pytest.raises(ValueError, match="backend authentication"):
        loaded.headers()
    updated = store.update(created.key, name="ARM costs")
    assert updated.allowed_tools == ["cost_query"]
    with pytest.raises(ValueError):
        store.update(created.key, allowed_tools=["create_budget"])
    monkeypatch.setenv("HARIS_FOUNDRY_MCP_CONNECTIONS", "{}")
    with pytest.raises(ValueError, match="administrator-approved"):
        store.update(created.key, enabled=True)
