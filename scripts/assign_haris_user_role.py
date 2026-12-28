"""Assign Haris.User to the user deploying this azd environment."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import UUID

from deployment_cli import resolve_cli

ROLE_NAME = "Haris.User"
ARGUMENT_PATTERN = re.compile(r"[A-Za-z0-9._:/@+=,-]*")


def command(cli: str, *arguments: str) -> str:
    if any(not ARGUMENT_PATTERN.fullmatch(argument) for argument in arguments):
        raise RuntimeError("Unsafe deployment CLI argument; refusing to run.")
    command_arguments = [resolve_cli(cli), *arguments]
    if cli == "az":
        command_arguments.append("--only-show-errors")
    try:
        result = subprocess.run(
            command_arguments,
            capture_output=True,
            text=True,
            check=False,
            shell=False,
        )
    except OSError:
        raise RuntimeError(f"Could not start {cli}; Haris.User assignment stopped.") from None
    if result.returncode:
        raise RuntimeError(f"{cli} command failed ({result.returncode}); Haris.User assignment stopped.")
    return result.stdout.strip()


def json_command(cli: str, *arguments: str) -> dict:
    try:
        value = json.loads(command(cli, *arguments, "--output", "json"))
    except ValueError:
        raise RuntimeError("Invalid CLI JSON; Haris.User assignment stopped.") from None
    if not isinstance(value, dict):
        raise RuntimeError("Unexpected CLI response; Haris.User assignment stopped.")
    return value


def read_environment() -> dict:
    environment = os.environ.get("AZURE_ENV_NAME", "")
    if not environment:
        raise RuntimeError("AZURE_ENV_NAME must identify the active azd environment.")
    values = json_command(
        "azd", "env", "get-values", "--environment", environment
    )
    if values.get("AZURE_ENV_NAME") != environment:
        raise RuntimeError("Loaded azd environment does not match the hook environment.")
    return values


def normalize_object_id(value: str) -> str:
    try:
        return str(UUID(value))
    except (AttributeError, TypeError, ValueError):
        raise RuntimeError("HARIS_USER_OBJECT_ID must be a valid Entra object ID.") from None


def resolve_user_id(values: dict) -> str:
    configured = values.get("HARIS_USER_OBJECT_ID", "").strip()
    if configured:
        return normalize_object_id(configured)

    account = json_command("az", "account", "show")
    user_type = (account.get("user") or {}).get("type", "").lower()
    if user_type != "user":
        raise RuntimeError(
            "Set HARIS_USER_OBJECT_ID to the intended user's Entra object ID "
            "for service-principal or noninteractive deployments."
        )
    return normalize_object_id(command(
        "az", "ad", "signed-in-user", "show", "--query", "id", "--output", "tsv",
        "--only-show-errors",
    ))


def graph_json(token: str, method: str, url: str, body: dict | None = None) -> dict:
    payload = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    request = Request(url, data=payload, headers=headers, method=method)
    try:
        with urlopen(request, timeout=30) as response:
            content = response.read()
    except HTTPError as error:
        if error.code == 409:
            return {}
        raise RuntimeError(f"Microsoft Graph {method} failed (HTTP {error.code}).") from None
    except URLError:
        raise RuntimeError("Could not reach Microsoft Graph to assign Haris.User.") from None
    if not content:
        return {}
    try:
        result = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise RuntimeError("Microsoft Graph returned invalid JSON.") from None
    if not isinstance(result, dict):
        raise RuntimeError("Microsoft Graph returned an unexpected response.")
    return result


def has_role_assignment(token: str, service_principal_id: str, user_id: str, role_id: str) -> bool:
    url = (
        "https://graph.microsoft.com/v1.0/servicePrincipals/"
        f"{service_principal_id}/appRoleAssignedTo?$select=principalId,appRoleId"
    )
    while url:
        response = graph_json(token, "GET", url)
        assignments = response.get("value", [])
        if any(
            assignment.get("principalId", "").lower() == user_id.lower()
            and assignment.get("appRoleId", "").lower() == role_id.lower()
            for assignment in assignments
            if isinstance(assignment, dict)
        ):
            return True
        url = response.get("@odata.nextLink", "")
    return False


def ensure_role_assignment(
    token: str, service_principal_id: str, user_id: str, role_id: str
) -> bool:
    if has_role_assignment(token, service_principal_id, user_id, role_id):
        return False
    graph_json(
        token,
        "POST",
        f"https://graph.microsoft.com/v1.0/users/{user_id}/appRoleAssignments",
        {
            "principalId": user_id,
            "resourceId": service_principal_id,
            "appRoleId": role_id,
        },
    )
    if not has_role_assignment(token, service_principal_id, user_id, role_id):
        raise RuntimeError("Haris.User assignment was not found after the Graph request.")
    return True


def main() -> int:
    try:
        values = read_environment()
        api_client_id = values.get("entraApiClientId", "").strip()
        if not api_client_id:
            print("Entra sign-in is disabled; skipping Haris.User assignment.")
            return 0

        user_id = resolve_user_id(values)
        service_principal = json_command("az", "ad", "sp", "show", "--id", api_client_id)
        role = next(
            (
                item for item in service_principal.get("appRoles", [])
                if item.get("value") == ROLE_NAME and item.get("isEnabled")
            ),
            None,
        )
        service_principal_id = service_principal.get("id", "")
        if not service_principal_id or not role or not role.get("id"):
            raise RuntimeError("The deployed API service principal does not expose Haris.User.")

        token = command(
            "az", "account", "get-access-token", "--resource-type", "ms-graph",
            "--query", "accessToken", "--output", "tsv", "--only-show-errors",
        )
        if not token:
            raise RuntimeError("Could not acquire a Microsoft Graph token.")
        created = ensure_role_assignment(
            token, service_principal_id, user_id, role["id"]
        )
        print("Haris.User assigned to deployment user." if created else "Deployment user already has Haris.User.")
        return 0
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        return 1
    except (KeyError, TypeError, AttributeError):
        print("Haris.User assignment failed due to an unexpected response.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())