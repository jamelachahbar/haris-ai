from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND = Path(__file__).resolve().parents[2]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from services.actions.executor import (
    ActionExecutorError,
    AzureActionExecutor,
    DemoActionExecutor,
    execution_failure_from_exception,
    get_action_preflight_executor,
)
from services.actions.models import ActionExecutionFailure, ActionProposal


@pytest.fixture(autouse=True)
def legacy_execution_identity(monkeypatch):
    # These tests exercise existing provider behavior, not delegated auth.
    monkeypatch.setenv("HARIS_EXECUTION_IDENTITY", "managed_identity")


RESOURCE_ID = (
    "/subscriptions/sub-1/resourceGroups/rg-finops/providers/"
    "Microsoft.Storage/storageAccounts/storage1"
)
VM_RESOURCE_ID = (
    "/subscriptions/sub-1/resourceGroups/rg-compute/providers/"
    "Microsoft.Compute/virtualMachines/vm1"
)


def tag_proposal() -> ActionProposal:
    return ActionProposal(
        type="set_tag",
        target_resource_id=RESOURCE_ID,
        current={"tags": {}},
        proposed={"tags": {"environment": "development"}},
        estimated_savings={"monthly_usd": 0, "provenance": {"source": "test"}},
        monthly_impact_usd=0,
        owner_id="owner-1",
        created_by="alex",
    )


def vm_resize_proposal() -> ActionProposal:
    return ActionProposal(
        type="vm_resize",
        target_resource_id=VM_RESOURCE_ID,
        current={"vm_size": "Standard_D2s_v5"},
        proposed={"vm_size": "Standard_B2s_v2"},
        estimated_savings={"monthly_usd": 0, "provenance": {"source": "test"}},
        monthly_impact_usd=0,
        owner_id="owner-1",
        created_by="alex",
    )


class ResourceClient:
    def __init__(self, begin_update, current_tags=None):
        self.tags = self
        self._begin_update = begin_update
        self.current_tags = current_tags or {}
        self.calls = []

    def get_at_scope(self, scope):
        self.calls.append(("get_at_scope", scope))
        return {"properties": {"tags": dict(self.current_tags)}}

    def begin_update_at_scope(self, scope, parameters):
        self.calls.append(("begin_update_at_scope", scope, parameters))
        return self._begin_update()


def test_begin_update_timeout_has_unknown_outcome(monkeypatch):
    executor = AzureActionExecutor()

    def timeout():
        raise TimeoutError("connection dropped after request dispatch")

    monkeypatch.setattr(
        executor, "_resource_client", lambda _: ResourceClient(timeout)
    )

    with pytest.raises(ActionExecutorError) as caught:
        executor.execute(tag_proposal(), "idempotency-key")

    failure = caught.value.failure
    assert failure.stage == "submit"
    assert failure.operation_outcome == "unknown"
    assert failure.retry_safe is False
    assert failure.code == "azure_operation_outcome_unknown"


@pytest.mark.parametrize("status_code", [403, 404])
def test_poller_http_error_remains_unknown_after_submission(
    monkeypatch, status_code
):
    executor = AzureActionExecutor()

    class ProviderError(Exception):
        error = type("ErrorBody", (), {"code": "PollingFailed"})()
        response = type(
            "Response",
            (),
            {"headers": {"x-ms-request-id": f"poll-{status_code}"}},
        )()

        def __init__(self):
            super().__init__("poll response")
            self.status_code = status_code

    class Poller:
        def result(self):
            raise ProviderError()

    monkeypatch.setattr(
        executor, "_resource_client", lambda _: ResourceClient(Poller)
    )

    with pytest.raises(ActionExecutorError) as caught:
        executor.execute(tag_proposal(), "idempotency-key")

    failure = caught.value.failure
    assert failure.stage == "await_result"
    assert failure.operation_outcome == "unknown"
    assert failure.retry_safe is False
    assert failure.provider_status_code == status_code
    assert failure.provider_request_id == f"poll-{status_code}"


def test_set_tag_merges_only_proposed_tags_at_resource_scope(monkeypatch):
    executor = AzureActionExecutor()
    existing = {"owner": "platform", "environment": "staging"}

    class Poller:
        def result(self):
            return {"properties": {"tags": dict(existing)}}

    client = ResourceClient(Poller, current_tags=existing)

    def merge_poller():
        _op, _scope, parameters = client.calls[-1]
        existing.update(parameters.properties.tags)
        return Poller()

    client._begin_update = merge_poller
    monkeypatch.setattr(executor, "_resource_client", lambda _: client)

    executor.execute(tag_proposal(), "idempotency-key")

    op, scope = client.calls[0]
    assert op == "get_at_scope"
    assert scope == RESOURCE_ID
    op, scope, parameters = client.calls[1]
    assert op == "begin_update_at_scope"
    assert scope == RESOURCE_ID
    assert parameters.serialize() == {
        "operation": "Merge",
        "properties": {"tags": {"environment": "development"}},
    }
    assert existing == {"owner": "platform", "environment": "development"}
    result = executor.execute(tag_proposal(), "idempotency-key-2")
    assert result["before_tags"] == {"owner": "platform", "environment": "development"}
    assert result["after_tags"] == {"owner": "platform", "environment": "development"}


@pytest.mark.parametrize(
    "scope",
    [
        "/subscriptions/sub-1",
        "/subscriptions/sub-1/resourceGroups/rg-finops",
        "/subscriptions/sub-1/resourceGroups/rg-finops/providers/Microsoft.Sql/servers/sql1/databases/db1",
    ],
)
def test_set_tag_accepts_subscription_resource_group_and_nested_scopes(monkeypatch, scope):
    executor = AzureActionExecutor()

    class Poller:
        def result(self):
            return {"properties": {"tags": {"owner": "platform", "environment": "development"}}}

    client = ResourceClient(Poller, current_tags={"owner": "platform"})
    monkeypatch.setattr(executor, "_resource_client", lambda subscription_id: client)
    proposal = tag_proposal()
    proposal.target_resource_id = scope

    result = executor.execute(proposal, "idempotency-key")

    assert result["resource_id"] == scope
    assert result["before_tags"] == {"owner": "platform"}
    assert result["after_tags"] == {"owner": "platform", "environment": "development"}
    assert client.calls[0] == ("get_at_scope", scope)
    assert client.calls[1][0] == "begin_update_at_scope"
    assert client.calls[1][1] == scope


def test_set_tag_read_current_failure_is_recorded_before_submission(monkeypatch):
    executor = AzureActionExecutor()

    class ProviderError(Exception):
        status_code = 404
        error = type("ErrorBody", (), {"code": "NotFound"})()

    class Client:
        tags = None

        def __init__(self):
            self.tags = self

        def get_at_scope(self, scope):
            raise ProviderError("missing")

        def begin_update_at_scope(self, *args):
            pytest.fail("Tag update must not be submitted after read_current failure")

    monkeypatch.setattr(executor, "_resource_client", lambda _: Client())

    with pytest.raises(ActionExecutorError) as caught:
        executor.execute(tag_proposal(), "idempotency-key")

    failure = caught.value.failure
    assert failure.stage == "read_current"
    assert failure.operation_outcome == "rejected"
    assert failure.code == "azure_target_not_found"


def test_invalid_target_value_error_is_actionable_not_generic():
    failure = execution_failure_from_exception(
        ValueError("Resource scopes must contain type/name pairs after the provider namespace"),
        stage="execute",
        operation_submitted=False,
    )

    assert failure.code == "invalid_action_target"
    assert failure.operation_outcome == "not_started"
    assert failure.message == (
        "Invalid action target: Resource scopes must contain type/name pairs after the provider namespace"
    )


def test_client_authentication_error_classifies_obo_token_exchange():
    from azure.core.exceptions import ClientAuthenticationError

    failure = execution_failure_from_exception(
        ClientAuthenticationError("private provider body"),
        stage="execute",
        operation_submitted=False,
        execution_identity="obo",
    )

    assert failure.code == "obo_token_exchange_failed"
    assert failure.operation_outcome == "not_started"
    assert "Sign in again" in failure.message
    assert "user_impersonation" in failure.message
    assert "private provider body" not in failure.message


def test_vm_resize_preflight_reads_live_state_and_does_not_claim_readiness(monkeypatch):
    executor = AzureActionExecutor()

    class ComputeClient:
        virtual_machines = None
        resource_skus = None

        def __init__(self):
            self.virtual_machines = self
            self.resource_skus = self
            self.calls = []

        def get(self, resource_group, name):
            self.calls.append(("get", resource_group, name))
            return SimpleNamespace(
                location="swedencentral",
                hardware_profile=SimpleNamespace(vm_size="Standard_D2s_v5"),
                zones=["1"],
            )

        def instance_view(self, resource_group, name):
            self.calls.append(("instance_view", resource_group, name))
            return SimpleNamespace(
                statuses=[SimpleNamespace(code="PowerState/running")]
            )

        def list(self, *, filter):
            self.calls.append(("sku_list", filter))
            return [
                SimpleNamespace(
                    name="Standard_B2s_v2",
                    restrictions=[
                        SimpleNamespace(
                            type=SimpleNamespace(value="Zone"),
                            reason_code=SimpleNamespace(value="NotAvailableForSubscription"),
                            values=["1"],
                        )
                    ],
                ),
            ]

    client = ComputeClient()
    monkeypatch.setattr(executor, "_compute_client", lambda _: client)
    result = executor.preflight(vm_resize_proposal())

    assert result["live_state"] == {
        "status": "read",
        "location": "swedencentral",
        "current_size": "Standard_D2s_v5",
        "power_state": "running",
        "zones": ["1"],
    }
    assert result["requested_size"]["regional_catalog_status"] == "listed"
    assert result["requested_size"]["availability_assurance"] == "none"
    assert result["compatibility_assessment"]["status"] == "catalog_only"
    assert result["requested_size"]["restrictions"] == [
        {
            "type": "Zone",
            "reason_code": "NotAvailableForSubscription",
            "values": ["1"],
        }
    ]
    assert result["authorization"] == {
        "status": "not_verified",
        "required_action": "Microsoft.Compute/virtualMachines/write",
        "scope": VM_RESOURCE_ID,
        "resize_only_permission": False,
        "message": "Preflight does not test write authorization.",
    }
    assert result["quota"]["status"] == "unknown"
    assert result["capacity"]["status"] == "not_verified"
    assert result["operation_simulation"]["status"] == "not_performed"
    assert result["disruption"]["status"] == "warning"
    assert result["simulated"] is False
    assert client.calls == [
        ("get", "rg-compute", "vm1"),
        ("instance_view", "rg-compute", "vm1"),
        ("sku_list", "location eq 'swedencentral'"),
    ]


def test_preflight_uses_read_only_azure_executor_when_writes_are_disabled(monkeypatch):
    monkeypatch.delenv("HARIS_DEMO_MODE", raising=False)
    monkeypatch.delenv("HARIS_ACTIONS_EXECUTE", raising=False)
    assert isinstance(get_action_preflight_executor(), AzureActionExecutor)

    monkeypatch.setenv("HARIS_DEMO_MODE", "true")
    assert isinstance(get_action_preflight_executor(), DemoActionExecutor)


def _constraint_client(target_caps=None, current_family="standardDSv5Family", errors=()):
    caps = {
        "vCPUs": "2", "vCPUsAvailable": "2", "CpuArchitecture": "x64",
        "HyperVGenerations": "V1,V2", "MaxDataDiskCount": "4", "PremiumIO": "True",
        "EphemeralOSDiskSupported": "True", "CachedDiskBytes": str(64 * 1024 ** 3),
    }
    caps.update(target_caps or {})
    target = SimpleNamespace(
        name="Standard_B2s_v2", resource_type="virtualMachines", family="standardBSv2Family",
        capabilities=[SimpleNamespace(name=name, value=value) for name, value in caps.items()],
        location_info=[SimpleNamespace(location="swedencentral", zones=["1"], zone_details=[])], restrictions=[],
    )
    current = SimpleNamespace(
        name="Standard_D2s_v5", resource_type="virtualMachines", family=current_family,
        capabilities=[SimpleNamespace(name="vCPUs", value="2"), SimpleNamespace(name="CpuArchitecture", value="x64")],
    )
    vm = SimpleNamespace(
        location="swedencentral", zones=["1"], hardware_profile=SimpleNamespace(vm_size=current.name),
        storage_profile=SimpleNamespace(data_disks=[], os_disk=SimpleNamespace(
            managed_disk=SimpleNamespace(storage_account_type="Premium_LRS"), disk_size_gb=32,
            diff_disk_settings=SimpleNamespace(option="Local", placement="CacheDisk"))),
        security_profile=SimpleNamespace(security_type="Standard", encryption_at_host=False),
    )

    class Client:
        def __init__(self):
            self.virtual_machines = self
            self.resource_skus = self
            self.usage = self
            self.writes = []
            self.reads = []
            self.vm, self.target = vm, target

        def get(self, *args):
            self.reads.append("get")
            return vm

        def instance_view(self, *args):
            self.reads.append("instance_view")
            if "instance_view" in errors:
                raise RuntimeError("denied")
            return SimpleNamespace(statuses=[SimpleNamespace(code="PowerState/running")], hyper_v_generation="V2")

        def list_available_sizes(self, *args):
            self.reads.append("sizes")
            if "sizes" in errors:
                raise RuntimeError("denied")
            return [SimpleNamespace(name=target.name)]

        def list(self, location=None, *, filter=None):
            self.reads.append("usage" if location else "skus")
            if ("usage" if location else "skus") in errors:
                raise RuntimeError("denied")
            if filter:
                return [target, current]
            return [SimpleNamespace(name=SimpleNamespace(value=name), current_value=used, limit=limit)
                    for name, used, limit in [("cores", 8, 8), (target.family, 4, 5)]]

        def begin_update(self, *args, **kwargs):
            self.writes.append("resize")
            pytest.fail("No writes allowed")

        def begin_deallocate(self, *args, **kwargs):
            self.writes.append("deallocate")
            pytest.fail("No writes allowed")

    return Client()


def test_preflight_family_switch_never_credits_other_family_quota(monkeypatch):
    client = _constraint_client()
    executor = AzureActionExecutor()
    monkeypatch.setattr(executor, "_compute_client", lambda _: client)
    monkeypatch.setattr(executor, "_resource_client", lambda _: pytest.fail("No ARM simulation"))
    result = executor.preflight(vm_resize_proposal())
    checks = result["compatibility_assessment"]["checks"]
    assert checks["architecture"]["status"] == "supported"
    assert checks["hyper_v_generation"]["status"] == "supported"
    assert checks["ephemeral_disk_placement"]["status"] == "supported"
    assert checks["current_cluster_sizes"]["status"] == "listed"
    assert result["quota"]["checks"]["regional_vcpus"]["required_net_additional"] == 0
    assert result["quota"]["checks"]["target_family_vcpus"]["required_net_additional"] == 2
    assert result["quota"]["status"] == "blocked"
    assert result["capacity"]["status"] == "not_verified"
    assert result["policy_and_locks"]["status"] == "not_verified"
    assert client.writes == []


@pytest.mark.parametrize("restriction_state, expected", [
    ("missing", "unknown"), (None, "unknown"), ([], "none_reported"),
], ids=["missing", "none", "empty"])
@pytest.mark.parametrize("architecture_blocked", [False, True], ids=["no-blocker", "concrete-blocker"])
def test_preflight_restrictions_missing_vs_explicit_empty(monkeypatch, restriction_state, expected, architecture_blocked):
    client = _constraint_client(
        {"CpuArchitecture": "Arm64"} if architecture_blocked else None,
        current_family="standardBSv2Family",
    )
    if restriction_state == "missing":
        del client.target.restrictions
    else:
        client.target.restrictions = restriction_state
    executor = AzureActionExecutor()
    monkeypatch.setattr(executor, "_compute_client", lambda _: client)
    result = executor.preflight(vm_resize_proposal())
    assessment = result["compatibility_assessment"]
    assert assessment["checks"]["subscription_restrictions"]["status"] == expected
    assert assessment["checks"]["subscription_restrictions"]["applicable"] == []
    if architecture_blocked:
        assert assessment["checks"]["architecture"]["status"] == "blocked"
        assert assessment["constraint_status"] == "blocked"
    elif expected == "unknown":
        assert assessment["constraint_status"] == "partial"
    assert result["capacity"]["status"] == "not_verified"
    assert result["authorization"]["status"] == "not_verified"
    assert client.writes == []


@pytest.mark.parametrize("restriction, expected", [
    ({"type": "Location", "values": []}, "unknown"),
    ({"type": "Location", "values": ["EASTUS"]}, "none_reported"),
    ({"type": "Location", "values": ["SwedenCentral"]}, "blocked"),
    ({"type": "Zone", "values": ["eastus"], "restrictionInfo": {"zones": ["1"]}}, "none_reported"),
    ({"type": "Zone", "values": ["swedencentral"], "restrictionInfo": {"zones": ["1"]}}, "blocked"),
    ({"type": "Zone", "restrictionInfo": {"zones": ["1"]}}, "unknown"),
    ({"type": "Zone", "values": ["swedencentral"]}, "unknown"),
    ({"type": "Zone", "values": ["eastus"]}, "none_reported"),
    ({"type": "Zone", "values": ["1"]}, "unknown"),
    ({"type": "Zone", "restrictionInfo": {"locations": ["eastus"], "zones": ["1"]}}, "none_reported"),
    ({"type": "Location", "values": ["eastus", ""]}, "unknown"),
])
def test_swedencentral_b2s_to_b2as_restriction_applicability(monkeypatch, restriction, expected):
    from azure.mgmt.compute.models import ResourceSkuRestrictions

    sdk_restriction = ResourceSkuRestrictions.deserialize(dict(restriction, reasonCode="NotAvailableForSubscription"))
    assert sdk_restriction.values == restriction.get("values")
    client = _constraint_client(current_family="standardBSv2Family")
    client.target.name = "Standard_B2as_v2"
    client.target.restrictions = [sdk_restriction]
    client.vm.hardware_profile.vm_size = "Standard_B2s_v2"
    original_list = client.list

    def list_with_exact_current(location=None, *, filter=None):
        result = original_list(location, filter=filter)
        if filter:
            result[-1].name = "Standard_B2s_v2"
        return result

    client.list = list_with_exact_current
    executor = AzureActionExecutor()
    monkeypatch.setattr(executor, "_compute_client", lambda _: client)
    proposal = vm_resize_proposal()
    proposal.current = {"vm_size": "Standard_B2s_v2"}
    proposal.proposed = {"vm_size": "Standard_B2as_v2"}
    result = executor.preflight(proposal)
    assert result["live_state"]["current_size"] == "Standard_B2s_v2"
    assert result["live_state"]["zones"] == ["1"]
    assert result["compatibility_assessment"]["checks"]["subscription_restrictions"]["status"] == expected
    if expected == "unknown":
        assert result["compatibility_assessment"]["constraint_status"] == "partial"
    assert result["capacity"]["status"] == "not_verified"
    assert result["authorization"]["status"] == "not_verified"
    assert client.writes == []


def test_preflight_same_family_uses_net_delta_and_keeps_capacity_unknown(monkeypatch):
    client = _constraint_client(current_family="standardBSv2Family")
    executor = AzureActionExecutor()
    monkeypatch.setattr(executor, "_compute_client", lambda _: client)
    result = executor.preflight(vm_resize_proposal())
    assert result["quota"]["status"] == "sufficient"
    assert result["quota"]["checks"]["target_family_vcpus"]["required_net_additional"] == 0
    assert result["compatibility_assessment"]["constraint_status"] != "ready"
    assert result["disruption"]["status"] == "warning"
    assert client.writes == []


def test_preflight_missing_allocation_and_zone_evidence_stays_unknown(monkeypatch):
    client = _constraint_client(current_family="standardBSv2Family", errors=("instance_view",))
    client.target.location_info[0].zones = None
    executor = AzureActionExecutor()
    monkeypatch.setattr(executor, "_compute_client", lambda _: client)
    result = executor.preflight(vm_resize_proposal())
    assert result["quota"]["status"] == "unknown"
    assert all(check["required_net_additional"] is None for check in result["quota"]["checks"].values())
    assert result["compatibility_assessment"]["checks"]["zone_support"]["status"] == "unknown"
    assert result["compatibility_assessment"]["constraint_status"] == "partial"
    assert client.writes == []


def test_preflight_blocks_concrete_zone_architecture_and_disk_mismatches(monkeypatch):
    client = _constraint_client({"CpuArchitecture": "Arm64", "MaxDataDiskCount": "0", "PremiumIO": "False", "CachedDiskBytes": "0"})
    client.vm.storage_profile.data_disks = [SimpleNamespace(managed_disk=SimpleNamespace(storage_account_type="Premium_LRS"))]
    client.target.restrictions = [SimpleNamespace(type="Zone", values=["swedencentral"],
        restriction_info=SimpleNamespace(locations=["swedencentral"], zones=["1"]), reason_code="NotAvailableForSubscription")]
    executor = AzureActionExecutor()
    monkeypatch.setattr(executor, "_compute_client", lambda _: client)
    result = executor.preflight(vm_resize_proposal())
    checks = result["compatibility_assessment"]["checks"]
    for name in ["subscription_restrictions", "architecture", "data_disk_count", "premium_storage", "ephemeral_disk_placement"]:
        assert checks[name]["status"] == "blocked"
    assert result["compatibility_assessment"]["constraint_status"] == "blocked"
    assert client.writes == []


@pytest.mark.parametrize("errors", [("sizes",), ("usage",), ("skus", "instance_view")])
def test_preflight_partial_read_errors_are_unknown_not_global_failure(monkeypatch, errors):
    client = _constraint_client(errors=errors)
    executor = AzureActionExecutor()
    monkeypatch.setattr(executor, "_compute_client", lambda _: client)
    result = executor.preflight(vm_resize_proposal())
    assert result["live_state"]["status"] == "read"
    assert result["compatibility_assessment"]["read_errors"]
    if "usage" in errors or "skus" in errors:
        assert result["quota"]["status"] == "unknown"
    if "sizes" in errors:
        assert result["compatibility_assessment"]["checks"]["current_cluster_sizes"]["status"] == "unknown"
    assert client.writes == []


def test_vm_resize_preflight_reports_prior_authorization_rejection(monkeypatch):
    executor = AzureActionExecutor()

    class ComputeClient:
        virtual_machines = None
        resource_skus = None

        def __init__(self):
            self.virtual_machines = self
            self.resource_skus = self

        def get(self, resource_group, name):
            return SimpleNamespace(
                location="swedencentral",
                hardware_profile=SimpleNamespace(vm_size="Standard_D2s_v5"),
                zones=[],
            )

        def instance_view(self, resource_group, name):
            return SimpleNamespace(statuses=[])

        def list(self, *, filter):
            return []

    proposal = vm_resize_proposal()
    proposal.execution_failure = ActionExecutionFailure(
        code="azure_authorization_failed",
        message="Azure denied the backend managed identity.",
        stage="submit",
        operation_outcome="rejected",
        retry_safe=False,
        provider_status_code=403,
        provider_error_code="AuthorizationFailed",
    )
    monkeypatch.setattr(executor, "_compute_client", lambda _: ComputeClient())

    result = executor.preflight(proposal)

    assert result["authorization"]["status"] == "previous_attempt_denied"
    assert result["authorization"]["scope"] == VM_RESOURCE_ID


def test_vm_resize_change_summary_does_not_claim_arm_what_if(monkeypatch):
    executor = AzureActionExecutor()
    monkeypatch.setattr(
        executor,
        "_resource_client",
        lambda _: pytest.fail("VM resize must not invoke ARM template what-if"),
    )

    preview = executor.dry_run(vm_resize_proposal())

    assert preview["mode"] == "change_summary"
    assert preview["operation_simulated"] is False
    assert preview["arm_what_if"]["status"] == "not_applicable"


@pytest.mark.parametrize(
    "proposed",
    [{"description": "add tag"}, {"tags": {}}, {"tags": {"a": 1}}, {"tags": ["a"]}],
)
def test_set_tag_malformed_tags_fail_before_any_azure_call(monkeypatch, proposed):
    executor = AzureActionExecutor()
    monkeypatch.setattr(
        executor,
        "_resource_client",
        lambda _: pytest.fail("Azure must not be called for an invalid payload"),
    )
    proposal = tag_proposal()
    proposal.proposed = proposed

    with pytest.raises(ValueError, match="set_tag"):
        executor.execute(proposal, "idempotency-key")
