"""Deployment policy for durable application records (not transient sessions)."""

from __future__ import annotations

import logging
import os
import threading

logger = logging.getLogger(__name__)
_ready_containers = {}
_readiness_lock = threading.Lock()
COSMOS_ALIASES = frozenset({"cosmos", "cosmosdb", "azure-cosmos"})
_ENVIRONMENTS = {
    "production": "production",
    "prod": "production",
    "staging": "staging",
    "development": "development",
    "dev": "development",
    "local": "development",
    "test": "test",
}
_HOST_MARKERS = (
    "CONTAINER_APP_NAME",
    "CONTAINER_APP_REVISION",
    "CONTAINER_APP_ENV_DNS_SUFFIX",
    "WEBSITE_INSTANCE_ID",
    "WEBSITE_SITE_NAME",
    "WEBSITE_HOSTNAME",
)


class PersistenceUnavailableError(RuntimeError):
    """Sanitized, explicit durable-state configuration/readiness failure."""


def environment() -> str:
    values = []
    for name in ("ENVIRONMENT", "APP_ENV"):
        if name in os.environ:
            value = _ENVIRONMENTS.get(os.environ[name].strip().lower())
            if value is None:
                raise PersistenceUnavailableError(f"Invalid {name} deployment policy")
            values.append(value)
    if len(set(values)) > 1:
        raise PersistenceUnavailableError("Conflicting ENVIRONMENT and APP_ENV deployment policies")
    if values:
        return values[0]
    return "production" if any(os.getenv(name) for name in _HOST_MARKERS) else "development"


def strict_persistence() -> bool:
    return environment() in {"production", "staging"}


def select_backend(
    selector: str, *, fallback: str | None = "MEMORY_BACKEND", default: str = "sqlite"
) -> str:
    strict = strict_persistence()
    value = os.getenv(selector)
    if value is None or (not strict and not value):
        value = os.getenv(fallback) if fallback else None
    if value is None:
        value = "cosmos" if strict else default
    backend = value.strip().lower()
    if strict and backend not in COSMOS_ALIASES:
        raise PersistenceUnavailableError(f"{selector} must select Cosmos in {environment()}")
    return backend


def require_cosmos_store(store, selector: str):
    """Check BEFORE singleton/cache returns, including injected development stores."""
    if strict_persistence() and store is not None and not type(store).__name__.startswith("Cosmos"):
        raise PersistenceUnavailableError(f"{selector} cached/injected store is not Cosmos")
    if strict_persistence() and store is not None:
        containers = [
            getattr(store, name, None)
            for name in ("_container", "_ledger_container", "_audit_container")
        ]
        containers = [container for container in containers if container is not None]
        if not containers:
            raise PersistenceUnavailableError(f"{selector} has no Cosmos container")
        for container in containers:
            with _readiness_lock:
                if _ready_containers.get(id(container)) is container:
                    continue
                try:
                    # The SDK absolute timeout includes retries; no document scan or write.
                    container.read(timeout=5, connection_timeout=5)
                except Exception:
                    logger.error("Required Cosmos data-plane readiness failed: %s", selector)
                    raise PersistenceUnavailableError(
                        f"Required Cosmos persistence unavailable: {selector}"
                    ) from None
                _ready_containers[id(container)] = container
    return store


def initialization_failed(selector: str) -> None:
    if strict_persistence():
        logger.error("Required Cosmos persistence initialization failed: %s", selector)
        raise PersistenceUnavailableError(
            f"Required Cosmos persistence unavailable: {selector}"
        ) from None


def reject_local_path() -> None:
    if strict_persistence():
        raise PersistenceUnavailableError("Explicit SQLite persistence is development-only")
