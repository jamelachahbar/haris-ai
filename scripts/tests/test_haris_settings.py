"""The azd settings stay in sync: parameters file, Bicep defaults, the settings script and the guide."""

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
spec = importlib.util.spec_from_file_location("haris_settings", ROOT / "scripts" / "haris_settings.py")
hs = importlib.util.module_from_spec(spec)
sys.modules["haris_settings"] = hs
spec.loader.exec_module(hs)

BICEP = (ROOT / "infra" / "main.bicep").read_text(encoding="utf-8")
GUIDE = (ROOT / "docs" / "operations" / "deployment-settings.md").read_text(encoding="utf-8")


def _bicep_default(param: str) -> str:
    match = re.search(rf"^param {param} \w+ = (.+)$", BICEP, re.MULTILINE)
    assert match, f"{param} has no default in main.bicep"
    return match.group(1).strip().strip("'")


def test_every_variable_is_grouped_documented_and_matches_bicep():
    import json

    params = json.loads(hs.PARAMETERS.read_text())["parameters"]
    grouped = {s.name for _, settings in hs.GROUPS for s in settings}
    seen = set()
    for param, entry in params.items():
        if not isinstance(entry["value"], str):
            continue  # structured values (frontendProvisioning) are written by preserve_ui_image.py
        name, default = hs._PLACEHOLDER.match(entry["value"]).groups()
        if param == "authPassword":
            assert name == "AUTH_PASSWORD" and default == ""
            assert re.search(r"@secure\(\)\s*\nparam authPassword string\s*$", BICEP, re.MULTILINE)
            assert name not in grouped
        elif param == "apiAppExists":  # azd writes this one before each provision
            assert default == _bicep_default(param) and name not in grouped
        else:
            seen.add(name)
            assert default == _bicep_default(param), param  # azd default never changes a deployment
        assert f"`{name}`" in GUIDE, f"{name} missing from deployment-settings.md"
    assert seen == grouped


def test_defaults_are_valid_and_quiet():
    errors, warnings = hs.problems(hs.defaults())
    assert errors == [] and warnings == []
    assert hs.features_on(hs.defaults()) == []


def test_helper_alias_falls_back_to_custom_model_and_must_not_collide() -> None:
    values = hs.effective({"AZURE_OPENAI_MODEL_NAME": "custom", "AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME": "CUSTOM"})
    assert values["AZURE_OPENAI_MODEL_DEPLOYMENT_NAME"] == ""
    assert any("AZURE_OPENAI_MODEL_DEPLOYMENT_NAME" in error for error in hs.problems(values)[0])
    values["AZURE_OPENAI_MODEL_DEPLOYMENT_NAME"] = "helper"
    assert hs.problems(values) == ([], [])
    values["AZURE_OPENAI_MODEL_NAME"] = "another-model"
    values["AZURE_OPENAI_MODEL_DEPLOYMENT_NAME"] = " custom "
    assert any("AZURE_OPENAI_MODEL_DEPLOYMENT_NAME" in error for error in hs.problems(values)[0])


def test_backend_cost_reader_requires_separate_opt_in() -> None:
    values = hs.effective({"GRANT_PROJECT_COST_READER": "true"})
    assert values["GRANT_BACKEND_COST_READER"] == "false"
    assert "module backendCostReaderRole 'modules/subscription-role.bicep' = if (grantBackendCostReader)" in BICEP
    values["GRANT_BACKEND_COST_READER"] = "true"
    assert any("GRANT_BACKEND_COST_READER" in warning for warning in hs.problems(values)[1])


def test_skill_grading_uses_helper_deployment_in_both_templates():
    terraform = (ROOT / "infra" / "main.tf").read_text(encoding="utf-8")
    assert re.search(r"name: 'SKILL_EVAL_MODEL_DEPLOYMENT_NAME'\s+value: effectiveHelperDeploymentName", BICEP)
    assert re.search(r'name\s+= "SKILL_EVAL_MODEL_DEPLOYMENT_NAME"\s+value\s+= local.helper_deployment_name',
                     terraform)


def test_contradictions_are_reported():
    values = hs.effective({"PREFLIGHT_MODE": "preview", "WEEKLY_INSIGHTS_MODE": "on",
                           "PREFLIGHT_CONTEXT_PROVIDER": "azure"})
    errors, warnings = hs.problems(values)
    assert any("PREFLIGHT_ALLOWED_REPOS is empty" in e for e in errors)
    assert any("WEEKLY_INSIGHTS_MODE='on'" in e for e in errors)
    assert any("PREFLIGHT_SUBSCRIPTIONS" in w for w in warnings)
    assert any("FEATURE_PREVIEW_PRINCIPALS" in w for w in warnings)


def test_unknown_azd_values_are_ignored():
    assert "AZURE_ENV_NAME" not in hs.effective({"AZURE_ENV_NAME": "x"})


def test_toolbox_server_without_reachable_url_is_an_error():
    values = hs.effective({"DEPLOY_FOUNDRY_TOOLBOX": "true", "MCP_TOOLBOX_SERVERS": "microsoft_learn,aro_mcp"})
    assert any("FOUNDRY_TOOLBOX_ARO_MCP_URL" in e for e in hs.problems(values)[0])
    values = hs.effective({**values, "FOUNDRY_TOOLBOX_ARO_MCP_URL": "https://aro.example.com/mcp"})
    assert hs.problems(values)[0] == []


@pytest.mark.parametrize("value", ["", "not-base64", "W10="])
def test_obsolete_mcp_admin_settings_are_ignored(value):
    values = hs.effective({"HARIS_MCP_ADMIN_PRINCIPALS_BASE64": value,
                           "HARIS_MCP_ADMIN_PRINCIPALS": value})
    assert "HARIS_MCP_ADMIN_PRINCIPALS_BASE64" not in values
    assert "HARIS_MCP_ADMIN_PRINCIPALS" not in values
    assert hs.problems(values) == ([], [])


def test_setup_never_prompts_for_bootstrap_or_changes_legacy_settings(monkeypatch):
    def unexpected_call(*args, **kwargs):
        pytest.fail("Unchanged settings must not invoke azd")

    questions = []
    monkeypatch.setattr(hs, "ask", lambda question, default="": default)
    monkeypatch.setattr(hs, "yes", lambda question, *args: questions.append(question) or False)
    monkeypatch.setattr(hs.subprocess, "run", unexpected_call)
    assert hs.setup({"HARIS_MCP_ADMIN_PRINCIPALS_BASE64": "obsolete"}) == 0
    assert not any("administrator" in question.lower() for question in questions)


@pytest.mark.parametrize("env, pinned", [
    ({"AZURE_LOCATION": "westeurope"}, "westeurope"),
    ({"AZURE_LOCATION": "westeurope", "AZURE_CONTAINER_REGISTRY_ENDPOINT": "acr.azurecr.io"}, "eastus2"),
    ({"AZURE_LOCATION": "westeurope", "HARIS_LOCATION": "swedencentral"}, None),
])
def test_location_is_pinned_once_without_moving_existing_resources(monkeypatch, env, pinned):
    calls = []
    monkeypatch.setattr(hs.subprocess, "run", lambda args, **kwargs: calls.append(args))
    hs.pin_location(env)
    assert calls == ([["azd", "env", "set", "HARIS_LOCATION", pinned]] if pinned else [])


def test_api_container_drops_unread_and_duplicate_settings():
    terraform = (ROOT / "infra" / "main.tf").read_text(encoding="utf-8")
    for name in ("PROMPT_PATH", "PROJECT_CONNECTION_STRING", "AI_SERVICES_NAME", "KEY_VAULT_URI",
                 "OPEN_AI_ENDPOINT", "AZURE_MONITOR_CONNECTION_STRING", "COSMOS_DATABASE",
                 "COSMOS_MEMORY_CONTAINER", "MAX_TOOL_OUTPUT_LENGTH"):
        assert f"name: '{name}'" not in BICEP, name
        assert f'name  = "{name}"' not in terraform, name


def test_entra_only_sign_in_requires_entra_app():
    values = hs.effective({"ENTRA_ONLY_SIGN_IN": "true", "DEPLOY_ENTRA_AUTH": "false"})
    assert any("ENTRA_ONLY_SIGN_IN" in e for e in hs.problems(values)[0])
    values = hs.effective({"ENTRA_ONLY_SIGN_IN": "true"})
    assert hs.problems(values) == ([], [])
    assert "Sign-in: Entra ID only (preview)" in hs.features_on(values)


def test_removed_bootstrap_command_cannot_write_settings(monkeypatch):
    def unexpected_call(*args, **kwargs):
        pytest.fail("Removed bootstrap command must not write settings")

    monkeypatch.setattr(hs, "azd_values", lambda: {})
    monkeypatch.setattr(hs.subprocess, "run", unexpected_call)
    assert hs.main(["haris_settings.py", "mcp-admin"]) == 2
    assert not hasattr(hs, "encode_mcp_admins")
    assert not hasattr(hs, "validate_mcp_admins")


def test_infrastructure_has_no_bootstrap_and_preserves_project_pin():
    paths = ["main.bicep", "main.parameters.json", "main.tf", "variables.tf", "terraform.tfvars.example"]
    if (ROOT / "infra" / "main.tfvars.json").is_file():
        paths.append("main.tfvars.json")
    for path in paths:
        content = (ROOT / "infra" / path).read_text(encoding="utf-8")
        assert "HARIS_MCP_ADMIN_PRINCIPALS" not in content
        assert "mcpAdminPrincipalsBase64" not in content
        assert "mcp_admin_principals_base64" not in content
        if path.endswith(".json"):
            json.loads(content)
    assert "name: 'FOUNDRY_PROJECT_RESOURCE_ID'" in BICEP
    assert "resourceId('Microsoft.CognitiveServices/accounts/projects', aiFoundry.outputs.aiServicesName, aiFoundry.outputs.aiProjectName)" in BICEP
    terraform = (ROOT / "infra" / "main.tf").read_text(encoding="utf-8")
    assert 'name  = "FOUNDRY_PROJECT_RESOURCE_ID"' in terraform
    assert 'value = azapi_resource.ai_foundry_project.id' in terraform
