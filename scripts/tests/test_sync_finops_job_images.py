"""Offline deployment-hook regression coverage; never accesses Azure."""

import copy
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


with pytest.MonkeyPatch.context() as monkeypatch:
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1]))
    import deployment_cli
    import sync_finops_job_images as sync_images
    import reconcile_weekly_insights_jobs as reconcile_jobs


@pytest.fixture(autouse=True)
def deployment_cli_on_path(monkeypatch):
    monkeypatch.setattr(deployment_cli, "which", lambda name: name)


@pytest.mark.parametrize("module", [sync_images, reconcile_jobs])
def test_cli_json_uses_resolved_executable(monkeypatch, module):
    executable = r"C:\Program Files\Azure CLI\az.cmd"
    monkeypatch.setattr(deployment_cli, "which", lambda name: executable if name == "az" else None)
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=0, stdout='{"name": "job"}')

    monkeypatch.setattr(module.subprocess, "run", run)
    assert module.cli_json("containerapp", "job", "show") == {"name": "job"}
    assert calls == [([
        executable, "containerapp", "job", "show", "--output", "json", "--only-show-errors",
    ], {"capture_output": True, "text": True, "check": False})]


@pytest.mark.parametrize("module", [sync_images, reconcile_jobs])
def test_cli_json_failure_stops_hook(monkeypatch, module):
    monkeypatch.setattr(
        deployment_cli, "which", lambda name: r"C:\Program Files\Azure CLI\az.cmd",
    )
    monkeypatch.setattr(
        module.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout="not JSON"),
    )
    with pytest.raises(RuntimeError, match=r"Azure CLI containerapp failed \(1\)\."):
        module.cli_json("containerapp", "job", "show")


@pytest.mark.parametrize("module", [sync_images, reconcile_jobs])
@pytest.mark.parametrize("cli", ["az", "azd"])
def test_missing_cli_stops_before_subprocess(monkeypatch, module, cli):
    monkeypatch.setattr(deployment_cli, "which", lambda name: None)
    monkeypatch.setattr(
        module.subprocess, "run",
        lambda *args, **kwargs: pytest.fail("Missing CLI must not invoke subprocess"),
    )
    with pytest.raises(
        RuntimeError, match=rf"Required deployment CLI {cli} was not found on PATH\.",
    ):
        if cli == "az":
            module.cli_json("containerapp", "job", "list")
        elif module is sync_images:
            module.environment_value("resourceGroupName", optional=True)
        else:
            module.environment_value("resourceGroupName")


@pytest.mark.parametrize("module", [sync_images, reconcile_jobs])
@pytest.mark.parametrize("environment", [None, "haristest"])
def test_output_lookup_targets_hook_environment(monkeypatch, module, environment):
    if environment is None:
        monkeypatch.delenv("AZURE_ENV_NAME", raising=False)
    else:
        monkeypatch.setenv("AZURE_ENV_NAME", environment)
    executable = r"C:\Program Files\Azure Developer CLI\azd.cmd"
    monkeypatch.setattr(deployment_cli, "which", lambda name: executable if name == "azd" else None)
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0, stdout="rg-haristest\n")

    monkeypatch.setattr(module.subprocess, "run", run)
    assert module.environment_value("resourceGroupName") == "rg-haristest"
    expected = [executable, "env", "get-value", "resourceGroupName"]
    if environment:
        expected.extend(["--environment", environment])
    assert calls == [expected]


@pytest.mark.parametrize("module", [sync_images, reconcile_jobs])
def test_required_deployment_output_failure_stops_hook(monkeypatch, module):
    monkeypatch.setenv("AZURE_ENV_NAME", "haristest")
    monkeypatch.setattr(
        module.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout=""),
    )
    with pytest.raises(RuntimeError, match="Missing deployment output resourceGroupName"):
        module.environment_value("resourceGroupName")


def test_reconciliation_uses_emitted_resource_group_output(monkeypatch):
    values = {
        "knownWeeklyDigestJobName": "weekly",
        "knownIndependentFinopsJobNames": '["cost"]',
        "weeklyInsightsJobsDeployed": "false",
        "independentFinopsJobsDeployed": "false",
        "resourceGroupName": "rg-haristest",
        "AZURE_SUBSCRIPTION_ID": "subscription",
    }
    monkeypatch.setattr(reconcile_jobs, "environment_value", values.__getitem__)
    reconciled = []
    monkeypatch.setattr(
        reconcile_jobs, "reconcile_jobs",
        lambda group, subscription, names: reconciled.append((group, subscription, names)),
    )
    reconcile_jobs.main()
    assert reconciled == [("rg-haristest", "subscription", ["weekly", "cost"])]


def job():
    return {
        "identity": {"type": "UserAssigned", "userAssignedIdentities": {"identity": {}}},
        "properties": {
            "provisioningState": "Succeeded",
            "environmentId": "environment",
            "workloadProfileName": "Consumption",
            "configuration": {"triggerType": "Schedule", "secrets": [{"name": "auth-password"}]},
            "template": {
                "containers": [{
                    "name": "worker", "image": "old", "imageType": "ContainerImage",
                    "env": [{"name": "AUTH_PASSWORD", "secretRef": "auth-password"}],
                    "resources": {"cpu": 2.75, "memory": "5.5Gi", "ephemeralStorage": ""},
                }],
            },
        },
    }


def test_image_template_preserves_operational_fields_and_secret_reference():
    original = job()["properties"]["template"]
    updated = sync_images.image_template(original, "new")
    assert original["containers"][0]["image"] == "old"
    container = updated["containers"][0]
    assert container["image"] == "new"
    assert container["env"] == [{"name": "AUTH_PASSWORD", "secretRef": "auth-password"}]
    assert container["resources"] == {"cpu": 2.75, "memory": "5.5Gi"}
    assert "imageType" not in container


@pytest.mark.parametrize("drift", [None, "env", "configuration", "identity"])
def test_sync_sends_only_full_template_and_rejects_drift(monkeypatch, drift):
    original = job()
    saved = copy.deepcopy(original)
    saved["properties"]["template"] = sync_images.image_template(
        original["properties"]["template"], "new"
    )
    if drift == "env":
        saved["properties"]["template"]["containers"][0]["env"][0]["value"] = ""
    elif drift == "configuration":
        saved["properties"]["configuration"]["triggerType"] = "Manual"
    elif drift == "identity":
        saved["identity"]["type"] = "SystemAssigned"
    calls = []

    def request(req, timeout):
        calls.append(req)
        assert timeout == 120
        response = original if len(calls) == 1 else saved
        return io.BytesIO(json.dumps(response).encode())

    monkeypatch.setattr(sync_images.urllib.request, "urlopen", request)
    if drift:
        with pytest.raises(RuntimeError):
            sync_images.synchronize_job("/resource", "new", "test-token")
    else:
        sync_images.synchronize_job("/resource", "new", "test-token")
    assert [request.method for request in calls] == ["GET", "PATCH", "GET"]
    payload = json.loads(calls[1].data)
    assert set(payload) == {"properties"}
    assert set(payload["properties"]) == {"template"}
    assert payload["properties"]["template"]["containers"][0]["env"] == [
        {"name": "AUTH_PASSWORD", "secretRef": "auth-password"}
    ]


def test_sync_accepts_empty_patch_response_and_waits_for_persisted_image(monkeypatch):
    original = job()
    saved = copy.deepcopy(original)
    saved["properties"]["template"] = sync_images.image_template(
        original["properties"]["template"], "new"
    )
    responses = iter([original, None, original, saved])
    waits = []

    def request(req, timeout):
        response = next(responses)
        return io.BytesIO(b"" if response is None else json.dumps(response).encode())

    monkeypatch.setattr(sync_images.urllib.request, "urlopen", request)
    monkeypatch.setattr(sync_images.time, "sleep", waits.append)
    sync_images.synchronize_job("/resource", "new", "test-token")
    assert waits == [3]


@pytest.mark.parametrize("state", ["Failed", "Canceled", "Updating"])
def test_matching_image_is_not_terminal_success(monkeypatch, state):
    original = job()
    saved = copy.deepcopy(original)
    saved["properties"]["template"] = sync_images.image_template(original["properties"]["template"], "new")
    saved["properties"]["provisioningState"] = state
    calls = []
    def request(req, timeout):
        calls.append(req)
        return io.BytesIO(json.dumps(original if len(calls) == 1 else saved).encode())
    monkeypatch.setattr(sync_images.urllib.request, "urlopen", request)
    monkeypatch.setattr(sync_images.time, "sleep", lambda seconds: None)
    with pytest.raises(RuntimeError):
        sync_images.synchronize_job("/resource", "new", "test-token")


def test_waits_for_succeeded_even_when_image_already_matches(monkeypatch):
    original = job()
    saved = copy.deepcopy(original)
    saved["properties"]["template"] = sync_images.image_template(original["properties"]["template"], "new")
    updating = copy.deepcopy(saved)
    updating["properties"]["provisioningState"] = "Updating"
    responses = iter([original, None, updating, saved])
    monkeypatch.setattr(sync_images.urllib.request, "urlopen",
                        lambda req, timeout: io.BytesIO(json.dumps(next(responses)).encode()))
    waits = []
    monkeypatch.setattr(sync_images.time, "sleep", waits.append)
    sync_images.synchronize_job("/resource", "new", "test-token")
    assert waits == [3]


def test_job_cleanup_tracks_feature_deployment_state():
    assert reconcile_jobs.jobs_to_remove(
        "weekly", ["cost", "anomaly"], weekly_enabled=False, independent_enabled=False,
    ) == ["weekly", "cost", "anomaly"]
    assert reconcile_jobs.jobs_to_remove(
        "weekly", ["cost", "anomaly"], weekly_enabled=True, independent_enabled=False,
    ) == ["cost", "anomaly"]
    assert reconcile_jobs.jobs_to_remove(
        "weekly", ["cost", "anomaly"], weekly_enabled=True, independent_enabled=True,
    ) == []


def test_image_sync_skips_when_no_jobs_are_deployed(monkeypatch, capsys):
    values = {
        "weeklyInsightsJobsDeployed": "false",
        "independentFinopsJobsDeployed": "false",
        "weeklyDigestJobName": "",
        "independentFinopsJobNames": "[]",
    }
    monkeypatch.setattr(sync_images, "environment_value", lambda name, optional=False: values[name])
    monkeypatch.setattr(sync_images, "cli_json", lambda *args: pytest.fail("Azure CLI should not be called"))
    sync_images.main()
    assert "No Weekly Insights Container Apps Jobs" in capsys.readouterr().out


def test_image_sync_uses_legacy_outputs_until_bicep_provision_updates_them(monkeypatch):
    values = {
        "weeklyInsightsJobsDeployed": "",
        "independentFinopsJobsDeployed": "",
        "weeklyDigestJobName": "weekly",
        "independentFinopsJobNames": "[]",
        "containerAppName": "api",
        "resourceGroupName": "rg",
        "AZURE_SUBSCRIPTION_ID": "subscription",
    }
    monkeypatch.setattr(sync_images, "environment_value", lambda name, optional=False: values[name])
    monkeypatch.setattr(sync_images, "cli_json", lambda *args: (
        {"properties": {"template": {"containers": [{"image": "api-image"}]}}}
        if args[1] == "show" else {"accessToken": "token"}
    ))
    synchronized = []
    monkeypatch.setattr(sync_images, "synchronize_job", lambda resource, image, token: synchronized.append(resource))
    sync_images.main()
    assert synchronized == ["/subscriptions/subscription/resourceGroups/rg/providers/Microsoft.App/jobs/weekly"]


def test_job_reconciliation_deletes_only_known_jobs_in_target_subscription(monkeypatch):
    executable = r"C:\Program Files\Azure CLI\az.cmd"
    monkeypatch.setattr(deployment_cli, "which", lambda name: executable if name == "az" else None)
    listed = []
    deleted = []

    def cli_json(*arguments):
        listed.extend(arguments)
        return [{"name": "weekly"}, {"name": "unrelated-job"}]

    def subprocess_run(arguments, **kwargs):
        deleted.append(arguments)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(reconcile_jobs, "cli_json", cli_json)
    monkeypatch.setattr(reconcile_jobs.subprocess, "run", subprocess_run)
    reconcile_jobs.reconcile_jobs("rg", "subscription", ["weekly", "stale-known-job"])

    assert listed == [
        "containerapp", "job", "list", "--resource-group", "rg",
        "--subscription", "subscription",
    ]
    assert deleted == [[
        executable, "containerapp", "job", "delete", "--name", "weekly",
        "--resource-group", "rg", "--subscription", "subscription",
        "--yes", "--only-show-errors",
    ]]
