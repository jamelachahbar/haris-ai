from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND = Path(__file__).resolve().parents[2]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from api.actions import router
from auth.dependencies import get_current_user
from auth.models import ExecutionCaller, UserSession
from services.actions.execution_identity import ARM_SCOPE, ASSERTION_SCOPE, user_credential
from services.actions.executor import (
    ActionExecutorError, AzureActionExecutor, get_action_executor,
    get_action_preflight_executor, execution_failure_from_exception,
)
from services.actions.models import ActionProposal, ActionStatus
from services.actions.service import ActionExecutionFailed, ActionService, get_action_service
from services.actions.store import InMemoryActionStore
from services.policy import Decision
from services.savings_ledger import verify_savings

pytestmark = pytest.mark.usefixtures("enabled_finops_features")

TARGET = "/subscriptions/sub-1/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm1"
PASSWORD_USER = {"user_id": "user-1", "username": "alex", "tenant_id": "tenant-1"}


def entra_user(oid="user-1", token="api-bearer-1"):
    user = UserSession(user_id=oid, username=oid + "@example.test", tenant_id="tenant-1",
                       expires_at=datetime.now(timezone.utc) + timedelta(hours=1))
    user._execution_caller = ExecutionCaller(oid, user.username, "tenant-1", token)
    return user


def proposal(owner="user-1", kind="vm_resize"):
    return ActionProposal(
        id="action-" + owner, owner_id=owner, created_by=owner,
        status=ActionStatus.APPROVED, type=kind, target_resource_id=TARGET,
        current={"vm_size": "Standard_D4s_v5"},
        proposed={"vm_size": "Standard_B2s"} if kind == "vm_resize" else {"tags": {"shutdown": "22:00"}},
        estimated_savings={"monthly_usd": 100, "provenance": {"source": "test"}},
        monthly_impact_usd=100,
    )


def make_service(record=None, factory=AzureActionExecutor):
    store = InMemoryActionStore()
    store.save_proposal(record or proposal())
    return ActionService(store=store, executor_factory=factory,
                         policy_evaluator=lambda *args: Decision("require_approval", [], 1))


def api_client(service, user):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_action_service] = lambda: service
    return TestClient(app)


@pytest.fixture(autouse=True)
def default_obo(monkeypatch, enabled_finops_features):
    monkeypatch.delenv("HARIS_EXECUTION_IDENTITY", raising=False)
    monkeypatch.delenv("HARIS_DEMO_MODE", raising=False)
    monkeypatch.setenv("HARIS_ACTIONS_EXECUTE", "true")


@pytest.fixture
def obo(monkeypatch):
    import core.config as config
    import msal
    import utils.cached_clients as clients

    monkeypatch.setattr(config, "ENTRA_API_CLIENT_ID", "api-app")
    monkeypatch.setattr(config, "ENTRA_TENANT_ID", "tenant-1")
    monkeypatch.setenv("AZURE_CLIENT_ID", "uami-client")
    state = SimpleNamespace(apps=[], calls=[], assertions=[], result=None, exception=None)

    class AssertionCredential:
        def get_token(self, scope):
            state.assertions.append(scope)
            return SimpleNamespace(token="federated-assertion")

    def assertion_credential(client_id):
        assert client_id == "uami-client"
        return AssertionCredential()

    def forbidden_mi():
        pytest.fail("Managed identity must never be used as an OBO ARM fallback")

    class Application:
        def __init__(self, client_id, **kwargs):
            assert client_id == "api-app"
            assert kwargs["authority"] == "https://login.microsoftonline.com/tenant-1"
            assert kwargs["enable_pii_log"] is False
            assert set(kwargs["client_credential"]) == {"client_assertion"}
            self.assertion = kwargs["client_credential"]["client_assertion"]
            assert callable(self.assertion)
            state.apps.append(self)

        def acquire_token_on_behalf_of(self, user_assertion, scopes, **kwargs):
            assert self.assertion() == "federated-assertion"
            state.calls.append((user_assertion, scopes))
            if state.exception:
                raise state.exception
            return state.result or {"access_token": "arm-for-" + user_assertion, "expires_in": 3600}

    monkeypatch.setattr(msal, "ConfidentialClientApplication", Application)
    monkeypatch.setattr(clients, "get_federated_assertion_credential", assertion_credential)
    monkeypatch.setattr(clients, "get_azure_credential", forbidden_mi)
    return state


def test_federated_obo_uses_exact_scopes_and_request_local_tokens(obo):
    first = user_credential(entra_user())
    second = user_credential(entra_user("user-2", "api-bearer-2"))
    assert first.get_token("https://management.azure.com/.default").token == "arm-for-api-bearer-1"
    assert second.get_token("https://management.azure.com/.default").token == "arm-for-api-bearer-2"
    assert obo.calls == [("api-bearer-1", [ARM_SCOPE]), ("api-bearer-2", [ARM_SCOPE])]
    assert obo.assertions == [ASSERTION_SCOPE, ASSERTION_SCOPE]
    assert len(obo.apps) == 2
    with pytest.raises(ActionExecutorError):
        first.get_token("https://graph.microsoft.com/.default")


def test_validated_auth_binds_bearer_privately_and_only_for_delegated_user(monkeypatch):
    import auth.entra_auth as auth

    monkeypatch.setattr(auth, "ENTRA_REQUIRED_ROLE", "")
    claims = {"oid": "user-1", "tid": "tenant-1", "preferred_username": "alex@example.test", "scp": "access_as_user"}
    monkeypatch.setattr(auth, "decode_token", lambda token: claims)
    user = auth.authenticate_bearer_token("private-api-bearer")
    assert user._execution_caller.bearer_token == "private-api-bearer"
    assert user._execution_caller.upn == "alex@example.test"
    assert "private-api-bearer" not in repr(user)
    assert "private-api-bearer" not in repr(user._execution_caller)
    assert "private-api-bearer" not in user.model_dump_json()
    assert UserSession.model_validate(user.model_dump())._execution_caller is None
    claims.pop("scp")
    assert auth.authenticate_bearer_token("app-token")._execution_caller is None


def test_password_execute_is_typed_403_before_claim(obo):
    service = make_service()
    before = service.store.get_proposal("action-user-1", "user-1")
    with api_client(service, PASSWORD_USER) as client:
        response = client.post("/api/actions/proposals/action-user-1/execute")
        assert client.get("/api/actions/proposals/action-user-1").status_code == 200
    assert response.status_code == 403
    detail = response.json()["detail"]
    assert detail["code"] == "execution_requires_entra_user"
    assert detail["message"] == "Sign in with Microsoft to run this as you"
    assert detail["operation_outcome"] == "not_started"
    assert detail["execution_attempt_id"] is None
    assert service.store.get_proposal("action-user-1", "user-1") == before
    assert not obo.calls


@pytest.mark.parametrize("result,code", [
    ({"error": "invalid_grant", "error_codes": [65001]}, "execution_consent_required"),
    ({"error": "consent_required"}, "execution_consent_required"),
    ({"error": "interaction_required", "suberror": "consent_required"}, "execution_consent_required"),
    ({"error": "interaction_required", "suberror": "basic_action", "error_codes": [65001]}, "execution_consent_required"),
    ({"error": "interaction_required"}, "execution_interaction_required"),
    ({"error": "interaction_required", "suberror": "basic_action", "claims": "private claims challenge"}, "execution_interaction_required"),
    ({"error": "interaction_required", "suberror": "additional_action", "error_codes": [50076], "error_description": "MFA private detail"}, "execution_interaction_required"),
    ({"error": "invalid_grant", "error_description": "AADSTS65001 private detail"}, "execution_consent_required"),
    ({"error": "invalid_client", "error_description": "private detail"}, "execution_identity_unavailable"),
])
def test_obo_failures_leave_approval_untouched_and_never_use_mi(obo, result, code):
    obo.result = result
    service = make_service()
    before = service.store.get_proposal("action-user-1", "user-1")
    with api_client(service, entra_user()) as client:
        response = client.post("/api/actions/proposals/action-user-1/execute")
    assert response.status_code == (503 if code == "execution_identity_unavailable" else 403)
    assert response.json()["detail"]["code"] == code
    assert response.json()["detail"]["stage"] == "identity"
    assert response.json()["detail"]["operation_outcome"] == "not_started"
    assert "private detail" not in response.text
    assert "private claims challenge" not in response.text
    assert response.json()["detail"]["execution_attempt_id"] is None
    if code == "execution_interaction_required":
        assert response.json()["detail"]["message"] == (
            "Sign in with Microsoft again to satisfy your tenant interactive authentication requirements."
        )
    assert service.store.get_proposal("action-user-1", "user-1") == before


def test_assertion_auth_exception_is_sanitized_and_fail_closed(obo, caplog):
    obo.exception = RuntimeError("private-api-bearer federated-assertion")
    with pytest.raises(ActionExecutionFailed) as caught:
        make_service().execute("action-user-1", entra_user())
    assert caught.value.failure.code == "execution_identity_unavailable"
    assert "private-api-bearer" not in str(caught.value)
    assert "private-api-bearer" not in caplog.text


@pytest.mark.parametrize("setting", ["broken", "", "user"])
def test_invalid_identity_configuration_never_claims_or_uses_mi(obo, monkeypatch, setting):
    monkeypatch.setenv("HARIS_EXECUTION_IDENTITY", setting)
    service = make_service()
    with api_client(service, entra_user()) as client:
        response = client.post("/api/actions/proposals/action-user-1/execute")
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "execution_identity_unavailable"
    assert service.get_proposal("action-user-1", entra_user()).status == ActionStatus.APPROVED
    assert not obo.calls


def test_missing_uami_configuration_has_no_fallback(obo, monkeypatch):
    monkeypatch.delenv("AZURE_CLIENT_ID")
    with pytest.raises(ActionExecutorError) as caught:
        user_credential(entra_user())
    assert caught.value.failure.code == "execution_identity_unavailable"
    assert not obo.calls


@pytest.mark.parametrize("kind", ["vm_resize", "vm_deallocate", "delete_unattached_disk", "set_tag"])
def test_all_provider_writes_use_user_credential_and_persist_audit_and_ledger(obo, monkeypatch, kind):
    import azure.mgmt.compute
    import azure.mgmt.resource
    import requests
    from services.actions.executor import _CLIENTS

    credentials = []
    submitted = []

    class Client:
        def __init__(self, credential, subscription_id):
            assert subscription_id == "sub-1"
            credentials.append(credential)
            assert credential.get_token("https://management.azure.com/.default").token == "arm-for-api-bearer-1"
            self.virtual_machines = self.disks = self.tags = self

        def get(self, *args):
            return SimpleNamespace(managed_by=None)

        def get_at_scope(self, *args):
            return {"properties": {"tags": {"owner": "platform"}}}

        def write(self, *args):
            submitted.append(args)
            return SimpleNamespace(result=lambda: SimpleNamespace(as_dict=lambda: {"done": True}))

        begin_update = begin_deallocate = begin_delete = begin_update_at_scope = write

    monkeypatch.setattr(azure.mgmt.compute, "ComputeManagementClient", Client)
    monkeypatch.setattr(azure.mgmt.resource, "ResourceManagementClient", Client)
    monkeypatch.setattr(requests, "get", lambda *args, **kwargs: SimpleNamespace(
        raise_for_status=lambda: None,
        json=lambda: {"value": [{"actions": ["*"], "notActions": []}]},
    ))
    record = proposal(kind=kind)
    if kind == "delete_unattached_disk":
        record.target_resource_id = TARGET.replace("virtualMachines/vm1", "disks/disk1")
    elif kind == "set_tag":
        record.target_resource_id = TARGET.replace("Microsoft.Compute/virtualMachines/vm1", "Microsoft.Storage/storageAccounts/storage1")
    executor = AzureActionExecutor()
    service = make_service(record, factory=lambda: executor)
    cache_before = dict(_CLIENTS)
    result = service.execute(record.id, entra_user())
    assert result.status == ActionStatus.EXECUTED
    assert result.execution_identity == "obo"
    assert result.executed_as.model_dump() == {"oid": "user-1", "upn": "user-1@example.test"}
    assert len(submitted) == 1
    assert len(credentials) == 1
    assert _CLIENTS == cache_before
    assert executor._credential is None  # Shared factory instance stayed caller-free.
    saved = service.store.get_proposal(record.id, "user-1")
    assert saved["execution_identity"] == "obo"
    assert saved["executed_as"] == result.executed_as.model_dump()
    events = service.store.list_audit("user-1")
    started = next(event for event in events if event["event_type"] == "execution_started")
    assert "executed_as" not in started["details"]
    succeeded = next(event for event in events if event["event_type"] == "execution_succeeded")
    assert succeeded["details"]["executed_as"] == saved["executed_as"]
    entry = verify_savings(result, service.store, demo_mode=True,
                           now=result.executed_at + timedelta(days=7))
    assert entry.execution_identity == "obo"
    assert entry.executed_as == result.executed_as
    assert service.store.list_ledger("user-1")[0]["executed_as"] == saved["executed_as"]
    assert "api-bearer" not in str(service.store._proposals)
    assert "api-bearer" not in str(events)
    assert "api-bearer" not in str(service.store._ledger)


def test_managed_identity_requires_explicit_optin_and_does_not_claim_user_identity(monkeypatch):
    monkeypatch.setenv("HARIS_EXECUTION_IDENTITY", "managed_identity")
    executor = AzureActionExecutor()
    monkeypatch.setattr(executor, "_compute_client", lambda _: SimpleNamespace(
        virtual_machines=SimpleNamespace(begin_update=lambda *args: SimpleNamespace(
            result=lambda: SimpleNamespace(as_dict=lambda: {"done": True})))))
    service = make_service(factory=lambda: executor)
    result = service.execute("action-user-1", PASSWORD_USER)
    assert result.execution_identity == "managed_identity"
    assert result.executed_as is None  # A password caller is not the ARM identity.


def provider_denial():
    exc = RuntimeError("Provider error")
    exc.status_code = 403
    exc.error = SimpleNamespace(code="AuthorizationFailed", message=(
        "The client does not have authorization to perform action "
        "'Microsoft.Compute/virtualMachines/write' over scope '" + TARGET + "'."))
    exc.response = SimpleNamespace(headers={"x-ms-request-id": "request-1"})
    return exc


def test_obo_arm403_has_exact_scope_action_and_preserves_failure_evidence(obo, monkeypatch):
    import requests

    executor = AzureActionExecutor()

    def denied(*args):
        raise provider_denial()

    monkeypatch.setattr(executor, "_compute_client", lambda _: SimpleNamespace(
        virtual_machines=SimpleNamespace(begin_update=denied)))
    monkeypatch.setattr(requests, "get", lambda *args, **kwargs: SimpleNamespace(
        raise_for_status=lambda: None,
        json=lambda: {"value": [{"actions": ["*"], "notActions": []}]},
    ))
    service = make_service(factory=lambda: executor)
    with api_client(service, entra_user()) as client:
        response = client.post("/api/actions/proposals/action-user-1/execute")
    assert response.status_code == 403
    detail = response.json()["detail"]
    assert detail["code"] == "user_lacks_write_on_scope"
    assert detail["target_scope"] == TARGET
    assert detail["missing_action"] == "Microsoft.Compute/virtualMachines/write"
    assert detail["stage"] == "submit"
    assert detail["operation_outcome"] == "rejected"
    assert detail["retry_safe"] is False
    assert detail["provider_request_id"] == "request-1"
    assert detail["execution_attempt_id"]
    saved = service.get_proposal("action-user-1", entra_user())
    assert saved.status == ActionStatus.FAILED
    assert saved.execution_identity == "obo"
    assert saved.executed_as.oid == "user-1"
    retried = service.retry_proposal(saved.id, entra_user())
    assert retried.retry_of == saved.id
    assert retried.execution_identity is None
    assert retried.executed_as is None


def test_poller_denial_does_not_become_replay_safe():
    failure = execution_failure_from_exception(provider_denial(), stage="await_result",
                                              operation_submitted=True, execution_identity="obo")
    assert failure.code == "user_lacks_write_on_scope"
    assert "reconcile" in failure.message
    assert failure.operation_outcome == "unknown"
    assert failure.target_scope == TARGET
    assert failure.retry_safe is False


@pytest.mark.parametrize("blocks,status", [
    ([{"actions": ["Microsoft.Compute/*"], "notActions": []}], "yes"),
    ([{"actions": ["*"], "notActions": ["Microsoft.Compute/virtualMachines/write"]}], "no"),
    ([{"actions": ["*"], "notActions": ["Microsoft.Compute/*"]},
      {"actions": ["microsoft.compute/virtualmachines/write"], "notActions": []}], "yes"),
    ([{"actions": ["Microsoft.Compute/*/read"], "notActions": []}], "no"),
    ([], "no"),
    ([{"actions": "*"}], "unknown"),
])
def test_permissions_read_is_get_only_and_union_subtracts_per_role(obo, monkeypatch, blocks, status):
    import requests

    calls = []
    def get(url, **kwargs):
        calls.append((url, kwargs))
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"value": blocks})

    monkeypatch.setattr(requests, "get", get)
    executor = AzureActionExecutor().for_user(entra_user())
    result = executor.user_authorization(proposal())
    assert result["status"] == status
    assert result["action"] == "Microsoft.Compute/virtualMachines/write"
    assert result["scope"] == TARGET
    assert len(calls) == 1
    assert calls[0][0] == "https://management.azure.com" + TARGET + "/providers/Microsoft.Authorization/permissions?api-version=2022-04-01"
    assert calls[0][1]["headers"]["Authorization"] == "Bearer arm-for-api-bearer-1"
    assert calls[0][1]["allow_redirects"] is False
    if status == "yes":
        assert "Deny assignments" in result["message"]


def test_permissions_failure_and_untrusted_pagination_are_unknown(obo, monkeypatch):
    import requests

    calls = []
    def get(url, **kwargs):
        calls.append(url)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
            "value": [{"actions": ["*"]}], "nextLink": "https://untrusted.test/token"})
    monkeypatch.setattr(requests, "get", get)
    executor = AzureActionExecutor().for_user(entra_user())
    assert executor.user_authorization(proposal())["status"] == "unknown"
    assert len(calls) == 1
    monkeypatch.setattr(requests, "get", lambda *args, **kwargs: (_ for _ in ()).throw(provider_denial()))
    assert executor.user_authorization(proposal())["status"] == "unknown"


def test_preflight_preserves_action_and_uses_obo_only_for_permissions(obo, monkeypatch):
    import requests

    executor = get_action_preflight_executor()
    assert executor.read_only is True
    monkeypatch.setattr(executor, "preflight", lambda record: {"mode": "read_only_preflight"})
    calls = []
    def get(url, **kwargs):
        calls.append(kwargs["headers"]["Authorization"])
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"value": [{"actions": ["*"]}]})
    monkeypatch.setattr(requests, "get", get)
    service = make_service()
    service.preflight_executor_factory = lambda: executor
    before = service.store.get_proposal("action-user-1", "user-1")
    result = service.preflight("action-user-1", entra_user())
    assert result["user_authorization"]["status"] == "yes"
    assert result["authorization"]["user_authorization"] == result["user_authorization"]
    assert calls == ["Bearer arm-for-api-bearer-1"]
    assert service.store.get_proposal("action-user-1", "user-1") == before
    assert service.preflight("action-user-1", PASSWORD_USER)["user_authorization"]["status"] == "unknown"
    with pytest.raises(ActionExecutorError):
        executor.execute(proposal(), "key")


def test_default_executor_and_direct_provider_calls_fail_closed(obo):
    assert isinstance(get_action_executor(), AzureActionExecutor)
    executor = AzureActionExecutor()
    with pytest.raises(ActionExecutorError):
        executor.execute(proposal(), "key")
    with pytest.raises(ActionExecutorError):
        executor._compute_client("sub-1")
    assert not obo.calls


def test_cached_assertion_helper_is_strict_uami_and_reuses_credential(monkeypatch):
    import azure.identity
    import utils.cached_clients as clients

    made = []
    def managed_identity(**kwargs):
        made.append(kwargs)
        return object()
    monkeypatch.setattr(azure.identity, "ManagedIdentityCredential", managed_identity)
    monkeypatch.setattr(clients, "_federated_assertion_credentials", {})
    first = clients.get_federated_assertion_credential("uami-client")
    assert clients.get_federated_assertion_credential("uami-client") is first
    assert made == [{"client_id": "uami-client"}]
    with pytest.raises(ValueError):
        clients.get_federated_assertion_credential("")


@pytest.mark.parametrize("expiry", [None, "bad", 0, -1])
def test_unusable_obo_expiry_is_typed_not_started(obo, expiry):
    obo.result = {"access_token": "arm-token", "expires_in": expiry}
    with pytest.raises(ActionExecutorError) as caught:
        user_credential(entra_user())
    assert caught.value.failure.code == "execution_identity_unavailable"
    assert caught.value.failure.operation_outcome == "not_started"


def test_obo_refresh_and_claims_challenge_stay_on_user_identity(obo):
    from azure.core.credentials import AccessToken

    credential = user_credential(entra_user())
    credential._token = AccessToken("expired-arm-token", 0)
    credential.get_token(ARM_SCOPE)
    credential.get_token(ARM_SCOPE, claims="claims-challenge")
    assert obo.calls == [("api-bearer-1", [ARM_SCOPE])] * 3
    assert obo.assertions == [ASSERTION_SCOPE] * 3


def test_user_sdk_clients_are_cached_only_within_their_request(obo, monkeypatch):
    import azure.mgmt.compute

    made = []
    def compute_client(credential, subscription_id):
        made.append(credential)
        return SimpleNamespace(credential=credential)
    monkeypatch.setattr(azure.mgmt.compute, "ComputeManagementClient", compute_client)
    shared = AzureActionExecutor()
    first = shared.for_user(entra_user())
    second = shared.for_user(entra_user("user-2", "api-bearer-2"))
    client1 = first._compute_client("sub-1")
    client2 = second._compute_client("sub-1")
    assert first._compute_client("sub-1") is client1
    assert client2 is not client1
    assert len(made) == 2
    assert client1.credential.get_token(ARM_SCOPE).token == "arm-for-api-bearer-1"
    assert client2.credential.get_token(ARM_SCOPE).token == "arm-for-api-bearer-2"
    assert shared._credential is None
    assert shared._request_clients == {}


def test_blocked_execution_audit_failure_still_returns_typed_error(obo, monkeypatch, caplog):
    service = make_service()
    def broken_audit(*args, **kwargs):
        raise RuntimeError("private-api-bearer")
    monkeypatch.setattr(service.store, "append_audit", broken_audit)
    with pytest.raises(ActionExecutionFailed) as caught:
        service.execute("action-user-1", PASSWORD_USER)
    assert caught.value.failure.code == "execution_requires_entra_user"
    assert "private-api-bearer" not in caplog.text
    assert service.get_proposal("action-user-1", PASSWORD_USER).status == ActionStatus.APPROVED


def test_request_dependency_carries_validated_bearer_into_threaded_execution(obo, monkeypatch):
    import auth.entra_auth as auth
    import core.config as config
    import requests

    monkeypatch.setattr(config, "AUTH_DISABLED", False)
    monkeypatch.setattr(config, "ENTRA_AUTH_ENABLED", True)
    monkeypatch.setattr(auth, "ENTRA_REQUIRED_ROLE", "Haris.User")
    claims = {"oid": "user-1", "tid": "tenant-1", "preferred_username": "alex@example.test",
              "scp": "access_as_user", "roles": ["Haris.User"]}
    monkeypatch.setattr(auth, "decode_token", lambda token: claims)
    executor = AzureActionExecutor()
    monkeypatch.setattr(executor, "_compute_client", lambda _: SimpleNamespace(
        virtual_machines=SimpleNamespace(begin_update=lambda *args: SimpleNamespace(
            result=lambda: SimpleNamespace(as_dict=lambda: {"done": True})))))
    monkeypatch.setattr(requests, "get", lambda *args, **kwargs: SimpleNamespace(
        raise_for_status=lambda: None,
        json=lambda: {"value": [{"actions": ["*"], "notActions": []}]},
    ))
    service = make_service(factory=lambda: executor)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_action_service] = lambda: service
    with TestClient(app) as client:
        response = client.post("/api/actions/proposals/action-user-1/execute",
                               headers={"Authorization": "Bearer api-bearer-1"})
    assert response.status_code == 200
    assert response.json()["executed_as"] == {"oid": "user-1", "upn": "alex@example.test"}
    assert response.json()["execution_identity"] == "obo"
    assert obo.calls == [("api-bearer-1", [ARM_SCOPE])]
    assert "api-bearer-1" not in response.text


def test_token_refresh_failure_after_dispatch_does_not_erase_unknown_outcome():
    from services.actions.execution_identity import identity_error

    failure = execution_failure_from_exception(
        identity_error("execution_identity_unavailable", "Could not refresh user token"),
        stage="await_result", operation_submitted=True, execution_identity="obo",
    )
    assert failure.code == "azure_operation_outcome_unknown"
    assert failure.operation_outcome == "unknown"
    assert failure.stage == "await_result"
    assert failure.retry_safe is False
