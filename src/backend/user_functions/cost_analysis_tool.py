"""
Agent-callable tools for analyzing ingested FOCUS cost & usage data.

Closes the offline-ingestion loop: a FinOps engineer uploads a FOCUS export
(Parquet/CSV) via the Cost panel / ingest API, and these tools let the agent
analyze that uploaded snapshot from inside a chat — "summarize my uploaded
cost data", "which service category costs the most", "how much am I saving vs
list price".

Three read-only shapes over services.cost_store:
  - list_cost_datasets:   what's been uploaded (pick one to analyze)
  - summarize_cost_dataset: FOCUS cost-metric totals + by-service-category
  - query_cost_items:     sample raw FOCUS rows for drill-down

FOCUS keeps four distinct cost metrics — BilledCost (invoiced),
EffectiveCost (amortized incl. commitments), ListCost (public price),
ContractedCost (negotiated) — so the agent can reason about commitment
savings (ListCost − EffectiveCost), not just one blended number.

All read-only / idempotent → no approval gate needed.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import pandas as pd

# Optional agent_framework import so these stay unit-testable without the full
# framework (mirrors session_search_tool). @tool becomes a passthrough then.
try:
    from agent_framework import tool  # type: ignore
except ImportError:  # pragma: no cover
    def tool(*dargs, **dkwargs):  # type: ignore
        if dargs and callable(dargs[0]) and not dkwargs:
            return dargs[0]
        def _wrap(fn):
            return fn
        return _wrap

from services.cost_store import get_cost_store

logger = logging.getLogger(__name__)

_DEMO_DATASET_ID = "demo-focus-1.2"


def _demo_dataset(
    dataset_id: str | None = None,
) -> tuple[pd.DataFrame, dict[str, Any]] | None:
    """Return the deterministic demo frame and its canonical metrics, if enabled."""
    from services.cost_data_source import get_cost_data_source

    source = get_cost_data_source()
    if not source.is_demo:
        return None
    if dataset_id is not None and dataset_id.strip() != _DEMO_DATASET_ID:
        return None

    from services.metrics import compute_focus_metrics

    frame = source.load_focus_dataframe()
    return frame, compute_focus_metrics(frame)


def _demo_manifest(frame: pd.DataFrame) -> dict[str, Any]:
    starts = frame.get("ChargePeriodStart")
    as_of = ""
    if starts is not None:
        parsed = pd.to_datetime(starts, errors="coerce", utc=True).dropna()
        if not parsed.empty:
            as_of = parsed.max().isoformat()
    return {
        "datasetId": _DEMO_DATASET_ID,
        "name": "Synthetic FOCUS 1.2 demo",
        "rows_ingested": len(frame),
        "focus_version": "1.2",
        "created_at": as_of,
    }


def _demo_provenance(
    result: dict[str, Any],
    frame: pd.DataFrame,
    operation: str,
) -> dict[str, Any]:
    from services.provenance import with_provenance

    periods = pd.to_datetime(frame.get("ChargePeriodStart"), errors="coerce", utc=True).dropna()
    window = (
        f"{periods.min().isoformat()} to {periods.max().isoformat()}"
        if not periods.empty
        else None
    )
    currencies = frame["BillingCurrency"].dropna() if "BillingCurrency" in frame else []
    return with_provenance(
        result,
        source="demo-focus",
        scope=_DEMO_DATASET_ID,
        window=window,
        currency=str(currencies.iloc[0]) if len(currencies) else None,
        as_of=periods.max().isoformat() if not periods.empty else None,
        query=operation,
        row_count=len(frame),
        cost_metric="EffectiveCost",
    )


def _store_provenance(
    result: dict[str, Any],
    store: Any,
    dataset_id: str,
    operation: str,
) -> dict[str, Any]:
    from services.provenance import with_provenance

    manifest = next(
        (
            item for item in store.list_datasets()
            if item.get("datasetId") == dataset_id
        ),
        {},
    )
    sample = store.query_items(dataset_id, limit=1)
    trend = result.get("daily_trend") or []
    window = None
    as_of = None
    if trend:
        first = trend[0].get("date")
        last = trend[-1].get("date")
        window = f"{first} to {last}" if first and last else None
        as_of = last
    elif sample:
        as_of = sample[0].get("ChargePeriodStart")
        window = as_of
    return with_provenance(
        result,
        source="focus-upload",
        scope=dataset_id,
        window=window,
        currency=sample[0].get("BillingCurrency") if sample else None,
        as_of=as_of,
        query=operation,
        row_count=manifest.get("rows_ingested"),
        cost_metric="EffectiveCost",
    )


@tool(
    description=(
        "List the FOCUS cost & usage datasets the user has uploaded (offline "
        "cost snapshots). Use this FIRST when the user asks to analyze their "
        "uploaded cost data, then pass a datasetId to summarize_cost_dataset. "
        "Returns each dataset's id, name, row count, and FOCUS version."
    )
)
def list_cost_datasets() -> dict[str, Any]:
    """Return uploaded FOCUS cost datasets (manifests).

    Returns:
        {"count": N, "datasets": [{datasetId, name, rows_ingested, focus_version, created_at}, ...],
         "note": "..."}  — note explains if persistence is disabled / nothing uploaded.
    """
    demo = _demo_dataset()
    if demo is not None:
        frame, _ = demo
        dataset = _demo_manifest(frame)
        return {
            "count": 1,
            "datasets": [dataset],
            "note": "",
        }

    store = get_cost_store()
    if not getattr(store, "enabled", False):
        return {
            "count": 0,
            "datasets": [],
            "note": "No durable cost store configured (COST_BACKEND=cosmos). "
                    "Ask the user to upload a FOCUS file in the Cost panel.",
        }
    datasets = store.list_datasets()
    slim = [
        {
            "datasetId": d.get("datasetId"),
            "name": d.get("name"),
            "rows_ingested": d.get("rows_ingested"),
            "focus_version": d.get("focus_version"),
            "created_at": d.get("created_at"),
        }
        for d in datasets
    ]
    return {
        "count": len(slim),
        "datasets": slim,
        "note": "Empty — ask the user to upload a FOCUS export." if not slim else "",
    }


@tool(
    description=(
        "Summarize an uploaded FOCUS cost dataset: total spend across the four "
        "FOCUS cost metrics (BilledCost/EffectiveCost/ListCost/ContractedCost) "
        "and a breakdown by service category, plus estimated savings vs list "
        "price. Use after list_cost_datasets to analyze a specific upload. "
        "Quote the headline numbers and the top cost-driving categories."
    )
)
def summarize_cost_dataset(dataset_id: str) -> dict[str, Any]:
    """Aggregate one uploaded FOCUS dataset's spend.

    Args:
        dataset_id: The datasetId from list_cost_datasets.

    Returns:
        {datasetId, total_effective_cost, total_billed_cost, total_list_cost,
         estimated_savings_vs_list, by_service_category: [{category, effective, billed, list, items}]}
        or {"error": "..."} if not found / store disabled.
    """
    from services.cost_data_source import demo_mode_enabled

    if demo_mode_enabled() and dataset_id.strip() != _DEMO_DATASET_ID:
        return {"error": f"Demo dataset '{dataset_id}' not found."}
    demo = _demo_dataset(dataset_id)
    if demo is not None:
        frame, metrics = demo
        totals = metrics["totals_by_metric"]
        list_cost = totals.get("ListCost")
        effective_cost = totals.get("EffectiveCost")
        result = {
            "datasetId": _DEMO_DATASET_ID,
            "total_effective_cost": effective_cost,
            "total_billed_cost": totals.get("BilledCost"),
            "total_list_cost": list_cost,
            "total_contracted_cost": totals.get("ContractedCost"),
            "estimated_savings_vs_list": (
                list_cost - effective_cost
                if list_cost is not None and effective_cost is not None
                else None
            ),
            "by_service_category": metrics.get("by_service_category", []),
            "daily_trend": metrics.get("daily_trend", []),
            "kpis": metrics["kpis"],
            "totals_by_metric": totals,
            "metrics": metrics,
        }
        return _demo_provenance(result, frame, "summarize-cost-dataset")

    store = get_cost_store()
    if not getattr(store, "enabled", False):
        return {"error": "No durable cost store configured (COST_BACKEND=cosmos)."}
    if not dataset_id or not dataset_id.strip():
        return {"error": "dataset_id is required — call list_cost_datasets first."}
    summary = store.get_summary(dataset_id.strip())
    if not summary:
        return {"error": f"Dataset '{dataset_id}' not found or empty."}
    return _store_provenance(summary, store, dataset_id.strip(), "summarize-cost-dataset")


@tool(
    description=(
        "Fetch a sample of raw FOCUS cost rows from an uploaded dataset for "
        "drill-down (e.g. inspecting specific resources, tags, or SKUs). Use "
        "after summarize_cost_dataset when the user wants line-item detail. "
        "Returns up to `limit` rows (default 50, max 200)."
    )
)
def query_cost_items(dataset_id: str, limit: int = 50) -> dict[str, Any]:
    """Return sample FOCUS cost-item rows for one dataset.

    Args:
        dataset_id: The datasetId from list_cost_datasets.
        limit: Max rows to return (1-200). Default 50.

    Returns:
        {"dataset_id": ..., "count": N, "items": [ {FOCUS row}, ... ]}
        or {"error": "..."} if not found / store disabled.
    """
    from services.cost_data_source import demo_mode_enabled

    if demo_mode_enabled() and dataset_id.strip() != _DEMO_DATASET_ID:
        return {"error": f"Demo dataset '{dataset_id}' not found."}
    demo = _demo_dataset(dataset_id)
    if demo is not None:
        frame, _ = demo
        capped = max(1, min(int(limit) if isinstance(limit, (int, float, str)) and str(limit).isdigit() else 50, 200))
        items = json.loads(frame.head(capped).to_json(orient="records", date_format="iso"))
        result = {"dataset_id": _DEMO_DATASET_ID, "count": len(items), "items": items}
        return _demo_provenance(result, frame, f"query-cost-items:{capped}")

    store = get_cost_store()
    if not getattr(store, "enabled", False):
        return {"error": "No durable cost store configured (COST_BACKEND=cosmos)."}
    if not dataset_id or not dataset_id.strip():
        return {"error": "dataset_id is required — call list_cost_datasets first."}
    capped = max(1, min(int(limit) if isinstance(limit, (int, float, str)) and str(limit).isdigit() else 50, 200))
    items = store.query_items(dataset_id.strip(), limit=capped)
    result = {"dataset_id": dataset_id, "count": len(items), "items": items}
    return _store_provenance(result, store, dataset_id.strip(), f"query-cost-items:{capped}")


@tool(
    description=(
        "Compute FinOps KPIs for an uploaded FOCUS cost dataset — Effective "
        "Savings Rate, commitment coverage, untagged cost %, amortization "
        "delta, daily burn rate, and more. Each KPI has a red/yellow/green "
        "status, the FinOps-Foundation formula, and a reference URL. Use after "
        "list_cost_datasets to assess cost-management health. Interpret the "
        "numbers and prioritize fixes (e.g. low ESR → add commitment coverage); "
        "do NOT recompute them yourself. Also lists KPIs that need extra data "
        "(budget, tagging policy, business telemetry) so you can tell the user "
        "what's missing."
    )
)
def analyze_cost_kpis(dataset_id: str) -> dict[str, Any]:
    """Return computed FinOps KPIs + the not-yet-computable catalog for a dataset.

    Args:
        dataset_id: The datasetId from list_cost_datasets.

    Returns:
        {"dataset_id", "kpis": [ {id,name,value,display,status,formula,category,
        reference,thresholds,computable,missing_inputs,detail}, ... ],
        "needs_more_data": [ {id,name,category,missing_inputs,reference}, ... ]}
        or {"error": "..."} if not found / store disabled.
    """
    from services.cost_data_source import demo_mode_enabled

    if demo_mode_enabled() and dataset_id.strip() != _DEMO_DATASET_ID:
        return {"error": f"Demo dataset '{dataset_id}' not found."}
    demo = _demo_dataset(dataset_id)
    if demo is not None:
        frame, metrics = demo
        from services.focus_kpis import NON_COMPUTABLE_KPIS

        result = {
            "dataset_id": _DEMO_DATASET_ID,
            "kpis": metrics["kpis"],
            "needs_more_data": NON_COMPUTABLE_KPIS,
        }
        return _demo_provenance(result, frame, "analyze-cost-kpis")

    store = get_cost_store()
    if not getattr(store, "enabled", False):
        return {"error": "No durable cost store configured (COST_BACKEND=cosmos)."}
    if not dataset_id or not dataset_id.strip():
        return {"error": "dataset_id is required — call list_cost_datasets first."}
    kpis = store.get_kpis(dataset_id.strip())
    if not kpis:
        return {"error": f"Dataset '{dataset_id}' not found or has no KPI-computable data."}
    try:
        from services.focus_kpis import NON_COMPUTABLE_KPIS
        needs_more = NON_COMPUTABLE_KPIS
    except Exception:
        needs_more = []
    result = {"dataset_id": dataset_id, "kpis": kpis, "needs_more_data": needs_more}
    return _store_provenance(result, store, dataset_id.strip(), "analyze-cost-kpis")


_COMMITMENT_PRICING_MODELS = {"reservation", "savingsplan", "savings plan"}


def _cost_query(**kwargs: Any) -> tuple[dict | None, str | None]:
    try:
        from user_functions.arm_cost_tools import query_costs

        raw = query_costs(**kwargs)
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except Exception as exc:  # noqa: BLE001 - report as blocked source, never raise into the agent turn
        logger.warning("analyze_live_cost_kpis: Cost Management fetch failed: %s", exc)
        return None, type(exc).__name__
    if not isinstance(parsed, dict) or parsed.get("error"):
        detail = parsed.get("error") if isinstance(parsed, dict) else "unexpected response"
        return None, str(detail)[:200]
    return parsed, None


def _fetch_arm_daily_costs(days: int) -> tuple[Any, str | None]:
    """Read amortized daily cost by pricing model, plus the actual total, through the in-process
    Cost Management query (read-only, managed identity, no approval)."""
    amortized, error = _cost_query(days_back=days, granularity="Daily", group_by=["PricingModel"],
                                   include_amortized=True)
    if amortized is None:
        return None, error
    if not amortized.get("daily_costs"):
        return None, "no dated cost rows returned"
    by_model = (amortized.get("breakdown") or {}).get("PricingModel") or {}
    result = {
        "daily_costs": amortized["daily_costs"],
        "currency": amortized.get("currency"),
        "record_count": amortized.get("record_count"),
        "cost_metric": "AmortizedCost",
        "committed_effective": sum(float(v or 0) for k, v in by_model.items()
                                   if str(k).strip().lower() in _COMMITMENT_PRICING_MODELS) if by_model else None,
    }
    actual, _ = _cost_query(days_back=days, granularity="None", group_by=["PricingModel"])
    if actual is not None and actual.get("total_cost") is not None:
        result["total_billed"] = float(actual["total_cost"])
    return result, None


@tool(
    description=(
        "Compute FinOps KPIs from the user's LIVE Azure cost data (ARM MCP Cost Management or FinOps Hub / "
        "ADX `Costs_v1_0`) for the last N days — Effective Savings Rate, "
        "commitment coverage, untagged cost %, amortization delta, daily burn "
        "rate, and more, each with red/yellow/green status and the FinOps "
        "formula. Use for 'what are my FinOps KPIs', 'how healthy is my cloud "
        "spend', 'cost scorecard' when the user means their REAL Azure spend "
        "(not an uploaded file). Interpret and prioritize; do not recompute. "
        "For remote ARM MCP Cost Management data, pass the successful tool result as arm_cost_result; without it and without ADX, the tool reads daily cost through Cost Management itself. ESR/commitment fields may remain not-computable if ARM does not expose ListCost or commitment identifiers. Never substitute an uploaded FOCUS file for live Azure spend."
    )
)
def analyze_live_cost_kpis(days_back: int = 30, arm_cost_result: Any = None) -> dict[str, Any]:
    """Return FinOps KPIs computed from live FinOps Hub (ADX) data.

    Args:
        days_back: Days of charge history to include (default 30, max 365).

    Returns:
        {"days_back", "source": "finops-hub-adx", "kpis": [...],
        "needs_more_data": [...]} or {"error": "..."} when ADX isn't
        configured or returns no data.
    """
    from services.live_cost_kpis import get_live_kpi_context, live_kpis_available

    days = max(1, min(int(days_back) if isinstance(days_back, (int, float, str)) and str(days_back).isdigit() else 30, 365))
    if arm_cost_result is None and not live_kpis_available():
        arm_cost_result, fetch_error = _fetch_arm_daily_costs(days)
        if arm_cost_result is None:
            return {
                "error": "No live KPI source is available: ADX is not configured and the Cost Management "
                         f"query failed ({fetch_error}). Do not substitute uploaded FOCUS data; it answers a different source.",
            }
    context = get_live_kpi_context(days, arm_cost_result=arm_cost_result)
    kpis = context.get("kpis", [])
    if not kpis:
        return {"error": f"No live cost data returned for the last {days} day(s)."}
    try:
        from services.focus_kpis import NON_COMPUTABLE_KPIS
        needs_more = NON_COMPUTABLE_KPIS
    except Exception:
        needs_more = []
    result = {
        "days_back": days,
        "source": context.get("source", "finops-hub-adx"),
        "kpis": kpis,
        "needs_more_data": needs_more,
    }
    from services.provenance import with_provenance

    window_start = context.get("window_start")
    window_end = context.get("window_end")
    return with_provenance(
        result,
        source=context.get("source", "finops-hub-adx"),
        scope=context.get("scope"),
        window=f"{window_start} to {window_end}" if window_start and window_end else None,
        currency=context.get("currency"),
        as_of=window_end,
        query=f"FinOps KPIs for last {days} days",
        row_count=context.get("row_count"),
        cost_metric="EffectiveCost",
    )


__all__ = [
    "list_cost_datasets",
    "summarize_cost_dataset",
    "query_cost_items",
    "analyze_cost_kpis",
    "analyze_live_cost_kpis",
]
