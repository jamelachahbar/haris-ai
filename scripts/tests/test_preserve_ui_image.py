"""Offline UI provisioning guards. All deployment subprocesses are mocked."""

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

with pytest.MonkeyPatch.context() as monkeypatch:
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1]))
    import deployment_cli
    import preserve_ui_image as ui


ROOT = Path(__file__).parents[2]
SUBSCRIPTION = "00000000-0000-0000-0000-000000000001"
GROUP = "rg-test"
PREFIX = ui.target_prefix(SUBSCRIPTION, GROUP)
IDENTITY = PREFIX + "Microsoft.ManagedIdentity/userAssignedIdentities/pull"
APP_ID = PREFIX + "Microsoft.App/containerApps/ui-test"
REGISTRY = "test.azurecr.io"
PROJECT_SERVER = "project.azurecr.io"
PROJECT_IDENTITY = PREFIX + "Microsoft.ManagedIdentity/userAssignedIdentities/project"
PROJECT_CLIENT = "11111111-1111-1111-1111-111111111111"
PROJECT_ACR_ID = PREFIX + "Microsoft.ContainerRegistry/registries/project"
IMAGE = REGISTRY + "/ui@sha256:" + "6" * 64
READY = "ui-test--ready"


@pytest.fixture(autouse=True)
def no_real_cli(monkeypatch):
    monkeypatch.setattr(
        ui.subprocess, "run", lambda *a, **k: pytest.fail("Unexpected real subprocess")
    )
    monkeypatch.setattr(deployment_cli, "which", lambda name: name)
    monkeypatch.setenv("AZURE_ENV_NAME", "test")
    monkeypatch.delenv("AZURE_SUBSCRIPTION_ID", raising=False)
    monkeypatch.delenv("AZURE_RESOURCE_GROUP", raising=False)


def environment():
    return {
        "AZURE_ENV_NAME": "test",
        "AZURE_SUBSCRIPTION_ID": SUBSCRIPTION,
        "AZURE_RESOURCE_GROUP": GROUP,
        "resourceGroupName": GROUP,
        "AZURE_CONTAINER_REGISTRY_ENDPOINT": PROJECT_SERVER,
        "containerRegistryLoginServer": PROJECT_SERVER,
        "containerRegistryName": "project",
        "AZURE_CLIENT_ID": PROJECT_CLIENT,
        "frontendUrl": "https://ui-test.example.azurecontainerapps.io",
        "SERVICE_UI_IMAGE_NAME": REGISTRY + "/ui:stale-tracked-tag",
    }


def app():
    return {
        "id": APP_ID,
        "name": "ui-test",
        "tags": {"azd-service-name": "ui"},
        "identity": {"userAssignedIdentities": {IDENTITY: {"clientId": "not-a-secret"}}},
        "properties": {
            "latestRevisionName": "ui-test--not-ready",
            "latestReadyRevisionName": READY,
            "configuration": {
                "activeRevisionsMode": "Single",
                "ingress": {
                    "fqdn": "ui-test.example.azurecontainerapps.io",
                    "traffic": [
                        {
                            "label": "label-1",
                            "latestRevision": True,
                            "revisionName": "",
                            "weight": 100,
                        }
                    ],
                },
                "registries": [{"server": REGISTRY, "identity": IDENTITY}],
            },
            "template": {"containers": [{"name": "haris-ai-ui", "image": REGISTRY + "/ui:unready"}]},
        },
    }


def revision():
    return {
        "name": READY,
        "properties": {
            "active": True,
            "healthState": "Healthy",
            "provisioningState": "Provisioned",
            "template": {"containers": [{"name": "haris-ai-ui", "image": IMAGE}]},
        },
    }


def mock_cli(
    monkeypatch,
    *,
    values=None,
    apps=None,
    ready=None,
    resources=None,
    exists=True,
    fail_at=None,
    live_registries=None,
    live_identities=None
):
    values = environment() if values is None else values
    apps = [app()] if apps is None else apps
    ready = revision() if ready is None else ready
    if resources is None:
        resources = [{"name": a["name"], "type": "Microsoft.App/containerApps"} for a in apps]
        resources += [
            {"name": "project", "type": "Microsoft.ContainerRegistry/registries"},
            {"name": "project", "type": "Microsoft.ManagedIdentity/userAssignedIdentities"},
        ]
    live_registries = (
        live_registries
        if live_registries is not None
        else [{"name": "project", "id": PROJECT_ACR_ID, "loginServer": PROJECT_SERVER}]
    )
    live_identities = (
        live_identities
        if live_identities is not None
        else [{"name": "project", "id": PROJECT_IDENTITY, "clientId": PROJECT_CLIENT}]
    )
    calls = []
    writes = []

    def run(command, **kwargs):
        assert kwargs == {"capture_output": True, "text": True, "check": False, "shell": False}
        calls.append(command)
        operation = tuple(command[1:4])
        if fail_at and tuple(command[1 : 1 + len(fail_at)]) == fail_at:
            return SimpleNamespace(
                returncode=7, stdout="sensitive-output", stderr="sensitive-error"
            )
        if command[0] == "azd":
            assert command[-2:] == ["--output", "json"] or command[-2:] == ["--environment", "test"]
            assert command[command.index("--environment") + 1] == "test"
            if operation == ("env", "get-values", "--environment"):
                output = values
            else:
                assert command[1:3] == ["env", "set"]
                writes.append(command[3:5])
                return SimpleNamespace(returncode=0, stdout="", stderr="")
        else:
            assert command[command.index("--subscription") + 1] == SUBSCRIPTION
            if command[1] == "group":
                assert command[command.index("--name") + 1] == GROUP
                output = exists
            else:
                assert command[command.index("--resource-group") + 1] == GROUP
                if command[1:3] == ["resource", "list"]:
                    output = resources
                elif command[1:3] == ["acr", "show"]:
                    output = next(
                        r
                        for r in live_registries
                        if r["name"] == command[command.index("--name") + 1]
                    )
                elif command[1:3] == ["identity", "show"]:
                    output = next(
                        i
                        for i in live_identities
                        if i["name"] == command[command.index("--name") + 1]
                    )
                elif command[1:4] == ["containerapp", "revision", "show"]:
                    assert command[command.index("--revision") + 1] == READY
                    output = ready
                else:
                    assert command[1:3] == ["containerapp", "show"]
                    name = command[command.index("--name") + 1]
                    output = next(a for a in apps if a["name"] == name)
        return SimpleNamespace(returncode=0, stdout=json.dumps(output), stderr="")

    monkeypatch.setattr(ui.subprocess, "run", run)
    return calls, writes


@pytest.mark.parametrize("container_name", ["haris-ui", "haris-ai-ui"])
def test_preserves_live_ready_image_not_tracked_tag_or_unready_template(monkeypatch, container_name):
    ready = revision()
    ready["properties"]["template"]["containers"][0]["name"] = container_name
    calls, writes = mock_cli(monkeypatch, ready=ready)
    ui.main()
    assert dict(writes) == {
        "HARIS_UI_APP_NAME": "ui-test",
        "HARIS_UI_IMAGE": IMAGE,
        "HARIS_UI_REGISTRY_SERVER": REGISTRY,
        "HARIS_UI_REGISTRY_IDENTITY": IDENTITY,
    }
    assert all(
        "stale-tracked-tag" not in " ".join(c) and "/ui:unready" not in " ".join(c) for c in calls
    )
    assert all(
        c[1] in ("group", "resource", "containerapp", "acr", "identity", "env") for c in calls
    )


@pytest.mark.parametrize("client_key", ["AZURE_CLIENT_ID", "userManagedIdentityClientId", None])
def test_existing_project_registry_deduplicates_and_is_preserved(monkeypatch, client_key):
    values, current, ready = environment(), app(), revision()
    values.pop("AZURE_CLIENT_ID")
    if client_key:
        values[client_key] = PROJECT_CLIENT
    current["identity"]["userAssignedIdentities"] = {PROJECT_IDENTITY: {"clientId": PROJECT_CLIENT}}
    current["properties"]["configuration"]["registries"] = [
        {"server": PROJECT_SERVER.upper(), "identity": PROJECT_IDENTITY.upper()}
    ]
    ready["properties"]["template"]["containers"][0]["image"] = PROJECT_SERVER + "/ui:live"
    _, writes = mock_cli(monkeypatch, values=values, apps=[current], ready=ready)
    ui.main()
    assert dict(writes)["HARIS_UI_IMAGE"] == PROJECT_SERVER + "/ui:live"
    assert dict(writes)["HARIS_UI_REGISTRY_SERVER"] == PROJECT_SERVER.upper()
    assert dict(writes)["HARIS_UI_REGISTRY_IDENTITY"] == PROJECT_IDENTITY.upper()


@pytest.mark.parametrize("live_registry", [REGISTRY, PROJECT_SERVER])
def test_reprovision_after_project_deploy_retains_both_bindings(monkeypatch, live_registry):
    current, ready = app(), revision()
    current["identity"]["userAssignedIdentities"][PROJECT_IDENTITY] = {"clientId": PROJECT_CLIENT}
    current["properties"]["configuration"]["registries"].append(
        {"server": PROJECT_SERVER, "identity": PROJECT_IDENTITY}
    )
    ready["properties"]["template"]["containers"][0]["image"] = live_registry + "/ui:live"
    _, writes = mock_cli(monkeypatch, apps=[current], ready=ready)
    ui.main()
    assert dict(writes)["HARIS_UI_IMAGE"] == live_registry + "/ui:live"
    assert dict(writes)["HARIS_UI_REGISTRY_SERVER"] == REGISTRY
    assert dict(writes)["HARIS_UI_REGISTRY_IDENTITY"] == IDENTITY


@pytest.mark.parametrize("key", ["AZURE_CLIENT_ID", "AZURE_CONTAINER_REGISTRY_ENDPOINT"])
def test_missing_project_output_fails_before_local_writes(monkeypatch, key):
    values = environment()
    values.pop(key)
    if key == "AZURE_CONTAINER_REGISTRY_ENDPOINT":
        values.pop("containerRegistryLoginServer")
        values.pop("containerRegistryName")
    _, writes = mock_cli(monkeypatch, values=values)
    with pytest.raises(RuntimeError, match="Project registry"):
        ui.main()
    assert writes == []


@pytest.mark.parametrize("revision_name", [None, "", READY])
def test_unspecified_or_ready_revision_with_latest_route_is_preserved(monkeypatch, revision_name):
    current = app()
    current["properties"]["configuration"]["ingress"]["traffic"][0]["revisionName"] = revision_name
    _, writes = mock_cli(monkeypatch, apps=[current])
    ui.main()
    assert dict(writes)["HARIS_UI_IMAGE"] == IMAGE


@pytest.mark.parametrize("latest", [None, False])
def test_empty_revision_requires_latest_route(monkeypatch, latest):
    current = app()
    current["properties"]["configuration"]["ingress"]["traffic"][0]["latestRevision"] = latest
    calls, writes = mock_cli(monkeypatch, apps=[current])
    with pytest.raises(RuntimeError, match="traffic"):
        ui.main()
    assert writes == []
    assert not any(c[1:4] == ["containerapp", "revision", "show"] for c in calls)


@pytest.mark.parametrize("registry_source", ["endpoint", "login-server", "name"])
@pytest.mark.parametrize("identity_source", ["client-output", "binding", "both-outputs"])
def test_fallback_outputs_and_verified_project_binding(
    monkeypatch, registry_source, identity_source
):
    values, current = environment(), app()
    values.pop("AZURE_CLIENT_ID")
    if identity_source != "binding":
        values["userManagedIdentityClientId"] = PROJECT_CLIENT.upper()
    if identity_source == "both-outputs":
        values["AZURE_CLIENT_ID"] = PROJECT_CLIENT
    if registry_source != "endpoint":
        values.pop("AZURE_CONTAINER_REGISTRY_ENDPOINT")
    if registry_source == "name":
        values.pop("containerRegistryLoginServer")
    current["identity"]["userAssignedIdentities"][PROJECT_IDENTITY] = {"clientId": PROJECT_CLIENT}
    current["properties"]["configuration"]["registries"].append(
        {"server": PROJECT_SERVER.upper(), "identity": PROJECT_IDENTITY.upper()}
    )
    # An unrelated live UAMI must not make the verified binding ambiguous.
    identities = [
        {"name": "project", "id": PROJECT_IDENTITY, "clientId": PROJECT_CLIENT},
        {"name": "unrelated", "id": PROJECT_IDENTITY + "-unrelated", "clientId": "other"},
    ]
    resources = [
        {"name": "ui-test", "type": "Microsoft.App/containerApps"},
        {"name": "project", "type": "Microsoft.ContainerRegistry/registries"},
    ] + [
        {"name": i["name"], "type": "Microsoft.ManagedIdentity/userAssignedIdentities"}
        for i in identities
    ]
    _, writes = mock_cli(
        monkeypatch, values=values, apps=[current], resources=resources, live_identities=identities
    )
    ui.main()
    assert dict(writes) == {
        "HARIS_UI_APP_NAME": "ui-test",
        "HARIS_UI_IMAGE": IMAGE,
        "HARIS_UI_REGISTRY_SERVER": REGISTRY,
        "HARIS_UI_REGISTRY_IDENTITY": IDENTITY,
    }


@pytest.mark.parametrize(
    "change",
    [
        "registry-server-conflict",
        "registry-name-conflict",
        "registry-outside-group",
        "identity-output-conflict",
        "identity-output-vs-binding",
        "identity-client-mismatch",
        "missing-binding",
        "duplicate-binding",
        "unattached-binding",
        "external-binding",
        "missing-live-identity",
        "identity-outside-group",
        "ambiguous-live-identity",
        "ambiguous-live-registry",
    ],
)
def test_fallback_evidence_conflicts_fail_before_writes(monkeypatch, change):
    values, current = environment(), app()
    values.pop("AZURE_CLIENT_ID")
    bindings = current["properties"]["configuration"]["registries"]
    bindings.append({"server": PROJECT_SERVER, "identity": PROJECT_IDENTITY})
    attached = current["identity"]["userAssignedIdentities"]
    attached[PROJECT_IDENTITY] = {"clientId": PROJECT_CLIENT}
    identities = [{"name": "project", "id": PROJECT_IDENTITY, "clientId": PROJECT_CLIENT}]
    registries = [{"name": "project", "id": PROJECT_ACR_ID, "loginServer": PROJECT_SERVER}]
    if change == "registry-server-conflict":
        values["containerRegistryLoginServer"] = "other.azurecr.io"
    elif change == "registry-name-conflict":
        values["containerRegistryName"] = "other"
    elif change == "registry-outside-group":
        registries[0]["id"] = PROJECT_ACR_ID.replace(GROUP, "other-group")
    elif change == "identity-output-conflict":
        values.update(AZURE_CLIENT_ID=PROJECT_CLIENT, userManagedIdentityClientId="other")
    elif change == "identity-output-vs-binding":
        values["AZURE_CLIENT_ID"] = PROJECT_CLIENT
        bindings[-1]["identity"] = IDENTITY
    elif change == "identity-client-mismatch":
        values["userManagedIdentityClientId"] = "other"
    elif change == "missing-binding":
        bindings.pop()
    elif change == "duplicate-binding":
        bindings[0] = {"server": PROJECT_SERVER, "identity": IDENTITY}
    elif change == "unattached-binding":
        attached.pop(PROJECT_IDENTITY)
    elif change == "external-binding":
        external = PROJECT_IDENTITY.replace(GROUP, "other-group")
        bindings[-1]["identity"] = external
        attached[external] = {}
        identities[0]["id"] = external
    elif change == "missing-live-identity":
        identities.clear()
    elif change == "identity-outside-group":
        values["userManagedIdentityClientId"] = PROJECT_CLIENT
        identities[0]["id"] = PROJECT_IDENTITY.replace(GROUP, "other-group")
    elif change == "ambiguous-live-identity":
        identities.append({**identities[0], "name": "duplicate"})
    elif change == "ambiguous-live-registry":
        registries.append({**registries[0], "name": "duplicate"})
    resources = [{"name": "ui-test", "type": "Microsoft.App/containerApps"}]
    resources += [
        {"name": r["name"], "type": "Microsoft.ContainerRegistry/registries"} for r in registries
    ]
    resources += [
        {"name": i["name"], "type": "Microsoft.ManagedIdentity/userAssignedIdentities"}
        for i in identities
    ]
    _, writes = mock_cli(
        monkeypatch,
        values=values,
        apps=[current],
        resources=resources,
        live_identities=identities,
        live_registries=registries,
    )
    with pytest.raises(RuntimeError):
        ui.main()
    assert writes == []


def test_conflicting_explicit_revision_and_latest_route_fails_before_revision_lookup(monkeypatch):
    current = app()
    current["properties"]["configuration"]["ingress"]["traffic"] = [
        {"revisionName": "ui-test--other", "latestRevision": True, "weight": 100}
    ]
    calls, writes = mock_cli(monkeypatch, apps=[current])
    with pytest.raises(RuntimeError, match="traffic"):
        ui.main()
    assert writes == []
    assert not any(c[1:4] == ["containerapp", "revision", "show"] for c in calls)


def test_unverified_project_resources_fail_before_writes(monkeypatch):
    resources = [{"name": "ui-test", "type": "Microsoft.App/containerApps"}]
    _, writes = mock_cli(monkeypatch, resources=resources)
    with pytest.raises(RuntimeError, match="Cannot verify the project registry"):
        ui.main()
    assert writes == []


def test_two_nonproject_registries_cannot_replace_project_access(monkeypatch):
    current = app()
    current["identity"]["userAssignedIdentities"][IDENTITY + "-other"] = {}
    current["properties"]["configuration"]["registries"].append(
        {"server": "other.azurecr.io", "identity": IDENTITY + "-other"}
    )
    _, writes = mock_cli(monkeypatch, apps=[current])
    with pytest.raises(RuntimeError, match="Multiple non-project"):
        ui.main()
    assert writes == []


def test_no_local_write_when_verified_parameters_already_match(monkeypatch):
    values = environment()
    values.update(dict(zip(ui.PARAMETERS.values(), ["ui-test", IMAGE, REGISTRY, IDENTITY])))
    _, writes = mock_cli(monkeypatch, values=values)
    ui.main()
    assert writes == []


@pytest.mark.parametrize("exists", [False, True])
def test_clean_new_group_uses_only_public_bootstrap_without_persisting_defaults(
    monkeypatch, exists
):
    values = {k: v for k, v in environment().items() if k.startswith("AZURE_")}
    _, writes = mock_cli(monkeypatch, values=values, exists=exists, resources=[])
    assert ui.discover(values) == {
        "name": "",
        "image": ui.BOOTSTRAP_IMAGE,
        "registryServer": "",
        "registryIdentity": "",
    }
    ui.main()
    assert writes == []


@pytest.mark.parametrize("evidence", ["frontendUrl", "FRONTEND_ORIGIN", "HARIS_UI_APP_NAME", "HARIS_UI_IMAGE"])
def test_missing_or_empty_group_with_old_deployment_evidence_fails(monkeypatch, evidence):
    values = {k: v for k, v in environment().items() if k.startswith("AZURE_")}
    values[evidence] = "old"
    _, writes = mock_cli(monkeypatch, values=values, exists=False)
    with pytest.raises(RuntimeError, match="deployment evidence"):
        ui.main()
    assert writes == []


def test_partial_provision_without_ui_uses_bootstrap(monkeypatch):
    values = {k: v for k, v in environment().items() if k.startswith("AZURE_")}
    other = app()
    other["name"] = "ca-skaelvox-vm-dev-token"
    other["tags"] = {"azd-service-name": "skaelvox"}
    calls, writes = mock_cli(monkeypatch, values=values, apps=[other])
    ui.main()
    assert writes == []
    assert any(c[1:3] == ["containerapp", "show"] for c in calls)


def test_partial_provision_with_tagged_custom_ui_fails_closed(monkeypatch):
    values = {k: v for k, v in environment().items() if k.startswith("AZURE_")}
    _, writes = mock_cli(monkeypatch, values=values)
    with pytest.raises(RuntimeError, match="frontendUrl"):
        ui.main()
    assert writes == []


@pytest.mark.parametrize("evidence", ["FRONTEND_ORIGIN", "HARIS_UI_APP_NAME", "HARIS_UI_IMAGE"])
def test_partial_provision_with_saved_ui_evidence_fails_closed(monkeypatch, evidence):
    values = {k: v for k, v in environment().items() if k.startswith("AZURE_")}
    values[evidence] = "old"
    _, writes = mock_cli(
        monkeypatch, values=values, apps=[],
        resources=[{"type": "Microsoft.Storage/storageAccounts", "name": "existing"}],
    )
    with pytest.raises(RuntimeError, match="frontendUrl"):
        ui.main()
    assert writes == []


@pytest.mark.parametrize("name", ["ca-haris-ui-dev-token", "CA-HARIS-UI-DEV-TOKEN"])
def test_partial_provision_with_possible_template_ui_fails_closed(monkeypatch, name):
    values = {k: v for k, v in environment().items() if k.startswith("AZURE_")}
    other = app()
    other["name"] = name
    other["tags"] = {}
    _, writes = mock_cli(monkeypatch, values=values, apps=[other])
    with pytest.raises(RuntimeError, match="frontendUrl"):
        ui.main()
    assert writes == []


@pytest.mark.parametrize(
    "url",
    [
        None,
        "http://localhost:5173",
        "https://unknown.example",
        "https://user:password@ui-test.example.azurecontainerapps.io",
        "https://ui-test.example.azurecontainerapps.io/path",
    ],
)
def test_missing_legacy_or_unmatched_frontend_output_fails(monkeypatch, url):
    values = environment()
    if url is None:
        values.pop("frontendUrl")
    else:
        values["frontendUrl"] = url
    _, writes = mock_cli(monkeypatch, values=values)
    with pytest.raises(RuntimeError):
        ui.main()
    assert writes == []


def test_duplicate_matching_resources_fail_not_first_match(monkeypatch):
    other = app()
    other["name"] = "other"
    _, writes = mock_cli(monkeypatch, apps=[app(), other])
    with pytest.raises(RuntimeError, match="exactly one"):
        ui.main()
    assert writes == []


def test_nonempty_shared_group_without_ui_is_not_first_provision(monkeypatch):
    _, writes = mock_cli(
        monkeypatch,
        apps=[],
        resources=[{"type": "Microsoft.Storage/storageAccounts", "name": "shared"}],
    )
    with pytest.raises(RuntimeError, match="exactly one"):
        ui.main()
    assert writes == []


@pytest.mark.parametrize(
    "change",
    [
        "group-output",
        "wrong-id",
        "not-ui",
        "no-ready",
        "multiple-mode",
        "weighted-traffic",
        "conflicting-traffic",
        "wrong-revision",
        "unhealthy",
        "inactive",
        "unprovisioned",
        "sidecar",
        "wrong-container",
        "missing-identity",
        "system-identity",
        "external-identity",
        "registry-secret",
        "app-secret",
        "additional-identity",
        "system-assigned-identity",
        "project-registry-conflict",
        "other-registry",
    ],
)
def test_unsupported_or_unproven_live_state_fails_closed(monkeypatch, change):
    values, current, ready = environment(), app(), revision()
    props = current["properties"]
    config = props["configuration"]
    state = ready["properties"]
    if change == "group-output":
        values["resourceGroupName"] = "another-group"
    elif change == "wrong-id":
        current["id"] = APP_ID.replace(GROUP, "another-group")
    elif change == "not-ui":
        current["tags"] = {}
    elif change == "no-ready":
        props.pop("latestReadyRevisionName")
    elif change == "multiple-mode":
        config["activeRevisionsMode"] = "Multiple"
    elif change == "weighted-traffic":
        config["ingress"]["traffic"][0]["weight"] = 50
    elif change == "conflicting-traffic":
        config["ingress"]["traffic"][0]["revisionName"] = "ui-test--other"
    elif change == "wrong-revision":
        ready["name"] = "other"
    elif change == "unhealthy":
        state["healthState"] = "Unhealthy"
    elif change == "inactive":
        state["active"] = False
    elif change == "unprovisioned":
        state["provisioningState"] = "Provisioning"
    elif change == "sidecar":
        state["template"]["containers"].append(copy.deepcopy(state["template"]["containers"][0]))
    elif change == "wrong-container":
        state["template"]["containers"][0]["name"] = "custom-ui"
    elif change == "missing-identity":
        current["identity"] = {}
    elif change == "system-identity":
        config["registries"][0]["identity"] = "system"
    elif change == "external-identity":
        config["registries"][0]["identity"] = IDENTITY.replace(GROUP, "another-group")
    elif change == "registry-secret":
        config["registries"][0]["passwordSecretRef"] = "pull-secret"
    elif change == "app-secret":
        config["secrets"] = [{"name": "existing"}]
    elif change == "additional-identity":
        current["identity"]["userAssignedIdentities"][IDENTITY + "-extra"] = {}
    elif change == "system-assigned-identity":
        current["identity"]["type"] = "SystemAssigned, UserAssigned"
    elif change == "project-registry-conflict":
        config["registries"][0]["server"] = PROJECT_SERVER
        state["template"]["containers"][0]["image"] = PROJECT_SERVER + "/ui:latest"
    elif change == "other-registry":
        state["template"]["containers"][0]["image"] = "external.azurecr.io/ui:latest"
    _, writes = mock_cli(monkeypatch, values=values, apps=[current], ready=ready)
    with pytest.raises(RuntimeError):
        ui.main()
    assert writes == []


@pytest.mark.parametrize(
    "operation",
    [
        ("env", "get-values"),
        ("group", "exists"),
        ("resource", "list"),
        ("containerapp", "show"),
        ("containerapp", "revision", "show"),
        ("acr", "show"),
        ("identity", "show"),
        ("env", "set"),
    ],
)
def test_subprocess_failure_propagates_without_output_leak_or_bootstrap(
    monkeypatch, capsys, operation
):
    _, writes = mock_cli(monkeypatch, fail_at=operation)
    with pytest.raises(RuntimeError, match=r"command failed \(7\)") as error:
        ui.main()
    assert "sensitive" not in str(error.value)
    assert "sensitive" not in str(capsys.readouterr())
    assert writes == []


@pytest.mark.parametrize("key", ["AZURE_ENV_NAME", "AZURE_SUBSCRIPTION_ID", "AZURE_RESOURCE_GROUP"])
def test_explicit_target_is_required(monkeypatch, key):
    values = environment()
    values.pop(key)
    if key == "AZURE_ENV_NAME":
        monkeypatch.delenv(key)
    _, writes = mock_cli(monkeypatch, values=values)
    with pytest.raises(RuntimeError):
        ui.main()
    assert writes == []


def test_process_target_must_match_persisted_environment(monkeypatch):
    monkeypatch.setenv("AZURE_SUBSCRIPTION_ID", "another-subscription")
    _, writes = mock_cli(monkeypatch)
    with pytest.raises(RuntimeError, match="disagrees"):
        ui.main()
    assert writes == []


@pytest.mark.parametrize("bad", ["a&whoami", "a%PATH%", 'a"b', "a|b", "a\nb"])
def test_windows_batch_metacharacters_never_reach_subprocess(bad):
    with pytest.raises(RuntimeError, match="Unsafe"):
        ui.command("az", "group", "exists", "--name", bad)


def test_windows_resolved_launcher_and_os_failure_are_safe(monkeypatch):
    monkeypatch.setattr(deployment_cli, "which", lambda name: r"C:\Program Files\Azure CLI\az.cmd")
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        raise OSError("sensitive process details")

    monkeypatch.setattr(ui.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="Could not start az") as error:
        ui.azure("group", "exists")
    assert "sensitive" not in str(error.value)
    assert calls[0][0][0].endswith("az.cmd")
    assert calls[0][1]["shell"] is False


def test_invalid_cli_json_does_not_expose_output(monkeypatch):
    monkeypatch.setattr(
        ui.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=0, stdout="sensitive invalid JSON"),
    )
    with pytest.raises(RuntimeError, match="Invalid azd environment JSON") as error:
        ui.main()
    assert "sensitive" not in str(error.value)


def test_parameter_and_hook_wiring_preserves_ui_and_deployment_hooks():
    parameters = json.loads((ROOT / "infra/main.parameters.json").read_text(encoding="utf-8"))[
        "parameters"
    ]["frontendProvisioning"]["value"]
    assert parameters == {
        "name": "${HARIS_UI_APP_NAME=}",
        "image": "${HARIS_UI_IMAGE=" + ui.BOOTSTRAP_IMAGE + "}",
        "registryServer": "${HARIS_UI_REGISTRY_SERVER=}",
        "registryIdentity": "${HARIS_UI_REGISTRY_IDENTITY=}",
    }
    template = (ROOT / "infra/main.bicep").read_text(encoding="utf-8")
    assert "'ca-${projectName}-ui-${environmentName}-${resourceToken}'" in template
    terraform = (ROOT / "infra/main.tf").read_text(encoding="utf-8")
    assert '"ca-${var.project_name}-ui-${var.environment_name}-${local.resource_token}"' in terraform
    section = template.split("module containerAppFrontend ", 1)[1].split(
        "// CONTAINER APP (SKAELVOX", 1
    )[0]
    assert "finelle-ui" not in section
    assert (
        "image: empty(frontendProvisioning.name) ? '"
        + ui.BOOTSTRAP_IMAGE
        + "' : frontendProvisioning.image"
        in section
    )
    assert "frontendProvisioning.registryIdentity" in section
    assert "frontendProvisioning.registryServer" in section
    assert "server: containerRegistry.outputs.loginServer" in section
    assert "identity: userManagedIdentity.outputs.resourceId" in section
    assert (
        "toLower(frontendProvisioning.registryServer) == toLower(containerRegistry.outputs.loginServer)"
        in section
    )
    assert (
        "toLower(frontendProvisioning.registryIdentity) == toLower(userManagedIdentity.outputs.resourceId)"
        in section
    )
    hooks = yaml.safe_load((ROOT / "azure.yaml").read_text(encoding="utf-8"))["hooks"]
    assert "scripts\\reconcile_weekly_insights_jobs.py" in hooks["postprovision"]["windows"]["run"]
    assert "scripts\\sync_finops_job_images.py" in hooks["postdeploy"]["windows"]["run"]


@pytest.mark.parametrize("platform", ["windows", "posix"])
def test_preprovision_only_checks_settings_then_preserves_ui_fail_closed(platform):
    hooks = yaml.safe_load((ROOT / "azure.yaml").read_text(encoding="utf-8"))["hooks"]
    assert set(hooks["preprovision"]) == {"windows", "posix"}
    hook = hooks["preprovision"][platform]
    assert hook["continueOnError"] is False
    commands = [
        line.strip()
        for line in hook["run"].splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    # Exact command lists guard order, failure propagation and the absence of
    # cloud probes/replacements or an MCP-off bypass on either platform.
    if platform == "windows":
        assert hook["shell"] == "pwsh"
        assert commands == [
            r"python scripts\haris_settings.py check",
            'if ($LASTEXITCODE -ne 0) { Write-Host "Fix the settings above with '
            "'azd env set', then run azd up again.\"; exit 1 }",
            r"python scripts\preserve_ui_image.py",
            'if ($LASTEXITCODE -ne 0) { throw "Could not preserve the deployed UI image." }',
        ]
    else:
        assert hook["shell"] == "sh"
        assert commands == [
            "set -eu",
            'python scripts/haris_settings.py check || { echo "Fix the settings above with '
            "'azd env set', then run azd up again.\"; exit 1; }",
            "python scripts/preserve_ui_image.py",
        ]
