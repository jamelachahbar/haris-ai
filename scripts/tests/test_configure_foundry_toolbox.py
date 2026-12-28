"""Offline Foundry Toolbox hook tests. All azd/az subprocesses are mocked."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

with pytest.MonkeyPatch.context() as monkeypatch:
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1]))
    import configure_foundry_toolbox as hook


ENDPOINT = "https://acct.services.ai.azure.com/api/projects/proj"
LEARN = {"type": "mcp", "server_label": "learn", "server_url": "https://learn.microsoft.com/api/mcp",
         "require_approval": "never"}


def settings(**values):
    base = {"DEPLOY_FOUNDRY_TOOLBOX": "true", "projectEndpoint": ENDPOINT}
    base.update(values)
    return lambda name, default="": base.get(name, default)


@pytest.fixture
def azd(monkeypatch):
    """Record azd/az calls; `responses` maps a verb tuple to (code, stdout)."""
    calls, files, responses, errors = [], {}, {}, {}
    monkeypatch.setattr(hook, "resolve_cli", lambda name: name)
    monkeypatch.delenv("AZURE_ENV_NAME", raising=False)

    def run(command, **_):
        calls.append(command)
        if "--from-file" in command:
            files["definition"] = json.loads(Path(command[command.index("--from-file") + 1]).read_text())
        code, out = responses.get(tuple(command[1:4]), (0, "{}"))
        return SimpleNamespace(returncode=code, stdout=out,
                               stderr=errors.get(tuple(command[1:4]), "boom") if code else "")

    monkeypatch.setattr(hook.subprocess, "run", run)
    return SimpleNamespace(calls=calls, files=files, responses=responses, errors=errors)


def test_disabled_does_nothing(azd):
    assert hook.configure(settings(DEPLOY_FOUNDRY_TOOLBOX="false")) == 0
    assert azd.calls == []


def test_build_definition_enables_search_and_keeps_approval_per_server():
    definition = hook.build_definition(
        "haris-tools", ["microsoft_learn", "aro_mcp"],
        {"microsoft_learn": LEARN["server_url"], "aro_mcp": "https://aro.example.com/mcp"}, {},
    )
    assert definition["tools"] == [
        LEARN,
        {"type": "mcp", "server_label": "aro", "server_url": "https://aro.example.com/mcp",
         "require_approval": "always"},
        {"type": "toolbox_search"},
    ]


@pytest.mark.parametrize("servers, message", [
    ("aro_mcp", "FOUNDRY_TOOLBOX_ARO_MCP_URL"),
    ("ask_finops", "unknown keys"),
])
def test_invalid_selection_fails_before_calling_azd(azd, servers, message):
    with pytest.raises(ValueError, match=message):
        hook.configure(settings(MCP_TOOLBOX_SERVERS=servers))
    assert azd.calls == []


def test_creates_missing_toolbox_from_file(azd):
    azd.responses[("ai", "toolbox", "show")] = (1, "")
    azd.errors[("ai", "toolbox", "show")] = 'toolbox "haris-tools" not found'
    assert hook.configure(settings()) == 0
    create = azd.calls[-1]
    assert create[1:5] == ["ai", "toolbox", "create", "haris-tools"]
    assert ["--project-endpoint", ENDPOINT] == create[create.index("--project-endpoint"):][:2]
    assert azd.files["definition"]["tools"] == [LEARN, {"type": "toolbox_search"}]


def test_unchanged_toolbox_is_left_alone(azd, monkeypatch):
    azd.responses[("ai", "toolbox", "show")] = (0, json.dumps(
        {"name": "haris-tools", "version": "1", "tools": [{"type": "toolbox_search"}, LEARN]}))
    monkeypatch.setattr(hook, "create_version", lambda *a: pytest.fail("no new version expected"))
    assert hook.configure(settings()) == 0
    assert not any("publish" in c or "create" in c for c in azd.calls)


def test_changed_toolbox_gets_new_published_version_and_azure_connection(azd, monkeypatch):
    azd.responses[("ai", "toolbox", "show")] = (0, json.dumps({"tools": [LEARN]}))
    created = {}
    monkeypatch.setattr(hook, "target_tenant", lambda lookup: "tenant-a")
    monkeypatch.setattr(hook, "create_version",
                        lambda endpoint, name, definition, tenant: created.update(definition) or "2")
    assert hook.configure(settings(
        MCP_TOOLBOX_SERVERS="microsoft_learn,azure",
        FOUNDRY_TOOLBOX_AZURE_URL="https://azmcp.example.com",
        AZURE_MCP_ENTRA_CLIENT_ID="client-id",
    )) == 0
    connection = next(c for c in azd.calls if c[1:3] == ["ai", "connection"])
    assert connection[connection.index("--audience") + 1] == "api://client-id"
    assert connection[connection.index("--auth-type") + 1] == "project-managed-identity"
    assert {"project_connection_id": "haris-azure-mcp", "server_label": "azure"}.items() <= created["tools"][1].items()
    assert azd.calls[-1][1:6] == ["ai", "toolbox", "publish", "haris-tools", "2"]


def test_show_access_failure_is_not_treated_as_missing(azd):
    azd.responses[("ai", "toolbox", "show")] = (1, "")
    azd.errors[("ai", "toolbox", "show")] = "HTTP 403: access denied"
    with pytest.raises(RuntimeError, match="data-plane access"):
        hook.configure(settings())
    assert not any("create" in command for command in azd.calls)


def test_version_token_uses_azd_for_target_tenant(azd, monkeypatch):
    monkeypatch.setenv("AZURE_ENV_NAME", "target")
    azd.responses[("auth", "token", "--scope")] = (0, "synthetic-token")
    assert hook.access_token("tenant-a") == "synthetic-token"
    command = azd.calls[-1]
    assert command[:3] == ["azd", "auth", "token"]
    assert command[command.index("--tenant-id") + 1] == "tenant-a"
    assert command[command.index("--environment") + 1] == "target"


def test_azd_toolbox_settings_are_wired_to_terraform():
    root = Path(__file__).parents[2]
    parameters = json.loads((root / "infra" / "main.tfvars.json").read_text(encoding="utf-8"))
    assert parameters["deploy_foundry_toolbox"] == "${DEPLOY_FOUNDRY_TOOLBOX=false}"
    assert parameters["foundry_toolbox_name"] == "${FOUNDRY_TOOLBOX_NAME=haris-tools}"
    assert parameters["mcp_toolbox_url"] == "${MCP_TOOLBOX_URL=}"
    assert parameters["mcp_toolbox_servers"] == "${MCP_TOOLBOX_SERVERS=microsoft_learn}"
    assert parameters["mcp_toolbox_approval_mode"] == "${MCP_TOOLBOX_APPROVAL_MODE=always}"
    outputs = (root / "infra" / "outputs.tf").read_text(encoding="utf-8")
    for name in ("knownWeeklyDigestJobName", "knownIndependentFinopsJobNames",
                 "weeklyInsightsJobsDeployed", "independentFinopsJobsDeployed"):
        assert f'output "{name}"' in outputs
