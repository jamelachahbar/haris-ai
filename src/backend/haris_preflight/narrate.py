"""Grounded narrative for a Preflight report.

``summarize`` writes the deterministic summary used in CI. ``validate`` checks
any narrative, including one written by the Haris agent, against the report:
every money amount in the text must exist in the report data, so the model can
explain numbers but never invent them.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from decimal import Decimal
from typing import TYPE_CHECKING

from .model import ADDED, CHANGED, REMOVED

if TYPE_CHECKING:
    from .engine import Report

SYMBOLS = {"EUR": "€", "USD": "$", "GBP": "£"}


def fmt_money(value: Decimal | float | None, currency: str, signed: bool = False) -> str:
    if value is None:
        return "unknown"
    v = Decimal(str(value)).quantize(Decimal("0.01"))
    sign = "+" if signed and v > 0 else ("−" if v < 0 else "")
    body = f"{abs(v):,.2f}"
    symbol = SYMBOLS.get(currency.upper())
    return f"{sign}{symbol}{body}" if symbol else f"{sign}{body} {currency.upper()}"


def _service_deltas(env) -> list[tuple[str, Decimal]]:
    totals: dict[str, Decimal] = {}
    for c in env.changes:
        if c.action == "unchanged" or c.delta is None or c.delta == 0:
            continue
        service = c.current.service or c.current.resource.short_type
        totals[service] = totals.get(service, Decimal(0)) + c.delta
    return sorted(totals.items(), key=lambda kv: abs(kv[1]), reverse=True)


def summarize(report: Report) -> str:
    env = report.primary
    cur = report.currency
    changed = [c for c in env.changes if c.action in (ADDED, CHANGED, REMOVED)]
    if not env.has_baseline:
        return (f"No baseline on the target branch, so this is the full estimate for {env.name}: "
                f"{fmt_money(env.head_totals.monthly, cur)} per month for the priced resources.")
    if not changed:
        return "This PR does not change any billable resource in the template."
    parts = []
    deltas = _service_deltas(env)
    unpriced = len(env.unpriced_changes) if env.has_baseline else 0
    if env.delta == 0 and not deltas and unpriced:
        parts.append(f"{unpriced} changed resource(s) in {env.name} could not be priced, so the monthly change is "
                     "not known.")
    elif env.delta == 0 and not deltas:
        parts.append(f"{len(changed)} resource(s) change, with no change to the priced monthly total in {env.name}.")
    else:
        direction = "adds" if env.delta > 0 else "removes"
        parts.append(f"This PR {direction} {fmt_money(abs(env.delta), cur)} per month in {env.name}"
                     + (f", not counting {unpriced} change(s) that could not be priced." if unpriced else "."))
        if len(deltas) > 1:
            same = [(svc, d) for svc, d in deltas if (d > 0) == (env.delta > 0)]
            other = [(svc, d) for svc, d in deltas if (d > 0) != (env.delta > 0)]
            lead = ", ".join(f"{svc} ({fmt_money(d, cur, signed=True)})" for svc, d in same[:2])
            if other:
                offset = ", ".join(f"{svc} ({fmt_money(d, cur, signed=True)})" for svc, d in other[:2])
                parts.append(f"Driven by {lead}, partly offset by {offset}.")
            elif lead:
                parts.append(f"Driven by {lead}.")
    unknown = [c for c in changed if c.after and c.after.monthly is None]
    if unknown:
        names = ", ".join(sorted({c.current.service or c.current.resource.short_type for c in unknown}))
        parts.append(f"{len(unknown)} changed resource(s) are usage-based or unpriced ({names}); they are not in "
                     "the total.")
    savings = [r for r in env.recommendations if r.monthly_saving]
    if savings:
        best = savings[0]
        parts.append(f"Biggest single saving: {best.title[0].lower()}{best.title[1:]} "
                     f"(up to {fmt_money(-best.monthly_saving, cur, signed=True)}).")
    return " ".join(parts)


_AMOUNT = re.compile(r"([+\-−]?)\s*([€$£])\s?(\d{1,3}(?:,\d{3})*(?:\.\d+)?|\d+(?:\.\d+)?)")


def report_amounts(data: dict) -> set[Decimal]:
    """Every amount in the JSON contract, rounded to cents, including sums a summary may quote."""
    found: set[Decimal] = set()

    def walk(value):
        if isinstance(value, dict):
            for k, v in value.items():
                if k in ("quantity", "unit_price"):
                    continue
                walk(v)
        elif isinstance(value, list):
            for v in value:
                walk(v)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            found.add(abs(Decimal(str(value)).quantize(Decimal("0.01"))))

    walk(data.get("environments", []))
    return found


def validate(text: str, data: dict, tolerance: Decimal = Decimal("0.01")) -> list[str]:
    """Return the money amounts in ``text`` that do not appear in the report."""
    allowed = report_amounts(data)
    bad = []
    for match in _AMOUNT.finditer(text or ""):
        amount = Decimal(match.group(3).replace(",", "")).quantize(Decimal("0.01"))
        rounded_match = any(abs(amount - a) <= tolerance or (amount == a.quantize(Decimal(1)) and amount % 1 == 0)
                            for a in allowed)
        if not rounded_match:
            bad.append(match.group(0).strip())
    return bad


def ground(text: str, data: dict, fallback: str) -> tuple[str, list[str]]:
    """Use ``text`` only if every amount in it is grounded; otherwise fall back."""
    problems = validate(text, data)
    return (fallback, problems) if problems else (text, [])


def service_deltas(env) -> Iterable[tuple[str, Decimal]]:
    return _service_deltas(env)
