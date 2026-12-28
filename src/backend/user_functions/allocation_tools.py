"""Deterministic cost showback and unit economics from FOCUS or Azure costs."""

from __future__ import annotations

import csv
import logging
import math
import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

import yaml

from user_functions.finops_demo_data import (
    demo_mode_enabled,
    filter_demo_rows_by_scope,
    load_demo_cost_rows,
    provenance,
)

try:
    from agent_framework import tool  # type: ignore
except ImportError:  # pragma: no cover
    def tool(*dargs, **dkwargs):  # type: ignore
        if dargs and callable(dargs[0]) and not dkwargs:
            return dargs[0]

        def _wrap(fn):
            return fn

        return _wrap


logger = logging.getLogger(__name__)
_CENT = Decimal("0.01")
_DEFAULT_RULES_PATH = Path(__file__).resolve().parents[1] / "config" / "allocation_rules.yaml"
_ALIASES = {
    "resource": ("ResourceId", "ResourceID", "ResourceName", "resource_id"),
    "resource_group": ("ResourceGroupName", "ResourceGroup", "resource_group"),
    "subscription": ("SubAccountId", "SubscriptionId", "SubscriptionName", "subscription_id"),
}


def _key(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


def _field(row: dict[str, Any], aliases: tuple[str, ...]) -> str:
    fields = {_key(key): value for key, value in row.items()}
    for alias in aliases:
        value = fields.get(_key(alias))
        if value not in (None, ""):
            return str(value)
    return ""


def _context(row: dict[str, Any]) -> dict[str, str]:
    resource = _field(row, _ALIASES["resource"])
    rg = _field(row, _ALIASES["resource_group"])
    subscription = _field(row, _ALIASES["subscription"])
    if resource:
        rg = rg or _arm_component(resource, "resourceGroups")
        subscription = subscription or _arm_component(resource, "subscriptions")
    return {"resource": resource, "resource_group": rg, "subscription": subscription}


def _arm_component(resource_id: str, component: str) -> str:
    match = re.search(rf"/{re.escape(component)}/([^/]+)", resource_id, re.IGNORECASE)
    return match.group(1) if match else ""


def _load_rules(rules_path: str | None):
    path = Path(rules_path).expanduser() if rules_path else _DEFAULT_RULES_PATH
    try:
        with path.open("r", encoding="utf-8") as stream:
            doc = yaml.safe_load(stream) or {}
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        return [], "evenly", f"Could not load allocation rules: {exc}"
    if not isinstance(doc, dict):
        return [], "evenly", "Allocation rules file must contain a YAML mapping."
    rules, method = doc.get("rules", []), doc.get("shared_split_method", "evenly")
    if not isinstance(rules, list) or method not in {"evenly", "proportionally"}:
        return [], "evenly", "Rules must be a list and shared_split_method must be evenly or proportionally."
    compiled = []
    for index, rule in enumerate(rules, 1):
        if not isinstance(rule, dict):
            return [], method, f"Rule {index} must be a mapping."
        patterns = {}
        for dimension in _ALIASES:
            value = rule.get(f"{dimension}_regex")
            if value is not None:
                try:
                    patterns[dimension] = re.compile(str(value), re.IGNORECASE)
                except re.error as exc:
                    return [], method, f"Rule {index} has invalid {dimension}_regex: {exc}"
        if not patterns:
            return [], method, f"Rule {index} must define a resource_regex, resource_group_regex, or subscription_regex."
        if rule.get("shared"):
            recipients = rule.get("recipients")
            if not isinstance(recipients, list) or not recipients:
                return [], method, f"Shared rule {index} must define one or more recipients."
            for recipient in recipients:
                if not isinstance(recipient, dict) or not (recipient.get("team") or recipient.get("product")):
                    return [], method, f"Each recipient in shared rule {index} must define team or product."
                if "weight" in recipient:
                    try:
                        weight = float(recipient["weight"])
                        if not math.isfinite(weight) or weight < 0:
                            raise ValueError
                    except (ValueError, TypeError):
                        return [], method, f"Shared rule {index} recipient weights must be finite non-negative numbers."
        compiled.append((rule, patterns))
    return compiled, method, None


def _matching_rule(row: dict[str, Any], rules):
    values = _context(row)
    for rule, patterns in rules:
        if all(pattern.search(values[key]) for key, pattern in patterns.items()):
            return rule
    return None


def _money(value: Any) -> Decimal:
    try:
        amount = Decimal(str(value or "0"))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"Invalid cost value: {value!r}") from exc
    if not amount.is_finite():
        raise ValueError(f"Invalid cost value: {value!r}")
    return amount.quantize(_CENT, rounding=ROUND_HALF_UP)


def _split(cost: Decimal, recipients: list[dict[str, Any]], method: str) -> list[Decimal]:
    if method == "proportionally":
        if any("weight" not in target for target in recipients):
            raise ValueError("Proportional shared-cost splitting requires a weight for every recipient.")
        weights = [Decimal(str(target["weight"])) for target in recipients]
        total_weight = sum(weights)
        if total_weight <= 0:
            raise ValueError("Proportional shared-cost weights must sum to more than zero.")
    else:
        weights = [Decimal(1)] * len(recipients)
        total_weight = Decimal(len(recipients))
    shares = [(cost * weight / total_weight).quantize(_CENT, rounding=ROUND_HALF_UP) for weight in weights]
    remainder = cost - sum(shares)
    step = _CENT if remainder > 0 else -_CENT
    while remainder:
        for index in range(len(shares)):
            if not remainder:
                break
            shares[index] += step
            remainder -= step
    return shares


def _cost(row: dict[str, Any]) -> tuple[Decimal, str]:
    values = {_key(key): value for key, value in row.items()}
    for metric in ("EffectiveCost", "BilledCost", "PreTaxCost", "AmortizedCost", "cost"):
        value = values.get(_key(metric))
        if value not in (None, ""):
            return _money(value), metric
    raise ValueError("Cost row has no EffectiveCost, BilledCost, PreTaxCost, AmortizedCost, or cost field.")


def _window(rows: list[dict[str, Any]], fallback: str) -> str:
    values = [_field(row, ("ChargePeriodStart", "UsageDate", "date", "StartDate", "BillingPeriodStart"))[:10]
              for row in rows]
    dates = [value for value in values if value]
    return f"{min(dates)} to {max(dates)}" if dates else fallback


def _row_date(row: dict[str, Any]) -> date | None:
    value = _field(row, ("ChargePeriodStart", "UsageDate", "BillingPeriodStart", "date"))
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None


def _cost_rows(source: str, days_back: int, scope: str | None):
    if source == "demo":
        if not demo_mode_enabled():
            return [], "local-focus-demo", "all available rows", "USD", None, "Demo mode is disabled."
        rows, path = load_demo_cost_rows()
        if not rows:
            return [], "local-focus-demo", "all available rows", "USD", path, "No local FOCUS demo dataset is available."
        if scope:
            rows = filter_demo_rows_by_scope(rows, scope)
            if not rows:
                return [], scope, "all available rows", "USD", path, "No local demo cost rows matched the requested scope."
        try:
            days = max(1, min(int(days_back), 365))
        except (TypeError, ValueError):
            return [], scope or "local-focus-demo", "invalid window", "USD", path, "days_back must be an integer from 1 to 365."
        today = datetime.now(timezone.utc).date()
        cutoff = today - timedelta(days=days - 1)
        dated_rows = [(row, _row_date(row)) for row in rows]
        if not any(row_date is not None for _, row_date in dated_rows):
            return [], scope or "local-focus-demo", f"last {days} days", "USD", path, "Local FOCUS rows have no recognized date, so the requested allocation window cannot be applied."
        rows = [
            row for row, row_date in dated_rows
            if row_date is not None and cutoff <= row_date <= today
        ]
        if not rows:
            return [], scope or "local-focus-demo", f"{cutoff.isoformat()}..{today.isoformat()}", "USD", path, "No local demo cost rows matched the requested scope and days_back window."
        currencies = {str(_field(row, ("BillingCurrency", "Currency"))).upper() for row in rows
                      if _field(row, ("BillingCurrency", "Currency"))}
        if len(currencies) > 1:
            return [], "local-focus-demo", "all available rows", "mixed", path, "Mixed-currency demo rows cannot be safely summed."
        return rows, scope or "local-focus-demo", _window(rows, f"{cutoff.isoformat()}..{today.isoformat()}"), next(iter(currencies), "USD"), path, None
    if source == "live":
        try:
            from user_functions.azure_cost_management import get_azure_cost_management_data
            result = get_azure_cost_management_data(
                scope=scope, timeframe="Custom", granularity="None", group_by=["ResourceId"],
                days_back=max(1, min(int(days_back), 365)), include_amortized=True,
            )
        except Exception as exc:
            logger.warning("Allocation Cost Management query failed (%s)", type(exc).__name__)
            return [], scope or "configured default Azure scope", f"last {days_back} days", "USD", None, "Azure Cost Management query failed."
        grouped = result.get("breakdown", {}).get("ResourceId", {}) if isinstance(result, dict) else {}
        if not grouped:
            return [], scope or "configured default Azure scope", f"last {days_back} days", "USD", None, "Cost Management returned no per-resource breakdown; aggregate-only data cannot be allocated."
        rows = [{"ResourceId": resource, "AmortizedCost": amount} for resource, amount in grouped.items()]
        period = result.get("period", {})
        window = f"{period.get('start', '')} to {period.get('end', '')}".strip(" to")
        return rows, scope or "configured default Azure scope", window or f"last {days_back} days", "USD", None, None
    if source == "adx":
        return [], scope or "FinOps Hub Costs_v1_0", f"last {days_back} days", "USD", None, "ADX helper exposes aggregate KPIs only; resource-level costs are unavailable for allocation."
    return [], str(scope or "unspecified"), "unspecified", "USD", None, "source must be 'demo', 'live', or 'adx'."


def _error(message: str, source: str, scope: str, window: str, currency: str = "USD") -> dict[str, Any]:
    return {"error": message, "provenance": provenance(source, scope, window, currency)}


@tool(description="Allocate local FOCUS demo or live Azure Cost Management resource costs to teams and products using configurable regex virtual-tag rules. Shared resources split evenly or by explicit recipient weights; unmatched costs remain Unallocated.")
def allocate_costs(source: str = "demo", days_back: int = 30, scope: str | None = None,
                   shared_split_method: str | None = None, rules_path: str | None = None) -> dict[str, Any]:
    """Return deterministic showback grouped by virtual team/product tags."""
    rows, row_scope, window, currency, data_path, source_error = _cost_rows(source, days_back, scope)
    source_name = {"demo": "local-focus-demo", "live": "azure-cost-management", "adx": "finops-hub-adx"}.get(source, "unknown")
    meta = provenance(source_name, row_scope, window, currency)
    if source_error:
        return {"error": source_error, "provenance": meta}
    rules, configured_method, rules_error = _load_rules(rules_path)
    if rules_error:
        return {"error": rules_error, "provenance": meta}
    method = shared_split_method or configured_method
    if method not in {"evenly", "proportionally"}:
        return {"error": "shared_split_method must be evenly or proportionally.", "provenance": meta}
    amounts: defaultdict[tuple[str, str], Decimal] = defaultdict(Decimal)
    total, metric_names = Decimal(0), set()
    try:
        for row in rows:
            amount, metric = _cost(row)
            if metric_names and metric not in metric_names:
                raise ValueError("Cost rows use inconsistent metrics; allocation cannot safely combine them.")
            metric_names.add(metric)
            total += amount
            rule = _matching_rule(row, rules)
            if rule and rule.get("shared"):
                for target, share in zip(rule["recipients"], _split(amount, rule["recipients"], method)):
                    amounts[(str(target.get("team", "Unallocated")), str(target.get("product", "Unallocated")))] += share
            else:
                team = str(rule.get("team", "Unallocated")) if rule else "Unallocated"
                product = str(rule.get("product", "Unallocated")) if rule else "Unallocated"
                amounts[(team, product)] += amount
    except (ValueError, InvalidOperation) as exc:
        return {"error": str(exc), "provenance": meta}
    allocations = [
        {"team": team, "product": product, "cost": float(amount.quantize(_CENT)), "currency": currency}
        for (team, product), amount in sorted(amounts.items())
    ]
    result = {
        "source": source, "allocations": allocations, "total_cost": float(total.quantize(_CENT)),
        "cost_metric": next(iter(metric_names)) if len(metric_names) == 1 else "mixed supported cost metrics",
        "shared_split_method": method,
        "unallocated_cost": float(amounts.get(("Unallocated", "Unallocated"), Decimal(0)).quantize(_CENT)),
        "provenance": meta,
    }
    if data_path:
        result["data_path"] = data_path
    return result


@tool(description="Calculate unit cost from allocated FOCUS/Azure costs divided by a business-metrics CSV. Specify backend-visible CSV path and exact metric dimension and numeric column; no business metrics are inferred.")
def calculate_unit_costs(metrics_csv_path: str, metric_dimension: str, metric_column: str,
                         source: str = "demo", days_back: int = 30, scope: str | None = None,
                         shared_split_method: str | None = None, rules_path: str | None = None) -> dict[str, Any]:
    """Calculate allocated cost per explicitly supplied business metric."""
    allocation = allocate_costs(source, days_back, scope, shared_split_method, rules_path)
    meta = allocation["provenance"]
    if "error" in allocation:
        return {"error": allocation["error"], "provenance": meta}
    dimension = metric_dimension.strip().lower()
    if dimension not in {"team", "product"}:
        return _error("metric_dimension must be 'team' or 'product'.", meta["source"], meta["scope"], meta["window"], meta["currency"])
    path = Path(metrics_csv_path).expanduser()
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream, strict=True)
            if not reader.fieldnames:
                return _error("Business-metrics CSV must include a header row.", meta["source"], meta["scope"], meta["window"], meta["currency"])
            fields = {_key(field): field for field in reader.fieldnames}
            dimension_field, metric_field = fields.get(_key(dimension)), fields.get(_key(metric_column))
            if not dimension_field or not metric_field:
                return _error(f"Business-metrics CSV must contain '{dimension}' and '{metric_column}' columns.", meta["source"], meta["scope"], meta["window"], meta["currency"])
            quantities: defaultdict[str, Decimal] = defaultdict(Decimal)
            for line_number, row in enumerate(reader, 2):
                label = (row.get(dimension_field) or "").strip()
                if not label:
                    raise ValueError(f"Business-metrics CSV row {line_number} has an empty {dimension} value.")
                try:
                    quantity = Decimal((row.get(metric_field) or "").strip())
                except InvalidOperation as exc:
                    raise ValueError(f"Business-metrics CSV row {line_number} has a non-numeric {metric_column} value.") from exc
                if not quantity.is_finite() or quantity < 0:
                    raise ValueError(f"Business-metrics CSV row {line_number} must have a finite non-negative {metric_column} value.")
                quantities[label] += quantity
    except (OSError, UnicodeError, csv.Error):
        return _error("Business-metrics CSV could not be read or parsed from the supplied path.", meta["source"], meta["scope"], meta["window"], meta["currency"])
    except ValueError as exc:
        return _error(str(exc), meta["source"], meta["scope"], meta["window"], meta["currency"])
    unit_costs = []
    for bucket in allocation["allocations"]:
        quantity = quantities.get(bucket[dimension])
        unit_costs.append({
            **bucket, "metric_dimension": dimension, "metric_column": metric_column,
            "metric_quantity": float(quantity) if quantity is not None else None,
            "unit_cost": round(bucket["cost"] / float(quantity), 6) if quantity else None,
        })
    allocation_keys = {bucket[dimension] for bucket in allocation["allocations"]}
    unmatched_metrics = sorted(set(quantities) - allocation_keys)
    return {
        "source": allocation["source"], "metric_dimension": dimension, "metric_column": metric_column,
        "metrics_csv_path": str(path.resolve()), "unit_costs": unit_costs,
        "unmatched_metric_keys": unmatched_metrics, "provenance": meta,
    }
