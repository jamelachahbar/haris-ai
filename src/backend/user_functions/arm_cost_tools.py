"""
ARM-modeled Cost Management & Pricing tools.

These local, in-process agent tools mirror the tool surface of the Azure
Resource Manager MCP server's **Cost Management & Pricing** toolset
(https://github.com/Azure/Azure-Resource-Manager-MCP/blob/main/docs/CostManagementAndPricingTools.md)
but run inside the Haris backend using the app's managed identity. This avoids
the ARM MCP server's interactive-user-only OAuth requirement (which returns 401
for headless service principals / managed identities).

Tool surface (matches the ARM MCP docs):

  CostManagement
    - query_costs                  actual/amortized cost & usage rows
    - query_aks_costs              AKS (Microsoft.ContainerService) cost split
    - forecast_costs               actual + forecasted cost through a period
    - list_dimensions              dimensions available for grouping/filtering
    - list_budgets                 budgets at a scope with spend vs limit
    - get_budget                   one budget's detail
    - create_budget       disabled (no supported approval path)
    - list_alerts                  cost alerts & anomaly notifications
    - list_benefit_utilization     reservation / savings plan utilization
    - get_benefit_recommendations  reservation / savings plan purchase advice
    - list_reservation_transactions reservation purchase/refund/exchange history

  Pricing
    - get_retail_prices            public Azure retail (PAYG) prices (no auth)

query_costs reuses the existing, throttling-aware
``get_azure_cost_management_data`` implementation. The remaining tools call the
Azure Resource Manager REST APIs directly with the managed identity, except
``get_retail_prices`` which uses the public, unauthenticated Retail Prices API.
"""

import json
import logging
import math
import os
import random
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx
import pandas as pd
from azure.identity import (
    AzureCliCredential,
    ChainedTokenCredential,
    ManagedIdentityCredential,
)

from .azure_cost_management import (
    VALID_DIMENSIONS,
    _cost_inline_wait_limit,
    _cost_record_throttle,
    _cost_retry_after_from_headers,
    _cost_scope_cooldown_wait,
    _cost_scope_remaining,
    _cost_throttle_gate,
    _cost_throttled_error,
    cost_unhinted_backoff,
    get_azure_cost_management_data,
)

logger = logging.getLogger(__name__)

# Azure Resource Manager control-plane base + public retail pricing endpoint.
_ARM_BASE = "https://management.azure.com"
_RETAIL_PRICES_URL = "https://prices.azure.com/api/retail/prices"
_ARM_SCOPE = "https://management.azure.com/.default"

# 429 handling for direct ARM calls: bounded retries inside the caller's timeout.
_ARM_MAX_RETRIES = 2
_ARM_MIN_REQUEST_SECONDS = 5.0

# Simple in-process ARM bearer-token cache: (token, expiry_epoch_seconds).
_arm_token: tuple[Optional[str], float] = (None, 0.0)


def _with_demo_provenance(
    result: Dict[str, Any],
    frame: pd.DataFrame,
    query: Any,
    cost_metric: str | None = "EffectiveCost",
) -> Dict[str, Any]:
    from services.provenance import with_provenance

    periods = pd.to_datetime(frame["ChargePeriodStart"], errors="coerce", utc=True).dropna()
    currencies = frame["BillingCurrency"].dropna() if "BillingCurrency" in frame else []
    return with_provenance(
        result,
        source="demo-focus",
        scope="all demo subscriptions",
        window=(
            f"{periods.min().isoformat()} to {periods.max().isoformat()}"
            if not periods.empty
            else None
        ),
        currency=str(currencies.iloc[0]) if len(currencies) else None,
        as_of=periods.max().isoformat() if not periods.empty else None,
        query=query,
        row_count=len(frame),
        cost_metric=cost_metric,
    )


def _credential():
    """Build an Azure credential (managed identity in Azure, CLI fallback locally)."""
    client_id = os.getenv("AZURE_CLIENT_ID")
    tenant_id = os.getenv("AZURE_TENANT_ID")
    if client_id:
        return ManagedIdentityCredential(client_id=client_id)
    cli_kwargs = {"tenant_id": tenant_id} if tenant_id else {}
    return ChainedTokenCredential(
        ManagedIdentityCredential(),
        AzureCliCredential(**cli_kwargs),
    )


def _arm_bearer() -> str:
    """Return a cached ARM control-plane bearer token (refreshed ~5 min before expiry)."""
    global _arm_token
    tok, exp = _arm_token
    if tok and exp - time.time() > 300:
        return tok
    token = _credential().get_token(_ARM_SCOPE)
    _arm_token = (token.token, float(token.expires_on))
    return token.token


def _subscription_scope(scope: Optional[str]) -> str:
    """Resolve a Cost Management scope, defaulting to the configured subscription."""
    if scope and scope.startswith("/"):
        return scope.rstrip("/")
    sub = os.getenv("AZURE_SUBSCRIPTION_ID", "")
    if scope and not scope.startswith("/"):
        # Treat a bare value as a subscription id.
        return f"/subscriptions/{scope}"
    return f"/subscriptions/{sub}"


def _arm_request(
    method: str,
    path: str,
    api_version: str,
    *,
    params: Optional[Dict[str, str]] = None,
    body: Optional[Dict[str, Any]] = None,
    timeout: float = 60.0,
) -> Dict[str, Any]:
    """Make an authenticated ARM REST call and return parsed JSON (or an error dict)."""
    from services.cost_data_source import demo_mode_enabled

    if demo_mode_enabled():
        return _with_demo_provenance(
            {
                "error": (
                    "Azure ARM calls are disabled in HARIS_DEMO_MODE; "
                    "this demo models FOCUS usage data only."
                )
            },
            pd.DataFrame(columns=["ChargePeriodStart"]),
            {"method": method, "path": path, "api_version": api_version, "params": params},
            cost_metric=None,
        )
    url = f"{_ARM_BASE}{path}"
    query = {"api-version": api_version}
    if params:
        query.update(params)
    # Include token acquisition and all pacing/retry waits in the caller's budget.
    budget_deadline = time.monotonic() + max(0.0, float(timeout))
    headers = {
        "Authorization": f"Bearer {_arm_bearer()}",
        "Content-Type": "application/json",
    }
    waited_until: Optional[float] = None
    resp = None
    for attempt in range(_ARM_MAX_RETRIES + 1):
        spare = budget_deadline - time.monotonic() - _ARM_MIN_REQUEST_SECONDS
        blocked_for = _cost_scope_cooldown_wait(path, waited_until=waited_until, max_wait=max(0.0, spare))
        if blocked_for is not None:
            return _cost_throttled_error(path, math.ceil(blocked_for))
        pacing_wait = _cost_throttle_gate(
            max_wait=max(0.0, budget_deadline - time.monotonic() - _ARM_MIN_REQUEST_SECONDS)
        )
        if pacing_wait is not None:
            return {
                "error": "ARM request timed out waiting for Cost Management request pacing.",
                "retryable": True,
                "retry_after_seconds": pacing_wait,
            }
        request_timeout = budget_deadline - time.monotonic()
        if request_timeout < _ARM_MIN_REQUEST_SECONDS:
            return {
                "error": "ARM request timed out before it could be sent.",
                "retryable": True,
                "retry_after_seconds": 0.0,
            }
        try:
            resp = httpx.request(
                method, url, params=query, headers=headers, json=body, timeout=request_timeout
            )
        except Exception as exc:  # network / DNS / TLS
            logger.warning("ARM %s %s failed: %s", method, path, exc)
            return {"error": f"ARM request failed: {exc}"}
        if resp.status_code != 429:
            break
        retry_after = _cost_retry_after_from_headers(resp.headers)
        base = 2 ** attempt
        own_deadline = _cost_record_throttle(path, retry_after if retry_after is not None else base)
        if attempt >= _ARM_MAX_RETRIES:
            break
        if retry_after is not None:
            delay = retry_after + random.uniform(0, 1.0)
        else:
            delay = cost_unhinted_backoff(attempt + 1)
        remaining = budget_deadline - time.monotonic()
        if delay > _cost_inline_wait_limit() or delay + _ARM_MIN_REQUEST_SECONDS > remaining:
            logger.warning("ARM %s %s throttled; wait %.1fs exceeds budget, not retrying", method, path, delay)
            break
        logger.warning(
            "ARM %s %s throttled (429); retrying in %.1fs (retry %s/%s)",
            method, path, delay, attempt + 1, _ARM_MAX_RETRIES,
        )
        time.sleep(delay)
        waited_until = own_deadline

    if resp.status_code == 429:
        retry_after = _cost_retry_after_from_headers(resp.headers)
        if retry_after is None:
            retry_after = math.ceil(_cost_scope_remaining(path))
        logger.warning("ARM %s %s -> 429 after retries", method, path)
        return _cost_throttled_error(path, retry_after, detail=resp.text[:800])
    if resp.status_code >= 400:
        detail = resp.text[:800]
        logger.warning("ARM %s %s -> %s: %s", method, path, resp.status_code, detail)
        return {"error": f"ARM {resp.status_code}", "detail": detail}
    if not resp.content:
        return {}
    try:
        return resp.json()
    except Exception:
        return {"raw": resp.text[:2000]}


# ---------------------------------------------------------------------------
# Cost Management — query & forecast
# ---------------------------------------------------------------------------

def query_costs(
    group_by: Optional[List[str]] = None,
    days_back: int = 30,
    granularity: str = "Daily",
    scope: Optional[str] = None,
    include_amortized: bool = False,
    resource_ids: Optional[List[str]] = None,
) -> str:
    """Query actual or amortized Azure cost & usage data, optionally grouped by dimensions.

    Mirrors the ARM MCP `query_costs` tool. Use for questions like
    "What did I spend this month, broken down by service?".

    Args:
        group_by: Up to 2 dimensions to group by, e.g. ["ServiceName"],
            ["ResourceGroupName"], ["ResourceLocation"]. Call list_dimensions to
            discover valid values. Defaults to ["ServiceName"].
        days_back: How many days back to include (1-365). Default 30.
        granularity: "Daily", "Monthly", or "None" (single total, fastest).
        scope: Full Azure scope path (e.g. "/subscriptions/<id>" or a resource
            group path). Defaults to the configured subscription.
        include_amortized: True for AmortizedCost (reservation/savings amortized),
            False for ActualCost (default).
        resource_ids: Full Azure resource IDs to get cost for specific resources
            (e.g. one Service Bus namespace or one VM). Scope defaults to the
            enclosing resource group, or subscription for subscription-level resources.

    Returns:
        JSON string with a cost summary, per-group breakdown, and (for Daily/
        Monthly) a time series.
    """
    if isinstance(group_by, str):
        group_by = [g.strip() for g in group_by.split(",") if g.strip()]
    if not group_by:
        group_by = ["ServiceName"]
    try:
        days_back = max(1, min(int(days_back), 365))
    except (TypeError, ValueError):
        days_back = 30

    result = get_azure_cost_management_data(
        scope=scope,
        timeframe="Custom",
        granularity=granularity,
        group_by=group_by,
        days_back=days_back,
        include_amortized=include_amortized,
        resource_ids=resource_ids,
    )
    return json.dumps(result, default=str)


def query_aks_costs(
    days_back: int = 30,
    granularity: str = "Daily",
    scope: Optional[str] = None,
) -> str:
    """Break down Azure Kubernetes Service (AKS) costs.

    Mirrors the ARM MCP `query_aks_costs` tool. Filters cost to
    Microsoft.ContainerService resources and groups by resource group and
    resource type so you can see AKS spend per cluster / component.

    Args:
        days_back: How many days back to include (1-365). Default 30.
        granularity: "Daily", "Monthly", or "None".
        scope: Full subscription scope path. Defaults to the configured subscription.

    Returns:
        JSON string with the AKS cost breakdown.
    """
    try:
        days_back = max(1, min(int(days_back), 365))
    except (TypeError, ValueError):
        days_back = 30

    result = get_azure_cost_management_data(
        scope=scope,
        timeframe="Custom",
        granularity=granularity,
        group_by=["ResourceGroupName", "ResourceType"],
        days_back=days_back,
        resource_types=["microsoft.containerservice/managedclusters"],
    )
    return json.dumps(result, default=str)


def forecast_costs(
    days_forward: int = 30,
    scope: Optional[str] = None,
    include_amortized: bool = False,
) -> str:
    """Forecast Azure cost for the current or an upcoming period.

    Mirrors the ARM MCP `forecast_costs` tool. Use for "What will my
    subscription cost by end of month?".

    Args:
        days_forward: Days from today to forecast through (1-365). Default 30.
        scope: Full Azure scope path. Defaults to the configured subscription.
        include_amortized: True for AmortizedCost, False for ActualCost (default).

    Returns:
        JSON string with actual + forecasted cost rows through the period end.
    """
    try:
        days_forward = max(1, min(int(days_forward), 365))
    except (TypeError, ValueError):
        days_forward = 30

    from services.cost_data_source import get_cost_data_source

    cost_source = get_cost_data_source()
    if cost_source.is_demo:
        from services.metrics import compute_focus_metrics
        from services.provenance import with_provenance

        cost_metric = "EffectiveCost" if include_amortized else "BilledCost"
        actuals = cost_source.query_cost_management(
            days_back=365,
            timeframe="Custom",
            granularity="Daily",
            group_by=[],
            include_amortized=include_amortized,
            resource_types=None,
            resource_groups=None,
            tags=None,
            scope=scope,
            export_file=None,
        )
        metric_frame = [
            {"ChargePeriodStart": row["date"], cost_metric: row["cost"]}
            for row in actuals["daily_costs"]
        ]
        metrics = compute_focus_metrics(
            pd.DataFrame(metric_frame),
            forecast_days=days_forward,
        )
        result = {
            "source": cost_source.name,
            "cost_metric": cost_metric,
            "days_forward": days_forward,
            "history_total": actuals["total_cost"],
            "month_to_date": metrics["month_to_date"],
            "daily_costs": actuals["daily_costs"],
            "forecast": metrics["forecast"],
            "metrics": metrics,
        }
        period = actuals["period"]
        return json.dumps(
            with_provenance(
                result,
                source=cost_source.name,
                scope=scope or "all demo subscriptions",
                window=f"{period['start']} to {period['end']}",
                currency=actuals["currency"],
                as_of=period["end"],
                query={"days_forward": days_forward, "cost_metric": cost_metric},
                row_count=actuals["record_count"],
                cost_metric=cost_metric,
            ),
            default=str,
        )

    scope_path = _subscription_scope(scope)
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=1)
    end = now + timedelta(days=days_forward)
    body = {
        "type": "AmortizedCost" if include_amortized else "ActualCost",
        "timeframe": "Custom",
        "timePeriod": {
            "from": start.strftime("%Y-%m-%dT00:00:00+00:00"),
            "to": end.strftime("%Y-%m-%dT23:59:59+00:00"),
        },
        "dataset": {
            "granularity": "Daily",
            "aggregation": {"totalCost": {"name": "Cost", "function": "Sum"}},
        },
        "includeActualCost": True,
        "includeFreshPartialCost": False,
    }
    result = _arm_request(
        "POST",
        f"{scope_path}/providers/Microsoft.CostManagement/forecast",
        "2023-11-01",
        body=body,
    )
    from services.provenance import with_provenance

    result = with_provenance(
        result,
        source="azure-cost-management-forecast",
        scope=scope_path,
        window=f"{start.date().isoformat()} to {end.date().isoformat()}",
        as_of=end.isoformat(),
        query={"type": body["type"], "days_forward": days_forward},
        cost_metric="EffectiveCost" if include_amortized else "BilledCost",
    )
    return json.dumps(result, default=str)


def list_dimensions(scope: Optional[str] = None) -> str:
    """List cost dimensions available for grouping or filtering cost queries.

    Mirrors the ARM MCP `list_dimensions` tool. Use before query_costs to learn
    what you can group by (e.g. ServiceName, ResourceGroupName, ResourceLocation).

    Args:
        scope: Ignored for the static list; accepted for ARM compatibility.

    Returns:
        JSON string with the list of supported dimension names.
    """
    return json.dumps({"dimensions": VALID_DIMENSIONS})


# ---------------------------------------------------------------------------
# Cost Management — budgets & alerts
# ---------------------------------------------------------------------------

def list_budgets(scope: Optional[str] = None) -> str:
    """List Cost Management budgets at a scope with current spend vs limit.

    Mirrors the ARM MCP `list_budgets` tool.

    Args:
        scope: Full Azure scope path. Defaults to the configured subscription.

    Returns:
        JSON string with the budgets and their current/forecasted spend.
    """
    scope_path = _subscription_scope(scope)
    result = _arm_request(
        "GET",
        f"{scope_path}/providers/Microsoft.Consumption/budgets",
        "2023-11-01",
    )
    return json.dumps(result, default=str)


def get_budget(budget_name: str, scope: Optional[str] = None) -> str:
    """Get the details of a specific budget, including spend, forecast, and notifications.

    Mirrors the ARM MCP `get_budget` tool.

    Args:
        budget_name: Exact budget name (as returned by list_budgets).
        scope: Full Azure scope path. Defaults to the configured subscription.

    Returns:
        JSON string with the budget detail.
    """
    if not budget_name:
        return json.dumps({"error": "budget_name is required"})
    scope_path = _subscription_scope(scope)
    result = _arm_request(
        "GET",
        f"{scope_path}/providers/Microsoft.Consumption/budgets/{budget_name}",
        "2023-11-01",
    )
    return json.dumps(result, default=str)


def create_budget(
    budget_name: str,
    amount: float,
    contact_emails: List[str],
    time_grain: str = "Monthly",
    first_threshold_percent: float = 80.0,
    second_threshold_percent: float = 100.0,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    scope: Optional[str] = None,
) -> str:
    """Create or update a Cost Management budget with threshold email notifications. (WRITE)

    Compatibility entry point only. Always returns an error without Azure calls.

    Args:
        budget_name: Name for the budget.
        amount: Budget amount in the billing currency.
        contact_emails: Emails to notify when thresholds are crossed.
        time_grain: "Monthly", "Quarterly", or "Annually". Default Monthly.
        first_threshold_percent: First alert threshold (% of amount). Default 80.
        second_threshold_percent: Second alert threshold (% of amount). Default 100.
        start_date: Budget start (YYYY-MM-DD). Defaults to the first of this month.
        end_date: Budget end (YYYY-MM-DD). Defaults to 5 years after start.
        scope: Full Azure scope path. Defaults to the configured subscription.

    Returns:
        JSON string with the created/updated budget, or an error.
    """
    return json.dumps({"error": "Budget creation is disabled: no supported approval path exists. "
                                "Create or update the budget in Azure Portal with authorized approval."})


def list_alerts(scope: Optional[str] = None) -> str:
    """List Cost Management alerts and anomaly notifications at a scope.

    Mirrors the ARM MCP `list_alerts` tool. Use for "Are there any unusual cost
    spikes this month?".

    Args:
        scope: Full Azure scope path. Defaults to the configured subscription.

    Returns:
        JSON string with the cost alerts.
    """
    scope_path = _subscription_scope(scope)
    result = _arm_request(
        "GET",
        f"{scope_path}/providers/Microsoft.CostManagement/alerts",
        "2023-08-01",
    )
    return json.dumps(result, default=str)


# ---------------------------------------------------------------------------
# Cost Management — reservations & savings plans
# ---------------------------------------------------------------------------

def list_benefit_utilization(billing_account_id: Optional[str] = None) -> str:
    """Show reservation and savings-plan utilization.

    Mirrors the ARM MCP `list_benefit_utilization` tool. Reservation/savings-plan
    utilization is exposed at the billing-account scope (EA/MCA); pass the
    billing account id when available.

    Args:
        billing_account_id: Billing account id. If omitted, attempts the
            configured AZURE_BILLING_ACCOUNT_ID.

    Returns:
        JSON string with utilization summaries, or guidance if no billing scope.
    """
    from services.cost_data_source import get_cost_data_source

    cost_source = get_cost_data_source()
    if cost_source.is_demo:
        from services.metrics import compute_focus_metrics

        frame = cost_source.load_focus_dataframe()
        metrics = compute_focus_metrics(frame)
        utilization = next(
            (item for item in metrics["kpis"] if item.get("id") == "commitment-utilization"),
            None,
        )
        result = {
            "source": cost_source.name,
            "commitment_utilization": utilization,
            "note": (
                "Utilization is non-computable unless FOCUS usage includes "
                "commitment capacity and consumed-quantity fields."
            ),
        }
        return json.dumps(
            _with_demo_provenance(result, frame, "commitment-utilization"),
            default=str,
        )

    ba = billing_account_id or os.getenv("AZURE_BILLING_ACCOUNT_ID")
    if not ba:
        return json.dumps({
            "error": "billing_account_id required",
            "hint": "Reservation/savings-plan utilization is billing-account scoped. "
                    "Provide an EA/MCA billing account id or set AZURE_BILLING_ACCOUNT_ID.",
        })
    path = (
        f"/providers/Microsoft.Billing/billingAccounts/{ba}"
        f"/providers/Microsoft.CostManagement/benefitUtilizationSummaries"
    )
    result = _arm_request("GET", path, "2024-08-01", params={"grainParameter": "Daily"})
    from services.provenance import with_provenance

    result = with_provenance(
        result,
        source="azure-cost-management",
        scope=f"/providers/Microsoft.Billing/billingAccounts/{ba}",
        as_of=datetime.now(timezone.utc).isoformat(),
        query={"operation": "benefitUtilizationSummaries", "grain": "Daily"},
        cost_metric="EffectiveCost",
    )
    return json.dumps(result, default=str)


def get_benefit_recommendations(scope: Optional[str] = None) -> str:
    """Get reservation / savings-plan purchase recommendations with projected savings.

    Mirrors the ARM MCP `get_benefit_recommendations` tool.

    Args:
        scope: Full Azure scope path (subscription or billing). Defaults to the
            configured subscription.

    Returns:
        JSON string with purchase recommendations.
    """
    from services.cost_data_source import get_cost_data_source

    cost_source = get_cost_data_source()
    if cost_source.is_demo:
        from services.metrics import compute_focus_metrics

        frame = cost_source.load_focus_dataframe()
        metrics = compute_focus_metrics(frame)
        coverage = next(
            (item for item in metrics["kpis"] if item.get("id") == "commitment-coverage"),
            None,
        )
        result = {
            "source": cost_source.name,
            "commitment_coverage": coverage,
            "recommendations": [],
            "note": "Purchase recommendations require Azure reservation inventory not present in demo data.",
        }
        return json.dumps(
            _with_demo_provenance(result, frame, "benefit-recommendations"),
            default=str,
        )

    scope_path = _subscription_scope(scope)
    result = _arm_request(
        "GET",
        f"{scope_path}/providers/Microsoft.CostManagement/benefitRecommendations",
        "2024-08-01",
    )
    from services.provenance import with_provenance

    result = with_provenance(
        result,
        source="azure-cost-management",
        scope=scope_path,
        as_of=datetime.now(timezone.utc).isoformat(),
        query={"operation": "benefitRecommendations"},
        cost_metric="EffectiveCost",
    )
    return json.dumps(result, default=str)


def list_reservation_transactions(
    start_date: str,
    end_date: Optional[str] = None,
    billing_account_id: Optional[str] = None,
) -> str:
    """List reservation/savings-plan purchase, refund, and exchange transactions.

    Mirrors the ARM MCP `list_reservation_transactions` tool. Transactions are
    billing-account scoped (EA/MCA).

    Args:
        start_date: Start of the date range (YYYY-MM-DD), required.
        end_date: End of the range (YYYY-MM-DD). Defaults to today.
        billing_account_id: EA/MCA billing account id. Falls back to
            AZURE_BILLING_ACCOUNT_ID.

    Returns:
        JSON string with the transactions, or guidance if no billing scope.
    """
    if not start_date:
        return json.dumps({"error": "start_date (YYYY-MM-DD) is required"})
    ba = billing_account_id or os.getenv("AZURE_BILLING_ACCOUNT_ID")
    if not ba:
        return json.dumps({
            "error": "billing_account_id required",
            "hint": "Reservation transactions are billing-account scoped (EA/MCA). "
                    "Provide a billing account id or set AZURE_BILLING_ACCOUNT_ID.",
        })
    if not end_date:
        end_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    flt = f"properties/eventDate ge {start_date} AND properties/eventDate le {end_date}"
    path = (
        f"/providers/Microsoft.Billing/billingAccounts/{ba}"
        f"/providers/Microsoft.Consumption/reservationTransactions"
    )
    result = _arm_request("GET", path, "2023-05-01", params={"$filter": flt})
    return json.dumps(result, default=str)


# ---------------------------------------------------------------------------
# Pricing (public, no auth)
# ---------------------------------------------------------------------------

def get_retail_prices(
    sku_name: Optional[str] = None,
    arm_region: Optional[str] = None,
    service_name: Optional[str] = None,
    meter_name: Optional[str] = None,
    price_type: Optional[str] = None,
    currency: str = "USD",
) -> str:
    """Look up public Azure retail (pay-as-you-go) prices. No authentication required.

    Mirrors the ARM MCP `get_retail_prices` tool. Use for "How much is a
    Standard_D4s_v5 VM in East US?".

    Args:
        sku_name: ARM SKU name, e.g. "Standard_D4s_v5".
        arm_region: ARM region, e.g. "eastus", "westeurope".
        service_name: Service name, e.g. "Virtual Machines", "Storage".
        meter_name: Specific meter name to filter by.
        price_type: "Consumption", "Reservation", or "DevTestConsumption".
        currency: ISO currency code for prices. Default "USD".

    Returns:
        JSON string with matching retail price records (capped at 100).
    """
    from services.cost_data_source import demo_mode_enabled

    if demo_mode_enabled():
        from services.cost_data_source import get_cost_data_source

        frame = get_cost_data_source().load_focus_dataframe()
        return json.dumps(
            _with_demo_provenance(
                {"error": "Retail pricing is not included in the demo FOCUS dataset."},
                frame,
                {
                    "sku_name": sku_name,
                    "arm_region": arm_region,
                    "service_name": service_name,
                    "meter_name": meter_name,
                    "price_type": price_type,
                    "currency": currency,
                },
                cost_metric=None,
            ),
            default=str,
        )

    filters = []
    if sku_name:
        filters.append(f"armSkuName eq '{sku_name}'")
    if arm_region:
        filters.append(f"armRegionName eq '{arm_region}'")
    if service_name:
        filters.append(f"serviceName eq '{service_name}'")
    if meter_name:
        filters.append(f"meterName eq '{meter_name}'")
    if price_type:
        filters.append(f"priceType eq '{price_type}'")

    params = {"currencyCode": currency}
    if filters:
        params["$filter"] = " and ".join(filters)

    try:
        items: List[Dict[str, Any]] = []
        url: Optional[str] = _RETAIL_PRICES_URL
        first = True
        # Follow up to a few NextPageLink pages, capping total records.
        while url and len(items) < 100:
            resp = httpx.get(url, params=params if first else None, timeout=60.0)
            first = False
            if resp.status_code >= 400:
                return json.dumps({"error": f"Retail Prices {resp.status_code}", "detail": resp.text[:500]})
            data = resp.json()
            items.extend(data.get("Items", []))
            url = data.get("NextPageLink")
        return json.dumps({"count": len(items[:100]), "items": items[:100]}, default=str)
    except Exception as exc:
        logger.warning("Retail Prices request failed: %s", exc)
        return json.dumps({"error": f"Retail Prices request failed: {exc}"})


# Convenience list of all ARM-modeled cost tools for registration.
ARM_COST_TOOLS = [
    query_costs,
    query_aks_costs,
    forecast_costs,
    list_dimensions,
    list_budgets,
    get_budget,
    list_alerts,
    list_benefit_utilization,
    get_benefit_recommendations,
    list_reservation_transactions,
    get_retail_prices,
]
