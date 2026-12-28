"""Read-only, independently recoverable weekly FinOps evidence sections."""

from __future__ import annotations

import json
import math
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from urllib.parse import quote

from services.scheduler.digest_executor import DigestStageError

_PUBLIC_REASONS = frozenset({
    "upstream_query_failed", "invalid_numeric_evidence",
    "subscription_scope_required", "currency_mismatch", "missing_sku_evidence",
    "missing_savings_evidence", "insufficient_daily_history",
    "daily_breakdown_unavailable", "action_owner_not_configured",
    "no_billable_cost_data", "current_spend_unavailable",
    "cost_query_failed", "invalid_cost_evidence", "cost_denied",
    "advisor_denied", "fixture_source_unavailable",
    "anomaly_analysis_unavailable", "savings_summary_incomplete",
})


def _checked(result):
    if not isinstance(result, dict) or result.get("error"):
        raise ValueError("upstream_query_failed")
    return result


def _number(value):
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("invalid_numeric_evidence")
    return result


def _date(value):
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=timezone.utc)


class WeeklySectionSources:
    """Adapters use existing Cost Management, Advisor/ARG and ledger services."""

    def costs(self, scope, start, end, dimensions):
        from user_functions.azure_cost_management import (
            cost_retry_sleep_budget,
            get_azure_cost_management_data,
        )

        start_date = _date(start).date().isoformat()
        end_date = _date(end).date().isoformat()
        query_end = (_date(end_date) - timedelta(days=1)).date().isoformat()
        with cost_retry_sleep_budget(10):
            return _checked(get_azure_cost_management_data(
                scope=scope, days_back=(_date(end_date) - _date(start_date)).days,
                range_start=start_date, range_end=query_end, granularity="Daily",
                group_by=dimensions, max_retries=1, include_raw_data=True,
            ))

    def savings(self, owner_id):
        from services.actions.store import get_action_store
        from services.savings_ledger import ledger_summary

        store = get_action_store()
        return ledger_summary(store, owner_id), store.list_proposals(owner_id, limit=500)

    def graph(self, scope, query):
        from user_functions.resource_graph import query_resource_graph

        parts = scope.strip("/").split("/")
        if len(parts) < 2 or parts[0].lower() != "subscriptions":
            raise ValueError("subscription_scope_required")
        # Resource Graph accepts subscriptions, not a resource-group scope.
        # Filter a group scope explicitly instead of widening authorization.
        if len(parts) >= 4 and parts[2].lower() == "resourcegroups":
            group = parts[3].replace("'", "''")
            query += f" | where resourceGroup =~ '{group}'"
        result = _checked(json.loads(query_resource_graph(query, subscriptions=[parts[1]])))
        return result.get("preview") or []

    def rightsizing(self, scope):
        return self.graph(scope, """
advisorresources
| where type =~ 'microsoft.advisor/recommendations'
| where properties.category == 'Cost'
| extend resource_id=tolower(tostring(properties.resourceMetadata.resourceId)),
         ext=properties.extendedProperties
| where resource_id contains '/providers/Microsoft.Compute/virtualMachines/'
| extend target_sku=coalesce(tostring(ext.targetSku), tostring(ext.TargetSku))
| where isnotempty(target_sku)
| project resource_id, recommended_sku=target_sku,
          current_sku=coalesce(tostring(ext.currentSku), tostring(ext.CurrentSku)),
          monthly_savings=ext.savingsAmount,
          annual_savings=coalesce(ext.annualSavingsAmount, ext.annualSavings),
          currency=tostring(ext.savingsCurrency),
          cpu_p95=ext.MaxCpuP95, memory_p95=ext.MaxMemoryP95,
          impact=tostring(properties.impact), resourceGroup
| join kind=leftouter (
    resources | where type =~ 'microsoft.compute/virtualmachines'
    | project resource_id=tolower(id), vm_name=name, location,
              inventory_sku=tostring(properties.hardwareProfile.vmSize)
) on resource_id
""")

    def utilization(self, resource_id, location, sku, start, end):
        """P95 from observed hourly samples, never inferred from VM costs."""
        import httpx
        from utils.cached_clients import get_azure_credential

        parts = resource_id.strip("/").split("/")
        if len(parts) < 8 or parts[0].lower() != "subscriptions":
            raise ValueError("invalid_vm_resource_id")
        token = get_azure_credential().get_token("https://management.azure.com/.default").token
        headers = {"Authorization": f"Bearer {token}"}
        base = "https://management.azure.com"
        with httpx.Client(timeout=30) as client:
            metrics = {}
            for metric_name in ("Percentage CPU", "Available Memory Bytes"):
                try:
                    response = client.get(
                        f"{base}{resource_id}/providers/microsoft.insights/metrics",
                        params={"api-version": "2018-01-01", "metricnames": metric_name,
                                "timespan": f"{start}/{end}", "interval": "PT1H",
                                "aggregation": "Average"},
                        headers=headers,
                    )
                    response.raise_for_status()
                    for metric in response.json().get("value", []):
                        name = (metric.get("name") or {}).get("value")
                        metrics[name] = [
                            _number(sample["average"])
                            for series in metric.get("timeseries", [])
                            for sample in series.get("data", [])
                            if sample.get("average") is not None
                        ]
                except httpx.HTTPStatusError:
                    # Guest memory collection is frequently unavailable even
                    # when platform CPU observations are readable.
                    metrics[metric_name] = []
            cpu = metrics.get("Percentage CPU") or []
            available = metrics.get("Available Memory Bytes") or []
            memory = []
            if available and location:
                sizes = client.get(
                    f"{base}/subscriptions/{parts[1]}/providers/Microsoft.Compute"
                    f"/locations/{location}/vmSizes",
                    params={"api-version": "2023-09-01"}, headers=headers,
                )
                sizes.raise_for_status()
                capacity = next(
                    (_number(size["memoryInMB"]) * 1024 * 1024
                     for size in sizes.json().get("value", []) if size["name"] == sku),
                    None,
                )
                if capacity:
                    memory = [max(0, min(100, (1 - value / capacity) * 100)) for value in available]
        return {
            "cpu_p95": _percentile95(cpu), "memory_p95": _percentile95(memory),
            "cpu_samples": len(cpu), "memory_samples": len(memory),
            "window_start": start, "window_end": end,
            "aggregation": "p95 of hourly average samples",
            "source": "Azure Monitor",
        }

    def changes(self, scope, start, end):
        return self.graph(scope, f"""
resourcechanges
| extend timestamp=todatetime(properties.changeAttributes.timestamp),
         resource_id=tostring(properties.targetResourceId),
         change_type=tostring(properties.changeType)
| where timestamp >= datetime({start}) and timestamp < datetime({end})
| project timestamp, resource_id, changeType=change_type, properties,
          resourceGroup=tostring(split(resource_id, '/')[4])
""")

    def activity(self, scope, start, end):
        import httpx
        from utils.cached_clients import get_azure_credential

        parts = scope.strip("/").split("/")
        if len(parts) < 2 or parts[0].lower() != "subscriptions":
            raise ValueError("subscription_scope_required")
        token = get_azure_credential().get_token("https://management.azure.com/.default").token
        filter_text = f"eventTimestamp ge '{start}' and eventTimestamp lt '{end}'"
        if len(parts) >= 4 and parts[2].lower() == "resourcegroups":
            filter_text += " and resourceGroupName eq '" + parts[3].replace("'", "''") + "'"
        url = (
            f"https://management.azure.com/subscriptions/{parts[1]}"
            "/providers/microsoft.insights/eventtypes/management/values"
        )
        rows = []
        with httpx.Client(timeout=30) as client:
            params = {"api-version": "2015-04-01", "$filter": filter_text}
            for _ in range(20):
                response = client.get(url, params=params, headers={"Authorization": f"Bearer {token}"})
                response.raise_for_status()
                payload = response.json()
                rows.extend({
                    "timestamp": item.get("eventTimestamp"),
                    "resource_id": item.get("resourceId"),
                    "changeType": (item.get("operationName") or {}).get("value"),
                    "status": (item.get("status") or {}).get("value"),
                    "source": "Activity Log",
                } for item in payload.get("value", []))
                url = payload.get("nextLink")
                if not url:
                    return rows
                if not url.startswith("https://management.azure.com/"):
                    raise ValueError("invalid_activity_pagination")
                params = None
        raise ValueError("activity_log_truncated")


def _rows(result):
    raw = result.get("raw_data") or {}
    raw = raw.get("properties", raw)
    columns = [column["name"] for column in raw.get("columns", [])]
    rows = [dict(zip(columns, row)) for row in raw.get("rows", [])]
    if not rows:
        raise ValueError("daily_breakdown_unavailable")
    for row in rows:
        if "PreTaxCost" in row:
            row["Cost"] = row["PreTaxCost"]
        value = row.get("UsageDate")
        if value is not None:
            text = str(int(value)) if isinstance(value, (int, float)) else str(value)
            if len(text) == 8 and text.isdigit():
                row["UsageDate"] = f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return rows


def _percentile95(values):
    if not values:
        return None
    values = sorted(values)
    index = (len(values) - 1) * .95
    lower = math.floor(index)
    upper = math.ceil(index)
    return values[lower] + (values[upper] - values[lower]) * (index - lower)


def _header(sources, run, evidence):
    window = run["evidence_window"]
    start = _date(window["start"])
    previous = sources.costs(
        run["scope"], (start - timedelta(days=7)).isoformat(),
        start.isoformat(), ["ServiceName"],
    )
    if str(previous.get("currency") or "Unknown") != evidence["currency"]:
        raise ValueError("currency_mismatch")
    baseline = _number(previous["total_cost"])
    current = _number(evidence["total_cost"])
    delta = current - baseline
    percentage = delta / baseline * 100 if baseline else None
    return {
        "current_spend": current, "previous_spend": baseline,
        "delta": round(delta, 2), "delta_percent": percentage,
        "currency": evidence["currency"],
    }, (
        f"Spend {current:,.2f} {evidence['currency']}; WoW {delta:+,.2f} "
        f"({percentage:+.1f}%)." if percentage is not None else
        f"Spend {current:,.2f} {evidence['currency']}; WoW {delta:+,.2f}; percentage unavailable:zero_baseline."
    )


def _savings(sources, run):
    from services.actions.models import payload_issue

    owner = _action_owner(run)
    summary, actions = sources.savings(owner)
    if summary.get("summary_complete") is not True:
        raise ValueError("savings_summary_incomplete")
    realized = _number(summary["realized_monthly_savings_usd"])
    superseded = {item.get("supersedes") for item in actions if item.get("supersedes")}
    eligible = [
        item for item in actions
        if item.get("status") == "proposed" and not item.get("dismissed_at")
        and item.get("id") not in superseded
        and payload_issue(item.get("type"), item.get("proposed") or {}) is None
    ]
    proposed = round(sum(
        _number((item.get("estimated_savings") or {}).get("monthly_usd", 0))
        for item in eligible
    ), 2)
    return {
        **summary, "estimated_monthly_savings_usd": proposed,
        "eligible_proposed_count": len(eligible), "action_owner_id": owner,
    }, (
        f"Savings Ledger qualified observed run-rate delta {realized:,.2f} USD/month; "
        f"eligible Action Center estimates {proposed:,.2f} USD/month "
        "(observed cost comparison, not invoice-reconciled savings or proof of causation; estimates are proposed only)."
    )


def _rightsizing(sources, run, top_n):
    from services.actions.models import payload_issue

    raw = sources.rightsizing(run["scope"])
    warnings = []
    try:
        _, actions = sources.savings(_action_owner(run))
    except Exception:
        actions = []
        warnings.append("action_links unavailable:action_store_failed")
    superseded = {item.get("supersedes") for item in actions if item.get("supersedes")}
    links = {
        str(item.get("target_resource_id", "")).lower(): (
            f"/actions?proposal={quote(str(item['id']), safe='')}"
        )
        for item in actions
        if item.get("status") in {"proposed", "approved", "verified"}
        and not item.get("dismissed_at") and item["id"] not in superseded
        and item.get("type") == "vm_resize"
        and payload_issue(item["type"], item.get("proposed") or {}) is None
    }
    recommendations = {}
    for item in raw:
        rid = str(item.get("resource_id") or "")
        current = item.get("inventory_sku") or item.get("current_sku")
        target = item.get("recommended_sku")
        if not rid or not current or not target:
            warnings.append("recommendation unavailable:missing_sku_evidence")
            continue
        currency = item.get("currency") or "Unknown"
        monthly = item.get("monthly_savings")
        if monthly is None and item.get("annual_savings") is not None:
            monthly = _number(item["annual_savings"]) / 12
        if monthly is None:
            warnings.append("recommendation unavailable:missing_savings_evidence")
            continue
        monthly = _number(monthly)
        if monthly <= 0 or current == target:
            continue
        cpu = item.get("cpu_p95")
        memory = item.get("memory_p95")
        utilization = {"source": "Azure Advisor", "cpu_p95": cpu, "memory_p95": memory}
        if (cpu is None or memory is None) and hasattr(sources, "utilization"):
            try:
                end = _date(run["evidence_window"]["end"])
                utilization = sources.utilization(
                    rid, item.get("location"), current,
                    (end - timedelta(days=30)).isoformat(), end.isoformat(),
                )
                cpu = cpu if cpu is not None else utilization.get("cpu_p95")
                memory = memory if memory is not None else utilization.get("memory_p95")
            except Exception:
                warnings.append(f"{rid.split('/')[-1]} metrics unavailable:monitor_query_failed")
        row = {
            "resource_id": rid, "name": item.get("vm_name") or rid.split("/")[-1],
            "current_sku": current, "recommended_sku": target,
            "cpu_p95": _number(cpu) if cpu is not None else None,
            "memory_p95": _number(memory) if memory is not None else None,
            "monthly_savings": round(monthly, 2), "currency": currency,
            "confidence": "medium" if cpu is not None and memory is not None else "low",
            "utilization_evidence": utilization,
            "action_link": links.get(rid.lower()),
            "source": "Azure Advisor; resource-optimization / vm-rightsizing-skaelvox fallback",
            "caveat": "Review SKU availability, uptime and ISF/RI compatibility before any action.",
        }
        prior = recommendations.get(rid.lower())
        if prior is None or row["monthly_savings"] > prior["monthly_savings"]:
            recommendations[rid.lower()] = row
    rows = sorted(recommendations.values(), key=lambda row: row["monthly_savings"], reverse=True)
    totals = {}
    for row in rows:
        totals[row["currency"]] = round(totals.get(row["currency"], 0) + row["monthly_savings"], 2)
    text = ["VM rightsizing (read-only Advisor recommendations):"]
    for row in rows[:top_n]:
        cpu = f"{row['cpu_p95']:.1f}%" if row["cpu_p95"] is not None else "unavailable:no_cpu_p95"
        memory = f"{row['memory_p95']:.1f}%" if row["memory_p95"] is not None else "unavailable:no_memory_p95"
        text.append(
            f"- {row['name']}: {row['current_sku']} -> {row['recommended_sku']}; "
            f"CPU p95 {cpu}; memory p95 {memory}; "
            f"{row['monthly_savings']:,.2f} {row['currency']}/month; "
            f"confidence {row['confidence']}; action "
            f"{'[Open existing action](' + row['action_link'] + ')' if row['action_link'] else 'unavailable:no_existing_action'}."
        )
    text.append("Total monthly savings: " + (
        "; ".join(f"{amount:,.2f} {currency}" for currency, amount in totals.items()) or "0 (no candidates)"
    ))
    text.append("Review uptime, SKU availability and ISF/RI compatibility; no actions created or executed.")
    text.extend(warnings)
    return {"recommendations": rows[:top_n], "total_count": len(rows),
            "total_monthly_savings": totals, "warnings": warnings}, "\n".join(text)


def _action_owner(run):
    # Digest artifacts are scope-owned; action/ledger records are user-owned.
    # A scheduled run needs an explicitly configured ledger partition.
    owner = run.get("action_owner_id") or os.getenv("HARIS_DIGEST_ACTION_OWNER_ID")
    if not owner:
        raise ValueError("action_owner_not_configured")
    return owner


def _anomalies(sources, run, top_n):
    from user_functions.anomaly_detection import (
        robust_analyze_timeseries_anomalies,
        robust_correlate_changes_with_anomalies,
        robust_rank_anomaly_drivers,
    )

    window = run["evidence_window"]
    end = _date(window["end"])
    start = (end - timedelta(days=45)).isoformat()
    history = sources.costs(run["scope"], start, window["end"], ["ServiceName"])
    points = sorted(history.get("daily_costs") or [], key=lambda point: str(point["date"]))
    if len(points) < 30:
        raise ValueError("insufficient_daily_history")
    analysis = _checked(robust_analyze_timeseries_anomalies(
        points, method="ensemble", generate_chart=False, max_retries=1,
    ))
    if "anomaly_indices" not in analysis:
        raise ValueError("anomaly_analysis_unavailable")
    week_start = _date(window["start"])
    indices = analysis.get("anomaly_indices") or []
    windows = [
        {"start": point["date"], "end": point["date"]}
        for index, point in enumerate(points)
        if index in indices and week_start <= _date(point["date"]) < end
    ]
    impact = []
    for item in analysis.get("cost_impact", []):
        if not item.get("start") or _date(item["start"]) >= end:
            continue
        if _date(item.get("end") or item["start"]) < week_start:
            continue
        observed = [
            point for point in points
            if max(week_start, _date(item["start"])) <= _date(point["date"])
            <= min(end - timedelta(days=1), _date(item.get("end") or item["start"]))
        ]
        scoped = {**item, "past_week_observation_days": len(observed)}
        if observed and item.get("baseline") is not None and not item.get("skipped"):
            scoped["past_week_excess_cost"] = round(
                sum(_number(point["cost"]) - _number(item["baseline"]) for point in observed), 2,
            )
        impact.append(scoped)
    warnings = []
    drivers = {}
    if windows:
        for dimension in ("ServiceName", "ResourceGroupName", "ResourceId"):
            try:
                breakdown = history if dimension == "ServiceName" else sources.costs(
                    run["scope"], start, window["end"], [dimension],
                )
                drivers[dimension] = _checked(robust_rank_anomaly_drivers(
                    _rows(breakdown), windows, group_by=dimension, top_n=top_n,
                ))
            except Exception:
                warnings.append(f"{dimension} drivers unavailable:driver_query_failed")
    changes = []
    if windows:
        change_start = (week_start - timedelta(days=1)).isoformat()
        for label, reader in (("Resource Graph", sources.changes), ("Activity Log", sources.activity)):
            try:
                changes.extend(
                    {**item, "source": label}
                    for item in reader(run["scope"], change_start, window["end"])
                )
            except Exception:
                warnings.append(f"{label} unavailable:change_query_failed")
    correlation_windows = [
        {"start": item["start"],
         "end": (_date(item["end"]) + timedelta(days=1) - timedelta(microseconds=1)).isoformat()}
        for item in windows
    ]
    correlated = _checked(robust_correlate_changes_with_anomalies(changes, correlation_windows))
    data = {"lookback_days": 45, "daily_points": len(points), "currency": history.get("currency"),
            "anomalies": windows, "cost_impact": impact, "drivers": drivers,
            "changes": correlated, "change_evidence": changes, "warnings": warnings}
    text = [f"Past-week cost anomalies: {len(windows)}; 45-day daily baseline."]
    for item in impact:
        text.append(f"- Cost impact: {json.dumps(item, default=str, sort_keys=True)}")
    for dimension, result in drivers.items():
        text.append(f"- {dimension} drivers: {json.dumps(result['windows'], default=str, sort_keys=True)}")
    if windows:
        text.append(f"- Correlated resource changes / Activity Log (not causation): {json.dumps(correlated['windows'], default=str, sort_keys=True)}")
    text.extend(warnings)
    return data, "\n".join(text)


def collect_weekly_sections(run, evidence=None, *, sources=None, cost_error=None, top_n=5):
    """Return additive detail + rendered text; raise only when every section fails."""
    sources = sources or WeeklySectionSources()
    sections = {}
    top_n = max(1, min(int(top_n), 20))

    def collect(name: str, reader: Callable):
        try:
            data, text = reader()
            sections[name] = {"status": "available", "data": data, "rendered": text}
        except Exception as exc:
            reason = exc.code if isinstance(exc, DigestStageError) else (
                str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            )
            # Avoid persisting credential-bearing Azure exception bodies.
            reason = reason if reason in _PUBLIC_REASONS else "upstream_query_failed"
            sections[name] = {"status": "unavailable", "reason": reason,
                              "rendered": f"unavailable:{reason}"}

    def cost():
        if cost_error:
            raise cost_error
        if evidence is None:
            raise ValueError("no_billable_cost_data")
        return evidence, (
            f"Azure cost was {_number(evidence['total_cost']):,.2f} "
            f"{evidence['currency']} over {evidence['days']} days."
        )

    collect("cost", cost)
    def header():
        if evidence is None:
            raise ValueError("current_spend_unavailable")
        return _header(sources, run, evidence)

    collect("header", header)
    collect("savings", lambda: _savings(sources, run))
    collect("vm_rightsizing", lambda: _rightsizing(sources, run, top_n))
    collect("cost_anomalies", lambda: _anomalies(sources, run, top_n))
    if not any(section["status"] == "available" for section in sections.values()):
        raise DigestStageError("upstream", "all_sections_unavailable",
                               "All weekly digest sections are unavailable.",
                               retryable=bool(getattr(cost_error, "retryable", False)),
                               retry_after_seconds=getattr(cost_error, "retry_after_seconds", None))
    labels = {
        "header": "Weekly Spend",
        "savings": "Savings",
        "cost": "Cost Review",
        "vm_rightsizing": "VM Rightsizing",
        "cost_anomalies": "Cost Anomalies",
    }
    rendered = "\n\n".join(
        f"## {label}\n{sections[name]['rendered']}"
        for name, label in labels.items()
    )
    return sections, rendered
