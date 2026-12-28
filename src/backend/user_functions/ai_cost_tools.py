"""Typed, deterministic Azure OpenAI / AI Foundry cost analysis tools."""
from __future__ import annotations

import logging
import math
import os
import re
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

try:
    from agent_framework import tool
except ImportError:  # pragma: no cover - framework is optional in unit tests
    def tool(*dargs: Any, **dkwargs: Any):
        if dargs and callable(dargs[0]) and not dkwargs:
            return dargs[0]
        return lambda fn: fn

from user_functions.finops_demo_data import demo_mode_enabled, demo_reference_now, load_demo_cost_rows, provenance

logger = logging.getLogger(__name__)
_AI_TERMS = ("azure openai", "openai", "ai foundry", "cognitive services", "gpt-")
_MODEL_RE = re.compile(r"\b(?:gpt[- ]?[\w.]+|o[134](?:[- ][\w.]+)?|text-embedding[- ][\w.]+)\b", re.I)
_KQL = r"""
let _start = startofday(now()) - {days}d;
Costs_v1_0
| where ChargePeriodStart >= _start
| where tolower(strcat(tostring(ServiceName), " ", tostring(ServiceCategory), " ",
    tostring(x_SkuMeterName), " ", tostring(x_SkuMeterCategory), " ",
    tostring(x_SkuMeterSubcategory), " ", tostring(x_SkuDescription), " ",
    tostring(ResourceName), " ", tostring(ResourceId), " ", tostring(x_Operation))) contains "openai"
  or tolower(strcat(tostring(ServiceName), " ", tostring(ServiceCategory), " ",
    tostring(x_SkuMeterName), " ", tostring(x_SkuDescription))) contains "foundry"
  or tolower(strcat(tostring(ServiceName), " ", tostring(ServiceCategory), " ",
    tostring(x_SkuMeterCategory), " ", tostring(x_SkuDescription))) contains "cognitive services"
  or tolower(strcat(tostring(x_SkuMeterName), " ", tostring(x_SkuDescription))) contains "gpt-"
| project ChargePeriodStart, BillingCurrency, EffectiveCost, BilledCost, ConsumedQuantity,
    ConsumedUnit, ServiceName, ServiceCategory, ResourceName, ResourceId, SkuId, SkuPriceId,
    x_SkuMeterName, x_SkuMeterCategory, x_SkuMeterSubcategory, x_Operation, x_SkuDescription,
    CommitmentDiscountCategory, CommitmentDiscountType, PricingCategory, PricingUnit
"""


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _field(row: dict[str, Any], *names: str) -> Any:
    values = {str(key).lower(): value for key, value in row.items()}
    for name in names:
        value = values.get(name.lower())
        if value is not None and _text(value):
            return value
    return None


def _number(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _cost(row: dict[str, Any]) -> float:
    for key in ("EffectiveCost", "BilledCost", "Cost"):
        value = _number(_field(row, key))
        if value is not None:
            return value
    return 0.0


def _description(row: dict[str, Any]) -> str:
    keys = ("ServiceName", "ServiceCategory", "MeterName", "Meter", "MeterCategory",
            "MeterSubCategory", "x_SkuMeterName", "x_SkuMeterCategory", "x_SkuMeterSubcategory",
            "x_SkuDescription", "x_Operation", "SkuId", "ResourceName", "ResourceId", "Model", "ModelName")
    return " ".join(_text(_field(row, key)) for key in keys).lower()


def _is_ai(row: dict[str, Any]) -> bool:
    return any(term in _description(row) for term in _AI_TERMS)


def _is_ptu(row: dict[str, Any]) -> bool:
    description = _description(row)
    return "ptu" in description or "provisioned throughput" in description


def _model(row: dict[str, Any]) -> str:
    value = _field(row, "Model", "ModelName", "x_ModelName", "x_SkuModelName")
    match = _MODEL_RE.search(_description(row))
    return _text(value) if value else match.group(0) if match else "Unknown model"


def _deployment(row: dict[str, Any]) -> str:
    value = _field(row, "DeploymentName", "Deployment", "AzureResourceName", "ResourceName")
    resource = _text(_field(row, "ResourceId"))
    return _text(value) if value else resource.rstrip("/").rsplit("/", 1)[-1] if resource else "Unknown deployment"


def _meter(row: dict[str, Any]) -> str:
    value = _field(row, "MeterName", "Meter", "x_SkuMeterName", "x_SkuDescription",
                   "SkuDescription", "MeterSubCategory", "MeterCategory", "SkuId")
    return _text(value) if value else "Unknown meter"


def _token_kind(row: dict[str, Any]) -> str | None:
    for kind, fields in (("cached_input", ("CachedInputTokens", "InputCachedTokens", "CachedTokens")),
                         ("input", ("InputTokens", "PromptTokens")),
                         ("output", ("OutputTokens", "CompletionTokens"))):
        if _number(_field(row, *fields)) is not None:
            return kind
    unit, desc = _text(_field(row, "ConsumedUnit", "PricingUnit")).lower(), _description(row)
    if "token" not in unit and "token" not in desc:
        return None
    # Cost Management meter names abbreviate: "5.4 cd inp Gl 1M Tokens", "5.4 opt Gl 1M Tokens".
    words = set(re.findall(r"[a-z]+", desc))
    if "cached" in desc or words & {"cd", "cchd"}:
        return "cached_input"
    if "input" in desc or "prompt" in desc or "inp" in words:
        return "input"
    if "output" in desc or "completion" in desc or words & {"opt", "outp"}:
        return "output"
    return "unclassified"


def _quantity(row: dict[str, Any], kind: str) -> float:
    aliases = {"cached_input": ("CachedInputTokens", "InputCachedTokens", "CachedTokens"),
               "input": ("InputTokens", "PromptTokens"),
               "output": ("OutputTokens", "CompletionTokens"), "unclassified": ()}[kind]
    value = _number(_field(row, *aliases)) if aliases else None
    if value is not None:
        return max(0.0, value)
    value = _number(_field(row, "ConsumedQuantity", "Quantity", "UsageQuantity")) or 0.0
    unit = _text(_field(row, "ConsumedUnit", "PricingUnit")).lower().replace(",", "")
    match = re.search(r"\b(\d+(?:\.\d+)?)\s*([kmb]?)\s*tokens?\b", unit)
    scale = {"k": 1_000, "m": 1_000_000, "b": 1_000_000_000}
    factor = float(match.group(1)) * scale.get(match.group(2), 1) if match else 1
    return max(0.0, value * factor)


def _parse_date(value: Any) -> datetime | None:
    try:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(_text(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _load_rows(days: int) -> tuple[list[dict[str, Any]], dict[str, str], str | None]:
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 365:
        return [], provenance("unavailable", "Azure OpenAI / AI Foundry", "invalid window"), "days_back must be an integer from 1 to 365."
    window = f"last {days} days"
    if demo_mode_enabled():
        try:
            rows, path = load_demo_cost_rows()
        except Exception as exc:
            logger.warning("AI cost demo data load failed: %s", type(exc).__name__)
            return [], provenance("local-focus-demo", "src/backend/demo/data", window), f"Could not read local demo FOCUS data ({type(exc).__name__})."
        info = provenance("local-focus-demo", path or "src/backend/demo/data (no CSV or Parquet fixture found)", window)
        if not rows:
            return [], info, "No local FOCUS cost rows found in src/backend/demo/data. Add a CSV or Parquet fixture; no spend was assumed."
        cutoff = demo_reference_now(rows) - timedelta(days=days)
        recent = [row for row in rows if (period := _parse_date(_field(row, "ChargePeriodStart"))) and period >= cutoff]
        return (recent, info, None) if recent else ([], info, f"No FOCUS rows fall within the {window} demo window.")

    cluster, database = os.getenv("ADX_CLUSTER_URL"), os.getenv("ADX_DATABASE")
    if not cluster or not database:
        return _load_cost_management_rows(days)
    info = provenance("finops-hub-adx", database or "Costs_v1_0", window)
    try:
        from azure.kusto.data.helpers import dataframe_from_result_table
        from utils.azure_clients import get_kusto_client
        response = get_kusto_client(cluster).execute(database, _KQL.format(days=days))
        rows = dataframe_from_result_table(response.primary_results[0]).to_dict(orient="records")
    except Exception as exc:
        logger.warning("AI cost ADX query failed: %s", type(exc).__name__)
        return [], info, f"FinOps Hub ADX query failed ({type(exc).__name__}). Check ADX access and Costs_v1_0 schema."
    return (rows, info, None) if rows else ([], info, f"No Azure OpenAI / AI Foundry cost rows found in Costs_v1_0 for the {window}.")


_AI_SERVICE_NAMES = ["Foundry Models", "Azure OpenAI", "Cognitive Services", "Foundry Tools",
                     "Azure AI Foundry", "Azure AI services"]
_COST_MANAGEMENT_SOURCE = "cost-management-api"
_METER_DETAIL_WORDS = {"cd", "cchd", "inp", "opt", "outp", "input", "output", "cached", "longco", "gl", "glbl",
                       "regnl", "dz", "batch", "tokens", "token", "ptu", "provisioned"}


_CM_CACHE: dict[tuple[str, int], tuple[float, list[dict[str, Any]], dict[str, str]]] = {}
_CM_CACHE_TTL_SECONDS = 300
_CM_CACHE_LOCK = threading.Lock()
_CM_KEY_LOCKS: dict[tuple[str, int], threading.Lock] = {}


def _load_cost_management_rows(days: int) -> tuple[list[dict[str, Any]], dict[str, str], str | None]:
    """AI spend by meter straight from Cost Management, for deployments without ADX.

    Successful results are cached briefly: the AI tools are usually called together and
    Cost Management throttles repeated queries on the same scope.
    """
    window = f"last {days} days"
    info = provenance(_COST_MANAGEMENT_SOURCE, "Azure Cost Management query (ActualCost)", window)
    try:
        from services.scheduler.run_store import configured_cost_scope

        scope = configured_cost_scope()
    except Exception as exc:  # noqa: BLE001 - reported as a blocked source
        return [], info, (f"No cost source: FinOps Hub ADX is not configured and no Cost Management scope is "
                          f"available ({type(exc).__name__}). Set AZURE_SUBSCRIPTION_ID or HARIS_COST_SCOPE.")
    key = (scope, days)
    with _CM_CACHE_LOCK:
        key_lock = _CM_KEY_LOCKS.setdefault(key, threading.Lock())
    # Parallel AI tool calls share one query instead of racing into Cost Management throttling.
    with key_lock:
        cached = _CM_CACHE.get(key)
        if cached and time.monotonic() - cached[0] < _CM_CACHE_TTL_SECONDS:
            return [dict(row) for row in cached[1]], dict(cached[2]), None
        return _query_cost_management(key, info, window)


def _query_cost_management(key: tuple[str, int], info: dict[str, str],
                           window: str) -> tuple[list[dict[str, Any]], dict[str, str], str | None]:
    from user_functions.arm_cost_tools import _arm_request

    scope, days = key
    end = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    body = {
        "type": "ActualCost",
        "timeframe": "Custom",
        "timePeriod": {"from": (end - timedelta(days=days)).isoformat(),
                       "to": (end - timedelta(seconds=1)).isoformat()},
        "dataset": {
            "granularity": "None",
            "aggregation": {"Cost": {"name": "Cost", "function": "Sum"},
                            "UsageQuantity": {"name": "UsageQuantity", "function": "Sum"}},
            # Two groupings max; the unit is required to turn quantities into token counts.
            "grouping": [{"type": "Dimension", "name": "Meter"}, {"type": "Dimension", "name": "UnitOfMeasure"}],
            "filter": {"dimensions": {"name": "ServiceName", "operator": "In", "values": _AI_SERVICE_NAMES}},
        },
    }
    data = _arm_request("POST", f"{scope}/providers/Microsoft.CostManagement/query", "2023-11-01", body=body)
    if not isinstance(data, dict) or data.get("error"):
        detail = data.get("error") if isinstance(data, dict) else "unexpected response"
        return [], info, f"Cost Management query for AI services failed ({detail})."
    properties = data.get("properties") or {}
    columns = [column.get("name") for column in properties.get("columns", [])]
    raw = [dict(zip(columns, row)) for row in properties.get("rows", [])]
    if not raw:
        return [], info, f"No Azure OpenAI / AI Foundry spend found in Cost Management for the {window}."
    if properties.get("nextLink"):
        info["truncated"] = "true"
    rows = []
    for row in raw:
        name, unit = _text(row.get("Meter")), _text(row.get("UnitOfMeasure"))
        prefix = []
        for word in name.split():
            if word.lower() in _METER_DETAIL_WORDS or re.fullmatch(r"\d+[kmb]", word.lower()):
                break
            prefix.append(word)
        rows.append({
            "Model": " ".join(prefix) or None,
            "Cost": row.get("Cost"),
            "UsageQuantity": row.get("UsageQuantity"),
            "MeterName": name,
            "ResourceName": "All AI resources",
            "ConsumedUnit": f"{unit} tokens" if unit and "token" in name.lower() and "token" not in unit.lower() else unit,
            "BillingCurrency": row.get("Currency"),
        })
    _CM_CACHE[key] = (time.monotonic(), rows, dict(info))
    return rows, info, None


def _normalize_arm_result(arm_result: Any) -> list[dict[str, Any]]:
    import json

    parsed = arm_result
    if isinstance(parsed, str):
        try:
            parsed = json.loads(parsed)
        except (json.JSONDecodeError, TypeError):
            return []
    if not isinstance(parsed, dict):
        if isinstance(parsed, list):
            return [row for row in parsed if isinstance(row, dict)]
        return []

    if parsed.get("error") or parsed.get("isError") is True:
        return []

    for key in ("raw_data", "structuredContent", "properties", "data"):
        nested = parsed.get(key)
        if isinstance(nested, dict):
            if isinstance(nested, list):
                return [row for row in nested if isinstance(row, dict)]
            nested_parsed = _normalize_arm_result(nested)
            if nested_parsed:
                return nested_parsed
        if isinstance(nested, list):
            return [row for row in nested if isinstance(row, dict)]

    content = parsed.get("content")
    if isinstance(content, str):
        try:
            return _normalize_arm_result(json.loads(content))
        except (json.JSONDecodeError, TypeError):
            return []
    if isinstance(content, list):
        rows = []
        for item in content:
            if not isinstance(item, dict):
                continue
            nested_text = item.get("text")
            if isinstance(nested_text, str):
                try:
                    nested = json.loads(nested_text)
                    rows.extend(_normalize_arm_result(nested))
                except (json.JSONDecodeError, TypeError):
                    continue
        if rows:
            return rows

    columns = parsed.get("columns") or parsed.get("Columns")
    rows = parsed.get("rows") or parsed.get("Rows")
    if isinstance(columns, list) and isinstance(rows, list):
        names = []
        for column in columns:
            if isinstance(column, dict):
                names.append(column.get("name") or column.get("name") or column.get("ColumnName") or "")
            else:
                names.append(str(column))
        return [
            {names[index]: value for index, value in enumerate(row) if index < len(names)}
            for row in rows if isinstance(row, (dict, list))
        ]
    return [row for row in parsed.get("rows", []) if isinstance(row, dict)]


def _prepare(days: int, arm_cost_result: Any = None) -> tuple[list[dict[str, Any]], dict[str, str], str | None]:

    arm_rows = _normalize_arm_result(arm_cost_result) if arm_cost_result is not None else []
    if arm_rows:
        info = provenance("arm-mcp-cost-management", "Azure Resource Manager MCP", f"last {days} days")
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        recent = []
        for row in arm_rows:
            period = _parse_date(_field(row, "ChargePeriodStart", "UsageDate", "Date", "date"))
            if period is not None and period >= cutoff:
                recent.append(row)
        if not recent:
            return [], info, f"No AI cost rows fall within the last {days} days ARM MCP window."
        currencies = {_text(_field(row, "BillingCurrency", "currency")).upper() for row in recent if _field(row, "BillingCurrency", "currency")}
        if len(currencies) > 1:
            info["currency"] = "MIXED"
            return [], info, "AI cost rows contain multiple billing currencies; convert to one currency before aggregation."
        info["currency"] = next(iter(currencies)) if currencies else "UNKNOWN"
        return recent, info, None

    rows, info, error = _load_rows(days)
    if error:
        return [], info, error
    if info.get("source") != _COST_MANAGEMENT_SOURCE:  # already filtered to AI services by the query
        rows = [row for row in rows if _is_ai(row)]
    if not rows:
        return [], info, "No Azure OpenAI / AI Foundry rows matched the FOCUS data."
    currencies = {_text(_field(row, "BillingCurrency")).upper() for row in rows if _field(row, "BillingCurrency")}
    currency = next(iter(currencies)) if len(currencies) == 1 else "MIXED" if currencies else "UNKNOWN"
    info["currency"] = currency
    if currency == "MIXED":
        return [], info, "AI cost rows contain multiple billing currencies; convert to one currency before aggregation."
    return rows, info, None


def _stats() -> dict[str, Any]:
    return {"cost": 0.0, "ptu_cost": 0.0, "token_cost": 0.0,
            "tokens": defaultdict(float), "rates": defaultdict(lambda: {"cost": 0.0, "tokens": 0.0})}


def _record(stats: dict[str, Any], row: dict[str, Any]) -> None:
    cost, ptu = _cost(row), _is_ptu(row)
    stats["cost"] += cost
    if ptu:
        stats["ptu_cost"] += cost
    kind = _token_kind(row)
    if kind:
        count = _quantity(row, kind)
        stats["tokens"][kind] += count
        if not ptu and count > 0:
            stats["token_cost"] += cost
            stats["rates"][kind]["cost"] += cost
            stats["rates"][kind]["tokens"] += count


def _aggregate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    totals, groups, models = _stats(), {}, {}
    for row in rows:
        deployment, model, meter = _deployment(row), _model(row), _meter(row)
        _record(totals, row)
        key = (deployment, model, meter)
        group = groups.setdefault(key, {"deployment": deployment, "model": model, "meter": meter, **_stats()})
        _record(group, row)
        _record(models.setdefault(model, _stats()), row)
    return {"totals": totals, "groups": groups, "models": models}
def _token_counts(values: dict[str, float]) -> dict[str, float]:
    return {kind: round(values.get(kind, 0.0), 3)
            for kind in ("input", "output", "cached_input", "unclassified")}


def _rates(stats: dict[str, Any]) -> dict[str, dict[str, float]]:
    result = {}
    for kind, values in sorted(stats["rates"].items()):
        count = values["tokens"]
        if count > 0:
            result[kind] = {"cost": round(values["cost"], 8), "tokens": round(count, 3),
                            "cost_per_1k_tokens": round(values["cost"] * 1000 / count, 8)}
    return result


def _error(message: str, info: dict[str, str]) -> dict[str, Any]:
    return {"error": message, "provenance": info}


@tool(description="Break down Azure OpenAI / AI Foundry cost by deployment, model, and meter, including token usage and PTU charges.")
def analyze_azure_ai_costs(days_back: int = 30, group_limit: int = 100, arm_cost_result: Any = None) -> dict[str, Any]:
    """Summarize AI spend and tokens by deployment, model, and meter."""
    if isinstance(group_limit, bool) or not isinstance(group_limit, int) or not 1 <= group_limit <= 1000:
        return _error("group_limit must be an integer from 1 to 1000.",
                      provenance("unavailable", "Azure OpenAI / AI Foundry", "invalid window"))
    rows, info, error = _prepare(days_back, arm_cost_result=arm_cost_result)
    if error:
        return _error(error, info)
    data = _aggregate(rows)
    totals = data["totals"]
    ordered = sorted(data["groups"].values(), key=lambda item: (-item["cost"], item["deployment"], item["model"], item["meter"]))
    breakdown = [{"deployment": row["deployment"], "model": row["model"], "meter": row["meter"],
                  "cost": round(row["cost"], 8), "token_cost": round(row["token_cost"], 8),
                  "ptu_cost": round(row["ptu_cost"], 8), "tokens": _token_counts(row["tokens"])}
                 for row in ordered[:group_limit]]
    return {"days_back": days_back, "row_count": len(rows),
            "totals": {"cost": round(totals["cost"], 8), "token_cost": round(totals["token_cost"], 8),
                       "ptu_cost": round(totals["ptu_cost"], 8), "tokens": _token_counts(totals["tokens"])},
            "breakdown": breakdown, "omitted_groups": len(ordered) - len(breakdown), "provenance": info}


@tool(description="Calculate observed cost per 1,000 Azure OpenAI input, output, and cached-input tokens, optionally filtered by model. PTU charges are excluded.")
def calculate_ai_cost_per_1k_tokens(days_back: int = 30, model: str | None = None, arm_cost_result: Any = None) -> dict[str, Any]:
    """Calculate observed unit rates from non-PTU token-meter rows."""
    rows, info, error = _prepare(days_back, arm_cost_result=arm_cost_result)
    if error:
        return _error(error, info)
    if model:
        rows = [row for row in rows if _model(row).casefold() == model.strip().casefold()]
        if not rows:
            return _error(f"No cost rows found for model '{model}'.", info)
    rates = _rates(_aggregate(rows)["totals"])
    if not rates:
        return _error("No non-PTU token-meter costs and quantities are available to calculate rates.", info)
    return {"days_back": days_back, "model": model or "all models", "currency": info["currency"],
            "rates": rates, "provenance": info}


@tool(description="Estimate PTU versus PAYG break-even token volume from observed PTU charges and non-PTU token rates. This is not a purchase recommendation.")
def analyze_ptu_payg_break_even(days_back: int = 30, arm_cost_result: Any = None) -> dict[str, Any]:
    """Compare observed PTU costs and PAYG rates normalized to a 30-day month."""
    rows, info, error = _prepare(days_back, arm_cost_result=arm_cost_result)
    if error:
        return _error(error, info)
    totals = _aggregate(rows)["totals"]
    ptu = totals["ptu_cost"]
    payg_tokens = sum(value["tokens"] for value in totals["rates"].values())
    payg_cost = sum(value["cost"] for value in totals["rates"].values())
    if payg_tokens <= 0 or payg_cost <= 0:
        return _error("PAYG comparison requires non-PTU token-meter rows with positive cost and token quantity.", info)
    if ptu <= 0:
        # Normal for PAYG-only tenants: report the baseline instead of failing the tool call.
        return {"days_back": days_back, "currency": info["currency"], "break_even_computable": False,
                "reason": "No PTU charges in the window, so there is no observed PTU price to compare against.",
                "monthly_payg_token_cost": round(payg_cost * 30 / days_back, 8),
                "payg_cost_per_1k_tokens": round(payg_cost * 1000 / payg_tokens, 8),
                "observed_tokens_per_month": round(sum(totals["tokens"].values()) * 30 / days_back, 3),
                "provenance": info}
    monthly_ptu = ptu * 30 / days_back
    payg_rate = payg_cost / payg_tokens
    observed = sum(totals["tokens"].values()) * 30 / days_back
    threshold = monthly_ptu / payg_rate
    return {"days_back": days_back, "currency": info["currency"], "monthly_ptu_cost": round(monthly_ptu, 8),
            "payg_cost_per_1k_tokens": round(payg_rate * 1000, 8),
            "break_even_tokens_per_month": round(threshold, 3), "observed_tokens_per_month": round(observed, 3),
            "observed_volume_above_break_even": observed >= threshold,
            "assumptions": ["Observed spend and token volume scale linearly to 30 days.",
                            "PAYG rate is the weighted average across non-PTU token meters.",
                            "Capacity, quality, and workload suitability are not evaluated."],
            "provenance": info}
def _observed_alternatives(models: dict[str, Any], min_savings_pct: float) -> list[dict[str, Any]]:
    """Fallback: compare only models that appear in the caller's own cost data."""
    suggestions = []
    kinds = ("input", "output", "cached_input")
    for current, current_data in sorted(models.items()):
        if current == "Unknown model":
            continue
        alternatives = []
        for candidate, candidate_data in sorted(models.items()):
            if candidate in (current, "Unknown model"):
                continue
            common = [kind for kind in kinds
                      if current_data["rates"][kind]["tokens"] > 0
                      and candidate_data["rates"][kind]["tokens"] > 0]
            count = sum(current_data["rates"][kind]["tokens"] for kind in common)
            current_cost = sum(current_data["rates"][kind]["cost"] for kind in common)
            projected_cost = sum(current_data["rates"][kind]["tokens"]
                * candidate_data["rates"][kind]["cost"] / candidate_data["rates"][kind]["tokens"]
                for kind in common)
            if not common or count <= 0 or current_cost <= 0 or projected_cost < 0:
                continue
            saving = (current_cost - projected_cost) / current_cost * 100
            if saving >= min_savings_pct:
                alternatives.append({"current_model": current, "candidate_model": candidate,
                    "current_cost_per_1k_tokens": round(current_cost * 1000 / count, 8),
                    "candidate_cost_per_1k_tokens": round(projected_cost * 1000 / count, 8),
                    "observed_tokens": round(count, 3), "compared_token_types": common,
                    "estimated_savings_pct": round(saving, 2), "type": "suggestion"})
        if alternatives:
            suggestions.append(min(alternatives,
                key=lambda item: (-item["estimated_savings_pct"], item["candidate_model"])))
    suggestions.sort(key=lambda item: (-item["estimated_savings_pct"], item["current_model"]))
    return suggestions


def _usage_mix(rows: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    """(model, deployment) -> standard text-token counts and cost, keyed like the price catalog."""
    from services.ai_model_catalog import parse_meter

    mix: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        # Batch, long-context, cache-write and fine-tune meters have no like-for-like catalog price.
        parsed = None if _is_ptu(row) else parse_meter(_meter(row))
        if not parsed:
            continue
        model, deployment, kind = parsed
        entry = mix.setdefault((model, deployment), {"tokens": defaultdict(float), "cost": 0.0})
        entry["tokens"][kind] += _quantity(row, kind)
        entry["cost"] += _cost(row)
    return mix


def _catalog_alternatives(rows: list[dict[str, Any]], days_back: int, min_savings_pct: float,
                          max_candidates: int, providers: list[str] | None, min_price_ratio: float,
                          catalog: dict[tuple[str, str, str], dict[str, float]]) -> list[dict[str, Any]]:
    from services.ai_model_catalog import model_key, specialties

    wanted = [provider.strip().lower() for provider in providers or [] if provider.strip()]
    scale = 30 / days_back
    results = []
    for (model, deployment), usage in sorted(_usage_mix(rows).items(), key=lambda item: -item[1]["cost"])[:5]:
        tokens = {kind: count for kind, count in usage["tokens"].items() if count > 0}
        if not tokens or usage["cost"] <= 0:
            continue
        key = model_key(model)
        # Compare list price with list price when the current model is in the catalog.
        listed = [prices for (_, name, dep), prices in catalog.items() if dep == deployment and model_key(name) == key]
        def priced(prices: dict[str, float]) -> float:
            return sum(count / 1000 * prices.get(kind, prices["input"]) for kind, count in tokens.items())
        baseline = priced(listed[0]) if len(listed) == 1 else usage["cost"]
        options = []
        for (provider, name, dep), prices in catalog.items():
            if dep != deployment or model_key(name) == key or specialties(name) - specialties(model):
                continue
            if wanted and not any(term in provider.lower() or term in name for term in wanted):
                continue
            projected = priced(prices)
            saving = (baseline - projected) / baseline * 100 if baseline > 0 else 0
            # Price band as a coarse proxy for model class: skip far smaller models unless asked.
            if saving >= min_savings_pct and projected >= baseline * min_price_ratio:
                option = {"model": name, "provider": provider,
                          "projected_monthly_cost": round(projected * scale, 2),
                          "estimated_savings_pct": round(saving, 1)}
                if "cached_input" in tokens and "cached_input" not in prices:
                    option["cached_input_priced_as_input"] = True
                options.append(option)
        options.sort(key=lambda option: (-option["estimated_savings_pct"], option["model"]))
        seen: set[tuple[str, float]] = set()
        options = [option for option in options  # same provider at the same price is one model under two names
                   if (key_ := (option["provider"], option["projected_monthly_cost"])) not in seen and not seen.add(key_)]
        results.append({"current_model": model, "deployment": deployment,
                        "observed_monthly_cost": round(usage["cost"] * scale, 2),
                        "baseline": "list price" if len(listed) == 1 else "observed cost",
                        "baseline_monthly_cost": round(baseline * scale, 2),
                        "monthly_tokens": {kind: round(count * scale) for kind, count in tokens.items()},
                        "alternatives": options[:max_candidates]})
    return results


@tool(description="Compare the AI models you use against every Foundry model list price for the same token mix and deployment type, and return the cheapest alternatives. Suggestions only; quality and workload fit are not evaluated.")
def suggest_ai_model_mix_optimization(days_back: int = 30, min_savings_pct: float = 5.0, arm_cost_result: Any = None,
                                      max_candidates: int = 3, providers: list[str] | None = None,
                                      min_price_ratio: float = 0.2) -> dict[str, Any]:
    """Re-price observed token mixes on catalog models.

    providers filters by name, e.g. ["openai", "phi"]. min_price_ratio keeps alternatives
    costing at least that share of the current model (0 shows every cheaper model).
    """
    if isinstance(min_savings_pct, bool) or not isinstance(min_savings_pct, (int, float)) or not 0 <= min_savings_pct <= 100:
        return _error("min_savings_pct must be between 0 and 100.",
                      provenance("unavailable", "Azure OpenAI / AI Foundry", "invalid window"))
    max_candidates = max(1, min(int(max_candidates or 3), 10))
    try:
        min_price_ratio = max(0.0, min(float(min_price_ratio), 1.0))
    except (TypeError, ValueError):
        min_price_ratio = 0.2
    rows, info, error = _prepare(days_back, arm_cost_result=arm_cost_result)
    if error:
        return _error(error, info)
    note = "Suggestions only: validate quality, latency, safety, and workload fit before changing model routing."
    from services.ai_model_catalog import get_catalog

    catalog, meta, catalog_error = (({}, {}, "The retail price catalog is not used in demo mode.")
                                    if demo_mode_enabled() else get_catalog())
    if catalog:
        return {"days_back": days_back, "minimum_savings_pct": float(min_savings_pct), "currency": info["currency"],
                "models": _catalog_alternatives(rows, days_back, float(min_savings_pct), max_candidates, providers,
                                                 min_price_ratio, catalog),
                "min_price_ratio": min_price_ratio,
                "price_catalog": meta,
                "note": note + " Alternatives use list prices before negotiated discounts and stay within min_price_ratio of the current price.",
                "provenance": info}
    return {"days_back": days_back, "minimum_savings_pct": float(min_savings_pct),
            "suggestions": _observed_alternatives(_aggregate(rows)["models"], float(min_savings_pct)),
            "note": f"{note} {catalog_error} Compared only models present in your cost data.",
            "provenance": info}


@tool(description="Estimate an AI conversation cost from observed per-model input, output, and cached-input token rates and supplied token counts.")
def estimate_ai_conversation_cost(model: str, input_tokens: int, output_tokens: int,
                                  cached_input_tokens: int = 0, days_back: int = 30, arm_cost_result: Any = None) -> dict[str, Any]:
    """Estimate conversation cost from historical model-specific token rates."""
    counts = (input_tokens, output_tokens, cached_input_tokens)
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in counts):
        return _error("Token counts must be non-negative integers.",
                      provenance("unavailable", "Azure OpenAI / AI Foundry", "invalid window"))
    if cached_input_tokens > input_tokens:
        return _error("cached_input_tokens cannot exceed input_tokens.",
                      provenance("unavailable", "Azure OpenAI / AI Foundry", "invalid window"))
    if not isinstance(model, str) or not model.strip():
        return _error("model must be a non-empty model name.",
                      provenance("unavailable", "Azure OpenAI / AI Foundry", "invalid window"))
    rows, info, error = _prepare(days_back, arm_cost_result=arm_cost_result)
    if error:
        return _error(error, info)
    selected = [row for row in rows if _model(row).casefold() == model.strip().casefold()]
    if not selected:
        return _error(f"No cost rows found for model '{model}'.", info)
    rates = _aggregate(selected)["totals"]["rates"]
    if any(kind not in rates or rates[kind]["tokens"] <= 0 for kind in ("input", "output")):
        return _error(f"Historical input and output token rates are unavailable for model '{model}'.", info)
    input_rate = rates["input"]["cost"] / rates["input"]["tokens"]
    output_rate = rates["output"]["cost"] / rates["output"]["tokens"]
    cached = rates.get("cached_input")
    cached_rate = cached["cost"] / cached["tokens"] if cached and cached["tokens"] > 0 else input_rate
    line_items = {"input": (input_tokens - cached_input_tokens) * input_rate,
                  "cached_input": cached_input_tokens * cached_rate, "output": output_tokens * output_rate}
    return {"model": model.strip(), "currency": info["currency"],
            "token_counts": {"input": input_tokens, "uncached_input": input_tokens - cached_input_tokens,
                             "cached_input": cached_input_tokens, "output": output_tokens},
            "rates_per_1k_tokens": {"input": round(input_rate * 1000, 8),
                                    "cached_input": round(cached_rate * 1000, 8),
                                    "output": round(output_rate * 1000, 8)},
            "cost_by_token_type": {key: round(value, 10) for key, value in line_items.items()},
            "estimated_cost": round(sum(line_items.values()), 10),
            "assumptions": [] if cached and cached["tokens"] > 0 else
                ["No separate cached-input rate observed; normal input rate used for cached tokens."],
            "provenance": info}


__all__ = ["analyze_azure_ai_costs", "calculate_ai_cost_per_1k_tokens", "analyze_ptu_payg_break_even",
           "suggest_ai_model_mix_optimization", "estimate_ai_conversation_cost"]
