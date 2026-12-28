import os
import json
import time
import random
import hashlib
import threading
import logging
import math
import contextlib
import contextvars
import copy
from typing import List, Dict, Optional, Any
from datetime import datetime, timedelta, timezone
from azure.identity import AzureCliCredential, ChainedTokenCredential, ManagedIdentityCredential
from azure.mgmt.costmanagement import CostManagementClient
from azure.mgmt.costmanagement.models import (
    QueryDefinition, 
    QueryTimePeriod, 
    QueryDataset, 
    QueryAggregation, 
    QueryGrouping,
    QueryFilter,
    QueryComparisonExpression
)
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)


# Valid Azure Cost Management scope types and their path patterns
SCOPE_PATTERNS = {
    "subscription": "/subscriptions/{id}",
    "resource_group": "/subscriptions/{subscription_id}/resourceGroups/{id}",
    "management_group": "/providers/Microsoft.Management/managementGroups/{id}",
    "billing_account": "/providers/Microsoft.Billing/billingAccounts/{id}",
    "department": "/providers/Microsoft.Billing/billingAccounts/{billing_account_id}/departments/{id}",
    "enrollment_account": "/providers/Microsoft.Billing/billingAccounts/{billing_account_id}/enrollmentAccounts/{id}",
    "billing_profile": "/providers/Microsoft.Billing/billingAccounts/{billing_account_id}/billingProfiles/{id}",
    "invoice_section": "/providers/Microsoft.Billing/billingAccounts/{billing_account_id}/billingProfiles/{billing_profile_id}/invoiceSections/{id}",
    "customer": "/providers/Microsoft.Billing/billingAccounts/{billing_account_id}/customers/{id}",
}

# Valid grouping dimensions for Cost Management queries
VALID_DIMENSIONS = [
    "ResourceType", "ResourceGroupName", "ResourceLocation", "ServiceName",
    "MeterCategory", "MeterSubCategory", "Meter", "ChargeType",
    "PublisherType", "ResourceId", "SubscriptionId", "SubscriptionName",
    "InvoiceNumber", "BillingPeriod", "ReservationId", "ReservationName",
    "PartNumber", "ServiceFamily", "Frequency", "BenefitName", "BenefitId",
    "PricingModel", "Provider",
]


# ---------------------------------------------------------------------------
# Cost Management throttling mitigations (ARM 429s)
# ---------------------------------------------------------------------------
# Microsoft.CostManagement/query has strict per-subscription rate limits, so
# bursty/repeated calls cause 429 retry storms. Mitigations:
#   1) TTL-cache identical queries so repeated asks don't re-hit the API
#   2) Enforce a global minimum interval between calls (smooths bursts)
#   3) Honor the server's Retry-After on 429, plus jitter to avoid synchronized
#      retries across concurrent callers
# Tunable via env:
# - COST_MGMT_CACHE_TTL (s, default 14400 = 4h data refresh cadence)
# - COST_MGMT_MIN_INTERVAL (s, default 1.0)
# - COST_MGMT_SAME_QUERY_COOLDOWN (s, default 86400)
# - COST_MGMT_QPU_10S_LIMIT / _60S_LIMIT / _3600S_LIMIT
_COST_CACHE: Dict[str, tuple] = {}
_COST_CACHE_LOCK = threading.Lock()
_COST_RATE_LOCK = threading.Lock()
_COST_QPU_LOCK = threading.Lock()
_cost_last_call = 0.0
_COST_QPU_EVENTS: List[tuple] = []  # (monotonic_ts, qpu_estimate)
_COST_LAST_QUERY_TS: Dict[str, float] = {}
_COST_LAST_RESULT: Dict[str, Any] = {}

# Callers with their own durable retry (scheduler jobs) set a per-call sleep
# budget: a server wait above it ends the in-call retries so the caller can
# defer via its own schedule instead of truncating the wait and retrying early.
_RETRY_SLEEP_BUDGET: contextvars.ContextVar[Optional[float]] = contextvars.ContextVar(
    "cost_retry_sleep_budget", default=None
)


@contextlib.contextmanager
def cost_retry_sleep_budget(seconds: float):
    token = _RETRY_SLEEP_BUDGET.set(max(0.0, float(seconds)))
    try:
        yield
    finally:
        _RETRY_SLEEP_BUDGET.reset(token)


def _cost_cache_ttl() -> float:
    try:
        return float(os.environ.get("COST_MGMT_CACHE_TTL", "14400"))
    except ValueError:
        return 14400.0


def _cost_min_interval() -> float:
    try:
        return float(os.environ.get("COST_MGMT_MIN_INTERVAL", "1.0"))
    except ValueError:
        return 1.0


def _same_query_cooldown() -> float:
    try:
        return float(os.environ.get("COST_MGMT_SAME_QUERY_COOLDOWN", "86400"))
    except ValueError:
        return 86400.0


def _replica_count() -> float:
    """Number of backend replicas sharing the tenant QPU budget.

    The QPU ledger is per-process, so with N replicas each must enforce only
    its 1/N share to guarantee the *tenant-wide* limit is never collectively
    breached — without any shared store, network call, or coordination.

    Defaults to 1 (no change from single-replica behavior). Set
    COST_MGMT_REPLICA_COUNT to the Container App's maxReplicas for strict
    multi-replica safety. The cache + same-query cooldown already absorb most
    load, so the mild conservatism this adds is negligible in practice.
    """
    try:
        return max(1.0, float(os.environ.get("COST_MGMT_REPLICA_COUNT", "1")))
    except ValueError:
        return 1.0


def _qpu_limit_10s() -> float:
    try:
        return float(os.environ.get("COST_MGMT_QPU_10S_LIMIT", "12")) / _replica_count()
    except ValueError:
        return 12.0 / _replica_count()


def _qpu_limit_60s() -> float:
    try:
        return float(os.environ.get("COST_MGMT_QPU_60S_LIMIT", "60")) / _replica_count()
    except ValueError:
        return 60.0 / _replica_count()


def _qpu_limit_3600s() -> float:
    try:
        return float(os.environ.get("COST_MGMT_QPU_3600S_LIMIT", "600")) / _replica_count()
    except ValueError:
        return 600.0 / _replica_count()


def _cost_cache_key(*parts) -> str:
    raw = "|".join(json.dumps(p, sort_keys=True, default=str) for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _cost_cache_get(key: str):
    with _COST_CACHE_LOCK:
        entry = _COST_CACHE.get(key)
        if not entry:
            return None
        ts, val = entry
        if (time.monotonic() - ts) > _cost_cache_ttl():
            _COST_CACHE.pop(key, None)
            return None
        return val


def _cost_cache_put(key: str, val) -> None:
    with _COST_CACHE_LOCK:
        _COST_CACHE[key] = (time.monotonic(), val)
        if len(_COST_CACHE) > 256:  # light bound
            oldest = min(_COST_CACHE.items(), key=lambda kv: kv[1][0])[0]
            _COST_CACHE.pop(oldest, None)


def _cost_throttle_gate(max_wait: Optional[float] = None) -> Optional[float]:
    """Enforce a global minimum interval; return required wait if budget is too short."""
    global _cost_last_call
    with _COST_RATE_LOCK:
        wait = _cost_min_interval() - (time.monotonic() - _cost_last_call)
        if wait > 0 and max_wait is not None and wait > max_wait:
            return wait
        if wait > 0:
            time.sleep(wait)
        _cost_last_call = time.monotonic()
    return None


def _estimate_qpu(days_back: int) -> float:
    """Estimate query cost in QPU from date range length.

    Microsoft docs indicate query cost is roughly proportional to months queried.
    We use a conservative estimate of ceil(days_back / 30), minimum 1.
    """
    safe_days = max(1, int(days_back or 1))
    return float(max(1, math.ceil(safe_days / 30)))


def _prune_qpu_events(now_ts: float) -> None:
    cutoff = now_ts - 3600.0
    while _COST_QPU_EVENTS and _COST_QPU_EVENTS[0][0] < cutoff:
        _COST_QPU_EVENTS.pop(0)


def _sum_qpu(window_seconds: float, now_ts: float) -> float:
    cutoff = now_ts - window_seconds
    return sum(q for ts, q in _COST_QPU_EVENTS if ts >= cutoff)


def _cost_qpu_gate(est_qpu: float) -> None:
    """Local QPU shaper to smooth bursts before the API enforces tenant limits."""
    while True:
        sleep_for = 0.0
        with _COST_QPU_LOCK:
            now_ts = time.monotonic()
            _prune_qpu_events(now_ts)

            used_10s = _sum_qpu(10.0, now_ts)
            used_60s = _sum_qpu(60.0, now_ts)
            used_3600s = _sum_qpu(3600.0, now_ts)

            over_10s = (used_10s + est_qpu) - _qpu_limit_10s()
            over_60s = (used_60s + est_qpu) - _qpu_limit_60s()
            over_3600s = (used_3600s + est_qpu) - _qpu_limit_3600s()

            if over_10s <= 0 and over_60s <= 0 and over_3600s <= 0:
                _COST_QPU_EVENTS.append((now_ts, est_qpu))
                return

            # Compute the soonest expiry that can clear the tightest window.
            candidates: List[float] = []
            if over_10s > 0:
                oldest_10s = next((ts for ts, _ in _COST_QPU_EVENTS if ts >= now_ts - 10.0), now_ts)
                candidates.append((oldest_10s + 10.0) - now_ts)
            if over_60s > 0:
                oldest_60s = next((ts for ts, _ in _COST_QPU_EVENTS if ts >= now_ts - 60.0), now_ts)
                candidates.append((oldest_60s + 60.0) - now_ts)
            if over_3600s > 0:
                oldest_3600s = next((ts for ts, _ in _COST_QPU_EVENTS if ts >= now_ts - 3600.0), now_ts)
                candidates.append((oldest_3600s + 3600.0) - now_ts)

            sleep_for = max(0.1, min(c for c in candidates if c > 0)) if candidates else 0.25

        logger.info("QPU guard delaying cost query by %.2fs (est_qpu=%.1f)", sleep_for, est_qpu)
        time.sleep(sleep_for)


def _extract_cost_ratelimit_headers(obj: Any) -> Dict[str, Any]:
    """Extract useful Cost Management rate-limit headers when available."""
    headers = None

    # Success path (SDK response object)
    resp = getattr(obj, "_response", None)
    if resp is not None:
        http_resp = getattr(resp, "http_response", None)
        if http_resp is not None:
            headers = getattr(http_resp, "headers", None)

    # Error path (exception.response.headers)
    if headers is None:
        resp = getattr(obj, "response", None)
        headers = getattr(resp, "headers", None) if resp is not None else None

    if not headers:
        return {}

    wanted = [
        "x-ms-ratelimit-microsoft.costmanagement-qpu-retry-after",
        "x-ms-ratelimit-microsoft.costmanagement-qpu-consumed",
        "x-ms-ratelimit-microsoft.costmanagement-qpu-remaining",
        "x-ms-ratelimit-microsoft.costmanagement-client-retry-after",
        "x-ms-ratelimit-microsoft.costmanagement-entity-retry-after",
        "retry-after",
        "Retry-After",
    ]

    out: Dict[str, Any] = {}
    for k in wanted:
        try:
            v = headers.get(k)
        except Exception:
            v = None
        if v is not None:
            out[k] = v
    return out


_RETRY_AFTER_SECONDS_HEADERS = (
    "retry-after",
    "x-ms-ratelimit-microsoft.costmanagement-qpu-retry-after",
    "x-ms-ratelimit-microsoft.costmanagement-client-retry-after",
    "x-ms-ratelimit-microsoft.costmanagement-entity-retry-after",
)


def _cost_retry_after_seconds(exc) -> Optional[float]:
    """Largest valid server-provided backoff (seconds) from a 429 response.

    Cost Management can return several independent quota headers (QPU, client,
    entity); honoring only the first one retries before the stricter quota
    resets, so take the maximum finite non-negative value. Values are never
    shortened: callers must wait at least this long or stop retrying.
    """
    resp = getattr(exc, "response", None)
    headers = getattr(resp, "headers", None) if resp is not None else None
    return _cost_retry_after_from_headers(headers)


def _cost_retry_after_from_headers(headers) -> Optional[float]:
    """Largest valid retry-after (seconds) from a header mapping, or None."""
    if not headers:
        return None
    try:
        lowered = {str(k).lower(): v for k, v in headers.items()}
    except Exception:
        return None

    def _seconds(raw, scale=1.0) -> Optional[float]:
        try:
            value = float(raw) * scale
        except (ValueError, TypeError):
            return None  # HTTP-date or garbage: ignore
        if not math.isfinite(value) or value < 0:
            return None
        return value

    candidates = [_seconds(lowered.get("x-ms-retry-after-ms"), 0.001)]
    candidates.extend(_seconds(lowered.get(name)) for name in _RETRY_AFTER_SECONDS_HEADERS)
    valid = [value for value in candidates if value is not None]
    return max(valid) if valid else None


# ---------------------------------------------------------------------------
# Process-wide, scope-aware 429 cooldown + single-flight dedup
# ---------------------------------------------------------------------------
# A 429 for one caller means every caller on the same scope is throttled too,
# so the "blocked until" deadline is shared: later callers wait (bounded) or
# fail fast instead of sending requests that only prolong the throttle window.
# Identical concurrent queries share one in-flight request.
# Tunable via env:
# - COST_MGMT_COOLDOWN_MAX_WAIT (s, default 15): longest wait on a shared cooldown
# - COST_MGMT_MAX_INLINE_WAIT (s, default 60): longest in-call sleep before a retry
# - COST_MGMT_SINGLE_FLIGHT_WAIT (s, default 240): longest wait for a duplicate query
# - COST_MGMT_UNHINTED_BACKOFF (s, default 5): first backoff for a 429 without retry-after
_COST_SCOPE_LOCK = threading.Lock()
_COST_SCOPE_BLOCKED_UNTIL: Dict[str, float] = {}  # scope key -> monotonic deadline
_COST_MAX_COOLDOWN_SECONDS = 86400.0
_COST_INFLIGHT_LOCK = threading.Lock()
_COST_INFLIGHT: Dict[str, "_CostFlight"] = {}


def _env_seconds(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        return default
    return value if math.isfinite(value) and value >= 0 else default


def _cost_cooldown_max_wait() -> float:
    return _env_seconds("COST_MGMT_COOLDOWN_MAX_WAIT", 15.0)


def _cost_inline_wait_limit() -> float:
    """Longest in-call retry sleep: env cap, tightened by a caller sleep budget."""
    limit = _env_seconds("COST_MGMT_MAX_INLINE_WAIT", 60.0)
    budget = _RETRY_SLEEP_BUDGET.get()
    return limit if budget is None else min(limit, budget)


def cost_unhinted_backoff(attempt: int) -> float:
    """Jittered backoff for a 429 without retry-after.

    The per-scope entity limit often answers 429 with no hint while hourly QPU
    quota remains; one- and two-second retries all land inside that window.
    """
    base = min(_env_seconds("COST_MGMT_UNHINTED_BACKOFF", 5.0) * 2 ** max(0, attempt - 1), 60.0)
    return base + random.uniform(0, base * 0.25)


def _cost_single_flight_wait() -> float:
    return _env_seconds("COST_MGMT_SINGLE_FLIGHT_WAIT", 240.0)


def _cost_scope_key(scope: Optional[str]) -> str:
    """Throttle bucket for a scope or ARM path: subscription or billing/provider root."""
    parts = [p for p in str(scope or "").lower().split("/") if p]
    if not parts:
        return "/"
    if parts[0] == "subscriptions":
        return "/" + "/".join(parts[:2])
    if parts[0] == "providers" and len(parts) >= 4:
        return "/" + "/".join(parts[:4])
    return "/" + "/".join(parts)


def _cost_record_throttle(scope: Optional[str], seconds: Optional[float]) -> float:
    """Record a shared cooldown for the scope; return this caller's own deadline.

    The stored deadline only ever grows, so the largest retry-after seen wins.
    """
    try:
        wait = float(seconds or 0.0)
    except (TypeError, ValueError):
        wait = 0.0
    if not math.isfinite(wait) or wait < 0:
        wait = 0.0
    wait = min(wait, _COST_MAX_COOLDOWN_SECONDS)
    key = _cost_scope_key(scope)
    now = time.monotonic()
    deadline = now + wait
    with _COST_SCOPE_LOCK:
        for stale in [k for k, until in _COST_SCOPE_BLOCKED_UNTIL.items() if until <= now]:
            _COST_SCOPE_BLOCKED_UNTIL.pop(stale, None)
        if deadline > _COST_SCOPE_BLOCKED_UNTIL.get(key, 0.0):
            _COST_SCOPE_BLOCKED_UNTIL[key] = deadline
    logger.warning("Cost Management throttled scope %s; shared cooldown %.1fs", key, wait)
    return deadline


def _cost_scope_remaining(scope: Optional[str]) -> float:
    with _COST_SCOPE_LOCK:
        deadline = _COST_SCOPE_BLOCKED_UNTIL.get(_cost_scope_key(scope))
    return max(0.0, deadline - time.monotonic()) if deadline is not None else 0.0


def _cost_scope_cooldown_wait(scope: Optional[str], *, waited_until: Optional[float] = None,
                              max_wait: Optional[float] = None) -> Optional[float]:
    """Wait out a shared scope cooldown if it is short enough.

    Returns None when the caller may send a request, or the remaining seconds
    when the cooldown exceeds the allowed wait (caller must fail fast).
    ``waited_until`` is a deadline this caller already slept through.
    """
    key = _cost_scope_key(scope)
    limit = _cost_cooldown_max_wait() if max_wait is None else min(max_wait, _cost_cooldown_max_wait())
    budget = _RETRY_SLEEP_BUDGET.get()
    if budget is not None:
        limit = min(limit, budget)
    limit = max(0.0, limit)
    while True:
        with _COST_SCOPE_LOCK:
            deadline = _COST_SCOPE_BLOCKED_UNTIL.get(key)
            now = time.monotonic()
            if deadline is None or deadline <= now:
                if deadline is not None:
                    _COST_SCOPE_BLOCKED_UNTIL.pop(key, None)
                return None
            if waited_until is not None and deadline <= waited_until:
                return None
            remaining = deadline - now
        if remaining > limit:
            logger.warning("Cost Management scope %s is cooling down for %.1fs; failing fast", key, remaining)
            return remaining
        # Jitter de-synchronizes callers released by the same deadline.
        pause = remaining + random.uniform(0, 0.5)
        logger.info("Cost Management scope %s cooling down; waiting %.1fs", key, pause)
        time.sleep(pause)
        limit = max(0.0, limit - pause)
        waited_until = deadline


def _cost_throttled_error(scope: Optional[str], retry_after_seconds: Optional[float],
                          detail: Optional[str] = None) -> Dict[str, Any]:
    """Agent-facing throttling error: scope, wait time, and do-not-retry guidance."""
    key = _cost_scope_key(scope)
    seconds = None
    if retry_after_seconds is not None:
        seconds = max(0.0, float(retry_after_seconds))
    when = f"about {math.ceil(seconds)} seconds" if seconds is not None else "a short while"
    out: Dict[str, Any] = {
        "error": (
            f"Azure Cost Management is throttling requests (HTTP 429) for scope {key}. "
            f"Retry after {when}. Do not retry immediately: reuse results already retrieved, "
            "or narrow the query (shorter date range, fewer group-by dimensions)."
        ),
        "error_code": "429",
        "retryable": True,
        "retry_after_seconds": seconds,
        "throttled": True,
        "scope": key,
    }
    if detail:
        out["detail"] = str(detail)[:800]
    return out


class _CostFlight:
    __slots__ = ("done", "result")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: Optional[Dict[str, Any]] = None


def _cost_single_flight(key: str, fn) -> Dict[str, Any]:
    """Run ``fn`` once per key at a time; concurrent duplicates share its result."""
    with _COST_INFLIGHT_LOCK:
        flight = _COST_INFLIGHT.get(key)
        leader = flight is None
        if leader:
            flight = _CostFlight()
            _COST_INFLIGHT[key] = flight
    if leader:
        try:
            result = fn()
            flight.result = copy.deepcopy(result)
            return result
        finally:
            with _COST_INFLIGHT_LOCK:
                if _COST_INFLIGHT.get(key) is flight:
                    _COST_INFLIGHT.pop(key, None)
            flight.done.set()
    logger.info("Identical Cost Management query in flight; waiting for its result")
    if not flight.done.wait(_cost_single_flight_wait()):
        return {
            "error": "An identical Cost Management query is still running. Do not retry immediately; "
                     "wait for it to finish and reuse its result.",
            "error_code": "InFlight",
            "retryable": True,
            "retry_after_seconds": None,
        }
    if flight.result is None:
        return {
            "error": "An identical concurrent Cost Management query failed unexpectedly.",
            "error_code": "Unknown",
            "retryable": False,
            "retry_after_seconds": None,
        }
    shared = copy.deepcopy(flight.result)
    if "error" not in shared:
        shared["cache_status"] = "shared"
    return shared


def _resolve_scope(scope: Optional[str] = None,
                   scope_type: Optional[str] = None,
                   scope_id: Optional[str] = None,
                   subscription_id: Optional[str] = None,
                   billing_account_id: Optional[str] = None,
                   billing_profile_id: Optional[str] = None) -> str:
    """
    Resolve a Cost Management scope from either a direct path or typed components.

    If ``scope`` is already a full path (starts with '/'), it is validated and returned.
    Otherwise builds a scope from ``scope_type`` + IDs.
    """
    if scope and scope.startswith("/"):
        # Accept direct scope paths — just fix common mistakes
        if "{subscription_id}" in scope or "current" in scope:
            if not subscription_id:
                subscription_id = os.environ.get("AZURE_SUBSCRIPTION_ID", "")
            scope = scope.replace("{subscription_id}", subscription_id)
            scope = scope.replace("current", subscription_id)
        if scope.startswith("/subscriptions/providers"):
            if not subscription_id:
                subscription_id = os.environ.get("AZURE_SUBSCRIPTION_ID", "")
            scope = f"/subscriptions/{subscription_id}"
        return scope

    if not subscription_id:
        subscription_id = os.environ.get("AZURE_SUBSCRIPTION_ID", "")

    if not scope_type:
        scope_type = "subscription"

    scope_type = scope_type.lower().replace(" ", "_").replace("-", "_")

    if scope_type == "subscription":
        return f"/subscriptions/{scope_id or subscription_id}"
    if scope_type == "resource_group":
        if not scope_id:
            return f"/subscriptions/{subscription_id}"
        return f"/subscriptions/{subscription_id}/resourceGroups/{scope_id}"
    if scope_type == "management_group":
        return f"/providers/Microsoft.Management/managementGroups/{scope_id}"
    if scope_type == "billing_account":
        return f"/providers/Microsoft.Billing/billingAccounts/{scope_id or billing_account_id}"
    if scope_type == "department":
        return f"/providers/Microsoft.Billing/billingAccounts/{billing_account_id}/departments/{scope_id}"
    if scope_type == "enrollment_account":
        return f"/providers/Microsoft.Billing/billingAccounts/{billing_account_id}/enrollmentAccounts/{scope_id}"
    if scope_type == "billing_profile":
        return f"/providers/Microsoft.Billing/billingAccounts/{billing_account_id or scope_id}/billingProfiles/{billing_profile_id or scope_id}"
    if scope_type == "invoice_section":
        return f"/providers/Microsoft.Billing/billingAccounts/{billing_account_id}/billingProfiles/{billing_profile_id}/invoiceSections/{scope_id}"
    if scope_type == "customer":
        return f"/providers/Microsoft.Billing/billingAccounts/{billing_account_id}/customers/{scope_id}"

    # Fallback
    return f"/subscriptions/{subscription_id}"


def _calculate_date_range(days_back=30):
    """
    Calculate a valid date range for Cost Management queries.
    Azure Cost Management API requires:
    - Time period range not exceeding one year
    - Both start and end dates must be set
    
    Args:
        days_back: How many days back to query (default 30, max 365)
    
    Returns:
        Tuple of (start_date_str, end_date_str) in YYYY-MM-DD format
    """
    logger.debug("Calculating date range with days_back=%s", days_back)
    # Limit to maximum 365 days
    if days_back > 365:
        days_back = 365
    
    end_date = datetime.now(tz=timezone.utc).date()
    start_date = end_date - timedelta(days=days_back)
    
    start_str = start_date.strftime("%Y-%m-%d")
    end_str = end_date.strftime("%Y-%m-%d")
    logger.debug("Calculated date range: %s to %s", start_str, end_str)
    return start_str, end_str


_MAX_RESOURCE_IDS = 50


def _normalize_resource_ids(resource_ids) -> tuple[list[str], Optional[str], Optional[str]]:
    """Return ``(ids, enclosing_scope, error)`` for a ResourceId cost filter.

    Cost Management rejects individual resources as query scopes, so filtered
    queries run at the shared resource group, or the subscription for
    subscription-level resources and resources spread across groups.
    """
    if isinstance(resource_ids, str):
        resource_ids = [r.strip() for r in resource_ids.split(",") if r.strip()]
    ids: list[str] = []
    subs: set[str] = set()
    groups: set[str] = set()
    for raw in resource_ids or []:
        rid = str(raw).strip().rstrip("/").lower()
        parts = rid.split("/")
        if len(parts) < 5 or parts[0] or parts[1] != "subscriptions" or not parts[2] or "providers" not in parts:
            return [], None, (
                f"Invalid resource ID '{raw}'. Use a full Azure resource ID such as "
                "/subscriptions/<sub>/resourceGroups/<rg>/providers/<namespace>/<type>/<name>."
            )
        subs.add(parts[2])
        if "resourcegroups" in parts:
            idx = parts.index("resourcegroups")
            groups.add("/".join(parts[: idx + 2]))
        else:
            groups.add("")
        if rid not in ids:
            ids.append(rid)
    if len(ids) > _MAX_RESOURCE_IDS:
        return [], None, f"Too many resource IDs ({len(ids)}); the limit is {_MAX_RESOURCE_IDS}."
    if len(subs) > 1:
        return [], None, "Resource IDs span multiple subscriptions; query each subscription separately."
    if not ids:
        return [], None, None
    sub_scope = f"/subscriptions/{next(iter(subs))}"
    if len(groups) == 1 and "" not in groups:
        # Preserve the caller's casing for the scope path.
        first = str(resource_ids[0]).strip().split("/")
        idx = [p.lower() for p in first].index("resourcegroups")
        return ids, "/".join(first[: idx + 2]), None
    return ids, sub_scope, None


def _build_filter(resource_types=None, resource_groups=None, tags=None, resource_ids=None):
    """
    Build a QueryFilter for cost queries using AND logic.
    
    Each filter type produces a separate QueryFilter leaf:
    - resource_types → QueryFilter(dimensions=...) with name="ResourceType"
    - resource_groups → QueryFilter(dimensions=...) with name="ResourceGroup"
    - tags → QueryFilter(tags=...) with name="TagKey"
    - resource_ids → QueryFilter(dimensions=...) with name="ResourceId"
    
    Multiple filters are combined with QueryFilter(and_property=[...]).
    """
    logger.debug(
        "Building filter with resource_types=%s, resource_groups=%s, tags=%s",
        resource_types,
        resource_groups,
        tags,
    )
    filter_leaves = []
    
    if resource_types:
        filter_leaves.append(QueryFilter(
            dimensions=QueryComparisonExpression(
                name="ResourceType",
                operator="In",
                values=resource_types,
            )
        ))
    
    if resource_groups:
        filter_leaves.append(QueryFilter(
            dimensions=QueryComparisonExpression(
                name="ResourceGroup",
                operator="In",
                values=resource_groups,
            )
        ))
    
    if resource_ids:
        filter_leaves.append(QueryFilter(
            dimensions=QueryComparisonExpression(
                name="ResourceId",
                operator="In",
                values=resource_ids,
            )
        ))

    if tags:
        for tag_key, tag_value in tags.items():
            tag_values = [tag_value] if isinstance(tag_value, str) else list(tag_value)
            filter_leaves.append(QueryFilter(
                tags=QueryComparisonExpression(
                    name=tag_key,
                    operator="In",
                    values=tag_values,
                )
            ))
    
    if not filter_leaves:
        return None
    
    if len(filter_leaves) == 1:
        return filter_leaves[0]
    
    # Combine with AND logic (API requires at least 2 items)
    return QueryFilter(and_property=filter_leaves)


def _process_cost_data(data: Dict[str, Any], group_by: Optional[List[str]] = None) -> Dict[str, Any]:
    """
    Process raw Cost Management API response and extract summary information.
    
    Now also extracts a daily_costs time series (list of {date, cost} dicts)
    suitable for feeding into anomaly detection tools.
    """
    summary: Dict[str, Any] = {}
    logger.debug("Processing cost data payload")
    
    try:
        # API response may have rows/columns at top level or nested under 'properties'
        if 'rows' in data and 'columns' in data:
            rows = data['rows']
            columns = data['columns']
        elif 'properties' in data and 'rows' in data.get('properties', {}):
            rows = data['properties']['rows']
            columns = data['properties'].get('columns', [])
        else:
            logger.warning("Cost data missing expected rows/columns. keys=%s", list(data.keys()) if isinstance(data, dict) else type(data))
            return {"summary": {}, "raw_data": data}
        
        logger.debug("Cost data rows=%s columns=%s", len(rows), len(columns))
        
        # Build column index map
        col_index: Dict[str, int] = {}
        for idx, col in enumerate(columns):
            col_index[col.get('name')] = idx
        
        cost_idx = col_index.get('PreTaxCost')
        currency_idx = col_index.get('Currency')
        # UsageDate comes back as int YYYYMMDD when granularity is Daily
        date_idx = col_index.get('UsageDate') or col_index.get('UsageDateTime') or col_index.get('BillingMonth')
        
        # Determine which grouping columns are present
        effective_groups = group_by or []
        group_indices: Dict[str, int] = {}
        for dim in effective_groups:
            if dim in col_index:
                group_indices[dim] = col_index[dim]
        # Fallback: auto-detect ResourceType / ResourceGroupName
        if not group_indices:
            for fallback in ("ResourceType", "ResourceGroupName"):
                if fallback in col_index:
                    group_indices[fallback] = col_index[fallback]
        
        # Aggregate
        total_cost = 0.0
        by_dimension: Dict[str, Dict[str, float]] = {dim: {} for dim in group_indices}
        daily_costs: Dict[str, float] = {}  # date_str -> cost
        currencies: set[str] = set()
        
        for row in rows:
            try:
                cost = float(row[cost_idx]) if cost_idx is not None else 0.0
                total_cost += cost
                if currency_idx is not None and currency_idx < len(row) and row[currency_idx]:
                    currencies.add(str(row[currency_idx]))
                
                # Group by each requested dimension
                for dim, didx in group_indices.items():
                    val = row[didx] if didx < len(row) else "Unknown"
                    by_dimension[dim][val] = by_dimension[dim].get(val, 0.0) + cost
                
                # Build daily time series
                if date_idx is not None:
                    raw_date = row[date_idx]
                    # API returns int like 20240315
                    if isinstance(raw_date, (int, float)):
                        ds = str(int(raw_date))
                        date_str = f"{ds[:4]}-{ds[4:6]}-{ds[6:8]}"
                    else:
                        date_str = str(raw_date)[:10]
                    daily_costs[date_str] = daily_costs.get(date_str, 0.0) + cost
                
            except (ValueError, IndexError, TypeError):
                continue
        
        # Round aggregates
        breakdown: Dict[str, Dict[str, float]] = {}
        for dim, vals in by_dimension.items():
            breakdown[dim] = {k: round(v, 2) for k, v in vals.items()}
        
        # Sort daily costs chronologically
        sorted_daily = sorted(daily_costs.items())
        daily_time_series = [{"date": d, "cost": round(c, 2)} for d, c in sorted_daily]
        
        summary = {
            "total_cost": round(total_cost, 2),
            "currency": next(iter(currencies)) if len(currencies) == 1 else None,
            "row_count": len(rows),
            "breakdown": breakdown,
            # Legacy keys for backward compat
            "by_resource_type": breakdown.get("ResourceType", {}),
            "by_resource_group": breakdown.get("ResourceGroupName", {}),
        }
        
        logger.info("Processed cost data summary: total_cost=%s row_count=%s daily_points=%s",
                    summary["total_cost"], summary["row_count"], len(daily_time_series))
        return {"summary": summary, "daily_costs": daily_time_series, "raw_data": data}
    
    except Exception as e:
        logger.exception("Error processing cost data: %s", str(e))
        return {"summary": {}, "daily_costs": [], "raw_data": data}


def get_azure_cost_management_data(scope: Optional[str] = None,
                                   scope_type: Optional[str] = None,
                                   scope_id: Optional[str] = None,
                                   billing_account_id: Optional[str] = None,
                                   billing_profile_id: Optional[str] = None,
                                   timeframe: str = "Custom",
                                   granularity: str = "Daily",
                                   group_by: Optional[List[str]] = None,
                                   export_file: Optional[str] = None,
                                   max_retries: int = 3,
                                   days_back: int = 7,
                                   resource_types: Optional[List[str]] = None,
                                   resource_groups: Optional[List[str]] = None,
                                   tags: Optional[Dict[str, Any]] = None,
                                   include_amortized: bool = False,
                                   resource_ids: Optional[List[str]] = None,
                                   range_start: Optional[str] = None,
                                   range_end: Optional[str] = None,
                                   include_raw_data: bool = False):
    """
    Retrieve Azure Cost Management data with advanced filtering and aggregation.
    
    Supports ALL Azure Cost Management scopes:
      - subscription (default): /subscriptions/{id}
      - resource_group: /subscriptions/{id}/resourceGroups/{name}
      - management_group: /providers/Microsoft.Management/managementGroups/{id}
      - billing_account: /providers/Microsoft.Billing/billingAccounts/{id}
      - department: .../billingAccounts/{id}/departments/{id}
      - enrollment_account: .../billingAccounts/{id}/enrollmentAccounts/{id}
      - billing_profile: .../billingAccounts/{id}/billingProfiles/{id}
      - invoice_section: .../billingProfiles/{id}/invoiceSections/{id}
      - customer: .../billingAccounts/{id}/customers/{id}
    
    Args:
        scope: Full Azure scope path. If provided, scope_type/scope_id are ignored.
        scope_type: One of 'subscription', 'resource_group', 'management_group',
                    'billing_account', 'department', 'enrollment_account',
                    'billing_profile', 'invoice_section', 'customer'.
        scope_id: The ID of the scope entity (e.g., management group name, billing account ID).
        billing_account_id: Required for department/enrollment_account/billing_profile/invoice_section/customer scopes.
        billing_profile_id: Required for invoice_section scope.
        timeframe: 'Custom' (recommended), 'MonthToDate', 'WeekToDate', 'TheLastMonth',
                   'TheLastBillingMonth', 'BillingMonthToDate'.
        granularity: 'Daily' (default — returns daily time series for anomaly detection),
                     'Monthly', or 'None' (fastest, no date breakdown).
        group_by: List of dimensions to group by (max 2). Examples:
                  ['ServiceName'], ['ResourceType', 'ResourceGroupName'],
                  ['MeterCategory'], ['ResourceLocation'], ['SubscriptionName'].
                  If None, defaults to ['ResourceType', 'ResourceGroupName'].
        export_file: if provided, export results to this JSON file.
        max_retries: number of retry attempts (default 3).
        days_back: how many days back to query (default 7, max 365).
        resource_types: List of resource types to filter by.
        resource_groups: List of resource group names to filter by.
        tags: Dict of tags to filter by.
        resource_ids: Full Azure resource IDs to restrict cost to specific
            resources (e.g. "cost of this Service Bus namespace"). When no scope
            is given, the enclosing resource group or subscription is used.
        include_amortized: if True, uses AmortizedCost; if False, uses ActualCost.
    
    Returns:
        dict with daily_costs time series (for anomaly detection), breakdown by
        requested dimensions, and summary. Contains 'error' key on failure.
        
        The 'daily_costs' field is a list of {"date": "YYYY-MM-DD", "cost": float}
        records that can be fed directly to analyze_timeseries_anomalies() or
        analyze_with_adtk() for cost anomaly detection.
    """
    import time
    logger.info(
        "Starting cost management query with scope=%s timeframe=%s granularity=%s days_back=%s include_amortized=%s",
        scope,
        timeframe,
        granularity,
        days_back,
        include_amortized,
    )
    
    # === Parameter Type Validation & Conversion ===
    # Convert string numbers to integers (LLM may pass strings)
    try:
        if isinstance(days_back, str):
            days_back = int(days_back)
        if isinstance(max_retries, str):
            max_retries = int(max_retries)
        if isinstance(include_amortized, str):
            include_amortized = include_amortized.lower() in ('true', '1', 'yes')
    except (ValueError, TypeError) as e:
        logger.error("Invalid parameter type: %s", str(e))
        return {"error": f"Invalid parameter type: {str(e)}. days_back and max_retries must be integers."}
    
    # Convert group_by from string to list if LLM passed a string
    if isinstance(group_by, str):
        group_by = [g.strip() for g in group_by.split(",") if g.strip()]

    resource_ids, resource_scope, resource_error = _normalize_resource_ids(resource_ids)
    if resource_error:
        return {"error": resource_error}
    if resource_scope and not scope and not scope_type:
        scope = resource_scope

    from services.cost_data_source import get_cost_data_source

    cost_source = get_cost_data_source()
    if cost_source.is_demo:
        if resource_ids:
            return {"error": "resource_ids filtering is not supported by the demo FOCUS dataset."}
        demo_scope = scope
        demo_resource_groups = resource_groups
        if scope_type == "subscription":
            if not scope_id:
                return {"error": "scope_id is required for a demo subscription scope."}
            demo_scope = f"/subscriptions/{scope_id}"
        elif scope_type == "resource_group":
            if not scope_id:
                return {"error": "scope_id is required for a demo resource-group scope."}
            demo_resource_groups = [*(resource_groups or []), scope_id]
        elif scope_type:
            return {"error": f"Scope type '{scope_type}' is not supported by the demo FOCUS dataset."}
        result = cost_source.query_cost_management(
            days_back=max(1, min(days_back, 365)),
            timeframe=timeframe,
            granularity=granularity,
            group_by=group_by or ["ResourceType", "ResourceGroupName"],
            include_amortized=include_amortized,
            resource_types=resource_types,
            resource_groups=demo_resource_groups,
            tags=tags,
            scope=demo_scope,
            export_file=export_file,
        )
        from services.provenance import with_provenance

        period = result.get("period", {})
        return with_provenance(
            result,
            source=cost_source.name,
            scope=demo_scope or "all demo subscriptions",
            window=f"{period.get('start')} to {period.get('end')}",
            currency=result.get("currency"),
            as_of=period.get("end"),
            query={
                "timeframe": timeframe,
                "granularity": granularity,
                "group_by": group_by or ["ResourceType", "ResourceGroupName"],
                "include_amortized": include_amortized,
                "resource_types": resource_types,
                "resource_groups": demo_resource_groups,
                "tags": tags,
            },
            row_count=result.get("record_count"),
            cost_metric="EffectiveCost" if include_amortized else "BilledCost",
        )
    
    # Get subscription ID from environment
    subscription_id = os.environ.get("AZURE_SUBSCRIPTION_ID")
    if not subscription_id and (not scope or not scope.startswith("/providers/")):
        logger.error("AZURE_SUBSCRIPTION_ID environment variable is not set")
        return {"error": "AZURE_SUBSCRIPTION_ID environment variable is not set. Please set it to your Azure Subscription ID."}
    
    # Resolve scope using the flexible resolver
    scope = _resolve_scope(
        scope=scope,
        scope_type=scope_type,
        scope_id=scope_id,
        subscription_id=subscription_id,
        billing_account_id=billing_account_id,
        billing_profile_id=billing_profile_id,
    )
    
    print(f"Using scope: {scope}")
    logger.info("Using scope: %s", scope)
    
    # Validate and log filters
    if resource_types:
        print(f"Filtering by resource types: {resource_types}")
        logger.info("Filtering by resource types: %s", resource_types)
    if resource_groups:
        print(f"Filtering by resource groups: {resource_groups}")
        logger.info("Filtering by resource groups: %s", resource_groups)
    if tags:
        print(f"Filtering by tags: {tags}")
        logger.info("Filtering by tags: %s", tags)
    if resource_ids:
        logger.info("Filtering by %d resource ID(s)", len(resource_ids))

    client_id = os.getenv("AZURE_CLIENT_ID")
    tenant_id = os.getenv("AZURE_TENANT_ID")
    if client_id:
        credential = ManagedIdentityCredential(client_id=client_id)
    else:
        cli_kwargs = {"tenant_id": tenant_id} if tenant_id else {}
        credential = ChainedTokenCredential(
            ManagedIdentityCredential(),
            AzureCliCredential(**cli_kwargs),
        )
    client = CostManagementClient(credential)
    logger.debug("Initialized CostManagementClient")
    
    # Calculate date range for Custom timeframe
    if bool(range_start) != bool(range_end):
        return {"error": "range_start and range_end must be provided together"}
    if range_start and range_end:
        try:
            start_value = datetime.strptime(range_start, "%Y-%m-%d").date()
            end_value = datetime.strptime(range_end, "%Y-%m-%d").date()
        except ValueError:
            return {"error": "range_start and range_end must use YYYY-MM-DD format"}
        if start_value > end_value or (end_value - start_value).days + 1 > 365:
            return {"error": "Cost query date range must be ordered and no longer than 365 days"}
        start_date, end_date = range_start, range_end
        # Cost Management's custom time period includes both boundary dates.
        days_back = (end_value - start_value).days + 1
    else:
        start_date, end_date = _calculate_date_range(days_back)
    print(f"Query period: {start_date} to {end_date} ({days_back} days)")
    logger.info("Query period: %s to %s (%s days)", start_date, end_date, days_back)
    
    # Determine cost type
    cost_type = "AmortizedCost" if include_amortized else "ActualCost"
    print(f"Cost type: {cost_type}")
    logger.info("Cost type: %s", cost_type)
    
    # Build optional filter
    query_filter = _build_filter(resource_types, resource_groups, tags, resource_ids)
    logger.debug("Query filter set: %s", query_filter)
    
    # Build grouping — use caller's group_by or default to ResourceType + ResourceGroupName
    # API allows max 2 grouping dimensions
    if not group_by:
        group_by = ["ResourceType", "ResourceGroupName"]
    grouping_objs = [QueryGrouping(type="Dimension", name=dim) for dim in group_by[:2]]
    
    # Build dataset with aggregation, grouping, and filter
    # IMPORTANT: filter goes on QueryDataset, NOT on QueryDefinition
    dataset = QueryDataset(
        granularity=granularity if granularity != "None" else None,
        aggregation={
            "totalCost": QueryAggregation(name="PreTaxCost", function="Sum"),
            "usageQuantity": QueryAggregation(name="UsageQuantity", function="Sum")
        },
        grouping=grouping_objs,
        filter=query_filter,
    )
    logger.debug("Built dataset with granularity=%s, grouping=%s, filter=%s",
                 granularity, [g.name for g in grouping_objs], query_filter is not None)
    
    # Build query with explicit time period (required by API)
    query = QueryDefinition(
        type=cost_type,
        timeframe=timeframe,
        time_period=QueryTimePeriod(
            from_property=datetime.strptime(start_date, "%Y-%m-%d"),
            to=datetime.strptime(end_date, "%Y-%m-%d")
        ) if timeframe == "Custom" else None,
        dataset=dataset,
    )
    logger.debug("Built QueryDefinition timeframe=%s", timeframe)

    # Throttle mitigation: serve identical recent queries from an in-process TTL
    # cache so repeated asks don't re-hit the rate-limited API. Skipped for
    # exports (which want fresh raw_data written to disk).
    cache_key = None
    if not export_file:
        cache_key = _cost_cache_key(
            scope, start_date, end_date, granularity, group_by,
            resource_types, resource_groups, tags, include_amortized, timeframe,
            include_raw_data, resource_ids,
            tenant_id, client_id or "managed-identity-or-cli",
        )
        cached = _cost_cache_get(cache_key)
        if cached is not None:
            logger.info("Cost Management cache hit — returning cached result (no API call)")
            return {**copy.deepcopy(cached), "cache_status": "hit"}

        # Additional guardrail: avoid re-running the exact same scope/date query
        # more than once per cooldown period when we already have a cached answer.
        with _COST_CACHE_LOCK:
            last_ts = _COST_LAST_QUERY_TS.get(cache_key)
        if last_ts is not None and (time.monotonic() - last_ts) < _same_query_cooldown():
            with _COST_CACHE_LOCK:
                stale = _COST_LAST_RESULT.get(cache_key)
            if stale is not None:
                logger.info("Same-query cooldown hit — returning cached result without API call")
                return {**copy.deepcopy(stale), "cache_status": "cooldown"}

    def _run() -> Dict[str, Any]:
        last_error = None
        last_error_code = "Unknown"
        last_retry_after = None
        last_retryable = False
        retry_delay = 1  # Start with 1 second

        last_is_throttle = False
        waited_until = None  # shared-cooldown deadline this caller already slept through
        attempt = 0
        for attempt in range(1, max_retries + 1):
            try:
                print(f"Querying Azure Cost Management (attempt {attempt}/{max_retries})")
                logger.info("Querying Azure Cost Management (attempt %s/%s)", attempt, max_retries)
                blocked_for = _cost_scope_cooldown_wait(scope, waited_until=waited_until)
                if blocked_for is not None:
                    return _cost_throttled_error(scope, math.ceil(blocked_for))
                _cost_throttle_gate()
                est_qpu = _estimate_qpu(days_back)
                _cost_qpu_gate(est_qpu)
                # The application owns retries, server waits, and shared scope cooldowns.
                # SDK retries would hide 429s and bypass the per-call sleep budget.
                result = client.query.usage(scope, query, retry_total=0)
                if result is None:
                    raise ValueError("Query returned no result")
                data = result.as_dict()
                ratelimit_headers = _extract_cost_ratelimit_headers(result)
                logger.debug("Cost query response keys: %s", list(data.keys()) if isinstance(data, dict) else type(data))
            
                # Log summary — rows may be at top level or under 'properties'
                response_rows = data.get('rows', []) or data.get('properties', {}).get('rows', [])
                if response_rows:
                    row_count = len(response_rows)
                    print(f"Retrieved {row_count} cost records")
                    logger.info("Retrieved %s cost records", row_count)
            
                if export_file:
                    with open(export_file, "w", encoding="utf-8") as f:
                        json.dump(data, f, indent=2)
                    print(f"Exported cost data to {export_file}")
                    logger.info("Exported cost data to %s", export_file)
            
                # Process data to extract summary information
                processed = _process_cost_data(data, group_by=group_by)
                summary = processed.get("summary", {})
                daily_time_series = processed.get("daily_costs", [])
            
                # Display summary information
                if summary:
                    total_cost = summary.get("total_cost", 0)
                    currency = summary.get("currency") or "Unknown"
                    print(f"Total Cost: {total_cost:,.2f} {currency}")
                    logger.info("Total Cost: %s", total_cost)
            
                print(f"Successfully retrieved cost data")
                logger.info("Successfully retrieved cost data")
            
                # Build lean response — structured data only, let the agent format it
                total_cost = summary.get("total_cost", 0)
                row_count = summary.get("row_count", 0)
                all_breakdown = summary.get("breakdown", {})
            
                # Return structured response matching ADX output style (summary + preview)
                # The agent will interpret and format this data itself
                result = {
                    "source_collected_at": datetime.now(timezone.utc).isoformat(),
                    "cache_status": "miss",
                    "summary": f"Total: {total_cost:,.2f} {currency} ({row_count} records, {start_date} to {end_date})",
                    "total_cost": total_cost,
                    "currency": currency,
                    "period": {
                        "start": start_date,
                        "end": end_date,
                        "days": days_back
                    },
                    "record_count": row_count,
                    "breakdown": all_breakdown,
                    "daily_costs": daily_time_series,
                    "query_strategy": {
                        "estimated_qpu": est_qpu,
                        "cache_ttl_seconds": _cost_cache_ttl(),
                        "same_query_cooldown_seconds": _same_query_cooldown(),
                    },
                }

                if ratelimit_headers:
                    result["rate_limit"] = ratelimit_headers
            
                if export_file or include_raw_data:
                    result["raw_data"] = data

                from services.provenance import with_provenance

                result = with_provenance(
                    result,
                    source="azure-cost-management",
                    scope=scope,
                    window=f"{start_date} to {end_date}",
                    currency=currency,
                    as_of=end_date,
                    query={
                        "timeframe": timeframe,
                        "granularity": granularity,
                        "group_by": group_by,
                        "resource_types": resource_types,
                        "resource_groups": resource_groups,
                        "tags": tags,
                        "resource_ids": resource_ids,
                        "include_amortized": include_amortized,
                    },
                    row_count=row_count,
                    cost_metric="EffectiveCost" if include_amortized else "BilledCost",
                )

                if cache_key is not None:
                    _cost_cache_put(cache_key, result)
                    with _COST_CACHE_LOCK:
                        _COST_LAST_QUERY_TS[cache_key] = time.monotonic()
                        _COST_LAST_RESULT[cache_key] = result
                return result
            
            except Exception as e:
                last_error = str(e)
                status_code = getattr(e, "status_code", None)
                error_obj = getattr(e, 'error', None)
                error_code = 'Unknown'
                if error_obj is not None:
                    if isinstance(error_obj, dict):
                        error_code = error_obj.get('code', 'Unknown')
                    elif hasattr(error_obj, 'code'):
                        error_code = error_obj.code or 'Unknown'
                last_error_code = str(status_code or error_code)
                last_retryable = (
                    status_code in {408, 409, 429, 500, 502, 503, 504}
                    or "429" in last_error
                    or "too many requests" in last_error.lower()
                )
                observed_retry_after = _cost_retry_after_seconds(e)
                if observed_retry_after is not None:
                    # A later 429 without headers must not erase earlier server guidance.
                    last_retry_after = observed_retry_after
                last_is_throttle = (
                    status_code == 429
                    or "429" in last_error
                    or "too many requests" in last_error.lower()
                )
                own_deadline = None
                if last_is_throttle:
                    # Share the throttle with every caller on this scope.
                    own_deadline = _cost_record_throttle(
                        scope,
                        observed_retry_after if observed_retry_after is not None
                        else min(2 ** (attempt - 1), 60),
                    )
            
                print(f"Error on attempt {attempt}: {last_error}")
                logger.exception("Error on attempt %s: %s", attempt, last_error)
            
                if attempt < max_retries:
                    # Handle 429 (Too Many Requests): honor Retry-After + jitter
                    if last_is_throttle:
                        headers = _extract_cost_ratelimit_headers(e)
                        if headers:
                            logger.warning("429 rate-limit headers: %s", headers)
                        server_wait = observed_retry_after
                        if server_wait is not None:
                            # Respect the server's guidance (often tens of seconds),
                            # plus a little jitter to de-synchronize callers.
                            retry_delay = server_wait + random.uniform(0, 1.0)
                        else:
                            # Jittered exponential backoff (cap 60s) — prevents the
                            # synchronized retry storm seen in the 429 telemetry.
                            retry_delay = cost_unhinted_backoff(attempt)
                        budget = _cost_inline_wait_limit()
                        if retry_delay > budget:
                            logger.warning(
                                "Rate limited (429). Server wait %.1fs exceeds per-call budget %.1fs; "
                                "deferring to caller retry schedule",
                                retry_delay, budget,
                            )
                            break
                        print(f"Rate limited (429). Backing off {retry_delay:.1f}s (attempt {attempt}/{max_retries})...")
                        logger.warning("Rate limited (429). Backing off %.1fs (attempt %s/%s)", retry_delay, attempt, max_retries)
                        time.sleep(retry_delay)
                        waited_until = own_deadline
                    # Handle BadRequest (validation errors) - these might need query adjustment
                    elif "BadRequest" in last_error or error_code == "BadRequest":
                        print(f"Bad request - validate query parameters. Retrying in 3 seconds...")
                        logger.warning("Bad request - validate query parameters. Retrying in 3 seconds")
                        time.sleep(3)
                    # Handle service errors (500, 503)
                    elif any(code in last_error for code in ["503", "500", "Service"]):
                        print(f"Service temporarily unavailable. Retrying in 5 seconds...")
                        logger.warning("Service temporarily unavailable. Retrying in 5 seconds")
                        time.sleep(5)
                    # Other errors: shorter retry
                    else:
                        print(f"Retrying in 2 seconds...")
                        logger.warning("Retrying in 2 seconds")
                        time.sleep(2)
    
        # If all retries failed, return error in agent-friendly format
        if last_is_throttle:
            wait_s = last_retry_after if last_retry_after is not None else math.ceil(_cost_scope_remaining(scope))
            return _cost_throttled_error(scope, wait_s, detail=last_error)
        return {
            "error": f"Failed to retrieve cost data after {attempt} attempt(s): {last_error}",
            "error_code": last_error_code,
            "retryable": last_retryable,
            "retry_after_seconds": last_retry_after,
        }

    if cache_key is None:
        return _run()
    return _cost_single_flight(cache_key, _run)


def query_cost_data_specialized(
    scope: Optional[str] = None,
    tags: Optional[Dict[str, Any]] = None,
    resource_types: Optional[List[str]] = None,
    days_back: int = 30,
    granularity: str = "Daily",
    group_by: Optional[List[str]] = None,
    include_amortized: bool = False,
    anomaly_series: bool = False,
) -> Dict[str, Any]:
    """Query Cost Management only for tag/type filters or the anomaly time-series fallback.

    Standard cost totals and breakdowns use ``query_costs``; this bounded agent-facing
    wrapper avoids exposing the same general query surface under a second tool name.
    """
    if not tags and not resource_types and not anomaly_series:
        return {
            "error": (
                "This specialized query requires tags, resource_types, or anomaly_series=true. "
                "Use query_costs for standard cost queries."
            )
        }
    if anomaly_series:
        granularity = "Daily"
    return get_azure_cost_management_data(
        scope=scope,
        tags=tags,
        resource_types=resource_types,
        days_back=days_back,
        granularity=granularity,
        group_by=group_by,
        include_amortized=include_amortized,
    )

# if __name__ == "__main__":
#     # Example usage
#     data = get_azure_cost_management_data()
#     print(json.dumps(data, indent=2))
