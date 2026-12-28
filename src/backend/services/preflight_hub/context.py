"""Tier 2 context: what Haris knows about the live estate that a workflow can't see.

The Preflight Action posts the resources it is about to price (type, name, module, location,
environment) and the budget it checks against. A context provider answers with:

- ``observed``: usage keyed like ``usage:`` in cost-policy.yml (module or resource name ->
  field -> value), measured from the deployed resources, which the CLI marks ``observed``
- ``budget``: live forecast and actual spend for the policy's budget
- ``notes``: one line per thing that could not be looked up

The provider is selected by ``PREFLIGHT_CONTEXT_PROVIDER``: ``azure`` (Haris' own identity,
read-only Resource Graph, Monitor and Consumption calls) or ``none`` (default).
"""

from __future__ import annotations

import logging
import os
from typing import Any, Protocol

from .oidc import WorkflowIdentity

logger = logging.getLogger(__name__)

MAX_RESOURCES = 500


class ContextProvider(Protocol):
    def build(self, identity: WorkflowIdentity, request: dict[str, Any]) -> dict[str, Any]: ...


class NullContextProvider:
    def build(self, identity: WorkflowIdentity, request: dict[str, Any]) -> dict[str, Any]:
        return {"observed": {}, "budget": None,
                "notes": ["Tier 2 context is not configured on this Haris (PREFLIGHT_CONTEXT_PROVIDER)"]}


_provider: ContextProvider | None = None


def get_context_provider() -> ContextProvider:
    global _provider
    if _provider is not None:
        return _provider
    kind = os.getenv("PREFLIGHT_CONTEXT_PROVIDER", "none").strip().lower()
    if kind == "azure":
        try:
            from .azure_context import AzureContextProvider

            _provider = AzureContextProvider()
            return _provider
        except Exception as exc:  # noqa: BLE001 - fall back rather than break the workflow
            logger.error("Azure Preflight context provider unavailable: %s", exc)
    _provider = NullContextProvider()
    return _provider


def set_context_provider(provider: ContextProvider | None) -> None:
    global _provider
    _provider = provider


def sanitize_request(body: dict[str, Any]) -> dict[str, Any]:
    resources = []
    for r in (body.get("resources") or [])[:MAX_RESOURCES]:
        if isinstance(r, dict):
            resources.append({k: str(r.get(k, ""))[:300] for k in ("address", "type", "name", "module", "location",
                                                                  "environment")})
    budget = body.get("budget") if isinstance(body.get("budget"), dict) else None
    return {"resources": resources,
            "environments": [str(e)[:100] for e in (body.get("environments") or [])][:20],
            "budget": {k: str(budget.get(k, ""))[:300] for k in ("name", "scope", "currency")} if budget else None}
