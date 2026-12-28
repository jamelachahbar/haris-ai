"""
Owner / tenant context for Cosmos-backed stores.

Future-proofs the data model for multi-user (Microsoft Entra ID) without a
partition-key migration later. Every durable document is stamped with:

  ownerId  - the principal that owns the data. Today a single shared value
             (DEFAULT_OWNER_ID, default "default"); when Entra ID lands this
             becomes the user's Entra **object id**.
  tenantId - the Entra **tenant id** (DEFAULT_TENANT_ID, default "default").

The memory, mcpservers, and skills containers are partitioned by ``/ownerId``;
sessions stays partitioned by ``/session_id`` (a conversation is naturally
session-scoped) but also carries ownerId/tenantId for future authorization.

Request-scoped override: a REST route (or, later, the agent path) can call
``set_current_owner(user_oid, tenant_id)`` so writes/reads are attributed to and
isolated by the authenticated user. Until then everything resolves to the
defaults — a single logical partition that keeps the single-user deployment
working while the schema is already multi-user shaped.
"""

from __future__ import annotations

import contextvars
from contextlib import contextmanager
import os
from typing import Optional

DEFAULT_OWNER_ID = os.environ.get("DEFAULT_OWNER_ID", "default")
DEFAULT_TENANT_ID = os.environ.get("DEFAULT_TENANT_ID", "default")

_owner_var: contextvars.ContextVar = contextvars.ContextVar("cosmos_owner", default=None)
_tenant_var: contextvars.ContextVar = contextvars.ContextVar("cosmos_tenant", default=None)
_identity_tenant_var: contextvars.ContextVar = contextvars.ContextVar("identity_tenant", default=None)
_auth_source_var: contextvars.ContextVar = contextvars.ContextVar("auth_source", default=None)


def resolve_tenant_id(explicit_tenant: Optional[str]) -> str:
    """Resolve explicit identity input without inheriting ambient tenant context."""
    return explicit_tenant or os.environ.get("DEFAULT_TENANT_ID", DEFAULT_TENANT_ID)


def set_current_owner(owner_id: Optional[str], tenant_id: Optional[str] = None) -> None:
    """Record the owning principal for the current request context."""
    try:
        if (owner_id, tenant_id) != (_owner_var.get(), _identity_tenant_var.get()):
            _auth_source_var.set(None)
        _owner_var.set(owner_id)
        _tenant_var.set(resolve_tenant_id(tenant_id))
        _identity_tenant_var.set(tenant_id)
    except Exception:  # pragma: no cover - defensive
        pass


def current_owner_id() -> str:
    """Resolve the owner id for the current context (defaults to DEFAULT_OWNER_ID)."""
    return _owner_var.get() or os.environ.get("DEFAULT_OWNER_ID", DEFAULT_OWNER_ID)


def has_current_owner_context() -> bool:
    return bool(_owner_var.get() and _tenant_var.get())


def set_current_auth_source(source: str | None) -> None:
    _auth_source_var.set((source, _owner_var.get(), _identity_tenant_var.get()) if source else None)


def current_auth_source() -> str | None:
    provenance = _auth_source_var.get()
    if provenance and provenance[1:] == (_owner_var.get(), _identity_tenant_var.get()):
        return provenance[0]
    return None


@contextmanager
def owner_context(owner_id: str, tenant_id: str | None):
    """Bounded background-agent attribution without leaking into the next job."""
    auth_source_token = _auth_source_var.set(
        _auth_source_var.get()
        if (owner_id, tenant_id) == (_owner_var.get(), _identity_tenant_var.get())
        else None
    )
    owner_token = _owner_var.set(owner_id)
    tenant_token = _tenant_var.set(resolve_tenant_id(tenant_id))
    identity_tenant_token = _identity_tenant_var.set(tenant_id)
    try:
        yield
    finally:
        _identity_tenant_var.reset(identity_tenant_token)
        _tenant_var.reset(tenant_token)
        _owner_var.reset(owner_token)
        _auth_source_var.reset(auth_source_token)


def current_tenant_id() -> str:
    """Private storage scope, never proof of Entra membership."""
    if current_auth_source() == "password" and _identity_tenant_var.get() is None:
        return "default"
    return resolve_tenant_id(_tenant_var.get())


def current_identity_tenant_id() -> str | None:
    """Return the authenticated tenant unchanged for identity-based policy checks."""
    return _identity_tenant_var.get()


__all__ = [
    "resolve_tenant_id",
    "set_current_owner",
    "current_owner_id",
    "current_tenant_id",
    "current_identity_tenant_id",
    "DEFAULT_OWNER_ID",
    "DEFAULT_TENANT_ID",
]
