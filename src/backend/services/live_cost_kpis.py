"""
Live FinOps KPIs over configured live sources. ADX / Fabric Eventhouse `Costs_v1_0` is preferred when configured; ARM MCP Cost Management is the remote live fallback.

The FinOps Hub table is FOCUS-shaped (same EffectiveCost / ListCost / Tags /
CommitmentDiscountId / ChargePeriodStart columns), so the SAME pure KPI
calculator that powers uploaded-FOCUS KPIs (services.focus_kpis.compute_kpis)
works here unchanged — only the data-gathering differs (KQL vs Cosmos).

This module runs ONE aggregate KQL query that returns every scalar the KPI math
needs, then hands it to compute_kpis(). No LLM, no per-row transfer.

Used by the agent tool ``analyze_live_cost_kpis`` so "what are my FinOps KPIs?"
can be answered against real, current Azure spend — no upload required.
"""

from __future__ import annotations

import datetime
import logging
import os
from typing import Any

import pandas as pd

logger = logging.getLogger(__name__)

ADX_CLUSTER_URL = os.getenv("ADX_CLUSTER_URL")
ADX_DATABASE = os.getenv("ADX_DATABASE")

# Single round-trip: every KPI input aggregated server-side. Filtered to the
# last N days of charge periods. Untagged = Tags is empty/missing; committed =
# a CommitmentDiscountId is present; credits = Credit/Refund charge categories.
_KPI_KQL = r"""
let _start = startofday(now()) - {days}d;
Costs_v1_0
| where ChargePeriodStart >= _start
| summarize
    total_effective = sum(EffectiveCost),
    total_billed    = sum(BilledCost),
    total_list      = sum(ListCost),
    untagged_effective = sumif(EffectiveCost, isempty(tostring(Tags)) or tostring(Tags) == "{{}}"),
    committed_effective = sumif(EffectiveCost, isnotempty(tostring(CommitmentDiscountId))),
    credits_effective = sumif(EffectiveCost, ChargeCategory in ("Credit", "Refund")),
    day_count = dcount(ChargePeriodStart),
    row_count = count(),
    window_start = min(ChargePeriodStart),
    window_end = max(ChargePeriodStart)
"""


def _aggregates_from_adx(days_back: int) -> dict[str, Any]:
    """Run the single aggregate KQL and return the KPI input dict.

    Raises on connection/query failure so the caller can report it explicitly.
    """
    if not ADX_CLUSTER_URL or not ADX_DATABASE:
        raise RuntimeError("ADX_CLUSTER_URL / ADX_DATABASE not configured")

    from azure.kusto.data.helpers import dataframe_from_result_table

    from utils.azure_clients import get_kusto_client

    kql = _KPI_KQL.format(days=int(days_back))
    kusto = get_kusto_client(ADX_CLUSTER_URL)
    res = kusto.execute(ADX_DATABASE, kql)
    df = dataframe_from_result_table(res.primary_results[0])
    if df.empty:
        return {}

    row = df.iloc[0].to_dict()

    def _num(key: str) -> float | None:
        val = row.get(key)
        if val is None:
            return None
        try:
            return float(val)
        except (ValueError, TypeError):
            return None

    return {
        "total_effective": _num("total_effective"),
        "total_billed": _num("total_billed"),
        "total_list": _num("total_list"),
        "untagged_effective": _num("untagged_effective"),
        "committed_effective": _num("committed_effective"),
        "credits_effective": _num("credits_effective"),
        "day_count": _num("day_count"),
        "row_count": _num("row_count"),
        "window_start": row.get("window_start"),
        "window_end": row.get("window_end"),
    }



def _optional_float(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _aggregates_from_arm(arm_result: Any, days_back: int) -> dict[str, Any]:
    """Convert an ARM MCP cost query result into honest partial KPI inputs.

    ARM Cost Management responses may not provide FOCUS ListCost or commitment
    discount identifiers. This returns only totals/daily burn that are directly
    evidenced, so ESR and commitment KPIs remain not-computable rather than
    being fabricated or substituted from uploaded FOCUS data.
    """
    import json

    parsed = arm_result
    if isinstance(parsed, str):
        try:
            parsed = json.loads(parsed)
        except (json.JSONDecodeError, TypeError):
            return {}
    if isinstance(parsed, dict):
        for key in ("structuredContent", "properties"):
            nested = parsed.get(key)
            if isinstance(nested, dict):
                parsed = nested
                break
        if isinstance(parsed.get("content"), list):
            text_items = [item.get("text") for item in parsed.get("content", []) if isinstance(item, dict) and isinstance(item.get("text"), str)]
            for text_payload in text_items:
                try:
                    parsed = json.loads(text_payload)
                    break
                except (json.JSONDecodeError, TypeError):
                    continue
        elif isinstance(parsed.get("content"), str):
            try:
                parsed = json.loads(parsed["content"])
            except (json.JSONDecodeError, TypeError):
                pass
    if not isinstance(parsed, dict):
        return {}
    if parsed.get("error") or parsed.get("isError") is True:
        return {}
    if not parsed.get("daily_costs") and "rows" in parsed and "columns" in parsed:
        # Raw Cost Management query result (e.g. from the remote ARM MCP query_costs).
        from user_functions.azure_cost_management import _process_cost_data

        processed = _process_cost_data(parsed, group_by=["PricingModel"])
        summary = processed.get("summary") or {}
        parsed = {"daily_costs": processed.get("daily_costs") or [], "currency": summary.get("currency"),
                  "record_count": summary.get("row_count"), "total_cost": summary.get("total_cost")}

    daily = parsed.get("daily_costs")
    if not isinstance(daily, list):
        daily = []
    cleaned_daily: dict[str, float] = {}
    for row in daily:
        if not isinstance(row, dict):
            continue
        date = row.get("date")
        cost = row.get("cost")
        try:
            cost_value = float(cost)
        except (TypeError, ValueError):
            continue
        if date is not None:
            cleaned_daily[str(date)] = cleaned_daily.get(str(date), 0.0) + cost_value

    total = sum(cleaned_daily.values())
    if not cleaned_daily:
        try:
            total = float(parsed.get("total_cost") or parsed.get("summary", {}).get("total_cost") or 0)
        except (TypeError, ValueError, AttributeError):
            total = 0.0

    if total == 0 and not cleaned_daily:
        return {}

    cost_metric = str(parsed.get("cost_metric") or "BilledCost")
    aggregate: dict[str, Any] = {
        "total_effective": total if cost_metric.lower() in {"effectivecost", "effective_cost", "amortizedcost"} else None,
        "total_billed": total if cost_metric.lower() in {"billedcost", "billed_cost", "actualcost", "pretaxcost"} else None,
        "total_list": None,
        "untagged_effective": None,
        "committed_effective": _optional_float(parsed.get("committed_effective")),
        "credits_effective": None,
        "day_count": float(len(cleaned_daily)) if cleaned_daily else None,
        "row_count": parsed.get("record_count") or len(cleaned_daily),
        "window_start": min(cleaned_daily) if cleaned_daily else None,
        "window_end": max(cleaned_daily) if cleaned_daily else None,
    }
    if aggregate["total_billed"] is None:
        aggregate["total_billed"] = _optional_float(parsed.get("total_billed"))
    aggregate["currency"] = parsed.get("currency")
    aggregate["cost_metric"] = cost_metric
    return aggregate


def get_live_kpi_context(days_back: int = 30, arm_cost_result: Any = None) -> dict[str, Any]:
    """Return KPIs and source-window metadata for one live or demo query."""
    from services.cost_data_source import get_cost_data_source

    cost_source = get_cost_data_source()
    if cost_source.is_demo:
        from services.metrics import compute_focus_metrics

        frame = cost_source.load_focus_dataframe()
        if "ChargePeriodStart" not in frame:
            raise ValueError("Demo FOCUS data must include ChargePeriodStart.")
        starts = pd.to_datetime(frame["ChargePeriodStart"], errors="coerce", utc=True)
        valid_starts = starts.dropna()
        if valid_starts.empty:
            return {
                "kpis": [],
                "source": cost_source.name,
                "scope": "all demo subscriptions",
                "window_start": None,
                "window_end": None,
                "currency": None,
                "row_count": 0,
            }
        as_of = valid_starts.max()
        window_start = as_of - datetime.timedelta(days=max(1, int(days_back)) - 1)
        frame = frame.loc[starts.between(window_start, as_of)].copy()
        metrics = compute_focus_metrics(frame)
        currencies = frame["BillingCurrency"].dropna() if "BillingCurrency" in frame else []
        if "ChargePeriodStart" in frame:
            periods = pd.to_datetime(frame["ChargePeriodStart"], errors="coerce", utc=True).dropna()
            first = periods.min() if not periods.empty else None
            last = periods.max() if not periods.empty else None
        else:
            first = last = None
        return {
            "kpis": metrics["kpis"],
            "source": cost_source.name,
            "scope": "all demo subscriptions",
            "window_start": first.isoformat() if first is not None else None,
            "window_end": last.isoformat() if last is not None else None,
            "currency": str(currencies.iloc[0]) if len(currencies) else None,
            "row_count": len(frame),
        }

    if arm_cost_result is not None:
        agg = _aggregates_from_arm(arm_cost_result, days_back)
        if agg:
            from services.focus_kpis import compute_kpis
            return {
                "kpis": compute_kpis(agg, currency=str(agg.get("currency") or "USD")),
                "source": "arm-mcp-cost-management",
                "scope": "ARM MCP live cost result",
                "window_start": agg.get("window_start"),
                "window_end": agg.get("window_end"),
                "currency": agg.get("currency"),
                "row_count": agg.get("row_count"),
                "cost_metric": agg.get("cost_metric"),
            }
        return {"error": "ARM MCP returned no usable dated cost rows.", "source": "arm-mcp-cost-management"}

    from services.focus_kpis import compute_kpis

    try:
        agg = _aggregates_from_adx(days_back)
    except Exception as exc:
        logger.warning("get_live_kpis: ADX aggregate failed: %s", exc)
        return {}
    if not agg:
        return {}
    try:
        return {
            "kpis": compute_kpis(agg),
            "source": "finops-hub-adx",
            "scope": ADX_DATABASE,
            "window_start": agg.get("window_start"),
            "window_end": agg.get("window_end"),
            "currency": "USD",
            "row_count": agg.get("row_count"),
        }
    except Exception as exc:
        logger.warning("get_live_kpis: compute failed: %s", exc)
        return {}


def get_live_kpis(days_back: int = 30) -> list[dict[str, Any]]:
    """Compute FinOps KPIs from live FinOps Hub data for the last ``days_back`` days."""
    return get_live_kpi_context(days_back).get("kpis", [])


def live_kpis_available() -> bool:
    """True if the FinOps Hub (ADX) is configured for live KPI queries."""
    from services.cost_data_source import demo_mode_enabled

    return demo_mode_enabled() or bool(ADX_CLUSTER_URL and ADX_DATABASE)


__all__ = ["get_live_kpi_context", "get_live_kpis", "live_kpis_available"]
