"""Create or update the Haris Foundry Toolbox after provisioning (azd postprovision hook).

Runs only when DEPLOY_FOUNDRY_TOOLBOX=true. Uses `azd ai connection` and `azd ai toolbox`
(install with `azd ext install microsoft.foundry`), so it behaves the same whether Bicep or
Terraform provisioned the infrastructure. The Toolbox exposes `tool_search` and `call_tool`;
Haris enforces approval itself (see MCP_TOOLBOX_APPROVAL_MODE).

Settings (azd env):
    DEPLOY_FOUNDRY_TOOLBOX          true to manage the Toolbox
    FOUNDRY_TOOLBOX_NAME            Toolbox name (default haris-tools)
    MCP_TOOLBOX_SERVERS             comma-separated server keys (default microsoft_learn)
    FOUNDRY_TOOLBOX_<KEY>_URL       Foundry-reachable URL for each server other than microsoft_learn

Guide: docs/operations/deployment-settings.md#foundry-toolbox-optional
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from deployment_cli import resolve_cli

API_VERSION = "v1"
DEFAULT_NAME = "haris-tools"
DEFAULT_SERVERS = "microsoft_learn"
AZURE_MCP_CONNECTION = "haris-azure-mcp"
INSTALL_HINT = "Install the Foundry azd extensions first: azd ext install microsoft.foundry"


@dataclass(frozen=True)
class Server:
    label: str
    require_approval: str
    url: str = ""


# Keys match the backend MCP server keys (src/backend/core/config.py). Haris's own MCP server
# (ask_finops) is deliberately absent: putting it in a Toolbox Haris consumes would recurse.
CATALOG: dict[str, Server] = {
    "microsoft_learn": Server("learn", "never", "https://learn.microsoft.com/api/mcp"),
    "azure": Server("azure", "never"),
    "antvis_chart": Server("antv", "never"),
    "aro_mcp": Server("aro", "always"),
    "skaelvox_vm": Server("skaelvox", "always"),
}


def env_value(name: str, default: str = "") -> str:
    if (value := os.environ.get(name)) is not None:
        return value.strip()
    command = [resolve_cli("azd"), "env", "get-value", name]
    if environment := os.environ.get("AZURE_ENV_NAME"):
        command.extend(["--environment", environment])
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    return result.stdout.strip() if result.returncode == 0 and result.stdout.strip() else default


def is_true(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


def selected_servers(raw: str) -> list[str]:
    keys = list(dict.fromkeys(k.strip() for k in raw.split(",") if k.strip()))
    unknown = [k for k in keys if k not in CATALOG]
    if unknown:
        raise ValueError(
            f"MCP_TOOLBOX_SERVERS has unknown keys {', '.join(unknown)}; use {', '.join(CATALOG)}"
        )
    if not keys:
        raise ValueError("MCP_TOOLBOX_SERVERS is empty; list at least one server key")
    return keys


def server_url(key: str, lookup) -> str:
    url = lookup(f"FOUNDRY_TOOLBOX_{key.upper()}_URL") or CATALOG[key].url
    if not url:
        raise ValueError(
            f"{key} needs a URL Foundry can reach: azd env set FOUNDRY_TOOLBOX_{key.upper()}_URL <https-url>. "
            "Haris's own MCP apps use internal ingress, which Foundry cannot reach without private networking."
        )
    if not url.startswith("https://"):
        raise ValueError(f"FOUNDRY_TOOLBOX_{key.upper()}_URL must be an https URL")
    return url


def build_definition(name: str, keys: list[str], urls: dict[str, str], connections: dict[str, str]) -> dict:
    tools: list[dict] = []
    for key in keys:
        server = CATALOG[key]
        tool = {
            "type": "mcp",
            "server_label": server.label,
            "server_url": urls[key],
            "require_approval": server.require_approval,
        }
        if key in connections:
            tool["project_connection_id"] = connections[key]
        tools.append(tool)
    tools.append({"type": "toolbox_search"})
    return {
        "name": name,
        "description": "Haris AI MCP tools: " + ", ".join(CATALOG[k].label for k in keys),
        "tools": tools,
    }


def _find_tools(payload) -> list | None:
    if isinstance(payload, dict):
        if isinstance(payload.get("tools"), list):
            return payload["tools"]
        for value in payload.values():
            if (found := _find_tools(value)) is not None:
                return found
    return None


def normalized_tools(tools: list) -> list[str]:
    keep = ("type", "server_label", "server_url", "require_approval", "project_connection_id")
    return sorted(
        json.dumps({k: t.get(k) for k in keep if t.get(k) is not None}, sort_keys=True)
        for t in tools
        if isinstance(t, dict)
    )


def needs_update(current: dict, desired: dict) -> bool:
    tools = _find_tools(current)
    return tools is None or normalized_tools(tools) != normalized_tools(desired["tools"])


def azd_ai(*arguments: str, endpoint: str, json_output: bool = False):
    command = [resolve_cli("azd"), "ai", *arguments, "--project-endpoint", endpoint, "--no-prompt"]
    if environment := os.environ.get("AZURE_ENV_NAME"):
        command.extend(["--environment", environment])
    if json_output:
        command.extend(["--output", "json"])
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if json_output and result.returncode == 0:
        return result.returncode, json.loads(result.stdout or "{}")
    return result.returncode, (result.stderr or result.stdout).strip()


def ensure_extension() -> None:
    result = subprocess.run(
        [resolve_cli("azd"), "ai", "toolbox", "--help"], capture_output=True, text=True, check=False
    )
    if result.returncode:
        raise RuntimeError(INSTALL_HINT)


def ensure_azure_mcp_connection(endpoint: str, url: str, client_id: str) -> str:
    if not client_id:
        raise ValueError("azure needs AZURE_MCP_ENTRA_CLIENT_ID (deploy the Azure MCP Server)")
    code, message = azd_ai(
        "connection", "create", AZURE_MCP_CONNECTION,
        "--kind", "remote-tool", "--target", url,
        "--auth-type", "project-managed-identity", "--audience", f"api://{client_id}",
        "--force", endpoint=endpoint,
    )
    if code:
        raise RuntimeError(f"Could not create connection {AZURE_MCP_CONNECTION}: {message}")
    return AZURE_MCP_CONNECTION


def target_tenant(lookup) -> str:
    if tenant := lookup("AZURE_TENANT_ID"):
        return tenant
    subscription = lookup("AZURE_SUBSCRIPTION_ID")
    if not subscription:
        raise RuntimeError("AZURE_SUBSCRIPTION_ID is required to resolve the target tenant")
    result = subprocess.run(
        [resolve_cli("az"), "account", "show", "--subscription", subscription,
         "--query", "tenantId", "--output", "tsv", "--only-show-errors"],
        capture_output=True, text=True, check=False,
    )
    if result.returncode or not result.stdout.strip():
        raise RuntimeError("Could not resolve the target subscription tenant with Azure CLI")
    return result.stdout.strip()


def access_token(tenant: str) -> str:
    command = [resolve_cli("azd"), "auth", "token", "--scope", "https://ai.azure.com/.default",
               "--tenant-id", tenant, "--no-prompt"]
    if environment := os.environ.get("AZURE_ENV_NAME"):
        command.extend(["--environment", environment])
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode or not result.stdout.strip():
        raise RuntimeError("Could not get a Foundry token from azd for the target tenant")
    return result.stdout.strip()


def create_version(endpoint: str, name: str, definition: dict, tenant: str) -> str:
    """azd ai toolbox has no 'new version from file' verb, so use the Toolboxes REST API."""
    body = {k: v for k, v in definition.items() if k != "name"}
    request = urllib.request.Request(
        f"{endpoint.rstrip('/')}/toolboxes/{name}/versions?api-version={API_VERSION}",
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={"Authorization": f"Bearer {access_token(tenant)}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            payload = json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")[:500]
        raise RuntimeError(f"Creating a Toolbox version failed ({error.code}): {detail}") from error
    version = str(payload.get("version") or payload.get("id") or "")
    if not version:
        raise RuntimeError("Toolbox version created but the response had no version id")
    return version


def configure(lookup=env_value) -> int:
    if not is_true(lookup("DEPLOY_FOUNDRY_TOOLBOX", "false")):
        print("Foundry Toolbox off (DEPLOY_FOUNDRY_TOOLBOX); skipping.")
        return 0
    endpoint = lookup("projectEndpoint") or lookup("PROJECT_ENDPOINT")
    if not endpoint:
        raise RuntimeError("Missing deployment output projectEndpoint")
    name = lookup("FOUNDRY_TOOLBOX_NAME", DEFAULT_NAME) or DEFAULT_NAME
    keys = selected_servers(lookup("MCP_TOOLBOX_SERVERS", DEFAULT_SERVERS) or DEFAULT_SERVERS)
    urls = {key: server_url(key, lookup) for key in keys}

    ensure_extension()
    connections: dict[str, str] = {}
    if "azure" in keys:
        connections["azure"] = ensure_azure_mcp_connection(
            endpoint, urls["azure"], lookup("AZURE_MCP_ENTRA_CLIENT_ID") or lookup("azureMcpEntraClientId")
        )
    definition = build_definition(name, keys, urls, connections)

    code, current = azd_ai("toolbox", "show", name, endpoint=endpoint, json_output=True)
    if code:
        missing = re.search(rf'toolbox ["\']{re.escape(name)}["\'] not found', str(current), re.IGNORECASE)
        if not missing:
            raise RuntimeError(f"Could not inspect Toolbox {name}; check Foundry data-plane access: {current}")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "toolbox.json"
            path.write_text(json.dumps(definition, indent=2), encoding="utf-8")
            code, message = azd_ai("toolbox", "create", name, "--from-file", str(path), endpoint=endpoint)
        if code:
            raise RuntimeError(f"Could not create Toolbox {name}: {message}")
        print(f"Created Foundry Toolbox {name} with {', '.join(keys)}.")
        return 0
    if not needs_update(current, definition):
        print(f"Foundry Toolbox {name} is up to date ({', '.join(keys)}).")
        return 0
    version = create_version(endpoint, name, definition, target_tenant(lookup))
    code, message = azd_ai("toolbox", "publish", name, version, endpoint=endpoint)
    if code:
        raise RuntimeError(f"Created Toolbox {name} version {version} but could not publish it: {message}")
    print(f"Published Foundry Toolbox {name} version {version} with {', '.join(keys)}.")
    return 0


def main() -> int:
    try:
        return configure()
    except (RuntimeError, ValueError) as error:
        print(f"Foundry Toolbox: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
