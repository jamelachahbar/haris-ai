"""
FinOps KPI computation over FOCUS™ cost & usage data.

Pure, dependency-free calculation layer — takes pre-aggregated numbers and
returns canonical KPI objects. Kept separate from cost_store so the math is
unit-testable without Cosmos, and so the SAME calculations back both the UI
KPI strip and the agent's compute_cost_kpis tool ("compute once, render many").

KPI shape (best practice, mirrors microsoft/finops-toolkit src/queries/KPI.md):
  {
    "id": "effective-savings-rate",
    "name": "Effective Savings Rate",
    "value": 0.182,                 # numeric (None if not computable)
    "display": "18.2%",             # formatted for direct render
    "unit": "percent",              # percent | currency | ratio | count
    "formula": "1 − (EffectiveCost / ListCost)",
    "category": "Rate Optimization",  # FinOps domain
    "reference": "https://www.finops.org/kpi/effective-savings-rate-percentage/",
    "status": "green",              # green | yellow | red | na | info
    "thresholds": "🟢 ≥20% · 🟡 5–20% · 🔴 <5%",
    "computable": true,
    "missing_inputs": [],           # e.g. ["budget", "tagging policy"]
    "detail": "…short interpretation…"
  }

Principles encoded here:
  - Adopt FinOps Foundation formulas + category + reference URL (auditable).
  - Explicit, documented red/yellow/green thresholds.
  - Honest about non-computable KPIs (computable=False + missing_inputs) rather
    than emitting a misleading 0.
  - The agent INTERPRETS these numbers; it never recomputes them.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# FinOps domains (toolkit "category" column).
CAT_RATE = "Rate Optimization"
CAT_ALLOCATION = "Allocation"
CAT_VISIBILITY = "Reporting & Analytics"
CAT_UNIT = "Unit Economics"

STATUS_GREEN = "green"
STATUS_YELLOW = "yellow"
STATUS_RED = "red"
STATUS_NA = "na"
STATUS_INFO = "info"


def _money(n: float | None, currency: str = "USD") -> str:
    if n is None:
        return "—"
    sign = "-" if n < 0 else ""
    return f"{sign}{currency} {abs(n):,.2f}"


def _pct(n: float | None) -> str:
    return "—" if n is None else f"{n * 100:.1f}%"


def _kpi(**kwargs: Any) -> dict[str, Any]:
    base = {
        "value": None,
        "display": "—",
        "unit": "percent",
        "formula": "",
        "category": CAT_VISIBILITY,
        "reference": "",
        "status": STATUS_INFO,
        "thresholds": "",
        "computable": True,
        "missing_inputs": [],
        "detail": "",
    }
    base.update(kwargs)
    return base


def compute_kpis(agg: Mapping[str, Any], *, currency: str = "USD") -> list[dict[str, Any]]:
    """Compute the FOCUS-derivable KPI catalog from pre-aggregated inputs.

    ``agg`` keys (all optional; missing → KPI marked not computable):
      total_effective, total_billed, total_list, total_contracted
      untagged_effective            — Σ EffectiveCost where Tags empty/missing
      committed_effective           — Σ EffectiveCost where CommitmentDiscountId set
      credits_effective             — Σ EffectiveCost where ChargeCategory in (Credit, Refund)
      day_count                     — distinct ChargePeriodStart days (for burn rate)
    """
    te = agg.get("total_effective")
    tb = agg.get("total_billed")
    tl = agg.get("total_list")
    untagged = agg.get("untagged_effective")
    committed = agg.get("committed_effective")
    credits = agg.get("credits_effective")
    days = agg.get("day_count")

    kpis: list[dict[str, Any]] = []

    # --- Effective Savings Rate (Rate Optimization) ---
    if te is not None and tl and tl > 0:
        esr = 1 - (te / tl)
        # Small epsilon so a value sitting exactly on a band edge (e.g. 20.0%)
        # isn't misclassified by floating-point error (1 - 0.8 == 0.199999…).
        if esr >= 0.20 - 1e-9:
            status = STATUS_GREEN
        elif esr >= 0.05 - 1e-9:
            status = STATUS_YELLOW
        else:
            status = STATUS_RED
        kpis.append(_kpi(
            id="effective-savings-rate", name="Effective Savings Rate", value=esr,
            display=_pct(esr), unit="percent",
            formula="1 − (Σ EffectiveCost / Σ ListCost)",
            category=CAT_RATE,
            reference="https://www.finops.org/kpi/effective-savings-rate-percentage/",
            status=status, thresholds="🟢 ≥20% · 🟡 5–20% · 🔴 <5%",
            detail="Discount efficiency vs public list price. Low ESR usually means little/no commitment coverage.",
        ))
    else:
        kpis.append(_kpi(
            id="effective-savings-rate", name="Effective Savings Rate", computable=False,
            status=STATUS_NA, unit="percent", category=CAT_RATE,
            formula="1 − (Σ EffectiveCost / Σ ListCost)",
            reference="https://www.finops.org/kpi/effective-savings-rate-percentage/",
            missing_inputs=["ListCost"], detail="Needs non-zero ListCost in the dataset.",
        ))

    # --- Commitment Coverage (Rate Optimization) ---
    if te is not None and te > 0 and committed is not None:
        cov = committed / te
        # Higher is better; bands are intentionally conservative for mixed workloads.
        if cov >= 0.70:
            status = STATUS_GREEN
        elif cov >= 0.30:
            status = STATUS_YELLOW
        else:
            status = STATUS_RED
        kpis.append(_kpi(
            id="commitment-coverage", name="Commitment Coverage", value=cov,
            display=_pct(cov), unit="percent",
            formula="Σ EffectiveCost with a CommitmentDiscountId / Σ EffectiveCost",
            category=CAT_RATE,
            reference="https://www.finops.org/kpi/percent-of-compute-spend-covered-by-commitment-based-discounts/",
            status=status, thresholds="🟢 ≥70% · 🟡 30–70% · 🔴 <30%",
            detail="Share of spend covered by reservations / savings plans. Note: dataset-wide, not compute-scoped.",
        ))
    else:
        kpis.append(_kpi(
            id="commitment-coverage", name="Commitment Coverage", computable=False,
            status=STATUS_NA, unit="percent", category=CAT_RATE,
            formula="Σ EffectiveCost with a CommitmentDiscountId / Σ EffectiveCost",
            reference="https://www.finops.org/kpi/percent-of-compute-spend-covered-by-commitment-based-discounts/",
            missing_inputs=["CommitmentDiscountId"],
        ))

    # --- Untagged Cost % (Allocation) ---
    if te is not None and te > 0 and untagged is not None:
        ut = untagged / te
        if ut <= 0.05:
            status = STATUS_GREEN
        elif ut <= 0.20:
            status = STATUS_YELLOW
        else:
            status = STATUS_RED
        kpis.append(_kpi(
            id="untagged-cost", name="Untagged Cost %", value=ut,
            display=_pct(ut), unit="percent",
            formula="Σ EffectiveCost where Tags empty / Σ EffectiveCost × 100",
            category=CAT_ALLOCATION,
            reference="https://www.finops.org/kpi/percentage-of-costs-associated-with-untagged-csp-cloud-resources/",
            status=status, thresholds="🟢 ≤5% · 🟡 5–20% · 🔴 >20%",
            detail="Spend on resources with no tags. High = poor allocation/chargeback hygiene.",
        ))
    else:
        kpis.append(_kpi(
            id="untagged-cost", name="Untagged Cost %", computable=False,
            status=STATUS_NA, unit="percent", category=CAT_ALLOCATION,
            formula="Σ EffectiveCost where Tags empty / Σ EffectiveCost × 100",
            reference="https://www.finops.org/kpi/percentage-of-costs-associated-with-untagged-csp-cloud-resources/",
            missing_inputs=["Tags"],
        ))

    # --- Amortization delta (Visibility, informational) ---
    if te is not None and tb is not None:
        delta = te - tb
        kpis.append(_kpi(
            id="amortization-delta", name="Amortized − Invoiced", value=delta,
            display=_money(delta, currency), unit="currency",
            formula="Σ EffectiveCost − Σ BilledCost",
            category=CAT_VISIBILITY,
            reference="https://focus.finops.org/",
            status=STATUS_INFO, thresholds="informational",
            detail="Gap between amortized and invoiced cost — reflects how commitments spread across the period.",
        ))

    # --- Daily burn rate (Visibility, informational) ---
    if te is not None and days and days > 0:
        burn = te / days
        kpis.append(_kpi(
            id="daily-burn-rate", name="Daily Burn Rate", value=burn,
            display=_money(burn, currency) + "/day", unit="currency",
            formula="Σ EffectiveCost / number of days",
            category=CAT_VISIBILITY,
            reference="https://www.finops.org/kpi/csp-cloud-budget-burn-rate/",
            status=STATUS_INFO, thresholds="informational",
            detail=f"Average effective spend per day across {int(days)} day(s).",
        ))

    # --- Credits & Refunds (Visibility, informational) ---
    if credits is not None and abs(credits) > 0:
        kpis.append(_kpi(
            id="credits-refunds", name="Credits & Refunds", value=credits,
            display=_money(credits, currency), unit="currency",
            formula="Σ EffectiveCost where ChargeCategory in (Credit, Refund)",
            category=CAT_VISIBILITY, reference="https://focus.finops.org/",
            status=STATUS_INFO, thresholds="informational",
            detail="Credits/refunds in the period — excluded from net usage spend.",
        ))

    return kpis


# KPIs that are well-known but NOT derivable from FOCUS cost rows alone. The
# skill surfaces these so the agent can tell the user what's missing and what
# data would unlock them, rather than silently omitting them.
NON_COMPUTABLE_KPIS: list[dict[str, Any]] = [
    {
        "id": "budget-variance", "name": "Budget vs Actual Variance",
        "category": "Budgeting", "missing_inputs": ["budget figures"],
        "reference": "https://www.finops.org/kpi/percentage-variance-of-budgeted-vs-actual-csp-cloud-spend/",
    },
    {
        "id": "tagging-policy-compliance", "name": "Tagging Policy Compliance",
        "category": CAT_ALLOCATION, "missing_inputs": ["tagging policy definition"],
        "reference": "https://www.finops.org/kpi/percentage-of-csp-cloud-costs-that-are-tagging-policy-compliant/",
    },
    {
        "id": "unit-cost", "name": "Unit Cost (cost per transaction/user)",
        "category": CAT_UNIT, "missing_inputs": ["business usage telemetry (denominator)"],
        "reference": "https://www.finops.org/kpi/saas-unit-cost/",
    },
    {
        "id": "commitment-utilization", "name": "Commitment Utilization",
        "category": CAT_RATE, "missing_inputs": ["commitment inventory (used vs total)"],
        "reference": "https://www.finops.org/kpi/commitment-utilization-score/",
    },
]


__all__ = ["compute_kpis", "NON_COMPUTABLE_KPIS"]
