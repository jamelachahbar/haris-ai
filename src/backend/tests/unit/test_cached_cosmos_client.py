"""Cold account discovery through the installed SDK, with no network."""

from unittest.mock import Mock

import pytest
from azure.core.credentials import AccessToken, TokenCredential
from azure.core.exceptions import ServiceRequestError
from azure.core.pipeline.transport import HttpTransport
from azure.cosmos import _retry_utility

from core import persistence_policy as policy
from utils import cached_clients


class DiscoveryFailureTransport(HttpTransport):
    def __init__(self):
        self.calls = []

    def open(self):
        pass

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def send(self, request, **kwargs):
        self.calls.append((request, kwargs))
        raise ServiceRequestError("secret sentinel discovery failure")


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setattr(cached_clients, "_cosmos_client_cache", {})


@pytest.mark.parametrize("environment", ["production", "staging", "development"])
def test_discovery_policy_reaches_installed_sdk(monkeypatch, environment, caplog):
    import azure.cosmos

    monkeypatch.setenv("ENVIRONMENT", environment)
    transport = DiscoveryFailureTransport()
    credential = Mock(spec=TokenCredential)
    credential.get_token.return_value = AccessToken("fake-token", 4102444800)
    getter = Mock(return_value=credential)
    monkeypatch.setattr(cached_clients, "get_azure_credential", getter)
    constructor = azure.cosmos.CosmosClient
    received, policies = [], []
    execute = _retry_utility.Execute

    def observe(client, manager, function, *args, **kwargs):
        received.append(kwargs.copy())
        policies.append(client.connection_policy)
        return execute(client, manager, function, *args, **kwargs)

    monkeypatch.setattr(_retry_utility, "Execute", observe)
    monkeypatch.setattr(
        azure.cosmos,
        "CosmosClient",
        lambda *args, **kwargs: constructor(*args, transport=transport, **kwargs),
    )
    error = policy.PersistenceUnavailableError if environment != "development" else ServiceRequestError
    with pytest.raises(error) as exc:
        cached_clients.get_cosmos_client("https://fake.invalid")
    assert cached_clients._cosmos_client_cache == {}
    assert received and transport.calls
    assert len(transport.calls) == 4  # Account health policy has three separate retries.
    request, network = transport.calls[0]
    assert request.method == "GET"
    # SDK 4.17.1 has account-specific connect/read overrides.
    assert 0 < network["connection_timeout"] <= 3
    assert network["read_timeout"] == 3
    connection = policies[0]
    retry = connection.ConnectionRetryConfiguration.configure_retries({})
    if environment != "development":
        assert received[0]["timeout"] == 5
        assert connection.RequestTimeout == connection.ReadTimeout == 5
        assert retry["total"] == retry["connect"] == retry["read"] == retry["status"] == 1
        assert connection.RetryOptions.MaxRetryAttemptCount == 1
        assert connection.RetryOptions.MaxWaitTimeInSeconds == 1
        assert connection.ConnectionRetryConfiguration.backoff_max == 1
        assert all(0 < options["connection_timeout"] <= 3 for _, options in transport.calls)
        assert all(0 < options["read_timeout"] <= 5 for _, options in transport.calls)
        assert "secret sentinel" not in str(exc.value)
        assert "secret sentinel" not in caplog.text
    else:
        assert "timeout" not in received[0]
        assert connection.RequestTimeout == 5
        assert connection.ReadTimeout == 65
        assert retry["total"] == 10
    getter.assert_called_once()


@pytest.mark.parametrize("core", ["cost", "skill"])
def test_constructor_failure_has_no_cache_or_local_store(monkeypatch, core):
    import azure.cosmos
    from services import cost_store, skill_store

    module = {"cost": cost_store, "skill": skill_store}[core]
    monkeypatch.setattr(module, "_store", None)
    monkeypatch.setenv("COSMOS_ENDPOINT", "https://fake.invalid")
    monkeypatch.setattr(cached_clients, "get_azure_credential", Mock(return_value=Mock()))
    monkeypatch.setattr(azure.cosmos, "CosmosClient", Mock(side_effect=RuntimeError("secret sentinel")))
    local = Mock(side_effect=AssertionError("local fallback"))
    monkeypatch.setattr(module, "SQLiteSkillStore" if core == "skill" else "_NoOpCostStore", local)
    with pytest.raises(policy.PersistenceUnavailableError) as exc:
        getattr(module, f"get_{core}_store")()
    assert "secret sentinel" not in str(exc.value)
    assert cached_clients._cosmos_client_cache == {}
    assert module._store is None
    local.assert_not_called()


def test_success_reuses_shared_client_and_credential(monkeypatch):
    import azure.cosmos

    credential = Mock()
    getter = Mock(return_value=credential)
    monkeypatch.setattr(cached_clients, "get_azure_credential", getter)
    constructor = Mock()
    monkeypatch.setattr(azure.cosmos, "CosmosClient", constructor)
    first = cached_clients.get_cosmos_client("https://fake.invalid")
    assert cached_clients.get_cosmos_client("https://fake.invalid") is first
    constructor.assert_called_once()
    assert constructor.call_args.kwargs["credential"] is credential
    getter.assert_called_once()


def test_installed_sdk_stops_discovery_at_operation_budget(monkeypatch):
    import azure.cosmos
    from azure.cosmos import exceptions

    clock = [0.0]
    monkeypatch.setattr(_retry_utility.time, "time", lambda: clock[0])
    transport = DiscoveryFailureTransport()
    original_send = transport.send

    def expire(request, **kwargs):
        clock[0] += 6  # Simulate a stalled first attempt, without sleeping.
        return original_send(request, **kwargs)

    monkeypatch.setattr(transport, "send", expire)
    credential = Mock(spec=TokenCredential)
    credential.get_token.return_value = AccessToken("fake-token", 4102444800)
    constructor = azure.cosmos.CosmosClient
    failures = []

    def construct(*args, **kwargs):
        try:
            return constructor(*args, transport=transport, **kwargs)
        except exceptions.CosmosClientTimeoutError as exc:
            failures.append(exc)
            raise

    monkeypatch.setattr(azure.cosmos, "CosmosClient", construct)
    with pytest.raises(policy.PersistenceUnavailableError):
        cached_clients.get_cosmos_client("https://fake.invalid", credential=credential)
    assert len(transport.calls) == 1
    assert len(failures) == 1  # Actual SDK deadline, not just an arbitrary kwarg.
    assert cached_clients._cosmos_client_cache == {}
