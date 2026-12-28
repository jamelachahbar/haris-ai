"""Deterministic cost forecasts and budget variance over local or live cost data."""

from __future__ import annotations

import calendar
import json
import math
import os
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

try:
    from agent_framework import tool
except ImportError:  # pragma: no cover - keeps tools testable without the agent framework
    def tool(*dargs: Any, **dkwargs: Any):
        if dargs and callable(dargs[0]) and not dkwargs:
            return dargs[0]

        def decorate(function):
            return function

        return decorate

from user_functions.finops_demo_data import (
    demo_mode_enabled,
    demo_reference_now,
    filter_demo_rows_by_scope,
    load_demo_cost_rows,
    provenance,
)

_Z_95 = 1.96
_BUDGET_FIELDS = ("MonthlyBudget", "BudgetAmount", "BudgetLimit", "monthly_budget", "budget_amount")


def _error(message: str, scope: str | None, window: str) -> dict[str, Any]:
    return {
        "error": message,
        "provenance": provenance(
            "local-focus-demo" if demo_mode_enabled() else "azure-cost-management",
            scope or ("local demo dataset" if demo_mode_enabled() else "configured Azure scope"),
            window,
        ),
    }


def _month_key(value: Any) -> str | None:
    if isinstance(value, (datetime, date)):
        return value.strftime("%Y-%m")
    if isinstance(value, (int, float)):
        value = str(int(value))
    text = str(value or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}", text):
        return text if 1 <= int(text[5:7]) <= 12 else None
    if len(text) == 6 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}"
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).strftime("%Y-%m")
    except ValueError:
        return None


def _row_month(row: dict[str, Any]) -> str | None:
    for field in ("ChargePeriodStart", "UsageDate", "BillingPeriodStart", "BillingPeriod"):
        if row.get(field) not in (None, ""):
            month = _month_key(row[field])
            if month:
                return month
    return None


def _row_cost(row: dict[str, Any], cost_field: str) -> float | None:
    value = row.get(cost_field)
    if value in (None, "") and cost_field == "EffectiveCost":
        value = row.get("BilledCost")
    try:
        cost = float(value)
    except (TypeError, ValueError):
        return None
    return cost if math.isfinite(cost) else None


def _currency(rows: list[dict[str, Any]]) -> str:
    currencies = {
        str(row.get("BillingCurrency") or row.get("Currency") or "").strip()
        for row in rows
        if row.get("BillingCurrency") or row.get("Currency")
    }
    return next(iter(currencies)) if len(currencies) == 1 else "unknown"


def _live_cost_rows(
    scope: str | None, history_months: int, cost_field: str
) -> tuple[list[dict[str, Any]], str | None]:
    from user_functions.azure_cost_management import get_azure_cost_management_data

    days_back = min(365, max(31, history_months * 31))
    result = get_azure_cost_management_data(
        scope=scope,
        granularity="Daily",
        group_by=[],
        days_back=days_back,
        include_amortized=cost_field == "EffectiveCost",
    )
    if result.get("error"):
        return [], str(result["error"])
    rows = [
        {
            "ChargePeriodStart": item.get("date"),
            cost_field: item.get("cost"),
            "BillingCurrency": result.get("currency", "unknown"),
        }
        for item in result.get("daily_costs", [])
        if item.get("date") is not None
    ]
    if not rows:
        return [], "Azure Cost Management returned no dated cost rows for the requested history."
    today = datetime.now(timezone.utc).date()
    start_date = today - timedelta(days=days_back)
    first_month = start_date.strftime("%Y-%m")
    if start_date.day > 1 and first_month < today.strftime("%Y-%m"):
        month_days = calendar.monthrange(start_date.year, start_date.month)[1]
        covered_days = month_days - start_date.day + 1
        normalization = month_days / covered_days
        for row in rows:
            if _row_month(row) == first_month:
                amount = _row_cost(row, cost_field)
                if amount is not None:
                    row[cost_field] = amount * normalization
                    row["_partial_month_normalized"] = True
    return rows, None


def _load_rows(
    scope: str | None, history_months: int, cost_field: str
) -> tuple[list[dict[str, Any]], dict[str, str] | None, str | None]:
    today = datetime.now(timezone.utc).date()
    if demo_mode_enabled():
        rows, source_path = load_demo_cost_rows()
        if not rows or not source_path:
            return [], None, (
                "Demo mode is enabled but no local cost data was found. Add a CSV or Parquet "
                "file under src/backend/demo/data/ and retry."
            )
        if scope:
            rows = filter_demo_rows_by_scope(rows, scope)
            if not rows:
                return [], None, "No local demo cost rows matched the requested scope; verify scope fields."
        currencies = {
            str(row.get("BillingCurrency") or row.get("Currency") or "").strip().upper()
            for row in rows
            if row.get("BillingCurrency") or row.get("Currency")
        }
        if len(currencies) > 1:
            return [], None, "Mixed-currency demo cost rows cannot be combined into a single forecast or budget variance."
        source = f"local-demo:{source_path}"
        # Anchor "today" to the dataset's own latest date, not the real wall clock,
        # so "current month" forecasts/budgets line up with the fixed demo window.
        today = demo_reference_now(rows).date()
    else:
        rows, error = _live_cost_rows(scope, history_months, cost_field)
        if error:
            return [], None, error
        source = "azure-cost-management"
    source_provenance = provenance(
        source=source,
        scope=scope or ("local demo dataset" if demo_mode_enabled() else "configured Azure scope"),
        window=f"history through {today.isoformat()}",
        currency=_currency(rows),
    )
    return rows, source_provenance, None


def _monthly_totals(rows: list[dict[str, Any]], cost_field: str) -> dict[str, float]:
    totals: dict[str, float] = {}
    for row in rows:
        month, cost = _row_month(row), _row_cost(row, cost_field)
        if month is not None and cost is not None:
            totals[month] = totals.get(month, 0.0) + cost
    return totals


def _month_offset(month: str, offset: int) -> str:
    year, month_number = (int(part) for part in month.split("-"))
    index = year * 12 + month_number - 1 + offset
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def _forecast_points(
    rows: list[dict[str, Any]], *, months_ahead: int, history_months: int,
    cost_field: str, today: date,
) -> tuple[list[dict[str, Any]], str | None]:
    totals = _monthly_totals(rows, cost_field)
    if not totals:
        return [], f"No valid dated {cost_field} or BilledCost values were found in the cost data."
    current_month = today.strftime("%Y-%m")
    historical = sorted(month for month in totals if month < current_month)[-history_months:]
    if not historical:
        return [], "Forecast requires at least one completed historical month before the current month."

    daily_rates = [
        totals[month] / calendar.monthrange(*map(int, month.split("-")))[1]
        for month in historical
    ]
    mean_index = (len(daily_rates) - 1) / 2
    mean_rate = sum(daily_rates) / len(daily_rates)
    denominator = sum((index - mean_index) ** 2 for index in range(len(daily_rates)))
    slope = (
        sum((index - mean_index) * (rate - mean_rate) for index, rate in enumerate(daily_rates)) / denominator
        if denominator else 0.0
    )
    intercept = mean_rate - slope * mean_index
    residuals = [
        rate - (intercept + slope * index)
        for index, rate in enumerate(daily_rates)
    ]
    residual_stddev = (
        math.sqrt(sum(value ** 2 for value in residuals) / (len(residuals) - 1))
        if len(residuals) > 1 else None
    )
    seasonal_rates: dict[int, list[float]] = {}
    for month, rate in zip(historical, daily_rates):
        seasonal_rates.setdefault(int(month[5:7]), []).append(rate)
    current_actual = totals.get(current_month, 0.0)
    days_remaining = calendar.monthrange(today.year, today.month)[1] - today.day
    points = []
    for offset in range(months_ahead):
        month = _month_offset(current_month, offset)
        days_in_month = calendar.monthrange(*map(int, month.split("-")))[1]
        actual = current_actual if offset == 0 else 0.0
        forecast_days = days_remaining if offset == 0 else days_in_month
        seasonal = seasonal_rates.get(int(month[5:7]), [daily_rates[-1]])
        seasonal_naive = sum(seasonal) / len(seasonal)
        linear = max(0.0, intercept + slope * (len(daily_rates) + offset))
        daily_forecast = (seasonal_naive + linear) / 2
        projected = actual + daily_forecast * forecast_days
        uncertainty = _Z_95 * residual_stddev * forecast_days if residual_stddev is not None else None
        points.append({
            "month": month,
            "actual_to_date": round(actual, 2),
            "forecast": round(projected, 2),
            "lower_bound": round(max(0.0, projected - uncertainty), 2) if uncertainty is not None else None,
            "upper_bound": round(projected + uncertainty, 2) if uncertainty is not None else None,
            "band_available": uncertainty is not None,
        })
    return points, None


def _prepare_forecast(
    *, months_ahead: int, history_months: int, scope: str | None, cost_field: str,
) -> dict[str, Any]:
    if not 1 <= months_ahead <= 12:
        return _error("months_ahead must be between 1 and 12.", scope, "invalid forecast window")
    if not 1 <= history_months <= 12:
        return _error("history_months must be between 1 and 12.", scope, "invalid history window")
    if cost_field not in {"EffectiveCost", "BilledCost"}:
        return _error("cost_field must be EffectiveCost or BilledCost.", scope, "invalid cost field")
    rows, source_provenance, error = _load_rows(scope, history_months, cost_field)
    if error:
        return _error(error, scope, f"history_months={history_months}")
    # Prefer the real wall clock for "today" so forecasts behave normally.
    # Only anchor to the dataset's own latest date (demo_reference_now) as a
    # fallback when the real wall clock leaves no historical month before the
    # current one, i.e. the committed demo snapshot and the real clock are in
    # the same calendar month.
    today = datetime.now(timezone.utc).date()
    points, error = _forecast_points(
        rows, months_ahead=months_ahead, history_months=history_months,
        cost_field=cost_field, today=today,
    )
    if error and demo_mode_enabled():
        fallback_today = demo_reference_now(rows).date()
        if fallback_today != today:
            fallback_points, fallback_error = _forecast_points(
                rows, months_ahead=months_ahead, history_months=history_months,
                cost_field=cost_field, today=fallback_today,
            )
            if not fallback_error:
                today, points, error = fallback_today, fallback_points, None
    if error:
        return _error(error, scope, f"history_months={history_months}")
    if source_provenance is None:
        return _error("Cost-source provenance could not be established.", scope, "unknown")
    source_provenance["window"] = f"{points[0]['month']} through {points[-1]['month']} forecast"
    return {
        "months_ahead": months_ahead,
        "cost_field": cost_field,
        "forecasts": points,
        "confidence_method": (
            "Seasonal-naive daily-rate baseline blended equally with a least-squares linear trend. "
            "Approximate 95% band uses historical trend-residual standard deviation scaled to forecast days; "
            "requires at least two completed months."
        ),
        "limitations": [
            "Forecast uses available same-calendar-month daily rates when present, otherwise the latest completed month, blended with a linear trend; it is not a calibrated Holt-Winters model.",
            "Historical costs do not include the current month except for its observed actual-to-date amount.",
            *(
                ["The oldest live history month was partial; its observed cost was normalized by covered calendar days."]
                if any(row.get("_partial_month_normalized") for row in rows) else []
            ),
        ],
        "provenance": source_provenance,
    }


@tool(description=(
    "Forecast month-end spend from local demo FOCUS data or live Azure Cost Management daily costs. "
    "Returns actual-to-date, projected total, approximate confidence band when two or more completed "
    "months exist, and source provenance."
))
def forecast_month_end(
    scope: str | None = None, history_months: int = 6, cost_field: str = "EffectiveCost",
) -> dict[str, Any]:
    """Forecast total spend through the current calendar month's end."""
    return _prepare_forecast(
        months_ahead=1, history_months=history_months, scope=scope, cost_field=cost_field,
    )


@tool(name="forecast_monthly_costs", description=(
    "Forecast monthly spend from the current month-end through the requested horizon (1-12 months, "
    "including the current month). Uses local demo data or live Azure Cost Management daily costs."
))
def forecast_costs(
    months_ahead: int = 3, history_months: int = 6, scope: str | None = None,
    cost_field: str = "EffectiveCost",
) -> dict[str, Any]:
    """Return one projected spend total per month, starting with this month."""
    return _prepare_forecast(
        months_ahead=months_ahead, history_months=history_months, scope=scope, cost_field=cost_field,
    )


@tool(description=(
    "Return approximate 95% historical-variability bands for each forecast month. Bands are "
    "unavailable, not fabricated, when fewer than two completed months are available."
))
def forecast_confidence_bands(
    months_ahead: int = 3, history_months: int = 6, scope: str | None = None,
    cost_field: str = "EffectiveCost",
) -> dict[str, Any]:
    """Return lower/upper forecast bounds and disclose when history is insufficient."""
    result = _prepare_forecast(
        months_ahead=months_ahead, history_months=history_months, scope=scope, cost_field=cost_field,
    )
    if "error" in result:
        return result
    return {
        "confidence_method": result["confidence_method"],
        "bands": [{
            "month": item["month"], "lower_bound": item["lower_bound"],
            "upper_bound": item["upper_bound"], "available": item["band_available"],
        } for item in result["forecasts"]],
        "provenance": result["provenance"],
        "limitations": result["limitations"],
    }


@tool(description=(
    "Compare current-month spend with a user-supplied or locally configured monthly budget. "
    "In demo mode, budget may come from HARIS_DEMO_MONTHLY_BUDGET or budget fields in local rows. "
    "Live actuals come from Azure Cost Management; no budget is invented."
))
def calculate_budget_variance(
    budget_amount: float | None = None, scope: str | None = None,
    cost_field: str = "EffectiveCost", budget_name: str | None = None,
) -> dict[str, Any]:
    """Calculate current-month actual spend against an explicitly configured budget."""
    if cost_field not in {"EffectiveCost", "BilledCost"}:
        return {"error": "cost_field must be EffectiveCost or BilledCost."}
    rows, source_provenance, error = _load_rows(scope, history_months=1, cost_field=cost_field)
    if error:
        return {"error": error}
    amount = budget_amount
    if amount is None and demo_mode_enabled():
        configured = os.getenv("HARIS_DEMO_MONTHLY_BUDGET")
        if configured:
            try:
                amount = float(configured)
            except ValueError:
                return {"error": "HARIS_DEMO_MONTHLY_BUDGET must be a numeric monthly budget."}
        else:
            row_budgets = set()
            for row in rows:
                for field in _BUDGET_FIELDS:
                    if row.get(field) not in (None, ""):
                        try:
                            row_budgets.add(float(row[field]))
                        except (TypeError, ValueError):
                            return {"error": f"Local budget field {field} must be numeric."}
            if len(row_budgets) == 1:
                amount = row_budgets.pop()
            elif len(row_budgets) > 1:
                return {"error": "Local cost rows contain conflicting monthly budget values."}
    budget_source = "user-supplied"
    if amount is None and not demo_mode_enabled():
        try:
            from user_functions.arm_cost_tools import list_budgets

            response = json.loads(list_budgets(scope))
        except (ImportError, json.JSONDecodeError, TypeError, ValueError):
            return {"error": "Azure Budgets could not be read. Supply budget_amount or check Azure access."}
        if response.get("error"):
            return {"error": f"Azure Budgets query failed: {response['error']}"}
        budgets = response.get("value", [])
        if not isinstance(budgets, list):
            return {"error": "Azure Budgets returned an unexpected response; supply budget_amount."}
        monthly = [
            item for item in budgets
            if isinstance(item, dict)
            and str(item.get("properties", {}).get("timeGrain", "")).casefold() == "monthly"
        ]
        if budget_name:
            monthly = [
                item for item in monthly
                if str(item.get("name", "")).casefold() == budget_name.strip().casefold()
            ]
        if len(monthly) != 1:
            if not monthly:
                return {"error": "No matching monthly Azure Budget was found; supply budget_amount or a valid budget_name."}
            return {"error": "Multiple monthly Azure Budgets exist; specify budget_name or pass budget_amount."}
        selected_budget = monthly[0]
        amount = selected_budget.get("properties", {}).get("amount")
        budget_name = str(selected_budget.get("name", ""))
        budget_source = f"azure-budget:{budget_name}"
    if amount is None:
        return {
            "error": "Monthly budget is required. Pass budget_amount; in demo mode, alternatively set "
            "HARIS_DEMO_MONTHLY_BUDGET or include one consistent MonthlyBudget/BudgetAmount value in local rows."
        }
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        return {"error": "budget_amount must be a finite non-negative number."}
    if not math.isfinite(amount) or amount < 0:
        return {"error": "budget_amount must be a finite non-negative number."}

    today = demo_reference_now(rows).date() if demo_mode_enabled() else datetime.now(timezone.utc).date()
    month = today.strftime("%Y-%m")
    actual = sum(
        cost for row in rows if _row_month(row) == month
        if (cost := _row_cost(row, cost_field)) is not None
    )
    variance = actual - amount
    if source_provenance is None:
        return {"error": "Cost-source provenance could not be established."}
    source_provenance["window"] = month
    if budget_source.startswith("azure-budget:"):
        source_provenance["source"] = f"{source_provenance['source']} + {budget_source}"
    return {
        "month": month,
        "budget_name": budget_name,
        "budget": round(amount, 2),
        "actual_to_date": round(actual, 2),
        "variance": round(variance, 2),
        "variance_percent": round(variance / amount * 100, 2) if amount else None,
        "remaining_budget": round(amount - actual, 2),
        "status": "over_budget" if variance > 0 else "within_budget",
        "provenance": source_provenance,
        "limitations": [
            "Comparison is month-to-date; it is not a month-end budget forecast.",
            "Live variance uses actual Azure Cost Management spend and either the selected Azure Budget or a supplied amount.",
        ],
    }


__all__ = [
    "forecast_month_end", "forecast_costs", "forecast_confidence_bands", "calculate_budget_variance",
]
