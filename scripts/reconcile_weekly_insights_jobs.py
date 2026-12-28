"""Remove disabled Weekly Insights Container Apps Jobs after Bicep provisioning."""

from __future__ import annotations

import json
import os
import subprocess

from deployment_cli import resolve_cli


def environment_value(name: str) -> str:
    command = [resolve_cli("azd"), "env", "get-value", name]
    if environment := os.environ.get("AZURE_ENV_NAME"):
        command.extend(["--environment", environment])
    result = subprocess.run(
        command, capture_output=True, text=True, check=False,
    )
    if result.returncode:
        raise RuntimeError(f"Missing deployment output {name}.")
    return result.stdout.strip()


def cli_json(*arguments: str):
    result = subprocess.run(
        [resolve_cli("az"), *arguments, "--output", "json", "--only-show-errors"],
        capture_output=True, text=True, check=False,
    )
    if result.returncode:
        raise RuntimeError(f"Azure CLI {arguments[0]} failed ({result.returncode}).")
    return json.loads(result.stdout)


def jobs_to_remove(
    weekly_name: str,
    independent_names: list[str],
    *,
    weekly_enabled: bool,
    independent_enabled: bool,
) -> list[str]:
    candidates = []
    if not weekly_enabled and weekly_name:
        candidates.append(weekly_name)
    if not independent_enabled:
        candidates.extend(independent_names)
    return list(dict.fromkeys(name for name in candidates if name))


def reconcile_jobs(resource_group: str, subscription: str, names: list[str]) -> None:
    if not names:
        print("Weekly Insights Container Apps Jobs are enabled; nothing to remove.")
        return
    existing = {
        item.get("name")
        for item in cli_json(
            "containerapp", "job", "list", "--resource-group", resource_group,
            "--subscription", subscription,
        )
        if isinstance(item, dict)
    }
    for name in names:
        if name not in existing:
            continue
        result = subprocess.run(
            [resolve_cli("az"), "containerapp", "job", "delete", "--name", name,
             "--resource-group", resource_group, "--subscription", subscription,
             "--yes", "--only-show-errors"],
            capture_output=True, text=True, check=False,
        )
        if result.returncode:
            raise RuntimeError(f"Could not remove disabled Container Apps Job {name}.")
        print(f"Removed disabled Weekly Insights Container Apps Job {name}.")


def main() -> None:
    weekly_name = environment_value("knownWeeklyDigestJobName")
    independent_names = json.loads(environment_value("knownIndependentFinopsJobNames"))
    if not isinstance(independent_names, list) or not all(isinstance(name, str) for name in independent_names):
        raise RuntimeError("Invalid knownIndependentFinopsJobNames deployment output.")
    names = jobs_to_remove(
        weekly_name,
        independent_names,
        weekly_enabled=environment_value("weeklyInsightsJobsDeployed").lower() == "true",
        independent_enabled=environment_value("independentFinopsJobsDeployed").lower() == "true",
    )
    reconcile_jobs(
        environment_value("resourceGroupName"),
        environment_value("AZURE_SUBSCRIPTION_ID"),
        names,
    )


if __name__ == "__main__":
    main()
