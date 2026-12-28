"""Fail-closed, read-only Azure discovery before azd provisions the UI.

Only azd env set writes (local environment parameters); never updates Azure.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from urllib.parse import urlsplit

from deployment_cli import resolve_cli

BOOTSTRAP_IMAGE = "mcr.microsoft.com/azuredocs/containerapps-helloworld:latest"
PARAMETERS = {
    "name": "HARIS_UI_APP_NAME",
    "image": "HARIS_UI_IMAGE",
    "registryServer": "HARIS_UI_REGISTRY_SERVER",
    "registryIdentity": "HARIS_UI_REGISTRY_IDENTITY",
}


def command(cli: str, *arguments: str) -> str:
    # Windows may resolve az to az.cmd. Never pass shell metacharacters, even
    # with shell=False: Windows can dispatch batch launchers through cmd.exe.
    if any(not re.fullmatch(r"[A-Za-z0-9._:/@+=,-]*", arg) for arg in arguments):
        raise RuntimeError("Unsafe deployment CLI argument; refusing to run.")
    try:
        result = subprocess.run(
            [resolve_cli(cli), *arguments],
            capture_output=True,
            text=True,
            check=False,
            shell=False,
        )
    except OSError:
        raise RuntimeError(f"Could not start {cli}; UI preservation stopped.") from None
    if result.returncode:
        # CLI output and CalledProcessError can contain secrets. Never echo them.
        raise RuntimeError(f"{cli} command failed ({result.returncode}); UI preservation stopped.")
    return result.stdout.strip()


def azure(*arguments: str):
    try:
        return json.loads(command("az", *arguments, "--output", "json", "--only-show-errors"))
    except ValueError:
        raise RuntimeError("Invalid Azure CLI JSON; UI preservation stopped.") from None


def target_prefix(subscription: str, group: str) -> str:
    return f"/subscriptions/{subscription}/resourceGroups/{group}/providers/"


def discover(values: dict) -> dict:
    subscription = values.get("AZURE_SUBSCRIPTION_ID", "")
    group = values.get("AZURE_RESOURCE_GROUP", "")
    if not subscription or not group:
        raise RuntimeError(
            "Set AZURE_SUBSCRIPTION_ID and AZURE_RESOURCE_GROUP for this environment first."
        )
    if values.get("resourceGroupName", group).lower() != group.lower():
        raise RuntimeError("Resource group output disagrees with AZURE_RESOURCE_GROUP.")
    scope = ("--subscription", subscription, "--resource-group", group)
    exists = azure("group", "exists", "--name", group, "--subscription", subscription)
    if not isinstance(exists, bool):
        raise RuntimeError("Cannot establish whether the target resource group exists.")
    resources = azure("resource", "list", *scope) if exists else []
    if not isinstance(resources, list):
        raise RuntimeError("Cannot enumerate the target resource group.")
    has_ui_evidence = (
        values.get("frontendUrl")
        or values.get("FRONTEND_ORIGIN")
        or any(values.get(key) for key in PARAMETERS.values() if key != "HARIS_UI_IMAGE")
        or values.get("HARIS_UI_IMAGE", BOOTSTRAP_IMAGE) != BOOTSTRAP_IMAGE
    )
    if not resources:
        # A missing group is not permission/list failure. Do not mask a stale
        # target pointer or a deleted deployment as a clean first provision.
        if has_ui_evidence:
            raise RuntimeError(
                "UI deployment evidence exists but the target group is empty or missing."
            )
        return {"name": "", "image": BOOTSTRAP_IMAGE, "registryServer": "", "registryIdentity": ""}

    url = values.get("frontendUrl", "")
    if not has_ui_evidence:
        for resource in resources:
            if resource.get("type", "").lower() != "microsoft.app/containerapps":
                continue
            name = resource.get("name")
            if not isinstance(name, str) or not name or "-ui-" in name.lower():
                break
            app = azure("containerapp", "show", "--name", name, *scope)
            if (app.get("tags") or {}).get("azd-service-name", "").lower() == "ui":
                break
        else:
            return {"name": "", "image": BOOTSTRAP_IMAGE, "registryServer": "", "registryIdentity": ""}
    parsed = urlsplit(url)
    if not (
        parsed.scheme == "https"
        and parsed.hostname
        and parsed.netloc == parsed.hostname
        and parsed.path in ("", "/")
        and not parsed.query
        and not parsed.fragment
    ):
        raise RuntimeError(
            "A valid frontendUrl output is required for a nonempty group; no legacy-name fallback."
        )
    prefix = target_prefix(subscription, group)
    # Do not choose the first app or infer an environment from naming conventions.
    # The output belongs to the explicitly selected azd environment; the live
    # FQDN and resource ID must independently confirm it inside the target group.
    candidates = []
    for resource in resources:
        if resource.get("type", "").lower() != "microsoft.app/containerapps":
            continue
        app = azure("containerapp", "show", "--name", resource["name"], *scope)
        properties = app.get("properties", {})
        ingress = properties.get("configuration", {}).get("ingress") or {}
        if ingress.get("fqdn", "").lower() == parsed.hostname:
            candidates.append(app)
    if len(candidates) != 1:
        raise RuntimeError(
            "frontendUrl must identify exactly one live Container App in the target group."
        )
    app = candidates[0]
    expected_id = prefix + "Microsoft.App/containerApps/" + app["name"]
    if (
        app.get("id", "").lower() != expected_id.lower()
        or app.get("tags", {}).get("azd-service-name") != "ui"
    ):
        raise RuntimeError("The matched resource is not a proven UI service in the target group.")
    properties = app["properties"]
    configuration = properties["configuration"]
    traffic = configuration["ingress"].get("traffic", [])
    ready = properties.get("latestReadyRevisionName")
    if configuration.get("activeRevisionsMode") != "Single" or not ready or len(traffic) != 1:
        raise RuntimeError(
            "Only a single, ready, unambiguously routed UI revision can be preserved."
        )
    route = traffic[0]
    route_revision = route.get("revisionName")
    if (
        route.get("weight") != 100
        or (route_revision not in (None, "") and route_revision != ready)
        or not (route_revision == ready or route.get("latestRevision") is True)
    ):
        raise RuntimeError("UI traffic does not resolve exclusively to the ready revision.")
    revision = azure(
        "containerapp", "revision", "show", "--name", app["name"], "--revision", ready, *scope
    )
    state = revision.get("properties", {})
    if (
        revision.get("name") != ready
        or not state.get("active")
        or state.get("healthState") != "Healthy"
        or state.get("provisioningState") != "Provisioned"
    ):
        raise RuntimeError("The selected UI revision is not active, provisioned and healthy.")
    containers = state.get("template", {}).get("containers", [])
    if (
        len(containers) != 1
        or containers[0].get("name") not in ("haris-ui", "haris-ai-ui")
        or not containers[0].get("image")
    ):
        raise RuntimeError("Unsupported UI container layout; refusing to replace it.")
    image = containers[0]["image"]
    # Outputs constrain live evidence; missing identity outputs never authorize
    # choosing an arbitrary UAMI from the group. Only the existing project ACR
    # binding can establish identity without an explicit client ID.
    project_server = values.get("AZURE_CONTAINER_REGISTRY_ENDPOINT") or values.get(
        "containerRegistryLoginServer", ""
    )
    project_name = values.get("containerRegistryName", "")
    if not project_server and not project_name:
        raise RuntimeError("Project registry outputs are required.")
    if any(
        values.get(key) and values[key].lower() != project_server.lower()
        for key in ("AZURE_CONTAINER_REGISTRY_ENDPOINT", "containerRegistryLoginServer")
    ):
        raise RuntimeError("Project registry outputs disagree.")
    project_client = values.get("AZURE_CLIENT_ID") or values.get("userManagedIdentityClientId", "")
    if any(
        values.get(key) and values[key].lower() != project_client.lower()
        for key in ("AZURE_CLIENT_ID", "userManagedIdentityClientId")
    ):
        raise RuntimeError("Project managed identity outputs disagree.")
    project_registries = []
    for resource in resources:
        if resource.get("type", "").lower() != "microsoft.containerregistry/registries":
            continue
        registry_resource = azure("acr", "show", "--name", resource["name"], *scope)
        if (
            project_server
            and registry_resource.get("loginServer", "").lower() == project_server.lower()
        ) or (
            not project_server and registry_resource.get("name", "").lower() == project_name.lower()
        ):
            project_registries.append(registry_resource)
    if len(project_registries) != 1:
        raise RuntimeError("Cannot verify the project registry in the target group.")
    project_registry = project_registries[0]
    if project_name and project_registry.get("name", "").lower() != project_name.lower():
        raise RuntimeError("Project registry outputs disagree.")
    project_server = project_registry.get("loginServer", "")
    if not project_server:
        raise RuntimeError("Cannot verify the project registry login server.")
    registries = configuration.get("registries") or []
    project_bindings = [
        r for r in registries if r.get("server", "").lower() == project_server.lower()
    ]
    if len(project_bindings) > 1:
        raise RuntimeError("Ambiguous project registry bindings.")
    bound_identity = project_bindings[0].get("identity", "") if project_bindings else ""
    if not project_client and not bound_identity:
        raise RuntimeError(
            "Project registry binding is required when identity outputs are missing."
        )
    project_identities = []
    for resource in resources:
        if resource.get("type", "").lower() != "microsoft.managedidentity/userassignedidentities":
            continue
        identity_resource = azure("identity", "show", "--name", resource["name"], *scope)
        if (
            identity_resource.get("clientId", "").lower() == project_client.lower()
            if project_client
            else identity_resource.get("id", "").lower() == bound_identity.lower()
        ):
            project_identities.append(identity_resource)
    if len(project_identities) != 1:
        raise RuntimeError(
            "Cannot verify the project registry and managed identity in the target group."
        )
    project_identity = project_identities[0].get("id", "")
    expected_identity = (
        prefix + "Microsoft.ManagedIdentity/userAssignedIdentities/" + project_identities[0]["name"]
    )
    expected_registry = (
        prefix + "Microsoft.ContainerRegistry/registries/" + project_registry["name"]
    )
    if (
        project_identity.lower() != expected_identity.lower()
        or project_registry.get("id", "").lower() != expected_registry.lower()
    ):
        raise RuntimeError("Project registry or identity resource is outside the target group.")

    identity_config = app.get("identity") or {}
    identities = identity_config.get("userAssignedIdentities") or {}
    if "systemassigned" in (identity_config.get("type") or "").lower():
        raise RuntimeError("System-assigned UI identity cannot be preserved safely.")
    if configuration.get("secrets"):
        raise RuntimeError("Existing UI secrets cannot be preserved safely.")
    if not 1 <= len(registries) <= 2:
        raise RuntimeError("Unsupported existing UI registry bindings.")
    seen = set()
    for registry in registries:
        server = registry.get("server", "")
        identity = registry.get("identity", "")
        if (
            not server
            or server.lower() in seen
            or not identity.lower().startswith(
                (prefix + "Microsoft.ManagedIdentity/userAssignedIdentities/").lower()
            )
            or identity.lower() not in {key.lower() for key in identities}
            or registry.get("passwordSecretRef")
            or registry.get("username")
        ):
            raise RuntimeError(
                "Cannot preserve a proven, attached user-assigned registry identity."
            )
        seen.add(server.lower())
        if (
            server.lower() == project_server.lower()
            and identity.lower() != project_identity.lower()
        ):
            raise RuntimeError("Project registry has a conflicting managed identity.")
    if image != BOOTSTRAP_IMAGE and image.split("/", 1)[0].lower() not in seen:
        raise RuntimeError("UI image is outside its authorized registries.")
    # At most one non-project binding can be represented by the template.
    other = [r for r in registries if r["server"].lower() != project_server.lower()]
    if len(other) > 1:
        raise RuntimeError("Multiple non-project UI registries cannot be preserved safely.")
    registry = other[0] if other else registries[0]
    allowed_identities = {project_identity.lower(), registry["identity"].lower()}
    if any(key.lower() not in allowed_identities for key in identities):
        raise RuntimeError("Additional UI identities cannot be preserved safely.")
    return {
        "name": app["name"],
        "image": image,
        "registryServer": registry["server"],
        "registryIdentity": registry["identity"],
    }


def main() -> None:
    environment = os.environ.get("AZURE_ENV_NAME", "")
    if not environment:
        raise RuntimeError("AZURE_ENV_NAME must explicitly identify the azd hook environment.")
    try:
        values = json.loads(
            command("azd", "env", "get-values", "--environment", environment, "--output", "json")
        )
    except ValueError:
        raise RuntimeError("Invalid azd environment JSON; UI preservation stopped.") from None
    if not isinstance(values, dict) or values.get("AZURE_ENV_NAME") != environment:
        raise RuntimeError("The loaded azd environment does not match the hook environment.")
    for key in ("AZURE_SUBSCRIPTION_ID", "AZURE_RESOURCE_GROUP"):
        if os.environ.get(key) and os.environ[key].lower() != values.get(key, "").lower():
            raise RuntimeError("Hook target disagrees with the persisted azd environment.")
    selected = discover(values)
    # Validate every value before the first local write. Do not persist secrets
    # or stale SERVICE_UI_IMAGE_NAME; only the live ready revision is a source.
    if any(not re.fullmatch(r"[A-Za-z0-9._:/@+=,-]*", value) for value in selected.values()):
        raise RuntimeError("Unsupported UI provisioning value; refusing to persist it.")
    for field, key in PARAMETERS.items():
        value = selected[field]
        default = BOOTSTRAP_IMAGE if field == "image" else ""
        if values.get(key, default) != value:
            command("azd", "env", "set", key, value, "--environment", environment)
    print("UI provisioning source verified; azd deploy ui builds the current local frontend.")


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
    except (KeyError, TypeError, AttributeError, ValueError):
        # Unexpected response shapes fail closed without printing response data.
        print(
            "UI preservation failed. Verify the environment target, frontendUrl, ready revision and registry identity before provisioning.",
            file=sys.stderr,
        )
        sys.exit(1)
