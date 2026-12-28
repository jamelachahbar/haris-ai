"""Bounded identity/catalog runtime state; fingerprints never contain credentials."""

import contextvars
import hashlib
import hmac
import json
import secrets
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field

from services.store_identity import store_identity

_FINGERPRINT_KEY = secrets.token_bytes(32)
_generation = 0
_lock = threading.RLock()
_entries = OrderedDict()
_MAX_SCOPES = 128
_TTL = 300.0
# Version keys fingerprint every input Foundry stores in a version, so they outlive the MCP TTL.
_versions = OrderedDict()
_MAX_VERSIONS = 256
catalog_scope = contextvars.ContextVar("mcp_catalog_scope", default=None)
ui_context = contextvars.ContextVar("mcp_request_ui", default=None)


def fingerprint(value) -> str:
    serialized = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hmac.new(_FINGERPRINT_KEY, serialized, hashlib.sha256).hexdigest()


@dataclass(frozen=True)
class RuntimeScope:
    owner: str
    tenant: str
    catalog_auth: str
    generation: int


@dataclass
class RuntimeState:
    expires: float
    tools: dict = field(default_factory=dict)
    failed: set = field(default_factory=set)
    prompts: dict = field(default_factory=dict)
    prompt_failed: set = field(default_factory=set)
    versions: dict = field(default_factory=dict)
    lock: object = field(default_factory=threading.RLock)


def _as_configured(server):
    """A server without the Entra token Haris signs in with. Haris renews it by itself, which changes nothing."""
    if not isinstance(server, dict) or not server.get("entra"):
        return server
    headers = {name: value for name, value in (server.get("headers") or {}).items()
               if name.lower() != "authorization"}
    return {**server, "headers": headers}


def runtime_scope(catalog: dict) -> RuntimeScope:
    configured = {key: _as_configured(server) for key, server in catalog.items()}
    with _lock:
        return RuntimeScope(*store_identity(), fingerprint(configured), _generation)


def connection_key(url: str, transport: str, headers: dict | None) -> tuple:
    return (*store_identity(), fingerprint([url, transport, headers or {}]))


def runtime_state(scope: RuntimeScope, *, create: bool = True):
    with _lock:
        now = time.monotonic()
        for key in list(_entries):
            if _entries[key].expires <= now:
                _entries.pop(key)
        if scope.generation != _generation:
            return None
        state = _entries.get(scope)
        if state is None and create:
            while len(_entries) >= _MAX_SCOPES:
                _entries.popitem(last=False)
            state = RuntimeState(now + _TTL)
            _entries[scope] = state
        if state is not None:
            _entries.move_to_end(scope)
        return state


def invalidate_runtime_state() -> None:
    # Conservative process-local invalidation also rejects delayed captures from
    # in-flight agents built against a previous catalog generation.
    global _generation
    with _lock:
        _generation += 1
        _entries.clear()
        _versions.clear()


def cached_version(scope: RuntimeScope, key: str) -> str | None:
    with _lock:
        if scope.generation != _generation:
            return None
        version = _versions.get((scope, key))
        if version is not None:
            _versions.move_to_end((scope, key))
        return version


def remember_version(scope: RuntimeScope, key: str, version: str) -> None:
    with _lock:
        if scope.generation != _generation:
            return
        _versions.setdefault((scope, key), version)
        _versions.move_to_end((scope, key))
        while len(_versions) > _MAX_VERSIONS:
            _versions.popitem(last=False)


@contextmanager
def discovery_scope(scope):
    token = catalog_scope.set(scope)
    try:
        yield
    finally:
        catalog_scope.reset(token)


def runtime_cache_status() -> dict:
    """Owner-local diagnostics without resolving credentials or exposing scopes."""
    owner, tenant = store_identity()
    with _lock:
        states = [
            state
            for scope, state in _entries.items()
            if scope.owner == owner
            and scope.tenant == tenant
            and scope.generation == _generation
            and state.expires > time.monotonic()
        ]
        state = states[-1] if states else None
        return {
            "mcp_tools_cached": bool(state and state.tools),
            "mcp_tools_count": sum(len(pair[1]) for pair in state.tools.values()) if state else 0,
        }
