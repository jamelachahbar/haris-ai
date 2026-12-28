"""Editor lens: the monthly cost of each module/resource declaration in one Bicep file.

``haris-preflight lens`` prints JSON for the VS Code extension (CodeLens + status bar). One top-level
module (or resource) is one lens line; its components keep the per-meter detail.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

from .engine import BicepIndex, _line_source, _num, display_name, price_resources, resolve_side
from .model import ASSUMED, EXACT, FREE, OBSERVED, UNKNOWN, Priced
from .policy import Environment, Policy
from .pricers import Usage
from .prices import PriceBook

LENS_SCHEMA = "preflight-lens/v1"
# Least to most uncertain: a module is as uncertain as its least certain billable part.
_BASIS_RANK = {FREE: 0, EXACT: 1, OBSERVED: 2, ASSUMED: 3, UNKNOWN: 4}


def _same(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return False


def pick_environment(policy: Policy, name: str | None) -> Environment:
    if not policy.environments:
        return Environment("default")
    if not name:
        return policy.environments[0]
    for env in policy.environments:
        if env.name == name:
            return env
    raise ValueError(f"environment {name!r} is not in the policy ({', '.join(e.name for e in policy.environments)})")


def _is_unpriced(p: Priced) -> bool:
    return p.basis == UNKNOWN or (p.monthly is None and p.basis != FREE)


def _group(module: str, items: list[Priced], bicep: BicepIndex) -> dict[str, Any]:
    block = bicep.block(module)
    billable = [p for p in items if p.basis != FREE]
    unpriced = [p for p in billable if _is_unpriced(p)]
    if not billable:
        basis = FREE
    elif unpriced:
        basis = UNKNOWN
    else:
        basis = max((p.basis for p in billable), key=lambda b: _BASIS_RANK.get(b, 4))
    if unpriced:  # unknown is never zero: the module has no total while any part is unpriced
        monthly = low = high = None
    else:
        monthly = sum((p.monthly or Decimal(0) for p in billable), Decimal(0))
        low = sum((p.span()[0] or Decimal(0) for p in billable), Decimal(0))
        high = sum((p.span()[1] or Decimal(0) for p in billable), Decimal(0))
    shown = billable or items
    if len(shown) == 1:
        summary, rtype = shown[0].summary, shown[0].resource.type
    else:
        summary = f"{len(billable)} billable of {len(items)} resources"
        types = {p.resource.type for p in items}
        rtype = types.pop() if len(types) == 1 else "module"
    notes = [f"{display_name(p.resource)}: {p.note}" if len(items) > 1 else p.note
             for p in (unpriced or shown) if p.note]
    components = []
    for p in items:
        for c in p.components:
            components.append({"resource": display_name(p.resource), "label": c.label, "meter": c.meter,
                               "quantity": float(c.quantity), "unit": c.unit,
                               "unit_price": None if c.unit_price is None else float(c.unit_price),
                               "monthly": _num(c.monthly), "basis": c.basis})
    return {
        "line": block[0] + 1 if block else None,
        "symbol": module,
        "monthly": _num(monthly), "low": _num(low), "high": _num(high),
        "basis": basis, "summary": summary, "note": "; ".join(dict.fromkeys(notes)), "type": rtype,
        "resources": [{"address": p.resource.address, "name": display_name(p.resource), "type": p.resource.type,
                       "monthly": _num(p.monthly), "basis": p.basis, "summary": p.summary, "note": p.note}
                      for p in items],
        "components": components,
    }


def lens(policy: Policy, root: Path, file: Path, book: PriceBook, env_name: str | None = None,
         observed: dict[str, dict] | None = None) -> dict[str, Any]:
    """Price the Bicep file and return one entry per top-level module/resource declaration."""
    root = root.resolve()
    file = file if file.is_absolute() else root / file
    if not file.exists():
        raise ValueError(f"file not found: {file}")
    env = pick_environment(policy, env_name)
    template = root / policy.template
    policy_bicep = root / _line_source(policy.template)
    if _same(file, policy_bicep) or _same(file, template):
        # The policy's own template (or the compiled main.json next to it): use the environment's parameters.
        params = root / env.parameters if env.parameters else None
        resources, notes = resolve_side(template if template.exists() else file, params, env, policy)
        scope = "policy"
    else:
        # Any other Bicep file is compiled and priced on its own with the policy's region and usage.
        resources, notes = resolve_side(file, None, env, policy)
        scope = "file"
        notes = [*notes, "Priced on its own (not the policy template): parameter defaults, no environment parameters"]
    priced = price_resources(resources, book, Usage(policy.usage, observed))
    book.save()
    groups: dict[str, list[Priced]] = {}
    for p in priced:
        groups.setdefault(p.resource.module, []).append(p)
    bicep = BicepIndex(file)
    entries = [_group(module, items, bicep) for module, items in groups.items()]
    entries.sort(key=lambda e: (e["line"] is None, e["line"] or 0))
    billable = [e for e in entries if e["basis"] != FREE]
    total = sum((Decimal(str(e["monthly"])) for e in billable if e["monthly"] is not None), Decimal(0))
    low = sum((Decimal(str(e["low"])) for e in billable if e["low"] is not None), Decimal(0))
    high = sum((Decimal(str(e["high"])) for e in billable if e["high"] is not None), Decimal(0))
    unpriced = sum(1 for e in billable if e["monthly"] is None)
    return {
        "schema": LENS_SCHEMA,
        "currency": policy.currency,
        "environment": env.name,
        "environments": [e.name for e in policy.environments] or [env.name],
        "region": policy.region,
        "file": str(file),
        "scope": scope,
        "total": _num(total), "low": _num(low), "high": _num(high),
        "unpriced": unpriced,
        "budget": _num(env.budget_monthly),
        "notes": notes,
        "resources": entries,
        "source": "Azure Retail Prices API (public list prices)",
    }
