"""Image-only job synchronization for an explicitly authorized deployment hook."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import time
import urllib.request

from deployment_cli import resolve_cli


def cli_json(*arguments: str):
    result = subprocess.run(
        [resolve_cli("az"), *arguments, "--output", "json", "--only-show-errors"],
        capture_output=True, text=True, check=False,
    )
    if result.returncode:
        raise RuntimeError(f"Azure CLI {arguments[0]} failed ({result.returncode}).")
    return json.loads(result.stdout)


def environment_value(name: str, *, optional: bool = False) -> str:
    command = [resolve_cli("azd"), "env", "get-value", name]
    if environment := os.environ.get("AZURE_ENV_NAME"):
        command.extend(["--environment", environment])
    result = subprocess.run(
        command,
        capture_output=True, text=True, check=False,
    )
    if result.returncode:
        if optional:
            return ""
        raise RuntimeError(f"Missing deployment output {name}.")
    return result.stdout.strip()


def image_template(template: dict, image: str) -> dict:
    """Retain operational configuration; omit only ARM response-only fields."""
    updated = copy.deepcopy(template)
    for container in updated["containers"]:
        container["image"] = image
        container.pop("imageType", None)
        container.get("resources", {}).pop("ephemeralStorage", None)
    return updated


def synchronize_job(resource_id: str, image: str, token: str) -> None:
    url = f"https://management.azure.com{resource_id}?api-version=2024-03-01"

    def request(method: str, body: dict | None = None) -> dict:
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            url, data=payload, method=method,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=120) as response:
            content = response.read()
            if not content and method == "PATCH":
                return {}
            return json.loads(content)

    before = request("GET")
    template = image_template(before["properties"]["template"], image)
    # Do not send GET identity metadata or reconstruct env/secretRef entries.
    request("PATCH", {"properties": {"template": template}})
    for attempt in range(10):
        after = request("GET")
        state = after["properties"].get("provisioningState")
        if state in {"Failed", "Canceled"}:
            raise RuntimeError("Job image update failed provisioning.")
        if state == "Succeeded" and all(container["image"] == image for container in after["properties"]["template"]["containers"]):
            break
        if attempt < 9:
            time.sleep(3)
    else:
        raise RuntimeError("Job image update did not reach successful terminal provisioning.")
    if image_template(after["properties"]["template"], image) != template:
        raise RuntimeError("Job operational template changed during image synchronization.")
    if any(container["image"] != image for container in after["properties"]["template"]["containers"]):
        raise RuntimeError("Job image synchronization did not persist.")
    for field in ("configuration", "environmentId", "workloadProfileName"):
        if before["properties"].get(field) != after["properties"].get(field):
            raise RuntimeError(f"Job {field} changed during image synchronization.")
    if before.get("identity") != after.get("identity"):
        raise RuntimeError("Job identity changed during image synchronization.")


def main() -> None:
    weekly_deployment_state = environment_value("weeklyInsightsJobsDeployed", optional=True)
    independent_deployment_state = environment_value("independentFinopsJobsDeployed", optional=True)
    weekly = environment_value("weeklyDigestJobName", optional=True)
    optional_jobs = environment_value("independentFinopsJobNames", optional=True)
    independent_names = json.loads(optional_jobs) if optional_jobs else []
    weekly_enabled = weekly_deployment_state.lower() == "true" if weekly_deployment_state else bool(weekly)
    independent_enabled = (
        independent_deployment_state.lower() == "true"
        if independent_deployment_state else bool(independent_names)
    )
    jobs = [
        *([weekly] if weekly_enabled and weekly else []),
        *(independent_names if independent_enabled else []),
    ]
    if not jobs:
        print("No Weekly Insights Container Apps Jobs are deployed; skipping image synchronization.")
        return
    api = environment_value("containerAppName")
    group = environment_value("resourceGroupName")
    subscription = environment_value("AZURE_SUBSCRIPTION_ID")
    app = cli_json(
        "containerapp", "show", "--name", api, "--resource-group", group,
        "--subscription", subscription,
    )
    image = app["properties"]["template"]["containers"][0]["image"]
    token = cli_json(
        "account", "get-access-token", "--resource", "https://management.azure.com/",
        "--subscription", subscription,
    )["accessToken"]
    for job in jobs:
        resource_id = (
            f"/subscriptions/{subscription}/resourceGroups/{group}"
            f"/providers/Microsoft.App/jobs/{job}"
        )
        synchronize_job(resource_id, image, token)
        print(f"Synchronized backend image for {job}.")


if __name__ == "__main__":
    main()
