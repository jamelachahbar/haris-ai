"""Deterministic aggregation and forecasting for FOCUS-shaped pandas data.

Missing source columns remain explicit as ``None``/``computable=False``; this
module does not infer billed, effective, list, or contracted costs from one
another. Date windows are derived only from dates present in the input.
"""

from __future__ import annotations

import datetime as dt
import json
import math
from typing import Any

import pandas as pd

from services.metrics.kpi_catalog import (
    CAT_RATE, CAT_VISIBILITY, STATUS_INFO, STATUS_NA, compute_kpis,
)

_COST_COLUMNS = ("BilledCost", "EffectiveCost", "ListCost", "ContractedCost")
_COMMITMENT_INVENTORY_PAIRS = (
    ("CommitmentUsedQuantity", "CommitmentTotalQuantity", "quantity"),
    ("CommitmentUsedCost", "CommitmentTotalCost", "cost"),
    ("CommitmentUsed", "CommitmentTotal", "units"),
)


def _is_missing(value: Any) -> bool:
    if value is None:
        return True
    try:
        result = pd.isna(value)
        return bool(result) if not hasattr(result, "__len__") else False
    except (TypeError, ValueError):
        return False


def _number(value: Any) -> float | None:
    if _is_missing(value) or isinstance(value, (dict, list, tuple, bool)):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _sum_column(
    frame: pd.DataFrame, column: str, mask: pd.Series | None = None, *, empty_is_zero: bool = False
) -> float | None:
    if column not in frame.columns:
        return None
    values = pd.to_numeric(frame[column], errors="coerce")
    values = values.where(values.map(lambda value: pd.notna(value) and math.isfinite(float(value))))
    if values.notna().sum() == 0:
        return None
    if mask is not None:
        values = values.loc[mask]
    if values.notna().sum() == 0:
        return 0.0 if empty_is_zero else None
    return float(values.sum())


def _parse_date(value: Any) -> pd.Timestamp | None:
    if _is_missing(value) or isinstance(value, bool):
        return None
    try:
        if isinstance(value, (int, float)):
            number = float(value)
            if not math.isfinite(number):
                return None
            integer = int(number)
            if number == integer and 10_000_000 <= integer <= 99_999_999:
                parsed = pd.to_datetime(str(integer), format="%Y%m%d", errors="coerce", utc=True)
            elif number == integer and 1 <= integer <= 100_000:
                parsed = pd.Timestamp("1899-12-30", tz="UTC") + pd.to_timedelta(integer, unit="D")
            else:
                magnitude = abs(number)
                unit = "ns" if magnitude >= 1e14 else "ms" if magnitude >= 1e11 else "s"
                parsed = pd.to_datetime(number, unit=unit, errors="coerce", utc=True)
        else:
            parsed = pd.to_datetime(value, errors="coerce", utc=True)
        if pd.isna(parsed):
            return None
        return pd.Timestamp(parsed).normalize()
    except (TypeError, ValueError, OverflowError):
        return None


def _date_series(frame: pd.DataFrame) -> pd.Series:
    if "ChargePeriodStart" not in frame.columns:
        return pd.Series([pd.NaT] * len(frame), index=frame.index, dtype="datetime64[ns, UTC]")
    parsed = [_parse_date(value) for value in frame["ChargePeriodStart"].tolist()]
    return pd.Series(pd.to_datetime(parsed, utc=True), index=frame.index)


def _tags_empty(value: Any) -> bool:
    if _is_missing(value):
        return True
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return True
        try:
            value = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            return False
    return isinstance(value, (dict, list, tuple, set)) and len(value) == 0


def _kpi_metric(
    metric_id: str, name: str, value: float | None, *, currency: str, unit: str = "currency",
    formula: str, missing_inputs: list[str] | None = None, detail: str = "",
) -> dict[str, Any]:
    missing = missing_inputs or []
    computable = value is not None
    if value is None:
        display = "—"
    elif unit == "percent":
        display = f"{value * 100:.1f}%"
    else:
        sign = "-" if value < 0 else ""
        display = f"{sign}{currency} {abs(value):,.2f}"
    return {
        "id": metric_id, "name": name, "value": value, "display": display, "unit": unit,
        "formula": formula, "category": CAT_VISIBILITY, "reference": "https://focus.finops.org/",
        "status": STATUS_INFO if computable else STATUS_NA,
        "thresholds": "informational" if computable else "", "computable": computable,
        "missing_inputs": missing, "detail": detail,
    }


def _commitment_utilization(frame: pd.DataFrame) -> dict[str, Any]:
    pair = next((pair for pair in _COMMITMENT_INVENTORY_PAIRS
                 if pair[0] in frame.columns and pair[1] in frame.columns), None)
    used = total = None
    measure = None
    missing: list[str] = []
    if pair is None:
        missing = ["commitment used inventory", "commitment total inventory"]
    else:
        used_col, total_col, measure = pair
        used, total = _sum_column(frame, used_col), _sum_column(frame, total_col)
        if used is None:
            missing.append(used_col)
        if total is None or total <= 0:
            missing.append(total_col if total is None else f"{total_col} > 0")
    value = used / total if used is not None and total is not None and total > 0 else None
    return {
        "id": "commitment-utilization", "name": "Commitment Utilization", "value": value,
        "display": f"{value * 100:.1f}%" if value is not None else "—",
        "unit": "percent", "formula": "Σ commitment used inventory / Σ commitment total inventory",
        "category": CAT_RATE, "reference": "https://www.finops.org/kpi/commitment-utilization-score/",
        "status": STATUS_INFO if value is not None else STATUS_NA,
        "thresholds": "informational" if value is not None else "",
        "computable": value is not None, "missing_inputs": missing,
        "detail": f"Inventory measure: {measure}." if measure else "Usage alone is not commitment inventory.",
        "used": used, "total": total, "measure": measure,
    }


def _daily_cost_series(frame: pd.DataFrame, dates: pd.Series, column: str) -> pd.Series:
    """Aggregate finite metric values by valid charge date, independent of row index."""
    if column not in frame.columns:
        return pd.Series(dtype="float64")
    totals: dict[pd.Timestamp, float] = {}
    for day, raw_cost in zip(dates.tolist(), frame[column].tolist()):
        if _is_missing(day):
            continue
        cost = _number(raw_cost)
        if cost is not None:
            normalized_day = pd.Timestamp(day)
            totals[normalized_day] = totals.get(normalized_day, 0.0) + cost
    if not totals:
        return pd.Series(dtype="float64")
    ordered = sorted(totals.items())
    return pd.Series(
        [amount for _, amount in ordered],
        index=pd.DatetimeIndex([day for day, _ in ordered]),
        dtype="float64",
    )


def _forecast(daily: pd.Series, horizon_days: int) -> dict[str, Any]:
    if daily.empty:
        return {"horizon_days": horizon_days, "simple_linear": None, "seasonal_naive": None,
                "missing_inputs": ["ChargePeriodStart", "EffectiveCost"]}
    dates = list(daily.index)
    values = [float(value) for value in daily.tolist()]
    origin = dates[-1]
    xs = [(date - dates[0]).days for date in dates]
    if len(values) == 1:
        slope, intercept = 0.0, values[0]
    else:
        mean_x = sum(xs) / len(xs)
        mean_y = sum(values) / len(values)
        denominator = sum((x - mean_x) ** 2 for x in xs)
        slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, values)) / denominator if denominator else 0.0
        intercept = mean_y - slope * mean_x
    linear_values = [intercept + slope * ((origin - dates[0]).days + offset)
                     for offset in range(1, horizon_days + 1)]
    by_weekday: dict[int, list[float]] = {}
    for date, value in zip(dates, values):
        by_weekday.setdefault(date.weekday(), []).append(value)
    mean_daily = sum(values) / len(values)
    seasonal_values = [sum(by_weekday.get((origin + dt.timedelta(days=offset)).weekday(), [mean_daily]))
                       / len(by_weekday.get((origin + dt.timedelta(days=offset)).weekday(), [mean_daily]))
                       for offset in range(1, horizon_days + 1)]
    return {
        "horizon_days": horizon_days,
        "simple_linear": {"total": float(sum(linear_values)), "daily_values": linear_values,
                          "method": "least-squares trend over observed daily points; one point is flat"},
        "seasonal_naive": {"total": float(sum(seasonal_values)), "daily_values": seasonal_values,
                           "method": "mean observed spend for the forecast weekday; overall mean if unavailable"},
        "missing_inputs": [],
    }


def _period_comparison(frame: pd.DataFrame, dates: pd.Series, period_days: int) -> dict[str, Any]:
    valid = dates.notna()
    effective = _sum_column(frame, "EffectiveCost")
    if effective is None:
        return {"current": None, "previous": None, "delta": None, "delta_percent": None,
                "missing_inputs": ["EffectiveCost", "ChargePeriodStart"]}
    if not valid.any():
        return {"current": None, "previous": None, "delta": None, "delta_percent": None,
                "missing_inputs": ["ChargePeriodStart"]}
    end = dates.loc[valid].max()
    length = max(1, period_days)
    current_start = end - pd.Timedelta(days=length - 1)
    previous_end = current_start - pd.Timedelta(days=1)
    previous_start = previous_end - pd.Timedelta(days=length - 1)
    current_mask = dates.between(current_start, end)
    previous_mask = dates.between(previous_start, previous_end)
    current = _sum_column(frame, "EffectiveCost", current_mask)
    previous = _sum_column(frame, "EffectiveCost", previous_mask)
    delta = current - previous if current is not None and previous is not None else None
    percent = delta / previous if delta is not None and previous not in (None, 0) else None
    return {
        "current_window": {"start": current_start.date().isoformat(), "end": end.date().isoformat()},
        "previous_window": {"start": previous_start.date().isoformat(), "end": previous_end.date().isoformat()},
        "current": current, "previous": previous, "delta": delta, "delta_percent": percent,
        "missing_inputs": [] if delta is not None else ["EffectiveCost in both comparison periods"],
    }


def _top_n(frame: pd.DataFrame, top_n: int) -> dict[str, Any]:
    candidates = [column for column in ("ResourceName", "ResourceId", "ServiceName")
                  if column in frame.columns]
    dimension = next((column for column in candidates
                      if any(not _is_missing(value) and str(value).strip()
                             for value in frame[column].tolist())),
                     candidates[0] if candidates else None)
    if dimension is None:
        return {"dimension": None, "items": [], "missing_inputs": ["ResourceName, ResourceId, or ServiceName"]}
    if "EffectiveCost" not in frame.columns:
        return {"dimension": dimension, "items": [], "missing_inputs": ["EffectiveCost"]}
    values = pd.to_numeric(frame["EffectiveCost"], errors="coerce")
    grouped: dict[str, float] = {}
    for key, value in zip(frame[dimension].tolist(), values.tolist()):
        amount = _number(value)
        if amount is not None:
            label = str(key).strip() if not _is_missing(key) and str(key).strip() else "(unknown)"
            grouped[label] = grouped.get(label, 0.0) + amount
    ranked = sorted(grouped.items(), key=lambda item: (-item[1], item[0]))
    denominator = sum(grouped.values())
    running = 0.0
    items = []
    for rank, (label, amount) in enumerate(ranked[:top_n], 1):
        running += amount
        share = amount / denominator if denominator > 0 else None
        cumulative = running / denominator if denominator > 0 else None
        items.append({"rank": rank, "name": label, "effective_cost": amount,
                      "share": share, "cumulative_share": cumulative})
    missing = [] if items else ["numeric EffectiveCost"]
    return {
        "dimension": dimension, "items": items,
        "unattributed_effective_cost": grouped.get("(unknown)", 0.0),
        "missing_inputs": missing,
    }



def _service_category_breakdown(frame: pd.DataFrame) -> list[dict[str, Any]]:
    """Summarize each observed FOCUS ServiceCategory with distinct cost metrics."""
    if "ServiceCategory" not in frame.columns:
        return []
    categories: dict[str | None, list[int]] = {}
    for position, category in enumerate(frame["ServiceCategory"].tolist()):
        key = None if _is_missing(category) else str(category)
        categories.setdefault(key, []).append(position)

    records: list[dict[str, Any]] = []
    for category, positions in categories.items():
        group = frame.iloc[positions]
        records.append({
            "category": category,
            "effective": _sum_column(group, "EffectiveCost"),
            "billed": _sum_column(group, "BilledCost"),
            "list": _sum_column(group, "ListCost"),
            "items": len(positions),
        })
    records.sort(key=lambda item: (
        item["effective"] is None,
        -(item["effective"] or 0.0),
        item["category"] is None,
        item["category"] or "",
    ))
    return records


def _daily_trend(frame: pd.DataFrame, dates: pd.Series) -> list[dict[str, Any]]:
    """Return ascending [{date, effective, billed}] records for observed dates."""
    if "ChargePeriodStart" not in frame.columns or dates.notna().sum() == 0:
        return []
    positions_by_day: dict[pd.Timestamp, list[int]] = {}
    for position, day in enumerate(dates.tolist()):
        if not _is_missing(day):
            positions_by_day.setdefault(pd.Timestamp(day), []).append(position)
    trend: list[dict[str, Any]] = []
    for day in sorted(positions_by_day):
        group = frame.iloc[positions_by_day[day]]
        trend.append({
            "date": day.date().isoformat(),
            "effective": _sum_column(group, "EffectiveCost"),
            "billed": _sum_column(group, "BilledCost"),
        })
    return trend

def compute_focus_metrics(
    df: pd.DataFrame,
    *,
    currency: str = "USD",
    forecast_days: int = 30,
) -> dict[str, Any]:
    """Compute deterministic cost metrics from a FOCUS-shaped DataFrame.

    Cost columns are independently summed; absent or entirely invalid columns
    return ``None``. Date windows use ``ChargePeriodStart`` values actually
    present in the frame. No current wall-clock time or external data is used.
    """
    if not isinstance(df, pd.DataFrame):
        raise TypeError("df must be a pandas.DataFrame")
    if isinstance(forecast_days, bool) or not isinstance(forecast_days, int) or forecast_days < 1:
        raise ValueError("forecast_days must be a positive integer")
    if len(df.columns) == 0:
        frame = df.copy()
    else:
        frame = df
    totals = {column: _sum_column(frame, column) for column in _COST_COLUMNS}
    dates = _date_series(frame)
    valid_dates = dates.dropna()
    first = valid_dates.min() if not valid_dates.empty else None
    last = valid_dates.max() if not valid_dates.empty else None
    day_count = int(valid_dates.nunique())
    date_info = {"start": first.date().isoformat() if first is not None else None,
                 "end": last.date().isoformat() if last is not None else None, "day_count": day_count,
                 "missing_inputs": [] if day_count else ["ChargePeriodStart"]}

    agg: dict[str, Any] = {
        "total_effective": totals["EffectiveCost"], "total_billed": totals["BilledCost"],
        "total_list": totals["ListCost"], "total_contracted": totals["ContractedCost"],
        "day_count": day_count if day_count else None,
    }
    if "Tags" in frame.columns:
        untagged = pd.Series([_tags_empty(value) for value in frame["Tags"].tolist()], index=frame.index)
        agg["untagged_effective"] = _sum_column(
            frame, "EffectiveCost", untagged, empty_is_zero=True
        )
    if "CommitmentDiscountId" in frame.columns:
        committed = frame["CommitmentDiscountId"].map(lambda value: not _is_missing(value) and bool(str(value).strip()))
        agg["committed_effective"] = _sum_column(
            frame, "EffectiveCost", committed, empty_is_zero=True
        )
    if "ChargeCategory" in frame.columns:
        credits = frame["ChargeCategory"].astype("string").str.casefold().isin(["credit", "refund"])
        agg["credits_effective"] = _sum_column(
            frame, "EffectiveCost", credits, empty_is_zero=True
        )
    kpis = compute_kpis(agg, currency=currency)

    horizon = forecast_days
    observed_by_metric = {
        metric: _daily_cost_series(frame, dates, metric) for metric in _COST_COLUMNS
    }
    observed_daily = observed_by_metric["EffectiveCost"]
    forecast = _forecast(observed_daily, horizon)
    forecasts_by_metric: dict[str, dict[str, Any] | None] = {
        metric: (
            {
                "linear": metric_forecast["simple_linear"],
                "seasonal_naive": metric_forecast["seasonal_naive"],
                "horizon_days": horizon,
                "missing_inputs": metric_forecast["missing_inputs"],
            }
            if not observed_by_metric[metric].empty
            else None
        )
        for metric in _COST_COLUMNS
        for metric_forecast in [_forecast(observed_by_metric[metric], horizon)]
    }
    if observed_daily.empty:
        unavailable = []
        if not day_count:
            unavailable.append("ChargePeriodStart with valid dates")
        if totals["EffectiveCost"] is None:
            unavailable.append("EffectiveCost with numeric values")
        elif day_count:
            unavailable.append("EffectiveCost on dated rows")
        forecast["missing_inputs"] = unavailable
    if totals["EffectiveCost"] is None or day_count == 0:
        daily_burn = None
        run_rate = None
    else:
        daily_burn = float(totals["EffectiveCost"] / day_count)
        run_rate = daily_burn * 30
    kpis.append(_kpi_metric("run-rate", "30-Day Run-Rate", daily_burn * 30 if daily_burn is not None else None,
                            currency=currency, formula="mean observed daily EffectiveCost × 30",
                            missing_inputs=forecast["missing_inputs"],
                            detail="Based only on observed cost dates."))

    mtd: dict[str, Any] = {"month": None, "start": None, "end": None, "totals": {c: None for c in _COST_COLUMNS},
                           "missing_inputs": ["ChargePeriodStart"] if last is None else []}
    if last is not None:
        month_start = last.replace(day=1)
        month_mask = dates.between(month_start, last)
        mtd = {"month": last.strftime("%Y-%m"), "start": month_start.date().isoformat(),
               "end": last.date().isoformat(),
               "totals": {column: _sum_column(frame, column, month_mask) for column in _COST_COLUMNS},
               "missing_inputs": []}
    mtd_effective = mtd["totals"]["EffectiveCost"]
    kpis.append(_kpi_metric("mtd-effective-cost", "Month-to-Date Effective Cost", mtd_effective,
                            currency=currency, formula="Σ EffectiveCost in month containing latest observed date",
                            missing_inputs=["EffectiveCost"] if mtd_effective is None else []))

    linear_total = forecast["simple_linear"]["total"] if forecast["simple_linear"] else None
    seasonal_total = forecast["seasonal_naive"]["total"] if forecast["seasonal_naive"] else None
    kpis.extend([
        _kpi_metric(f"forecast-linear-{horizon}d", f"{horizon}-Day Linear Forecast", linear_total, currency=currency,
                    formula=f"sum of {horizon} daily least-squares trend estimates",
                    missing_inputs=forecast["missing_inputs"]),
        _kpi_metric(f"forecast-seasonal-naive-{horizon}d", f"{horizon}-Day Seasonal-Naive Forecast", seasonal_total,
                    currency=currency, formula=f"sum of historical same-weekday means for {horizon} forecast dates",
                    missing_inputs=forecast["missing_inputs"]),
    ])

    period_days = ((last - first).days + 1) // 2 if first is not None and last is not None else 0
    comparison = _period_comparison(frame, dates, period_days)
    kpis.append(_kpi_metric("period-over-period-delta", "Period-over-Period Effective Cost Delta",
                            comparison.get("delta"), currency=currency,
                            formula="current equal-length window EffectiveCost − preceding window EffectiveCost",
                            missing_inputs=comparison.get("missing_inputs", [])))
    if daily_burn is not None:
        kpis.append(_kpi_metric("daily-burn-rate", "Daily Burn Rate", daily_burn, currency=currency,
                                formula="Σ observed daily EffectiveCost / observed cost days",
                                detail=f"Average over {day_count} distinct ChargePeriodStart day(s)."))
    utilization = _commitment_utilization(frame)
    kpis.append(utilization)

    ranked = _top_n(frame, 10)
    full_ranking = _top_n(frame, max(10, len(frame)))
    items = full_ranking["items"]
    pareto = {"dimension": ranked["dimension"], "items": items,
              "threshold": 0.8, "reaches_threshold": any(item["cumulative_share"] is not None
                                                           and item["cumulative_share"] >= 0.8 for item in items),
              "missing_inputs": ranked["missing_inputs"]}
    if not any(item["cumulative_share"] is not None for item in items):
        pareto["reaches_threshold"] = None

    linear_forecast = forecast["simple_linear"]
    forecast_result = {
        "linear": linear_forecast,
        "simple_linear": linear_forecast,
        "seasonal_naive": forecast["seasonal_naive"],
        "by_metric": forecasts_by_metric,
        "horizon_days": horizon,
        "missing_inputs": forecast["missing_inputs"],
    }
    month_to_date = mtd
    period_over_period_result = comparison if comparison.get("delta") is not None else None
    by_service_category = _service_category_breakdown(frame)
    daily_trend = _daily_trend(frame, dates)

    return {
        "currency": currency, "row_count": int(len(frame)), "date_range": date_info,
        "totals": totals, "totals_by_metric": dict(totals), "kpis": kpis,
        "daily_burn_rate": daily_burn, "run_rate": run_rate,
        "month_to_date": month_to_date, "commitment_utilization": utilization,
        "by_service_category": by_service_category, "daily_trend": daily_trend,
        "daily": {"observations": [{"date": date.date().isoformat(), "effective_cost": float(value)}
                                    for date, value in observed_daily.items()],
                  "daily_burn_rate": daily_burn, "run_rate_30d": run_rate,
                  "missing_inputs": forecast["missing_inputs"]},
        "mtd": mtd, "forecast": forecast_result, "top_n": ranked, "pareto": pareto,
        "period_over_period": period_over_period_result,
        "available_columns": sorted(str(column) for column in frame.columns),
        "missing_cost_columns": [column for column in _COST_COLUMNS if column not in frame.columns],
        "missing_cost_data": [column for column, value in totals.items() if value is None],
    }


__all__ = ["compute_focus_metrics"]
