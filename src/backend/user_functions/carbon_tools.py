"""Read reported emissions exports or estimate impact from local FOCUS data."""

from __future__ import annotations

import csv
import logging
import math
import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    from agent_framework import tool  # type: ignore
except ImportError:  # pragma: no cover
    def tool(*dargs: Any, **dkwargs: Any) -> Any:
        if dargs and callable(dargs[0]) and not dkwargs:
            return dargs[0]

        def _wrap(function: Any) -> Any:
            return function

        return _wrap

from user_functions.finops_demo_data import (
    demo_mode_enabled,
    filter_demo_rows_by_scope,
    load_demo_cost_rows,
    provenance,
)

logger = logging.getLogger(__name__)

# Deterministic illustrative proxies, not Microsoft-published emissions factors.
_REGION_FACTORS: dict[str, tuple[float, float]] = {
    "australiaeast": (0.60, 0.18),
    "canadacentral": (0.12, 0.07),
    "centralus": (0.40, 0.12),
    "eastasia": (0.55, 0.16),
    "eastus": (0.39, 0.12),
    "eastus2": (0.39, 0.12),
    "francecentral": (0.06, 0.04),
    "japaneast": (0.45, 0.14),
    "northcentralus": (0.40, 0.12),
    "northeurope": (0.20, 0.08),
    "southcentralus": (0.39, 0.12),
    "southeastasia": (0.42, 0.13),
    "swedencentral": (0.01, 0.02),
    "uksouth": (0.18, 0.07),
    "westcentralus": (0.39, 0.12),
    "westeurope": (0.20, 0.08),
    "westus": (0.25, 0.09),
    "westus2": (0.20, 0.08),
    "westus3": (0.25, 0.09),
}
_DEFAULT_REGION_FACTOR = (0.40, 0.12)
_EMISSIONS_FIELDS = {
    "carbonkgco2e", "emissionskgco2e", "emissionskgco2eq",
    "totalemissionskgco2e", "totalemissionskgco2eq", "kgco2e", "kgco2eq",
}
_COST_FIELDS = ("billedcost", "costinbillingcurrency", "effectivecost", "cost")
_KWH_FIELDS = ("energykwh", "consumptionkwh", "usagekwh", "electricitykwh")
_QUANTITY_FIELDS = ("usagequantity", "quantity", "usageamount")
_REGION_FIELDS = ("regionname", "region", "resourcelocation", "location")
_CURRENCY_FIELDS = ("billingcurrency", "currency")


def _normalized(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


def _field_value(row: dict[str, Any], names: tuple[str, ...]) -> Any:
    fields = {_normalized(key): value for key, value in row.items()}
    for name in names:
        if name in fields:
            return fields[name]
    return None


def _row_date(row: dict[str, Any]) -> date | None:
    value = _field_value(row, ("chargeperiodstart", "usagedate", "billingperiodstart"))
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value in (None, ""):
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return date.fromisoformat(str(value)[:10])
        except ValueError:
            return None


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(str(value).replace(",", "").replace("$", "").strip())
        return number if math.isfinite(number) else None
    except (TypeError, ValueError):
        return None


def _export_path() -> str | None:
    return (
        os.environ.get("HARIS_EMISSIONS_IMPACT_EXPORT_PATH", "").strip()
        or os.environ.get("EMISSIONS_IMPACT_EXPORT_PATH", "").strip()
        or None
    )


def _load_export_rows(path: str) -> list[dict[str, Any]]:
    export = Path(path).expanduser()
    if not export.is_file():
        raise FileNotFoundError(f"Configured emissions export does not exist: {export}")
    if export.suffix.lower() == ".csv":
        with export.open("r", encoding="utf-8-sig", newline="") as stream:
            return [dict(row) for row in csv.DictReader(stream)]
    if export.suffix.lower() in {".parquet", ".pq"}:
        import pandas as pd

        return pd.read_parquet(export).to_dict(orient="records")
    raise ValueError("Emissions export must be a local CSV or Parquet file.")


def _no_data(message: str, source: str = "unavailable") -> dict[str, Any]:
    details = provenance(source, "all regions", "all available rows")
    return {"error": message, "provenance": details}


def _reported_emissions(
    rows: list[dict[str, Any]], *, scope: str = "all scopes", window: str = "all export rows",
) -> dict[str, Any]:
    if not rows:
        return _no_data(
            "Configured Emissions Impact export contains no rows.", "emissions-impact-export"
        )

    emissions_field = next(
        (key for key in rows[0] if _normalized(key) in _EMISSIONS_FIELDS), None
    )
    if emissions_field is None:
        return _no_data(
            "Configured export has no recognized kgCO2e emissions column.",
            "emissions-impact-export",
        )

    total_emissions = 0.0
    total_cost = 0.0
    cost_rows = 0
    invalid_emissions = 0
    by_region: dict[str, float] = {}
    currencies: set[str] = set()
    for row in rows:
        amount = _number(row.get(emissions_field))
        if amount is None:
            invalid_emissions += 1
            continue
        region = str(_field_value(row, _REGION_FIELDS) or "unknown").strip() or "unknown"
        by_region[region] = by_region.get(region, 0.0) + amount
        total_emissions += amount
        cost = _number(_field_value(row, _COST_FIELDS))
        if cost is not None:
            total_cost += cost
            cost_rows += 1
        currency = _field_value(row, _CURRENCY_FIELDS)
        if currency:
            currencies.add(str(currency).strip().upper())

    if invalid_emissions == len(rows):
        return _no_data(
            "Configured export has no valid kgCO2e values.", "emissions-impact-export"
        )

    currency = next(iter(currencies)) if len(currencies) == 1 else "mixed" if currencies else "USD"
    details = provenance("emissions-impact-export", scope, window, currency)
    return {
        "source": "emissions-impact-export",
        "emissions_kind": "reported",
        "cost": {
            "amount": round(total_cost, 2) if cost_rows and len(currencies) <= 1 else None,
            "currency": currency,
            "provenance": details,
        },
        "carbon": {
            "kgco2e": round(total_emissions, 4),
            "classification": "reported emissions from configured export",
            "provenance": details,
        },
        "by_region": [
            {"region": name, "kgco2e": round(value, 4)}
            for name, value in sorted(by_region.items(), key=lambda item: item[1], reverse=True)
        ],
        "cost_note": (
            "Cost total omitted because export rows contain multiple currencies."
            if len(currencies) > 1 else None
        ),
        "invalid_emissions_rows": invalid_emissions,
        "provenance": details,
    }


def _estimated_emissions(
    rows: list[dict[str, Any]],
    *,
    source: str = "demo-focus-estimate",
    scope: str = "all regions",
    window: str = "all local FOCUS rows",
) -> dict[str, Any]:
    if not rows:
        return _no_data(
            "No cost rows were available to estimate emissions.",
            source,
        )

    total_cost = 0.0
    cost_rows = 0
    total_emissions = 0.0
    estimated_rows = 0
    unestimated_rows = 0
    by_region: dict[str, dict[str, Any]] = {}
    currencies: set[str] = set()
    for row in rows:
        currency = _field_value(row, _CURRENCY_FIELDS)
        if currency:
            currencies.add(str(currency).strip().upper())

    for row in rows:
        cost = _number(_field_value(row, _COST_FIELDS))
        if cost is not None:
            total_cost += cost
            cost_rows += 1

        region = str(_field_value(row, _REGION_FIELDS) or "unknown").strip() or "unknown"
        region_key = _normalized(region)
        kwh_factor, cost_factor = _REGION_FACTORS.get(region_key, _DEFAULT_REGION_FACTOR)
        kwh = next(
            (
                value for name in _KWH_FIELDS
                if (value := _number(_field_value(row, (name,)))) is not None
            ),
            None,
        )
        method = "kwh" if kwh is not None else "cost"
        if kwh is None:
            quantity = _number(_field_value(row, _QUANTITY_FIELDS))
            unit = _normalized(_field_value(row, ("usageunit", "unit")) or "")
            if quantity is not None and unit in {"kwh", "kilowatthour", "kilowatthours"}:
                kwh = quantity
                method = "kwh"

        if kwh is not None:
            emissions = max(kwh, 0) * kwh_factor
            factor = kwh_factor
            factor_unit = "kgCO2e/kWh"
        elif cost is not None and len(currencies) <= 1:
            emissions = max(cost, 0) * cost_factor
            factor = cost_factor
            factor_unit = "kgCO2e/currency-unit"
        else:
            unestimated_rows += 1
            continue

        total_emissions += emissions
        estimated_rows += 1
        item = by_region.setdefault(
            region,
            {"kgco2e": 0.0, "method_counts": {"kwh": 0, "cost": 0}, "factor_source": "regional"},
        )
        item["kgco2e"] += emissions
        item["method_counts"][method] += 1
        if region_key not in _REGION_FACTORS:
            item["factor_source"] = "default unknown-region factor"
        item["factor"] = factor
        item["factor_unit"] = factor_unit

    if estimated_rows == 0:
        return _no_data(
            (
                "Mixed-currency cost proxies were excluded and no usable kWh values were available."
                if len(currencies) > 1
                else "Cost rows contain no usable costs or kWh values for an estimate."
            ),
            source,
        )

    currency = next(iter(currencies)) if len(currencies) == 1 else "mixed" if currencies else "USD"
    details = provenance(source, scope, window, currency)
    return {
        "source": source,
        "emissions_kind": "estimate",
        "cost": {
            "amount": round(total_cost, 2) if cost_rows and len(currencies) <= 1 else None,
            "currency": currency,
            "provenance": details,
        },
        "carbon": {
            "kgco2e": round(total_emissions, 4),
            "classification": "estimated; not measured or reported emissions",
            "method": (
                "kWh multiplied by regional proxy when kWh is present; otherwise "
                "cost multiplied by a coarse regional cost-intensity proxy"
            ),
            "provenance": details,
        },
        "by_region": [
            {
                "region": name,
                "kgco2e": round(item["kgco2e"], 4),
                "method_counts": item["method_counts"],
                "factor": item["factor"],
                "factor_unit": item["factor_unit"],
                "factor_source": item["factor_source"],
            }
            for name, item in sorted(
                by_region.items(), key=lambda entry: entry[1]["kgco2e"], reverse=True
            )
        ],
        "unestimated_rows": unestimated_rows,
        "cost_note": (
            "Cost total omitted and cost-based emissions skipped because rows contain multiple currencies."
            if len(currencies) > 1 else None
        ),
        "provenance": details,
    }


@tool(
    description=(
        "Return reported Azure emissions from a configured local Emissions Impact "
        "CSV/Parquet export, or a clearly labeled estimate from local FOCUS data "
        "when demo mode is enabled. Estimates use deterministic regional proxies "
        "and must never be presented as measured emissions."
    )
)
def get_carbon_impact(scope: str | None = None, days_back: int = 30) -> dict[str, Any]:
    """Read reported emissions or return an explicitly modeled demo estimate."""
    export_path = _export_path()
    if isinstance(days_back, bool) or not isinstance(days_back, int) or not 1 <= days_back <= 365:
        source = (
            "emissions-impact-export" if export_path else
            "demo-focus-estimate" if demo_mode_enabled() else
            "azure-cost-management-estimate"
        )
        return _no_data("days_back must be an integer from 1 to 365.", source)
    if export_path:
        try:
            rows = _load_export_rows(export_path)
            dated_rows = [(row, _row_date(row)) for row in rows]
            if rows and not any(row_date is not None for _, row_date in dated_rows):
                return _no_data(
                    "Configured emissions export has no recognized date column, so the requested days_back window cannot be applied.",
                    "emissions-impact-export",
                )
            today = datetime.now(timezone.utc).date()
            cutoff = today - timedelta(days=days_back - 1)
            rows = [
                row for row, row_date in dated_rows
                if row_date is not None and cutoff <= row_date <= today
            ]
            if scope:
                rows = filter_demo_rows_by_scope(rows, scope)
            if not rows:
                return _no_data(
                    "Configured emissions export has no rows matching the requested scope and days_back window.",
                    "emissions-impact-export",
                )
            return _reported_emissions(
                rows,
                scope=scope or "all scopes",
                window=f"{cutoff.isoformat()}..{today.isoformat()}",
            )
        except (FileNotFoundError, ImportError, OSError, ValueError) as exc:
            logger.warning("Unable to read configured emissions export: %s", exc)
            return _no_data(
                f"Unable to read configured emissions export: {exc}", "emissions-impact-export"
            )

    if not demo_mode_enabled():
        try:
            from user_functions.azure_cost_management import get_azure_cost_management_data

            result = get_azure_cost_management_data(
                scope=scope, timeframe="Custom", granularity="None",
                group_by=["ResourceLocation"], days_back=days_back,
                include_amortized=True,
            )
        except Exception as exc:
            logger.warning("Unable to read live regional costs for emissions estimate (%s)", type(exc).__name__)
            return _no_data(
                "No emissions export is configured and live regional costs could not be read. "
                "Configure an emissions export or check Azure Cost Management access.",
                "azure-cost-management-estimate",
            )
        if result.get("error"):
            return _no_data(
                f"No emissions export is configured and Azure Cost Management failed: {result['error']}",
                "azure-cost-management-estimate",
            )
        grouped = result.get("breakdown", {}).get("ResourceLocation", {})
        if not grouped:
            return _no_data(
                "No emissions export is configured and Cost Management returned no regional costs.",
                "azure-cost-management-estimate",
            )
        rows = [
            {"RegionName": region, "EffectiveCost": amount, "BillingCurrency": result.get("currency", "USD")}
            for region, amount in grouped.items()
        ]
        period = result.get("period", {})
        window = f"{period.get('start', '')} to {period.get('end', '')}".strip(" to")
        return _estimated_emissions(
            rows,
            source="azure-cost-management-estimate",
            scope=scope or "configured Azure scope",
            window=window or f"last {days_back} days",
        )

    try:
        rows, source_path = load_demo_cost_rows()
    except (ImportError, OSError, ValueError) as exc:
        logger.warning("Unable to read local FOCUS data for emissions estimate (%s)", type(exc).__name__)
        return _no_data(
            f"Local FOCUS data could not be read ({type(exc).__name__}).",
            "demo-focus-estimate",
        )
    if not rows:
        return _no_data(
            "Demo mode is enabled, but no local FOCUS cost rows were found. "
            "Add a CSV/Parquet file under src/backend/demo/data.",
            "demo-focus-estimate",
        )
    dated_rows = [(row, _row_date(row)) for row in rows]
    if not any(row_date is not None for _, row_date in dated_rows):
        return _no_data(
            "Local FOCUS rows have no recognized charge-period date, so the requested days_back window cannot be applied.",
            "demo-focus-estimate",
        )
    today = datetime.now(timezone.utc).date()
    cutoff = today - timedelta(days=days_back - 1)
    rows = [
        row for row, row_date in dated_rows
        if row_date is not None and cutoff <= row_date <= today
    ]
    if scope:
        rows = filter_demo_rows_by_scope(rows, scope)
    if not rows:
        return _no_data(
            "No local FOCUS cost rows matched the requested scope and days_back window.",
            "demo-focus-estimate",
        )
    source = f"demo-focus-estimate:{source_path}" if source_path else "demo-focus-estimate"
    return _estimated_emissions(
        rows,
        source=source,
        scope=scope or "local demo dataset",
        window=f"{cutoff.isoformat()}..{today.isoformat()}",
    )
