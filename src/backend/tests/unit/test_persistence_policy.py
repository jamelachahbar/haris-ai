import pytest

from core import persistence_policy as policy


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in (
        "ENVIRONMENT",
        "APP_ENV",
        *policy._HOST_MARKERS,
        "MEMORY_BACKEND",
        "STORE_BACKEND",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(
    "env,strict",
    [
        ("production", True),
        ("prod", True),
        ("staging", True),
        ("development", False),
        ("local", False),
        ("test", False),
    ],
)
def test_environment(monkeypatch, env, strict):
    monkeypatch.setenv("ENVIRONMENT", env)
    monkeypatch.setenv("DEBUG", "true")
    monkeypatch.setenv("HARIS_DEMO_MODE", "true")
    assert policy.strict_persistence() is strict


@pytest.mark.parametrize("env,alias", [("invalid", None), ("", None), ("production", "local")])
def test_invalid_conflicting(monkeypatch, env, alias):
    monkeypatch.setenv("ENVIRONMENT", env)
    if alias:
        monkeypatch.setenv("APP_ENV", alias)
    with pytest.raises(policy.PersistenceUnavailableError):
        policy.strict_persistence()


@pytest.mark.parametrize("marker", policy._HOST_MARKERS)
def test_host_detection(monkeypatch, marker):
    monkeypatch.setenv(marker, "host")
    assert policy.strict_persistence()


@pytest.mark.parametrize("backend", ["sqlite", "file", "json", "memory", "no-op", "unknown", ""])
def test_strict_selectors(monkeypatch, backend):
    monkeypatch.setenv("ENVIRONMENT", "production")
    assert policy.select_backend("STORE_BACKEND") == "cosmos"
    monkeypatch.setenv("STORE_BACKEND", backend)
    with pytest.raises(policy.PersistenceUnavailableError):
        policy.select_backend("STORE_BACKEND")


def test_local_cloud_endpoint_and_cache_boundary(monkeypatch):
    monkeypatch.setenv("COSMOS_ENDPOINT", "https://example.invalid")
    assert policy.select_backend("STORE_BACKEND") == "sqlite"
    local = object()
    assert policy.require_cosmos_store(local, "STORE_BACKEND") is local
    monkeypatch.setenv("ENVIRONMENT", "production")
    with pytest.raises(policy.PersistenceUnavailableError):
        policy.require_cosmos_store(local, "STORE_BACKEND")
