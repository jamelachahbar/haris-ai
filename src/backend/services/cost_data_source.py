"""Select the configured cost-data source for read-only cost tools."""

from __future__ import annotations

import json
import os
from datetime import timedelta
from pathlib import Path
from typing import Any, Protocol

import pandas as pd

_FOCUS_DIMENSIONS = {
    "ResourceType": ("ResourceType", "x_ResourceType"),
    "ResourceGroupName": ("x_ResourceGroupName",),
    "ResourceLocation": ("RegionName", "RegionId"),
    "ServiceName": ("ServiceName",),
    "MeterCategory": ("ServiceName",),
    "MeterSubCategory": ("SkuDescription", "ChargeDescription"),
    "Meter": ("SkuId", "SkuPriceId"),
    "ChargeType": ("ChargeCategory",),
    "ResourceId": ("ResourceId",),
    "SubscriptionId": ("SubAccountId",),
    "SubscriptionName": ("SubAccountName",),
    "BillingPeriod": ("BillingPeriodStart",),
    "ReservationId": ("CommitmentDiscountId",),
    "ReservationName": ("CommitmentDiscountName",),
    "BenefitId": ("CommitmentDiscountId",),
    "BenefitName": ("CommitmentDiscountName",),
    "PricingModel": ("PricingCategory",),
    "Provider": ("ProviderName",),
}


class CostDataSource(Protocol):
    """Data-source contract shared by live Azure and local demo paths."""

    name: str
    is_demo: bool

    def load_focus_dataframe(self) -> pd.DataFrame: ...

    def query_cost_management(
        self,
        *,
        days_back: int,
        timeframe: str,
        granularity: str,
        group_by: list[str],
        include_amortized: bool,
        resource_types: list[str] | None,
        resource_groups: list[str] | None,
        tags: dict[str, Any] | None,
        scope: str | None,
        export_file: str | None,
    ) -> dict[str, Any]: ...


class DemoCostDataSource:
    """Read the deterministic local FOCUS dataset without Azure credentials."""

    name = "demo-focus"
    is_demo = True

    def __init__(self, path: str | Path | None = None) -> None:
        configured_path = path or os.getenv("HARIS_DEMO_DATA_PATH")
        self._path = Path(configured_path) if configured_path else (
            Path(__file__).resolve().parents[1] / "demo" / "data" / "focus-1.2.parquet"
        )

    def load_focus_dataframe(self) -> pd.DataFrame:
        path = self._path
        if not path.is_file() and path.suffix.lower() == ".parquet":
            csv_path = path.with_suffix(".csv")
            if csv_path.is_file():
                path = csv_path
        if not path.is_file():
            raise FileNotFoundError(
                f"Demo FOCUS dataset not found at {self._path}. "
                "Generate it with `python -m demo.generate` from src/backend."
            )
        if path.suffix.lower() == ".csv":
            return pd.read_csv(path)
        if path.suffix.lower() == ".parquet":
            return pd.read_parquet(path)
        raise ValueError(f"Unsupported demo data format: {path.suffix}")

    def query_cost_management(
        self,
        *,
        days_back: int,
        timeframe: str,
        granularity: str,
        group_by: list[str],
        include_amortized: bool,
        resource_types: list[str] | None,
        resource_groups: list[str] | None,
        tags: dict[str, Any] | None,
        scope: str | None,
        export_file: str | None,
    ) -> dict[str, Any]:
        frame = self.load_focus_dataframe().copy()
        if granularity not in {"Daily", "Monthly", "None"}:
            raise ValueError("granularity must be Daily, Monthly, or None.")
        if timeframe not in {
            "Custom",
            "MonthToDate",
            "WeekToDate",
            "TheLastMonth",
            "TheLastBillingMonth",
            "BillingMonthToDate",
        }:
            raise ValueError(f"Unsupported demo Cost Management timeframe: {timeframe}.")
        cost_column = "EffectiveCost" if include_amortized else "BilledCost"
        if cost_column not in frame:
            raise ValueError(f"Demo FOCUS data must include {cost_column}.")
        if "ChargePeriodStart" not in frame:
            raise ValueError("Demo FOCUS data must include ChargePeriodStart.")

        charge_dates = pd.to_datetime(frame["ChargePeriodStart"], errors="coerce", utc=True)
        valid_dates = charge_dates.dropna()
        if valid_dates.empty:
            raise ValueError("Demo FOCUS data must contain valid ChargePeriodStart values.")
        today = valid_dates.max().date()
        if timeframe in {"MonthToDate", "BillingMonthToDate"}:
            start = today.replace(day=1)
            end = today
        elif timeframe == "WeekToDate":
            start = today - timedelta(days=today.weekday())
            end = today
        elif timeframe in {"TheLastMonth", "TheLastBillingMonth"}:
            this_month = today.replace(day=1)
            end = this_month - timedelta(days=1)
            start = end.replace(day=1)
        else:
            start = today - timedelta(days=max(1, int(days_back)) - 1)
            end = today
        mask = charge_dates.dt.date.between(start, end)
        frame = frame.loc[mask].copy()

        for filter_values, columns in (
            (resource_types, ("ResourceType", "x_ResourceType")),
            (resource_groups, ("x_ResourceGroupName",)),
        ):
            if filter_values:
                column = next((c for c in columns if c in frame), None)
                if column is None:
                    raise ValueError(f"Demo FOCUS data is missing a column for filter {columns[0]}.")
                frame = frame[frame[column].astype(str).isin(filter_values)]

        if scope:
            scope_match = scope.rstrip("/").split("/")
            subscription_index = (
                scope_match.index("subscriptions")
                if "subscriptions" in scope_match
                else -1
            )
            subscription = (
                scope_match[subscription_index + 1]
                if subscription_index >= 0 and len(scope_match) > subscription_index + 1
                else (scope if not scope.startswith("/") else None)
            )
            if subscription:
                if "SubAccountId" not in frame:
                    raise ValueError("Demo FOCUS data is missing SubAccountId for scoped queries.")
                frame = frame[frame["SubAccountId"].astype(str) == subscription]
            if "resourceGroups" in scope_match:
                if "x_ResourceGroupName" not in frame:
                    raise ValueError("Demo FOCUS data is missing x_ResourceGroupName for scoped queries.")
                group_index = scope_match.index("resourceGroups")
                if len(scope_match) > group_index + 1:
                    frame = frame[
                        frame["x_ResourceGroupName"].astype(str) == scope_match[group_index + 1]
                    ]
        if tags:
            if "Tags" not in frame:
                raise ValueError("Demo FOCUS data is missing Tags for tag-filtered queries.")

            def _matches_tags(value: Any) -> bool:
                if isinstance(value, str):
                    import json

                    try:
                        value = json.loads(value)
                    except (TypeError, ValueError):
                        return False
                return isinstance(value, dict) and all(
                    str(value.get(key, "")) == str(expected)
                    for key, expected in tags.items()
                )

            frame = frame[frame["Tags"].map(_matches_tags)]

        amounts = pd.to_numeric(frame[cost_column], errors="coerce").fillna(0)
        total = float(amounts.sum())
        breakdown: dict[str, Any] = {}
        for dimension in group_by[:2]:
            actual_column = next(
                (column for column in _FOCUS_DIMENSIONS.get(dimension, ()) if column in frame),
                None,
            )
            if actual_column is None:
                raise ValueError(f"Demo FOCUS data does not support grouping by {dimension}.")
            rows = frame.assign(_cost=amounts).groupby(actual_column, dropna=False)["_cost"].sum()
            breakdown[dimension] = {
                str(key if pd.notna(key) else "(unknown)"): round(float(value), 2)
                for key, value in rows.sort_values(ascending=False).items()
            }

        daily_costs: list[dict[str, Any]] = []
        if granularity != "None" and not frame.empty:
            grouped = frame.assign(
                _date=pd.to_datetime(frame["ChargePeriodStart"], errors="coerce", utc=True).dt.date,
                _cost=amounts,
            ).groupby("_date")["_cost"].sum()
            daily_costs = [
                {"date": str(day), "cost": round(float(value), 2)}
                for day, value in grouped.sort_index().items()
                if pd.notna(day)
            ]
            if granularity == "Monthly":
                monthly: dict[str, float] = {}
                for point in daily_costs:
                    month = point["date"][:7]
                    monthly[month] = monthly.get(month, 0.0) + point["cost"]
                daily_costs = [
                    {"date": month, "cost": round(value, 2)}
                    for month, value in sorted(monthly.items())
                ]

        currency = "USD"
        if "BillingCurrency" in frame:
            currencies = frame["BillingCurrency"].dropna()
            if not currencies.empty:
                currency = str(currencies.iloc[0] or "USD")
        result = {
            "source": self.name,
            "summary": {
                "total_cost": round(total, 2),
                "row_count": int(len(frame)),
                "breakdown": breakdown,
                "by_resource_type": breakdown.get("ResourceType", {}),
                "by_resource_group": breakdown.get("ResourceGroupName", {}),
            },
            "total_cost": round(total, 2),
            "currency": currency,
            "period": {"start": start.isoformat(), "end": end.isoformat(), "days": days_back},
            "record_count": int(len(frame)),
            "breakdown": breakdown,
            "daily_costs": daily_costs,
            "query_strategy": {"source": self.name},
        }
        if export_file:
            raw_data = frame.to_dict(orient="records")
            with open(export_file, "w", encoding="utf-8") as output:
                json.dump(raw_data, output, default=str)
            result["raw_data"] = raw_data
        return result


class AzureCostDataSource:
    """Marker source for existing Azure-backed cost-management operations."""

    name = "azure"
    is_demo = False

    def load_focus_dataframe(self) -> pd.DataFrame:
        raise NotImplementedError("Live Azure cost data is queried through Cost Management or ADX.")

    def query_cost_management(self, **kwargs: Any) -> dict[str, Any]:
        raise NotImplementedError("Live Azure Cost Management queries are implemented by the Azure SDK.")


def demo_mode_enabled() -> bool:
    """Whether cost tools must use the local deterministic FOCUS dataset."""
    return os.getenv("HARIS_DEMO_MODE", "").strip().lower() in {"1", "true", "yes", "on"}


def get_cost_data_source() -> CostDataSource:
    """Resolve source per call so tests and runtime configuration stay current."""
    if demo_mode_enabled():
        return DemoCostDataSource()
    return AzureCostDataSource()


__all__ = [
    "AzureCostDataSource",
    "CostDataSource",
    "DemoCostDataSource",
    "demo_mode_enabled",
    "get_cost_data_source",
]
