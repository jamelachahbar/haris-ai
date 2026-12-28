"""Deterministic analysis functions for proactive FinOps jobs."""

from __future__ import annotations

import logging
import math
import os
from datetime import datetime, timedelta, timezone
from typing import Any

from services.scheduler.digest_executor import DigestStageError
from services.scheduler.insights import make_insight

logger = logging.getLogger(__name__)

# In-call waits above this end the tool's retries; the durable run store then
# defers the run until the server-provided retry time instead.
_COST_CALL_SLEEP_BUDGET_SECONDS = 10.0


def _cost_data(
    days: int,
    *,
    scope: str | None = None,
    range_start: str | None = None,
    range_end: str | None = None,
) -> dict[str, Any]:
    from user_functions.azure_cost_management import (
        cost_retry_sleep_budget,
        get_azure_cost_management_data,
    )

    with cost_retry_sleep_budget(_COST_CALL_SLEEP_BUDGET_SECONDS):
        query_end = (
            (datetime.fromisoformat(range_end).date() - timedelta(days=1)).isoformat()
            if range_start and range_end
            else range_end
        )
        result = get_azure_cost_management_data(
            scope=scope or os.getenv("HARIS_COST_SCOPE") or None,
            days_back=days,
            granularity="Daily",
            group_by=["ServiceName"],
            max_retries=3,
            range_start=range_start,
            range_end=query_end,
        )
    if not isinstance(result, dict) or result.get("error"):
        retry_after = result.get("retry_after_seconds") if isinstance(result, dict) else None
        logger.error(
            "Azure Cost Management query failed code=%s retry_after=%s error=%s",
            result.get("error_code") if isinstance(result, dict) else None,
            retry_after,
            result.get("error") if isinstance(result, dict) else type(result).__name__,
        )
        raise DigestStageError(
            "upstream",
            "cost_query_failed",
            "Azure Cost Management data could not be read.",
            retryable=bool(result.get("retryable", False))
            if isinstance(result, dict)
            else False,
            retry_after_seconds=_valid_seconds(retry_after),
        )
    return result


def _valid_seconds(value: Any) -> float | None:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def _daily_anomaly_scan() -> list[dict[str, Any]]:
    from user_functions.anomaly_detection import analyze_timeseries_anomalies

    lookback = max(7, min(int(os.getenv("HARIS_ANOMALY_LOOKBACK_DAYS", "30")), 365))
    result = _cost_data(lookback)
    points = result.get("daily_costs") or []
    if not points:
        raise RuntimeError("Azure Cost Management returned no daily cost data")
    analysis = analyze_timeseries_anomalies(points, method="outlier", generate_chart=False)
    if analysis.get("error"):
        raise RuntimeError(str(analysis["error"]))
    indices = [
        index for index in analysis.get("anomaly_indices", [])
        if isinstance(index, int) and 0 <= index < len(points)
    ]
    anomalies = [
        {"date": points[index].get("date"), "cost": points[index].get("cost")}
        for index in indices
    ]
    summary = (
        f"Detected {len(anomalies)} anomalous daily cost point(s) in the last {lookback} days."
        if anomalies
        else f"No daily cost anomalies detected in the last {lookback} days."
    )
    today = datetime.now(timezone.utc).date().isoformat()
    return [
        make_insight(
            insight_id=f"daily-anomaly-scan-{today}",
            job_name="daily-anomaly-scan",
            title=f"Daily cost anomaly scan: {len(anomalies)} detected",
            summary=summary,
            details={"lookback_days": lookback, "anomalies": anomalies},
        )
    ]


def build_cost_evidence(
    job_name: str,
    days: int,
    *,
    scope: str | None = None,
    range_start: str | None = None,
    range_end: str | None = None,
    frozen_period: str | None = None,
) -> dict[str, Any] | None:
    result = _cost_data(
        days,
        scope=scope,
        range_start=range_start,
        range_end=range_end,
    )
    row_count = int(result.get("record_count") or 0)
    if row_count == 0:
        return None
    breakdown = (result.get("breakdown") or {}).get("ServiceName", {})
    top_services = sorted(
        (
            {"service": str(name), "cost": float(value)}
            for name, value in breakdown.items()
            if isinstance(value, (int, float))
        ),
        key=lambda row: row["cost"],
        reverse=True,
    )[:10]
    total = float(result.get("total_cost") or 0.0)
    currency = str(result.get("currency") or "Unknown")
    cost_period = result.get("period") or {}
    end_date = (
        datetime.fromisoformat(range_end).date()
        if range_end
        else datetime.now(timezone.utc).date()
    )
    if job_name == "weekly-digest":
        period_key = frozen_period
        if not period_key:
            calendar = end_date.isocalendar()
            period_key = f"{calendar.year}-W{calendar.week:02d}"
        period = f"week ending {end_date.isoformat()}"
        insight_id = f"{job_name}-{period_key}"
    else:
        period_key = frozen_period or f"{end_date.year:04d}-{end_date.month:02d}"
        period = period_key
        insight_id = f"{job_name}-{period_key}"
    return {
        "insight_id": insight_id,
        "job_name": job_name,
        "period": period,
        "days": days,
        "total_cost": total,
        "currency": currency,
        "row_count": row_count,
        "top_services": top_services,
        "source_period": {
            "start": cost_period.get("start"),
            "end": cost_period.get("end"),
        },
    }


def build_digest_insight(
    *,
    evidence: dict[str, Any],
    title: str,
    summary: str,
    observations: list[str],
    evidence_refs: list[str],
    executor: str,
    owner_id: str,
    correlation_id: str,
    sections: dict[str, Any] | None = None,
    rendered_sections: str | None = None,
) -> dict[str, Any]:
    top_services = evidence.get("top_services") or []
    deterministic_observations: list[str] = []
    if top_services:
        top = top_services[0]
        deterministic_observations.append(
            "Highest-cost service in supplied evidence: "
            f"{top['service']} ({float(top['cost']):,.2f} {evidence['currency']})."
        )
    cost_summary = (
        "Authoritative cost evidence reports "
        f"{float(evidence['total_cost']):,.2f} {evidence['currency']} across "
        f"{int(evidence['row_count'])} billing records for {int(evidence['days'])} days. "
        if evidence.get("total_cost") is not None else "Cost evidence unavailable. "
    )
    return make_insight(
        insight_id=evidence["insight_id"],
        job_name=evidence["job_name"],
        title=f"{title}: {evidence['period']}",
        summary=cost_summary + summary + (
            f"\n\n{rendered_sections}" if rendered_sections else ""
        ),
        owner_id=owner_id,
        details={
            **{key: value for key, value in evidence.items() if key != "insight_id"},
            "analysis": {
                "executor": executor,
                "observations": deterministic_observations + observations,
                "evidence_refs": evidence_refs,
                "numeric_source": (
                    "deterministic_cost_evidence" if evidence.get("total_cost") is not None
                    else "deterministic_section_evidence"
                ),
            },
            "correlation_id": correlation_id,
            **({"sections": sections, "rendered_sections": rendered_sections}
               if sections is not None else {}),
        },
    )


def _cost_digest(job_name: str, days: int, label: str) -> list[dict[str, Any]]:
    evidence = build_cost_evidence(job_name, days)
    if evidence is None:
        return []
    currency = evidence["currency"]
    return [
        make_insight(
            insight_id=evidence["insight_id"],
            job_name=job_name,
            title=f"{label}: {evidence['period']}",
            summary=(
                f"Azure cost was {evidence['total_cost']:,.2f} {currency} "
                f"over {days} days."
            ),
            details={key: value for key, value in evidence.items() if key != "insight_id"},
        )
    ]


def run_daily_anomaly_scan() -> list[dict[str, Any]]:
    return _daily_anomaly_scan()


def run_weekly_digest() -> list[dict[str, Any]]:
    return _cost_digest("weekly-digest", 7, "Weekly FinOps digest")


def run_monthly_close_pack() -> list[dict[str, Any]]:
    return _cost_digest("monthly-close-pack", 30, "Monthly close pack")
