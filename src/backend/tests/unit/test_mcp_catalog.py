import ast
from pathlib import Path

import pytest

from core.mcp_catalog import ARM, LEARN, Decision, decide, foundry_require_approval

BACKEND = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(("url", "tool", "mode", "expected"), [
    (LEARN.url, "microsoft_docs_search", None, Decision.ALLOW),
    (ARM.url, "query_costs", None, Decision.ALLOW),
    (ARM.url, "cost_query", "auto", Decision.ASK),
    (ARM.url, "create_budget", None, Decision.ASK),
    (ARM.url, "query_costs", "always", Decision.ASK),
    ("https://example.com/mcp", "query_costs", None, Decision.ASK),
    ("https://example.com/mcp", "query_costs", "auto", Decision.ASK),
    ("https://example.com/mcp", "query_costs", "typo", Decision.ASK),
    ("https://example.com/mcp", "anything", "never", Decision.ALLOW),
    (LEARN.url + "/", "microsoft_docs_search", None, Decision.ASK),
    (None, "microsoft_docs_search", None, Decision.ASK),
])
def test_decide(url, tool, mode, expected):
    assert decide(url, tool, mode) is expected


def test_foundry_value_is_decided_per_tool():
    assert foundry_require_approval(LEARN.url, LEARN.read_tools) == "never"
    assert foundry_require_approval("https://example.com/mcp", ["a"]) == "always"
    assert foundry_require_approval(LEARN.url, []) == "always"
    assert foundry_require_approval(LEARN.url, ["microsoft_docs_search", "new_tool"]) == {
        "always": {"tool_names": ["new_tool"]}, "never": {"tool_names": ["microsoft_docs_search"]},
    }
    assert foundry_require_approval(LEARN.url, LEARN.read_tools, "ask") == "always"


@pytest.mark.parametrize("setting", ["ask", "", "invalid"])
def test_reviewed_read_setting_fails_closed(setting):
    assert decide(LEARN.url, LEARN.read_tools[0], reviewed_reads=setting) is Decision.ASK
    assert decide(LEARN.url, LEARN.read_tools[0], "never", setting) is Decision.ALLOW
    assert decide(LEARN.url, LEARN.read_tools[0], "always", setting) is Decision.ASK


@pytest.mark.parametrize(("raw", "expected"), [
    (None, "allow"), (" ALLOW ", "allow"), ("Ask", "ask"), ("", "ask"), ("yes", "ask"),
])
def test_reviewed_read_env_value_fails_closed(raw, expected):
    from core.config import parse_reviewed_reads

    assert parse_reviewed_reads(raw) == expected


@pytest.mark.parametrize("tool", ARM.legacy_read_tools)
def test_legacy_arm_tools_require_approval(tool):
    assert decide(ARM.url, tool, "auto") is Decision.ASK


def test_local_servers_use_the_same_rule():
    from services.harness.toolbox_policy import requires_approval

    assert requires_approval({"name": "write"}, None, False, "https://example.com/mcp")
    assert not requires_approval({"name": "write"}, "never", False, "https://example.com/mcp")
    assert not requires_approval({"name": "microsoft_docs_search"}, None, False, LEARN.url)


def test_new_custom_servers_ask_by_default():
    from api.mcp_routes import ServerCreate

    assert ServerCreate(name="x", url="https://example.com/mcp").approval_mode == "always"


def test_every_builtin_server_states_its_approval_mode():
    from core import config

    assert all(server.get("approval_mode") for server in config.MCP_SERVERS.values())


def test_server_facts_live_only_in_the_catalog():
    facts = {LEARN.url, ARM.url, *LEARN.read_tools, *ARM.read_tools, *ARM.legacy_read_tools}
    offenders = [
        f"{path.relative_to(BACKEND)}:{node.lineno}: {node.value}"
        for folder in ("api", "core", "services") for path in (BACKEND / folder).rglob("*.py")
        if path.name != "mcp_catalog.py"
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in facts
    ]
    assert offenders == []


@pytest.mark.parametrize("setting", ["allow", "ask"])
def test_model_retry_recognizes_the_default_learn_tool(monkeypatch, setting):
    from core import config
    from services.harness.model_retry import _safe_tools
    from services.harness.native_mcp import make_tool

    monkeypatch.setattr(config, "HARIS_REVIEWED_READS", setting)
    tool = make_tool("microsoft_learn", {
        "url": LEARN.url, "native_mcp": {"connection_id": None, "allowed_tools": list(LEARN.read_tools)},
    })
    assert _safe_tools([tool])
