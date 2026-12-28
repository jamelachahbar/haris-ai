"""Read-only independent producers and evidence-only digest composition."""

from __future__ import annotations

import copy
import hashlib
import math
import os
import logging
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from services.scheduler.digest_executor import DigestStageError
from services.scheduler.digest_sections import (
    _PUBLIC_REASONS,
    WeeklySectionSources,
    _anomalies,
    _date,
    _header,
    _rows,
    _savings,
)
from services.scheduler.evidence_store import encode, get_evidence_store
from services.scheduler.run_store import new_run, scope_owner_id

PRODUCERS = ("daily-cost-collection", "daily-anomaly-scan", "weekly-vm-rightsizing")
INDEPENDENT_VERSION = "independent-v1"
logger = logging.getLogger(__name__)


def enabled():
    return os.getenv("HARIS_INDEPENDENT_FINOPS_ENABLED", "false").strip().lower() in {
        "true", "1", "yes", "on",
    }


def setting(name, default, minimum=1, maximum=86400):
    try:
        value = float(os.getenv(name, str(default)))
    except ValueError:
        raise ValueError(f"{name} must be numeric") from None
    if not math.isfinite(value) or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def validate_config():
    setting("HARIS_FINOPS_INPUT_MAX_AGE_HOURS", 36, maximum=168)
    setting("HARIS_FINOPS_RIGHTSIZING_MAX_AGE_HOURS", 192, maximum=720)
    setting("HARIS_FINOPS_JOB_TIMEOUT_SECONDS", 600)
    setting("HARIS_FINOPS_REFRESH_TIMEOUT_SECONDS", 900)


def public_failure(exc):
    if isinstance(exc, ValueError) and str(exc) in _PUBLIC_REASONS | {"evidence_size_limit", "invalid_cost_window"}:
        return DigestStageError("upstream", str(exc), "Read-only evidence is incomplete or invalid.")
    response = getattr(exc, "response", None)
    status = getattr(exc, "status_code", None) or getattr(response, "status_code", None)
    headers = getattr(response, "headers", {}) or {}
    from services.scheduler.jobs import _valid_seconds
    wait = _valid_seconds(headers.get("Retry-After") or headers.get("retry-after"))
    transient = status in {408, 429, 500, 502, 503, 504} or isinstance(exc, (TimeoutError, ConnectionError))
    return DigestStageError("upstream", "evidence_read_failed", "Read-only evidence source could not be collected.",
                            retryable=transient, retry_after_seconds=wait)


def record_attempt(run, outcome):
    events = run.setdefault("attempt_history", [])
    events.append({"attempt": run["attempt"], "correlation_id": run["correlation_id"],
                   "at": _now().isoformat(), "outcome": outcome, "stage": run["stage"],
                   "error": run.get("error"), "result": run.get("result") if outcome == "completed" else None})
    del events[:-25]


def _now():
    return datetime.now(timezone.utc)


def _age(stamp):
    if not stamp:
        return None
    try:
        parsed = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return None
        delta = (_now() - parsed.astimezone(timezone.utc)).total_seconds()
        return max(0, delta) if delta >= -300 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _identity(run):
    return scope_owner_id(run["tenant_id"], run["scope"])


def _valid_data(name, data):
    required = {
        "daily-cost-collection": {"scope", "window", "rows", "currency"},
        "daily-anomaly-scan": {"window", "cost_run_id", "rendered", "anomalies", "daily_points"},
        "weekly-vm-rightsizing": {"recommendations", "total_count", "total_monthly_savings", "warnings"},
    }
    if not isinstance(data, dict) or not required[name].issubset(data):
        return False
    if name == "weekly-vm-rightsizing":
        return isinstance(data["recommendations"], list) and all(
            isinstance(row, dict) and {"name", "current_sku", "recommended_sku", "monthly_savings", "currency", "cpu_p95", "memory_p95"}.issubset(row)
            for row in data["recommendations"]
        )
    if not isinstance(data["window"], dict) or not {"start", "end", "days"}.issubset(data["window"]):
        return False
    return isinstance(data["rows"], list) if name == "daily-cost-collection" else isinstance(data["rendered"], str)


def input_section(run, name, run_store, evidence_store=None, *, reference=None):
    """Never label prior success as current success after a failed/queued attempt."""
    owner = _identity(run)
    history = run_store.history(owner, name)
    current = run_store.get(reference, owner) if reference else (history[0] if history else None)
    superseded = bool(reference and current and history and history[0]["run_id"] != current["run_id"]
                      and history[0]["created_at"] > current["created_at"])
    if superseded:
        current = history[0]
    successes = [row for row in history if row["status"] == "completed" and (row.get("result") or {}).get("evidence_id")]
    prior = successes[0] if successes else None
    provenance = {
        "job_name": name, "scope": run["scope"], "tenant_id": run["tenant_id"],
        "selected_input_run_id": reference,
        "current_run_id": current.get("run_id") if current else None,
        "current_status": current.get("status") if current else "missing",
        "current_attempt": current.get("attempt") if current else None,
        "current_failure": current.get("error") if current else None,
        "current_updated_at": current.get("updated_at") if current else None,
        "next_attempt_at": current.get("available_at") if current and current["status"] == "queued" else None,
        "prior_success_at": (prior.get("result") or {}).get("collected_at") if prior else None,
        "prior_success_age_seconds": _age((prior.get("result") or {}).get("collected_at")) if prior else None,
        "prior_success_run_id": prior.get("run_id") if prior else None,
        "collected_at": None, "age_seconds": None,
    }
    reason = "input_unavailable"
    data = None
    if current and current["status"] == "completed" and not superseded:
        result = current.get("result") or {}
        stamp = result.get("collected_at")
        provenance.update(collected_at=stamp, age_seconds=_age(stamp),
                          source_window=result.get("source_window"), evidence_id=result.get("evidence_id"))
        hours = setting("HARIS_FINOPS_RIGHTSIZING_MAX_AGE_HOURS", 192, maximum=720) if name == "weekly-vm-rightsizing" else setting("HARIS_FINOPS_INPUT_MAX_AGE_HOURS", 36, maximum=168)
        if stamp and provenance["age_seconds"] is not None and provenance["age_seconds"] <= hours * 3600:
            try:
                document = (evidence_store or get_evidence_store(run_store)).get(result.get("evidence_id"), owner) if result.get("evidence_id") else None
            except Exception as exc:
                logger.error("FinOps evidence read failed run_id=%s source=%s error_type=%s",
                             run["run_id"], name, type(exc).__name__)
                raise DigestStageError("storage", "evidence_storage_read_failed",
                                       "Persisted evidence storage could not be read.",
                                       retryable=True) from None
            if document and document.get("tenant_id") == run["tenant_id"] and document.get("scope") == run["scope"] and document.get("job_name") == name and document.get("run_id") == current["run_id"] and document.get("collected_at") == stamp and _valid_data(name, document.get("data")):
                data = document["data"]
                reason = None
            else:
                reason = "evidence_unavailable"
        else:
            reason = "input_stale"
    if superseded:
        reason = "input_superseded"
    if data is not None and name == "daily-anomaly-scan":
        # An anomaly finding is only valid while its exact upstream dataset remains
        # successful/fresh. A subsequent collection failure must remain visible.
        source = input_section(run, "daily-cost-collection", run_store, evidence_store,
                               reference=data.get("cost_run_id") if reference else None)
        provenance["cost_input"] = source["provenance"]
        if source["status"] != "available" or source["provenance"].get("current_run_id") != data.get("cost_run_id"):
            data, reason = None, "anomaly_cost_input_not_current"
    status = "available" if data is not None else "stale" if reason == "input_stale" else "unavailable"
    text = (f"Evidence collected at {provenance['collected_at']}; age {provenance['age_seconds']} seconds; "
            f"CURRENT {provenance['current_status']} (run {provenance['current_run_id']}). "
            f"Current status timestamp {provenance['current_updated_at']}; failure code {(provenance['current_failure'] or {}).get('code')}; next attempt {provenance['next_attempt_at']}. "
            f"Prior success {provenance['prior_success_at']}; age {provenance['prior_success_age_seconds']} seconds.")
    return {"status": status, "reason": reason, "data": copy.deepcopy(data),
            "provenance": provenance, "rendered": text if data is not None else f"unavailable:{reason}. {text}"}


def _require(section):
    if section["status"] != "available":
        raise DigestStageError("upstream", section["reason"],
                               "Successful fresh collected cost evidence is required.",
                               retryable=section["provenance"]["current_status"] in {"missing", "queued", "running"})
    return section["data"]


class DatasetSources:
    """Only slice the coordinated dataset; never make additional cost calls."""
    def __init__(self, dataset, enrichment_sources=None):
        self.dataset = dataset
        self.enrichment_sources = enrichment_sources

    def costs(self, scope, start, end, dimensions):
        dataset = self.dataset
        if scope != dataset["scope"] or _date(start) < _date(dataset["window"]["start"]) or _date(end) > _date(dataset["window"]["end"]):
            raise ValueError("dataset_window_unavailable")
        selected = [row for row in dataset["rows"] if _date(start) <= _date(row["UsageDate"]) < _date(end)]
        expected_days = set()
        day = _date(start).date()
        while day < _date(end).date():
            expected_days.add(day.isoformat())
            day += timedelta(days=1)
        if {row["UsageDate"] for row in selected} != expected_days:
            raise DigestStageError("upstream", "missing_daily_cost_evidence",
                                   "Requested cost window has missing daily observations; missing days are not zero spend.")
        daily = defaultdict(float)
        breakdown = {dimension: defaultdict(float) for dimension in dimensions}
        for row in selected:
            daily[row["UsageDate"]] += row["Cost"]
            for dimension in dimensions:
                if dimension not in row:
                    raise ValueError("daily_breakdown_unavailable")
                breakdown[dimension][str(row[dimension])] += row["Cost"]

        columns = ["Cost", "UsageDate", *dimensions, "Currency"]
        total = sum(row["Cost"] for row in selected)
        values = [total, *daily.values(), *(cost for group in breakdown.values() for cost in group.values())]
        if not all(math.isfinite(value) for value in values):
            raise ValueError("invalid_numeric_evidence")
        return {"total_cost": total, "currency": dataset["currency"],
                "record_count": len(selected), "period": {"start": start, "end": end},
                "daily_costs": [{"date": date, "cost": cost} for date, cost in sorted(daily.items())],
                "breakdown": {dimension: dict(values) for dimension, values in breakdown.items()},
                "raw_data": {"columns": [{"name": name} for name in columns],
                             "rows": [[row.get(name) for name in columns] for row in selected]}}

    def changes(self, *args):
        if self.enrichment_sources is None:
            raise ValueError("collected_change_evidence_unavailable")
        return self.enrichment_sources.changes(*args)

    def activity(self, *args):
        if self.enrichment_sources is None:
            raise ValueError("collected_change_evidence_unavailable")
        return self.enrichment_sources.activity(*args)


def collect_cost_dataset(run, sources=None):
    # One grouped daily query supports all consumers, including resource drivers.
    # Use the existing bounded-retry tool context and preserve Retry-After metadata.
    from services.scheduler.jobs import _COST_CALL_SLEEP_BUDGET_SECONDS, _valid_seconds
    if sources is None:
        from user_functions.azure_cost_management import cost_retry_sleep_budget, get_azure_cost_management_data
        with cost_retry_sleep_budget(_COST_CALL_SLEEP_BUDGET_SECONDS):
            result = get_azure_cost_management_data(
                scope=run["scope"], days_back=45, granularity="Daily",
                group_by=["ServiceName", "ResourceId"],
                range_start=run["evidence_window"]["start"],
                range_end=(_date(run["evidence_window"]["end"]) - timedelta(days=1)).date().isoformat(),
                include_raw_data=True, max_retries=3,
            )
    else:
        result = sources.costs(run["scope"], run["evidence_window"]["start"], run["evidence_window"]["end"],
                               ["ServiceName", "ResourceId"])
    if not isinstance(result, dict) or result.get("error"):
        result = result if isinstance(result, dict) else {}
        raise DigestStageError("upstream", "cost_query_failed", "Azure Cost Management data could not be read.",
                               retryable=bool(result.get("retryable")),
                               retry_after_seconds=_valid_seconds(result.get("retry_after_seconds")))
    rows = _rows(result) if int(result.get("record_count") or 0) else []
    if not rows:
        raise DigestStageError("upstream", "no_billable_cost_data", "The successful cost query returned no billable daily evidence.")
    stamp = result.get("source_collected_at")
    age = _age(stamp)
    if age is None:
        raise DigestStageError("upstream", "cost_source_timestamp_unavailable",
                               "Cost retrieval timestamp is missing or invalid; query-window as_of is not retrieval freshness.")
    if age > setting("HARIS_FINOPS_INPUT_MAX_AGE_HOURS", 36, maximum=168) * 3600:
        raise DigestStageError("upstream", "cost_source_stale",
                               f"Cost source collected at {_date(stamp).isoformat()}; age {age:.0f} seconds exceeds the freshness limit.")
    currencies = {str(row.get("Currency") or result.get("currency") or "Unknown") for row in rows}
    if len(currencies) > 1:
        raise DigestStageError("upstream", "currency_mismatch", "Mixed currencies cannot be combined.")
    clean = []
    for row in rows:
        cost = float(row["Cost"])
        if not math.isfinite(cost):
            raise ValueError("invalid_numeric_evidence")
        date = _date(row["UsageDate"]).date().isoformat()
        if not run["evidence_window"]["start"] <= date < run["evidence_window"]["end"]:
            raise ValueError("invalid_cost_window")
        dimensions = {dimension: str(row[dimension]) for dimension in ("ServiceName", "ResourceGroupName", "ResourceId") if row.get(dimension) is not None}
        # Cost queries allow at most two grouping dimensions. Resource group is
        # actual ARM identity evidence, not a third Cost Management request.
        parts = dimensions.get("ResourceId", "").strip("/").split("/")
        resource_id = dimensions.get("ResourceId", "").lower()
        if run["scope"].startswith("/subscriptions/") and resource_id.startswith("/subscriptions/") and not resource_id.startswith(run["scope"] + "/"):
            raise DigestStageError("upstream", "cost_scope_mismatch", "Cost evidence contains resources outside the authorized scope.")
        if "ResourceGroupName" not in dimensions and len(parts) >= 4 and parts[2].lower() == "resourcegroups":
            dimensions["ResourceGroupName"] = parts[3]
        clean.append({"UsageDate": date, "Cost": cost, **dimensions})
    return {"scope": run["scope"], "window": run["evidence_window"], "rows": clean,
            "source_collected_at": stamp, "cache_status": result.get("cache_status", "unknown"),
            "currency": next(iter(currencies), str(result.get("currency") or "Unknown")),
            "source": "Azure Cost Management", "dimensions": ["ServiceName", "ResourceGroupName", "ResourceId"]}


def advisor_findings(run, sources=None):
    """Advisor only: no metrics, prices, cost queries, action store or SKU synthesis."""
    raw = (sources or WeeklySectionSources()).rightsizing(run["scope"])
    rows, warnings = {}, []
    for item in raw:
        rid = str(item.get("resource_id") or "").lower()
        # Explicitly defend the authorized scope, even if the adapter widens an ARG query.
        if not rid.startswith(run["scope"].lower().rstrip("/") + "/"):
            continue
        current = item.get("inventory_sku") or item.get("current_sku")
        target = item.get("recommended_sku")
        savings = item.get("monthly_savings")
        if savings is None and item.get("annual_savings") is not None:
            savings = float(item["annual_savings"]) / 12
        if not current or not target or savings is None:
            warnings.append("recommendation unavailable:missing_sku_or_savings_evidence")
            continue
        savings = float(savings)
        if not math.isfinite(savings) or savings <= 0 or current == target:
            continue
        recommendation = {"resource_id": rid, "name": item.get("vm_name") or rid.split("/")[-1],
                          "current_sku": current, "recommended_sku": target,
                          "monthly_savings": round(savings, 2), "currency": item.get("currency") or "Unknown",
                          "cpu_p95": item.get("cpu_p95"), "memory_p95": item.get("memory_p95"),
                          "confidence": "low", "source": "Azure Advisor", "action_link": None,
                          "caveat": "Read-only Advisor evidence; review uptime, SKU availability and RI compatibility."}
        if rid not in rows or rows[rid]["monthly_savings"] < savings:
            rows[rid] = recommendation
    recommendations = sorted(rows.values(), key=lambda row: row["monthly_savings"], reverse=True)
    totals = defaultdict(float)
    for row in recommendations:
        totals[row["currency"]] += row["monthly_savings"]
    return {"recommendations": recommendations[:20], "total_count": len(rows),
            "total_monthly_savings": dict(totals), "warnings": warnings,
            "source": "read-only Azure Advisor recommendations"}


def produce(run, run_store, evidence_store=None, sources=None):
    name = run["job_name"]
    if name == "daily-cost-collection":
        data = collect_cost_dataset(run, sources)
    elif name == "weekly-vm-rightsizing":
        data = advisor_findings(run, sources)
    elif name == "daily-anomaly-scan":
        section = input_section(run, "daily-cost-collection", run_store, evidence_store,
                                reference=run.get("cost_input_run_id"))
        dataset = _require(section)
        # Evaluate the last seven complete days of the actual collection window.
        analysis_run = copy.deepcopy(run)
        end = _date(dataset["window"]["end"])
        analysis_run["evidence_window"] = {"start": (end - timedelta(days=7)).date().isoformat(),
                                           "end": end.date().isoformat(), "days": 7}
        data, rendered = _anomalies(DatasetSources(dataset, sources or WeeklySectionSources()), analysis_run, 5)
        data.update(rendered=rendered, cost_run_id=section["provenance"]["current_run_id"],
                    input_provenance=section["provenance"], window=analysis_run["evidence_window"])
    else:
        raise ValueError("Unknown independent producer")
    persisted_at = _now().isoformat()
    stamp = data["source_collected_at"] if name == "daily-cost-collection" else persisted_at
    suffix = hashlib.sha256(str(run.get("lease_token") or run["attempt"]).encode()).hexdigest()[:16]
    document = {"id": f"finops-evidence-{run['run_id']}-{suffix}", "ownerId": _identity(run),
                "docType": "finops_evidence", "schema_version": 1,
                "tenant_id": run["tenant_id"], "scope": run["scope"], "job_name": name,
                "run_id": run["run_id"], "collected_at": stamp, "persisted_at": persisted_at, "data": data}
    document["id"] += "-" + hashlib.sha256(encode(document).encode()).hexdigest()[:24]
    if name != "daily-cost-collection" and len(encode(document)) > 200_000:
        raise DigestStageError("upstream", "findings_size_limit", "Findings exceeded the bounded report evidence size; no partial findings are claimed as complete.")
    store = evidence_store or get_evidence_store(run_store)
    if run.get("production_deadline") and _now() >= _date(run["production_deadline"]):
        raise DigestStageError("upstream", "job_timeout", "Evidence collection exceeded its deadline; no result was published.")
    if run.get("collection_token"):
        run_store.collection_lease(run, "check")
    store.create(document)
    return {"evidence_id": document["id"], "collected_at": stamp,
            "persisted_at": persisted_at,
            "source_window": data.get("window", run["evidence_window"]), "created_count": 0,
            "message": "Independent read-only evidence persisted; no inbox item or action created."}


def dispatch_refresh_inputs(run, run_store):
    """Scope-wide collection generations coordinate simultaneous owners' refreshes."""
    owner = _identity(run)
    history = run_store.history(owner, "daily-cost-collection")
    latest = history[0] if history else None
    if latest and latest["status"] in {"queued", "running"} and latest["evidence_window"]["end"] == run["evidence_window"]["end"]:
        cost = latest
    else:
        # Concurrent dispatches after the same previous generation collide durably.
        generation = latest["run_id"] if latest else "initial"
        candidate = new_run(tenant_id=run["tenant_id"], owner_id=owner, requested_by=run["requested_by"],
                            name="daily-cost-collection", scope=run["scope"], period=run["evidence_window"]["end"],
                            executor="deterministic", version=f"{INDEPENDENT_VERSION}:refresh:{generation}")
        end = _date(run["evidence_window"]["end"])
        candidate["evidence_window"] = {"start": (end - timedelta(days=45)).date().isoformat(),
                                        "end": end.date().isoformat(), "days": 45}
        candidate["independent_finops"] = True
        inherit_cost_backoff(candidate, history)
        cost, _ = run_store.enqueue(candidate)
    dependencies = {"daily-cost-collection": cost["run_id"]}
    for name in ("daily-anomaly-scan", "weekly-vm-rightsizing"):
        candidate = new_run(tenant_id=run["tenant_id"], owner_id=owner, requested_by=run["requested_by"],
                            name=name, scope=run["scope"], period=run["period"] if name == "weekly-vm-rightsizing" else run["evidence_window"]["end"], executor="deterministic",
                            version=f"{INDEPENDENT_VERSION}:input:{cost['run_id']}")
        candidate.update(independent_finops=True, cost_input_run_id=cost["run_id"])
        candidate["evidence_window"] = copy.deepcopy(run["evidence_window"])
        child, _ = run_store.enqueue(candidate)
        dependencies[name] = child["run_id"]
    return dependencies


def inherit_cost_backoff(candidate, history):
    waits = [row for row in history if row.get("scope_backoff_until") and _date(row["scope_backoff_until"]) > _now()]
    if waits:
        blocker = max(waits, key=lambda row: row["scope_backoff_until"])
        candidate.update(scope_backoff_until=blocker["scope_backoff_until"],
                         available_at=blocker["scope_backoff_until"],
                         blocked_by_run_id=blocker["run_id"], error=copy.deepcopy(blocker.get("error")))


def dependencies_pending(run, run_store):
    owner = _identity(run)
    return any((run_store.get(reference, owner) or {}).get("status") in {"queued", "running"}
               for reference in (run.get("input_runs") or {}).values())


def compose_cost_only(run, run_store):
    """The legacy monthly consumer also reuses the dataset when the gate is enabled."""
    section = input_section(run, "daily-cost-collection", run_store)
    evidence = {"insight_id": f"{run['job_name']}-{run['period']}", "job_name": run["job_name"],
                "period": run["period"], "days": run["evidence_window"]["days"]}
    if section["status"] == "available":
        try:
            result = DatasetSources(section["data"]).costs(run["scope"], run["evidence_window"]["start"], run["evidence_window"]["end"], ["ServiceName"])
            evidence.update(total_cost=result["total_cost"], currency=result["currency"], row_count=result["record_count"],
                            top_services=sorted(({"service": name, "cost": cost} for name, cost in result["breakdown"]["ServiceName"].items()), key=lambda row: row["cost"], reverse=True)[:10])
            section["data"] = evidence
        except Exception:
            section.update(status="unavailable", reason="dataset_window_unavailable", data=None,
                           rendered="unavailable:dataset_window_unavailable. " + section["rendered"])
    return evidence, section


def validate_composed_inputs(run, sections, run_store):
    """A source failure during model execution cannot be published as fresh."""
    refs = run.get("input_runs") or {}
    for label, name in (("cost", "daily-cost-collection"), ("cost_anomalies", "daily-anomaly-scan"),
                        ("vm_rightsizing", "weekly-vm-rightsizing")):
        original = sections[label]
        current = input_section(run, name, run_store, reference=refs.get(name))
        old = original.get("provenance") or {}
        new = current["provenance"]
        if any(old.get(key) != new.get(key) for key in ("current_run_id", "current_status", "collected_at")):
            raise DigestStageError("model", "synthesis_input_changed", "Evidence changed during synthesis; regenerate before publication.", retryable=True)
        if original["status"] == "available" and current["status"] != "available":
            raise DigestStageError("model", "synthesis_input_expired", "Evidence expired or became unavailable during synthesis; no report was published.")


def compose(run, run_store, evidence_store=None, sources=None):
    """No Azure cost/Advisor/anomaly analysis during composition; ledger remains owner-bound."""
    refs = run.get("input_runs") or {}
    sections = {}
    sections["cost"] = input_section(run, "daily-cost-collection", run_store, evidence_store,
                                     reference=refs.get("daily-cost-collection"))
    dataset = sections["cost"]["data"]
    evidence = None
    if dataset is not None:
        try:
            adapter = DatasetSources(dataset)
            window = run["evidence_window"]
            result = adapter.costs(run["scope"], window["start"], window["end"], ["ServiceName"])
            services = sorted(({"service": key, "cost": value} for key, value in result["breakdown"]["ServiceName"].items()), key=lambda row: row["cost"], reverse=True)[:10]
            evidence = {"insight_id": run.get("insight_id") or f"weekly-digest-{run['period']}",
                        "job_name": "weekly-digest", "period": run["period"], "days": 7,
                        "total_cost": result["total_cost"], "currency": result["currency"],
                        "row_count": result["record_count"], "top_services": services,
                        "source_period": {"start": window["start"], "end": window["end"]}}
            sections["cost"]["data"] = evidence
            sections["cost"]["rendered"] += f"\nAzure cost was {result['total_cost']:,.2f} {result['currency']} over 7 days."
        except Exception:
            evidence = None
            sections["cost"].update(status="unavailable", reason="dataset_window_unavailable", data=None,
                                     rendered="unavailable:dataset_window_unavailable. " + sections["cost"]["rendered"])
        if evidence is not None:
            try:
                data, text = _header(adapter, run, evidence)
                sections["header"] = {"status": "available", "data": data, "rendered": text + "\n" + sections["cost"]["rendered"], "provenance": sections["cost"]["provenance"]}
            except Exception:
                sections["header"] = {"status": "unavailable", "reason": "previous_week_unavailable", "data": None,
                                      "provenance": sections["cost"]["provenance"],
                                      "rendered": "unavailable:previous_week_unavailable. " + sections["cost"]["rendered"]}
    if "header" not in sections:
        sections["header"] = {**sections["cost"], "data": None}
    for label, name in (("cost_anomalies", "daily-anomaly-scan"), ("vm_rightsizing", "weekly-vm-rightsizing")):
        section = input_section(run, name, run_store, evidence_store, reference=refs.get(name))
        if section["status"] == "available":
            data = section["data"]
            if label == "cost_anomalies":
                if data.get("window") != run["evidence_window"]:
                    section.update(status="unavailable", reason="anomaly_window_mismatch", data=None,
                                   rendered="unavailable:anomaly_window_mismatch. " + section["rendered"])
                else:
                    section["rendered"] += "\n" + data["rendered"]
            else:
                section["rendered"] += f"\nVM rightsizing (read-only Advisor recommendations): {data['total_count']} candidates."
                for row in data["recommendations"]:
                    section["rendered"] += f"\n- {row['name']}: {row['current_sku']} -> {row['recommended_sku']}; {row['monthly_savings']} {row['currency']}/month; CPU p95 {row['cpu_p95']}; memory p95 {row['memory_p95']}; review before any action."
        sections[label] = section
    try:
        data, text = _savings(sources or WeeklySectionSources(), run)
        sections["savings"] = {"status": "available", "data": data, "rendered": text,
                               "provenance": {"collected_at": _now().isoformat(), "action_owner_id": run.get("action_owner_id") or os.getenv("HARIS_DIGEST_ACTION_OWNER_ID")}}
    except Exception:
        sections["savings"] = {"status": "unavailable", "reason": "owner_ledger_unavailable", "rendered": "unavailable:owner_ledger_unavailable"}
    labels = {"header": "Weekly Spend", "savings": "Savings", "cost": "Cost Review", "vm_rightsizing": "VM Rightsizing", "cost_anomalies": "Cost Anomalies"}
    rendered = "\n\n".join(f"## {title}\n{sections[name]['rendered']}" for name, title in labels.items())
    return evidence, sections, rendered
