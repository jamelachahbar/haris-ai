"""Tier 2 context from Haris' own read-only Azure access.

For the resources a workflow is about to price, ``AzureContextProvider``:

1. limits itself to the repository's scope (``PREFLIGHT_SUBSCRIPTIONS``, narrowed by
   ``PREFLIGHT_REPO_SCOPES``; see ``azure_http.scope_for_repo``),
2. finds the deployed resources with one Azure Resource Graph query, by ARM type and name
   (case-insensitive). A name that matches nothing, or more than one resource, is a note,
3. measures the last 30 days of usage with one small reader per ARM type (``READERS``),
   returning exactly the ``usage:`` fields the Preflight pricers read, keyed by the resource
   name (or its module when the name is unknown),
4. reads the policy's budget live with the Consumption Budgets API.

Every call is a read. Every failure becomes a note and the rest is still returned. Hard caps:
``MAX_RESOURCES`` resources and ``DEADLINE_SECONDS`` overall, with at most ``MAX_WORKERS``
calls in flight.

Readers (30-day window ending at the current hour):

- Log Analytics workspace: ``Usage | where IsBillable`` billable GB / 30 -> ``ingestion_gb_per_day``
- Container App: Monitor ``Replicas`` (hourly maximum) -> ``active_ratio`` = share of hours with
  at least one replica. An hour with any replica counts as fully active, so this over-states
  the billed active time a little: a conservative (higher-cost) approximation
- Container Apps Job: the job's executions -> ``runs_per_month`` and mean ``duration_minutes``
- Foundry / Azure OpenAI deployment (``account/deployment``): ``ProcessedPromptTokens`` and
  ``GeneratedTokens`` filtered by ``ModelDeploymentName``, daily average ->
  ``input_tokens_per_day`` / ``output_tokens_per_day``
- Key Vault: ``ServiceApiHit`` 30-day total -> ``operations_per_month``
- Storage account: latest ``UsedCapacity`` -> ``capacity_gb``
- Azure Firewall ``DataProcessed`` / NAT gateway ``ByteCount``: 30-day total -> ``data_processed_gb``
- Front Door (``microsoft.cdn/profiles``): ``RequestCount`` and ``ResponseSize`` 30-day totals ->
  ``requests_per_month`` / ``egress_gb``

Byte counts are converted with 1 GB = 1024^3 bytes. Log Analytics ``Quantity`` is in MB and is
divided by 1000, as the Usage table documents.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

from .azure_http import (
    _SAFE_NAME,
    ARM,
    LOG_ANALYTICS,
    AzureHttp,
    Scope,
    Wanted,
    describe_error,
    get_azure_http,
    parse_scope_path,
    resolve,
    scope_for_repo,
    scope_path,
    wanted_from,
)
from .oidc import WorkflowIdentity

logger = logging.getLogger(__name__)

MAX_RESOURCES = 100
DEADLINE_SECONDS = 20.0
MAX_WORKERS = 8
WINDOW_DAYS = 30
METRICS_API = "2023-10-01"
BUDGETS_API = "2023-05-01"
JOBS_API = "2024-03-01"
GB = 1024 ** 3

LA_QUERY = "Usage | where TimeGenerated > ago(30d) | where IsBillable == true | summarize GB=sum(Quantity)/1000"


class Window:
    def __init__(self, end: datetime, days: int = WINDOW_DAYS) -> None:
        self.end = end.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
        self.start = self.end - timedelta(days=days)
        self.days = days

    @property
    def hours(self) -> int:
        return self.days * 24

    def timespan(self) -> str:
        fmt = "%Y-%m-%dT%H:%M:%SZ"
        return f"{self.start.strftime(fmt)}/{self.end.strftime(fmt)}"


class NoDataError(Exception):
    """The source answered but has nothing for this resource; reported as a note."""


# ── Monitor metrics ──────────────────────────────────────────────────────

def metric_points(http: AzureHttp, resource_id: str, metric: str, aggregation: str, interval: str, window: Window,
                  *, dimension_filter: str | None = None, timeout: float = 10.0) -> list[float | None]:
    """Data points of one metric, summed across time series; ``None`` where Monitor has no value."""
    url = (f"{ARM}{resource_id}/providers/Microsoft.Insights/metrics?api-version={METRICS_API}"
           f"&metricnames={quote(metric)}&timespan={quote(window.timespan(), safe='/:')}"
           f"&interval={interval}&aggregation={aggregation}")
    if dimension_filter:
        url += f"&$filter={quote(dimension_filter)}"
    data = http.request("GET", url, timeout=timeout)
    field = aggregation.lower()
    series_list = [ts for value in data.get("value") or [] for ts in value.get("timeseries") or []]
    if not series_list:
        raise NoDataError(f"no {metric} data")
    by_stamp: dict[str, float | None] = {}
    for series in series_list:
        for point in series.get("data") or []:
            stamp, value = str(point.get("timeStamp", "")), point.get(field)
            if value is None:
                by_stamp.setdefault(stamp, None)
            else:
                by_stamp[stamp] = (by_stamp.get(stamp) or 0.0) + float(value)
    return [by_stamp[k] for k in sorted(by_stamp)]


def _total(points: list[float | None]) -> float:
    return sum(p for p in points if p is not None)


# ── Readers: one per ARM type ────────────────────────────────────────────

Reader = Callable[[AzureHttp, dict[str, Any], Wanted, Window, float], dict[str, float]]


def read_log_analytics(http, row, wanted, window, timeout):
    customer_id = str(row.get("customerId") or "")
    if not customer_id:
        raise NoDataError("the workspace has no customerId in Resource Graph")
    data = http.request("POST", f"{LOG_ANALYTICS}/v1/workspaces/{customer_id}/query",
                        json={"query": LA_QUERY, "timespan": f"P{window.days}D"}, audience=LOG_ANALYTICS,
                        timeout=timeout)
    tables = data.get("tables") or []
    rows = tables[0].get("rows") if tables else None
    gb = float(rows[0][0] or 0) if rows and rows[0] else 0.0
    return {"ingestion_gb_per_day": round(gb / window.days, 3)}


def read_container_app(http, row, wanted, window, timeout):
    points = metric_points(http, row["id"], "Replicas", "Maximum", "PT1H", window, timeout=timeout)
    active = sum(1 for p in points if p and p > 0)
    return {"active_ratio": round(min(1.0, active / window.hours), 3)}


def read_container_app_job(http, row, wanted, window, timeout):
    url = f"{ARM}{row['id']}/executions?api-version={JOBS_API}"
    runs, minutes = 0, []
    for _ in range(5):
        data = http.request("GET", url, timeout=timeout)
        for execution in data.get("value") or []:
            props = execution.get("properties") or execution
            start = _parse_time(props.get("startTime"))
            if start is None or start < window.start:
                continue
            runs += 1
            end = _parse_time(props.get("endTime"))
            if end and end > start:
                minutes.append((end - start).total_seconds() / 60)
        url = data.get("nextLink")
        if not url:
            break
    out = {"runs_per_month": float(runs)}
    if minutes:
        out["duration_minutes"] = round(sum(minutes) / len(minutes), 2)
    return out


def read_foundry_deployment(http, row, wanted, window, timeout):
    flt = f"ModelDeploymentName eq '{wanted.child}'"
    prompt = metric_points(http, row["id"], "ProcessedPromptTokens", "Total", "P1D", window,
                           dimension_filter=flt, timeout=timeout)
    generated = metric_points(http, row["id"], "GeneratedTokens", "Total", "P1D", window,
                              dimension_filter=flt, timeout=timeout)
    return {"input_tokens_per_day": round(_total(prompt) / window.days),
            "output_tokens_per_day": round(_total(generated) / window.days)}


def read_key_vault(http, row, wanted, window, timeout):
    points = metric_points(http, row["id"], "ServiceApiHit", "Total", "P1D", window, timeout=timeout)
    return {"operations_per_month": round(_total(points))}


def read_storage(http, row, wanted, window, timeout):
    points = metric_points(http, row["id"], "UsedCapacity", "Average", "PT1H", window, timeout=timeout)
    latest = next((p for p in reversed(points) if p is not None), None)
    if latest is None:
        raise NoDataError("no UsedCapacity data")
    return {"capacity_gb": round(latest / GB, 2)}


def _bytes_reader(metric: str) -> Reader:
    def read(http, row, wanted, window, timeout):
        points = metric_points(http, row["id"], metric, "Total", "P1D", window, timeout=timeout)
        return {"data_processed_gb": round(_total(points) / GB, 2)}

    return read


def read_front_door(http, row, wanted, window, timeout):
    requests = metric_points(http, row["id"], "RequestCount", "Total", "P1D", window, timeout=timeout)
    egress = metric_points(http, row["id"], "ResponseSize", "Total", "P1D", window, timeout=timeout)
    return {"requests_per_month": round(_total(requests)), "egress_gb": round(_total(egress) / GB, 2)}


READERS: dict[str, tuple[str, Reader]] = {
    "microsoft.operationalinsights/workspaces": ("workspace query", read_log_analytics),
    "microsoft.app/containerapps": ("Replicas metric", read_container_app),
    "microsoft.app/jobs": ("job executions", read_container_app_job),
    "microsoft.cognitiveservices/accounts/deployments": ("token metrics", read_foundry_deployment),
    "microsoft.keyvault/vaults": ("ServiceApiHit metric", read_key_vault),
    "microsoft.storage/storageaccounts": ("UsedCapacity metric", read_storage),
    "microsoft.network/azurefirewalls": ("DataProcessed metric", _bytes_reader("DataProcessed")),
    "microsoft.network/natgateways": ("ByteCount metric", _bytes_reader("ByteCount")),
    "microsoft.cdn/profiles": ("Front Door metrics", read_front_door),
}


def _parse_time(value: Any) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)


# ── Budget ───────────────────────────────────────────────────────────────

def _budget_scopes(scope: Scope, requested: str) -> list[str] | str:
    if requested:
        # Only /subscriptions/<guid>[/resourceGroups/<name>], rebuilt from the parsed parts: a path
        # such as /subscriptions/<allowed>/../<other> never reaches the URL.
        parsed = parse_scope_path(requested)
        if parsed is None:
            return f"budget: scope {requested[:200]} is not a subscription or resource group scope"
        text = scope_path(*parsed)
        if not scope.contains(text):
            return f"budget: scope {requested[:200]} is outside what Haris may read for this repository"
        return [text]
    scopes = [f"/subscriptions/{s}" for s in sorted(scope.subscriptions)]
    scopes += [f"/subscriptions/{s}/resourceGroups/{rg}" for s, rg in sorted(scope.resource_groups)]
    return scopes[:5]


def read_budget(http: AzureHttp, scope: Scope, budget: dict[str, Any], today: str,
                timeout: float) -> tuple[dict[str, Any] | None, list[str]]:
    name = str(budget.get("name") or "").strip()
    if not _SAFE_NAME.fullmatch(name):
        return None, [f"budget: {name[:100] or '(unnamed)'} is not a valid budget name"]
    scopes = _budget_scopes(scope, str(budget.get("scope") or ""))
    if isinstance(scopes, str):
        return None, [scopes]
    errors = []
    for candidate in scopes:
        url = f"{ARM}{candidate}/providers/Microsoft.Consumption/budgets/{name}?api-version={BUDGETS_API}"
        try:
            data = http.request("GET", url, timeout=timeout)
        except Exception as exc:  # noqa: BLE001 - try the next scope, report at the end
            errors.append(describe_error(exc))
            continue
        props = data.get("properties") or {}
        current, forecast = props.get("currentSpend") or {}, props.get("forecastSpend") or {}
        currency = current.get("unit") or forecast.get("unit") or budget.get("currency") or None
        return {"name": name, "scope": candidate, "amount": _num(props.get("amount")),
                "currency": str(currency).upper() if currency else None,
                "actual_monthly": _num(current.get("amount")), "forecast_monthly": _num(forecast.get("amount")),
                "time_grain": props.get("timeGrain"), "as_of": today}, []
    if not scopes:
        return None, ["budget: no scope to read it from"]
    reason = "not found" if all(e.startswith("not found") for e in errors) else ", ".join(sorted(set(errors)))
    return None, [f"budget: {name} {reason} in the scopes Haris may read"]


def _num(value: Any) -> float | None:
    try:
        return None if value is None else round(float(value), 2)
    except (TypeError, ValueError):
        return None


# ── Provider ─────────────────────────────────────────────────────────────

class _Bounded:
    """Run callables on a small pool and stop waiting at a shared deadline."""

    def __init__(self, deadline: float, workers: int = MAX_WORKERS) -> None:
        self.deadline = deadline
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="preflight-tier2")

    def remaining(self) -> float:
        return self.deadline - time.monotonic()

    def call_timeout(self) -> float:
        return max(1.0, min(10.0, self.remaining()))

    def run(self, tasks: dict[Any, Callable[[], Any]]) -> dict[Any, Any]:
        """Return label -> result or the exception; labels still running at the deadline -> TimeoutError."""
        futures = {self.pool.submit(fn): label for label, fn in tasks.items()}
        results: dict[Any, Any] = {}
        pending = set(futures)
        while pending and self.remaining() > 0:
            done, pending = wait(pending, timeout=self.remaining(), return_when=FIRST_COMPLETED)
            for future in done:
                exc = future.exception()
                results[futures[future]] = exc if exc is not None else future.result()
        for future in pending:
            future.cancel()
            results[futures[future]] = TimeoutError()
        return results

    def close(self) -> None:
        self.pool.shutdown(wait=False, cancel_futures=True)


class AzureContextProvider:
    def __init__(self, http: AzureHttp | None = None, *, now: Callable[[], datetime] | None = None,
                 deadline_seconds: float = DEADLINE_SECONDS, max_workers: int = MAX_WORKERS) -> None:
        self._http = http
        self._now = now or (lambda: datetime.now(UTC))
        self.deadline_seconds = deadline_seconds
        self.max_workers = max_workers

    @property
    def http(self) -> AzureHttp:
        return self._http or get_azure_http()

    def build(self, identity: WorkflowIdentity, request: dict[str, Any]) -> dict[str, Any]:
        notes: list[str] = []
        observed: dict[str, dict[str, float]] = {}
        scope = scope_for_repo(identity.repository)
        if scope.empty:
            why = f": {scope.note}" if scope.note else ""
            return {"observed": {}, "budget": None,
                    "notes": [f"Tier 2: no Azure scope for this repository{why} (PREFLIGHT_SUBSCRIPTIONS / "
                              "PREFLIGHT_REPO_SCOPES)"]}

        wanted: list[Wanted] = []
        seen: set[tuple[str, str]] = set()
        for resource in request.get("resources") or []:
            rtype = str(resource.get("type", "")).lower()
            if rtype not in READERS:
                continue
            key = str(resource.get("name") or resource.get("module") or "").strip()
            if not key or (rtype, key.lower()) in seen:
                continue
            seen.add((rtype, key.lower()))
            if len(wanted) >= MAX_RESOURCES:
                notes.append(f"Tier 2: only the first {MAX_RESOURCES} measurable resources were looked up")
                break
            w = wanted_from(resource, key)
            if isinstance(w, str):
                notes.append(w)
            else:
                wanted.append(w)

        http = self.http
        runner = _Bounded(time.monotonic() + self.deadline_seconds, self.max_workers)
        try:
            now = self._now()
            window = Window(now)
            first: dict[str, Callable[[], Any]] = {}
            if wanted:
                first["resolve"] = lambda: resolve(http, scope, wanted, timeout=runner.call_timeout())
            budget_request = request.get("budget") or {}
            if budget_request.get("name"):
                first["budget"] = lambda: read_budget(http, scope, budget_request, now.date().isoformat(),
                                                      runner.call_timeout())
            results = runner.run(first)

            budget = None
            if "budget" in results:
                outcome = results["budget"]
                if isinstance(outcome, BaseException):
                    notes.append(f"budget: {describe_error(outcome)}")
                else:
                    budget, budget_notes = outcome
                    notes.extend(budget_notes)

            if "resolve" in results:
                resolution = results["resolve"]
                if isinstance(resolution, BaseException):
                    notes.append(f"Resource Graph: {describe_error(resolution)}; no usage was measured")
                else:
                    notes.extend(resolution.notes)
                    tasks = {}
                    for index, row in resolution.found.items():
                        w = wanted[index]
                        _, reader = READERS[w.type]
                        tasks[index] = (lambda r=reader, row=row, w=w:
                                        r(http, row, w, window, runner.call_timeout()))
                    for index, outcome in runner.run(tasks).items():
                        w = wanted[index]
                        label = READERS[w.type][0]
                        if isinstance(outcome, NoDataError):
                            notes.append(f"{w.key}: {outcome}")
                        elif isinstance(outcome, BaseException):
                            notes.append(f"{w.key}: {label} failed: {describe_error(outcome)}")
                        elif outcome:
                            observed.setdefault(w.key, {}).update(outcome)
        finally:
            runner.close()
        return {"observed": observed, "budget": budget, "notes": notes}
