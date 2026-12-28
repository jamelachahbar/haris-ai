"""Read-only commitment analysis over local FOCUS snapshots or FinOps Hub ADX."""

from __future__ import annotations

import logging
import json
import os
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import Any

from user_functions.finops_demo_data import (
    demo_mode_enabled,
    demo_reference_now,
    filter_demo_rows_by_scope,
    load_demo_cost_rows,
    provenance,
)

try:
    from agent_framework import tool  # type: ignore
except ImportError:  # pragma: no cover - permits unit tests without Agent Framework
    def tool(*dargs: Any, **dkwargs: Any):  # type: ignore
        if dargs and callable(dargs[0]) and not dkwargs:
            return dargs[0]

        def _decorate(fn):
            return fn

        return _decorate

logger = logging.getLogger(__name__)
_ADX_CLUSTER_URL = os.getenv("ADX_CLUSTER_URL")
_ADX_DATABASE = os.getenv("ADX_DATABASE")
_MAX_ROWS = 5000


def _field(row: dict[str, Any], *names: str) -> Any:
    """Read a FOCUS column case-insensitively, accepting camel/snake variants."""
    indexed = {str(key).replace("_", "").lower(): value for key, value in row.items()}
    for name in names:
        key = name.replace("_", "").lower()
        if key in indexed:
            return indexed[key]
    return None


def _number(value: Any) -> float:
    try:
        result = float(value)
        return result if result == result and abs(result) != float("inf") else 0.0
    except (TypeError, ValueError):
        return 0.0


def _text(value: Any) -> str:
    if value is None:
        return ""
    try:
        if value != value:  # NaN / pandas NA-like scalar
            return ""
    except (TypeError, ValueError):
        pass
    return str(value).strip()


def _date_value(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = _text(value)
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return date.fromisoformat(raw[:10])
        except ValueError:
            return None


def _is_usage(row: dict[str, Any]) -> bool:
    category = _text(_field(row, "ChargeCategory", "Charge_Category")).lower()
    return not category or category == "usage"


def _commitment_kind(row: dict[str, Any]) -> str | None:
    values = " ".join(
        _text(_field(row, key))
        for key in (
            "CommitmentDiscountCategory", "CommitmentDiscountType",
            "CommitmentDiscountName", "CommitmentDiscountId",
        )
    ).lower()
    if "reservation" in values or "reserved instance" in values or "reservedinstance" in values:
        return "reservation"
    if "savings plan" in values or "savingsplan" in values:
        return "savings_plan"
    return None


def _analyze_rows(rows: list[dict[str, Any]], window_days: int) -> dict[str, Any]:
    """Calculate conservative FOCUS-derived coverage, utilization and options."""
    usage = [row for row in rows if _is_usage(row)]
    total_effective = sum(max(0.0, _number(_field(row, "EffectiveCost"))) for row in usage)
    committed = [
        row for row in usage
        if _text(_field(row, "CommitmentDiscountId", "CommitmentDiscountName"))
        or _commitment_kind(row)
    ]
    covered_effective = sum(max(0.0, _number(_field(row, "EffectiveCost"))) for row in committed)
    covered_list = sum(max(0.0, _number(_field(row, "ListCost"))) for row in committed)
    coverage = covered_effective / total_effective if total_effective else None
    observed_discount = (
        max(0.0, min(1.0, (covered_list - covered_effective) / covered_list))
        if covered_list > 0 else None
    )

    # FOCUS commitment status allows used/unused commitment costs to estimate
    # utilization. Do not infer inventory utilization from coverage alone.
    status_used = 0.0
    status_unused = 0.0
    status_found = False
    for row in rows:
        status = _text(_field(row, "CommitmentDiscountStatus")).lower()
        if status not in {"used", "unused"}:
            continue
        status_found = True
        cost = max(0.0, _number(_field(row, "EffectiveCost")))
        if status == "used":
            status_used += cost
        else:
            status_unused += cost
    utilization = (
        status_used / (status_used + status_unused)
        if status_found and status_used + status_unused > 0 else None
    )

    uncovered = max(0.0, total_effective - covered_effective)
    monthly_uncovered = uncovered / (max(1, window_days) / 30.0)
    purchase_rows = [
        row for row in rows
        if _text(_field(row, "ChargeCategory")).lower() == "purchase"
        and (_text(_field(row, "CommitmentDiscountId", "CommitmentDiscountName")) or _commitment_kind(row))
        and _number(_field(row, "BilledCost")) > 0
    ]
    purchase_cost_proxy = sum(max(0.0, _number(_field(row, "BilledCost"))) for row in purchase_rows)
    options: list[dict[str, Any]] = []
    if monthly_uncovered > 0 and observed_discount is not None and observed_discount > 0:
        monthly_savings = monthly_uncovered * observed_discount
        # Existing commitment purchase charges are the only local price signal;
        # this historical spend is a proxy, never a quote for the proposed term.
        breakeven = purchase_cost_proxy / monthly_savings if purchase_cost_proxy and monthly_savings else None
        for term, term_months in (("P1Y", 12), ("P3Y", 36)):
            options.append({
                "term": term,
                "eligible_uncovered_monthly_cost": round(monthly_uncovered, 2),
                "assumed_discount_rate": round(observed_discount, 4),
                "estimated_monthly_savings": round(monthly_savings, 2),
                "observed_commitment_purchase_cost_proxy": round(purchase_cost_proxy, 2) if purchase_cost_proxy else None,
                "break_even_months": round(breakeven, 2) if breakeven is not None else None,
                "estimate_basis": (
                    "FOCUS observed commitment discount and historical commitment BilledCost "
                    "as a price proxy; no term-specific offer is available. Break-even is "
                    "unavailable without a matching purchase charge. Verify actual Azure "
                    "pricing and recommendations before any purchase."
                ),
                "term_months": term_months,
                "action": "recommend_only",
            })

    hybrid_by_resource: dict[str, dict[str, Any]] = {}
    hybrid_base = 0.0
    for row in usage:
        resource = " ".join(
            _text(_field(row, key)) for key in ("ResourceType", "ServiceName", "SkuDescription", "ResourceName")
        ).lower()
        if "windows" not in resource or not any(token in resource for token in ("virtualmachine", "virtual machine", "vm ", "vm/")):
            continue
        cost = max(0.0, _number(_field(row, "EffectiveCost")))
        if cost <= 0:
            continue
        hybrid_base += cost
        resource_id = _text(_field(row, "ResourceId")) or None
        resource_type = _text(_field(row, "ResourceType")) or None
        key = resource_id or "|".join((
            resource_type or "",
            _text(_field(row, "ResourceName")),
            _text(_field(row, "SkuDescription")),
        ))
        candidate = hybrid_by_resource.setdefault(key, {
            "resource_id": resource_id,
            "resource_type": resource_type,
            "effective_cost": 0.0,
        })
        candidate["effective_cost"] += cost
    hybrid_rows = [
        {**candidate, "effective_cost": round(candidate["effective_cost"], 2)}
        for candidate in hybrid_by_resource.values()
    ]

    return {
        "row_count": len(rows),
        "usage_effective_cost": round(total_effective, 2),
        "commitment_coverage": {
            "covered_effective_cost": round(covered_effective, 2),
            "coverage_rate": round(coverage, 4) if coverage is not None else None,
            "reservation_effective_cost": round(sum(
                max(0.0, _number(_field(row, "EffectiveCost")))
                for row in committed if _commitment_kind(row) == "reservation"
            ), 2),
            "savings_plan_effective_cost": round(sum(
                max(0.0, _number(_field(row, "EffectiveCost")))
                for row in committed if _commitment_kind(row) == "savings_plan"
            ), 2),
        },
        "commitment_utilization": {
            "rate": round(utilization, 4) if utilization is not None else None,
            "used_effective_cost": round(status_used, 2) if status_found else None,
            "unused_effective_cost": round(status_unused, 2) if status_found else None,
            "status": "estimated_from_focus_commitment_status" if utilization is not None else "unavailable",
        },
        "purchase_options": options,
        "azure_hybrid_benefit": {
            "candidate_count": len(hybrid_rows),
            "eligible_windows_vm_effective_cost": round(hybrid_base, 2),
            "estimated_savings": None,
            "candidates": sorted(hybrid_rows, key=lambda item: (item["resource_id"] or "", item["resource_type"] or ""))[:50],
            "candidates_truncated": len(hybrid_rows) > 50,
            "note": (
                "Potential Azure Hybrid Benefit candidates from Windows VM FOCUS rows. "
                "Savings cannot be calculated without license entitlements and eligible SKU pricing; "
                "validate Windows Server licensing and SQL benefit eligibility before action."
            ),
        },
        "notes": [
            "Coverage is commitment-discounted EffectiveCost divided by usage EffectiveCost; it is not an inventory utilization measure.",
            "FOCUS does not contain an Azure purchase quote. Break-even uses historical commitment BilledCost only when present; purchase options are estimates, never purchase instructions.",
        ],
    }


def _scope_filter(scope: str | None) -> str | None:
    if not scope:
        return None
    parts = [part for part in scope.strip("/").split("/") if part]
    if len(parts) < 2 or parts[0].lower() != "subscriptions":
        raise ValueError("Live commitment cost scope must be an Azure subscription, resource group, or resource ARM path.")

    def literal(value: str) -> str:
        return "'" + value.replace("'", "''").lower() + "'"

    predicates = [f"tolower(SubAccountId) == {literal(parts[1])}"]
    if len(parts) == 2:
        return " | where " + " and ".join(predicates)
    if len(parts) >= 4 and parts[2].lower() == "resourcegroups":
        predicates.append(f"tolower(ResourceGroupName) == {literal(parts[3])}")
        if len(parts) == 4:
            return " | where " + " and ".join(predicates)
    if len(parts) >= 6 and parts[4].lower() == "providers":
        predicates.append(f"tolower(ResourceId) startswith {literal('/' + '/'.join(parts))}")
        return " | where " + " and ".join(predicates)
    raise ValueError("Live commitment cost scope must be an Azure subscription, resource group, or resource ARM path.")


def _read_live_rows(days_back: int, scope: str | None = None) -> list[dict[str, Any]]:
    if not _ADX_CLUSTER_URL or not _ADX_DATABASE:
        raise RuntimeError("Live FinOps Hub ADX is not configured (ADX_CLUSTER_URL / ADX_DATABASE).")
    from azure.kusto.data.helpers import dataframe_from_result_table
    from utils.azure_clients import get_kusto_client

    scope_filter = _scope_filter(scope) or ""
    query = f"""
Costs_v1_0
| where ChargePeriodStart >= startofday(now()) - {days_back}d
{scope_filter}
| order by ChargePeriodStart desc, ResourceId asc, CommitmentDiscountId asc
| project ChargePeriodStart, SubAccountId, ResourceGroupName, ChargeCategory, ServiceCategory, ServiceName, ResourceType,
          ResourceId, ResourceName, SkuDescription, EffectiveCost, ListCost,
          BillingCurrency, CommitmentDiscountId, CommitmentDiscountName,
          CommitmentDiscountCategory, CommitmentDiscountType, CommitmentDiscountStatus
| take {_MAX_ROWS + 1}
"""
    result = get_kusto_client(_ADX_CLUSTER_URL).execute(_ADX_DATABASE, query)
    frame = dataframe_from_result_table(result.primary_results[0])
    return frame.to_dict(orient="records") if not frame.empty else []


def _money_value(value: Any) -> float | None:
    if isinstance(value, dict):
        value = value.get("value")
    number = _number(value)
    return number if number is not None else None


def _read_live_recommendations(scope: str | None = None, days_back: int = 30) -> dict[str, Any]:
    """Read the Consumption reservation API and Cost Management benefit suggestions."""
    from user_functions.arm_cost_tools import (
        _arm_request,
        _subscription_scope,
        get_benefit_recommendations,
    )

    scope_path = _subscription_scope(scope)
    lookback = "Last7Days" if days_back <= 7 else "Last30Days" if days_back <= 30 else "Last60Days"
    reservations = _arm_request(
        "GET",
        f"{scope_path}/providers/Microsoft.Consumption/reservationRecommendations",
        "2023-05-01",
        params={"$filter": f"properties/scope eq 'Single' and properties/lookBackPeriod eq '{lookback}'"},
    )
    if reservations.get("error"):
        raise RuntimeError("Azure Consumption reservation recommendations could not be read.")
    values = reservations.get("value", [])
    if not isinstance(values, list):
        raise RuntimeError("Azure Consumption reservation recommendations returned an unexpected response.")

    normalized = []
    for item in values:
        if not isinstance(item, dict):
            continue
        props = item.get("properties") or {}
        net_savings = _money_value(props.get("netSavings"))
        currency_source = props.get("netSavings") or props.get("costWithNoReservedInstances")
        currency = (
            str(currency_source.get("currency", "")) if isinstance(currency_source, dict) else ""
        )
        normalized.append({
            "type": "reservation",
            "sku": props.get("skuName") or item.get("sku"),
            "resource_type": props.get("resourceType"),
            "region": props.get("location") or item.get("location"),
            "scope": props.get("scope"),
            "term": props.get("term"),
            "lookback_period": props.get("lookBackPeriod"),
            "recommended_quantity": _money_value(props.get("recommendedQuantity")),
            "net_savings": net_savings,
            "currency": currency or None,
            "break_even_months": None,
            "break_even_note": (
                "The Consumption recommendation does not include reservation purchase cost; "
                "break-even cannot be calculated without a separate current price quote."
            ),
            "action": "recommend_only",
        })

    try:
        benefit = json.loads(get_benefit_recommendations(scope))
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise RuntimeError("Azure Cost Management benefit recommendations returned invalid JSON.") from exc
    if not isinstance(benefit, dict):
        raise RuntimeError("Azure Cost Management benefit recommendations returned an unexpected response.")
    return {
        "reservation_recommendations": normalized,
        "reservation_recommendations_truncated": bool(reservations.get("nextLink")),
        "benefit_recommendations": benefit,
        "lookback_period": lookback,
    }


@tool(description=(
    "Analyze reservation and savings-plan coverage/utilization, estimate recommend-only "
    "purchase options and break-even months from local FOCUS data in demo mode or the "
    "FinOps Hub Costs_v1_0 ADX table in live mode, and identify Windows VM Azure Hybrid "
    "Benefit candidates. Read-only: never purchases or changes commitments."
))
def analyze_commitment_savings(days_back: int = 90, scope: str | None = None) -> dict[str, Any]:
    """Return read-only FOCUS commitment analysis for a bounded recent window."""
    requested_scope = scope
    try:
        days = max(1, min(int(days_back), 365))
    except (TypeError, ValueError):
        days = 90
    rows_truncated = False
    if demo_mode_enabled():
        try:
            rows, path = load_demo_cost_rows()

            def _window(as_of: date) -> list[dict[str, Any]]:
                cutoff = as_of - timedelta(days=days - 1)
                return [
                    row for row in rows
                    if (row_date := _date_value(_field(
                        row, "ChargePeriodStart", "UsageDate", "BillingPeriodStart"
                    ))) is not None
                    and cutoff <= row_date <= as_of
                ]

            # Prefer the real wall clock so recency windows behave normally.
            # Only anchor to the dataset's own max date (demo_reference_now)
            # when the real-world window would otherwise match zero rows,
            # i.e. the committed demo snapshot is older than the window.
            today = datetime.now(timezone.utc).date()
            windowed = _window(today)
            if not windowed and rows:
                today = demo_reference_now(rows).date()
                windowed = _window(today)
            rows = windowed
            if requested_scope:
                rows = filter_demo_rows_by_scope(rows, requested_scope)
            failure = None
        except Exception as exc:
            logger.warning("Commitment analysis local FOCUS data unavailable (%s)", type(exc).__name__)
            rows, path = [], None
            failure = "Local FOCUS data could not be read; no recommendation was generated."
        source = "local-focus"
        data_scope = requested_scope or "local-demo-snapshot"
        live_recommendations = None
    else:
        try:
            rows = _read_live_rows(days, requested_scope)
            rows_truncated = len(rows) > _MAX_ROWS
            if rows_truncated:
                rows = rows[:_MAX_ROWS]
        except Exception as exc:
            logger.warning("Commitment analysis live data unavailable (%s)", type(exc).__name__)
            rows = []
            source = "finops-hub-adx"
            data_scope = requested_scope or "Costs_v1_0"
            failure = "Live FinOps Hub data could not be read; no live recommendation was generated."
        else:
            source = "finops-hub-adx"
            data_scope = requested_scope or "Costs_v1_0"
            failure = None
        path = None
        try:
            live_recommendations = _read_live_recommendations(requested_scope, days)
        except Exception as exc:
            logger.warning("Azure commitment recommendations unavailable (%s)", type(exc).__name__)
            live_recommendations = None
            recommendation_failure = (
                "Azure Consumption reservation / Cost Management benefit recommendations "
                "could not be read; verify Azure RBAC, configured subscription, and API access."
            )
        else:
            recommendation_failure = None

    currencies = Counter(
        _text(_field(row, "BillingCurrency", "BillingCurrencyCode"))
        for row in rows if _text(_field(row, "BillingCurrency", "BillingCurrencyCode"))
    )
    currency = sorted(currencies, key=lambda key: (-currencies[key], key))[0] if currencies else "USD"
    if currency:
        rows = [
            row for row in rows
            if (
                _text(_field(row, "BillingCurrency", "BillingCurrencyCode")) == currency
                or (len(currencies) <= 1 and not _text(_field(row, "BillingCurrency", "BillingCurrencyCode")))
            )
        ]

    dates = [d for row in rows if (d := _date_value(_field(row, "ChargePeriodStart"))) is not None]
    if dates:
        start, end = min(dates), max(dates)
        window = f"{start.isoformat()}..{end.isoformat()}"
        period_days = max(1, (end - start).days + 1)
    else:
        window = f"last_{days}_days"
        period_days = days
    source_scope = f"{source}:{path}" if source == "local-focus" and path else source
    result_provenance = provenance(source_scope, data_scope, window, currency=currency)
    result: dict[str, Any] = {
        "provenance": result_provenance,
        "data_status": "partial" if rows_truncated else "available" if rows else "no_data",
        "commitment_coverage": {"covered_effective_cost": 0.0, "coverage_rate": None,
                                "reservation_effective_cost": 0.0, "savings_plan_effective_cost": 0.0},
        "commitment_utilization": {"rate": None, "used_effective_cost": None,
                                   "unused_effective_cost": None, "status": "unavailable"},
        "purchase_options": [],
        "azure_hybrid_benefit": {"candidate_count": 0, "eligible_windows_vm_effective_cost": 0.0,
                                  "estimated_savings": None, "candidates": [],
                                  "note": "No eligible Windows VM FOCUS rows were available."},
        "notes": ["No FOCUS cost rows were available for this window; coverage and recommendations are not inferable."],
    }
    if rows:
        result.update(_analyze_rows(rows, period_days))
        if len(currencies) > 1:
            result["notes"].append(f"Mixed currencies were present; analyzed {currency} rows only.")
    if rows_truncated:
        result["purchase_options"] = []
        result["notes"].append(
            f"More than {_MAX_ROWS:,} live cost rows matched. Metrics use only the newest "
            f"{_MAX_ROWS:,} rows and may be incomplete; purchase options were withheld."
        )
    if not demo_mode_enabled():
        result["purchase_options"] = []
        result["purchase_recommendations"] = (
            live_recommendations["reservation_recommendations"]
            if live_recommendations else []
        )
        result["recommendations_status"] = "available" if live_recommendations else "unavailable"
        result["recommendations_provenance"] = provenance(
            "azure-consumption-reservation-recommendations",
            requested_scope or "configured Azure subscription",
            live_recommendations.get("lookback_period", "unavailable")
            if live_recommendations else "unavailable",
            currency,
        )
        if live_recommendations:
            result["benefit_recommendations"] = live_recommendations["benefit_recommendations"]
            result["recommendations_truncated"] = live_recommendations["reservation_recommendations_truncated"]
        elif recommendation_failure:
            result["notes"].append(recommendation_failure)
    elif 'failure' in locals() and failure:
        result["notes"] = [failure]
    return result


__all__ = ["analyze_commitment_savings"]
