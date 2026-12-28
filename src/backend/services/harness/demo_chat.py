"""Deterministic, credential-free demo chat adapter.

THIS IS NOT A LARGE LANGUAGE MODEL. It is a small, fully deterministic router
that recognizes a handful of supported FinOps questions and calls the *same*
tool functions the live agent uses, against the local demo FOCUS dataset
(``HARIS_DEMO_MODE=true``). No network calls are made and no Azure OpenAI /
AI Foundry credentials are used, read, or required by this module.

Every response is explicitly labeled as a synthetic/offline demo answer, and
any dollar figures are labeled "simulated" -- this mode never reports real,
realized savings or live cloud spend.

This module is only invoked when demo-chat mode is enabled (see
``core/config.py:DEMO_CHAT_MODE``) and is wired in as an early branch in
``services/harness/runner.py:stream_response`` *before* any live-agent setup
runs. It has zero effect on the live Agent Framework path: if demo-chat mode
is disabled, this module is never imported for request handling and the live
agent behaves exactly as it did before this module existed. Live-mode
failures (e.g. missing ``PROJECT_ENDPOINT``) are never silently caught and
routed here -- routing only happens based on the explicit demo-chat flag.
"""

from __future__ import annotations

import logging
import re
import traceback
from collections.abc import Generator
from typing import Any, Callable

from .sse import (
    format_done,
    format_error,
    format_streaming_sse,
    format_tool_result,
    format_tool_start,
)

logger = logging.getLogger(__name__)

DISCLAIMER = (
    "**[DEMO MODE]** This is a deterministic, offline calculation over the local demo FOCUS "
    "dataset -- not a live LLM/agent response, and no Azure credentials were used. Any dollar "
    "figures below are **simulated**, not real spend or realized savings.\n"
)

_UNSUPPORTED_MESSAGE = (
    "**[DEMO MODE]** This question isn't one of the deterministic demo categories this offline "
    "adapter supports (cost drivers, cost anomalies, spend forecast, AI/token cost, PTU break-even, "
    "or commitment/reservation savings). Rather than guess, this honestly reports that it cannot "
    "answer it in demo mode. Ask about one of those six topics, or enable live agent mode "
    "(`-Live` on `scripts/dev.ps1`) with Azure OpenAI/AI Foundry credentials for open-ended questions."
)

# ---------------------------------------------------------------------------
# Classification -- simple deterministic keyword/regex routing. There is no
# LLM available in demo mode, so this intentionally stays simple and honest
# about what it can match instead of guessing.
# ---------------------------------------------------------------------------

_CATEGORY_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("anomaly", re.compile(r"\b(anomal\w*|spike\w*|unusual|unexpected\s+(?:cost|spend)|outlier\w*)\b", re.I)),
    ("ptu", re.compile(r"\bptu\b|provisioned\s+throughput|break[- ]?even", re.I)),
    ("ai_cost", re.compile(r"\b(ai\s+cost|token\w*|openai|ai\s+foundry|gpt|cognitive\s+services)\b", re.I)),
    ("commitments", re.compile(r"\b(commitment\w*|reserved\s+instance\w*|reservation\w*|savings\s+plan\w*)\b", re.I)),
    ("forecast", re.compile(r"\b(forecast\w*|project\w*|predict\w*|next\s+month|month[- ]?end)\b", re.I)),
    (
        "cost_drivers",
        re.compile(
            r"\b(cost\s+driver\w*|top\s+cost\w*|biggest\s+cost\w*|driving\s+(?:the\s+)?cost|"
            r"cost\s+breakdown|where\s+(?:is|are)\s+(?:my\s+|the\s+)?(?:money|cost\w*|spend)|"
            r"which\s+service)\b",
            re.I,
        ),
    ),
]


def classify_prompt(user_input: str) -> str | None:
    """Return a supported demo category name, or ``None`` if unsupported."""
    text = (user_input or "").strip()
    for category, pattern in _CATEGORY_PATTERNS:
        if pattern.search(text):
            return category
    return None


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------


def _money(value: Any) -> str:
    try:
        return f"${float(value):,.2f}"
    except (TypeError, ValueError):
        return "n/a"


def _pct(value: Any) -> str:
    """Format a 0-1 ratio (as returned by commitment_tools) as a percentage."""
    try:
        return f"{float(value) * 100:.1f}%"
    except (TypeError, ValueError):
        return "n/a"


def _render_generic(result: dict[str, Any], headline: str, money_keys: set[str]) -> str:
    """Render a result dict's scalar/list fields as a readable bullet list.

    ``money_keys`` names fields that should be labeled "(simulated)" because
    they represent cost/savings figures computed over demo data.
    """
    lines = [headline, ""]
    for key, value in result.items():
        if key in ("provenance", "error", "raw_data"):
            continue
        if isinstance(value, dict):
            continue
        label = key.replace("_", " ")
        if key in money_keys:
            lines.append(f"- {label}: {_money(value)} (simulated)")
        elif isinstance(value, list):
            if not value:
                continue
            lines.append(f"- {label}:")
            for item in value[:10]:
                lines.append(f"  - {item}")
        else:
            lines.append(f"- {label}: {value}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Category handlers. Each returns (tool_name, result_dict, markdown_text).
# They call the exact same tool functions used by the live agent -- only the
# *invocation* (not the calculation logic) is demo-adapter specific.
# ---------------------------------------------------------------------------


def _handle_cost_drivers(_user_input: str) -> tuple[str, dict[str, Any], str]:
    from user_functions.azure_cost_management import get_azure_cost_management_data

    tool_name = "get_azure_cost_management_data"
    result = get_azure_cost_management_data(
        group_by=["ServiceName"], granularity="None", days_back=30, include_amortized=True,
    )
    if result.get("error"):
        return tool_name, result, f"Could not compute demo cost drivers: {result['error']}"

    breakdown = (result.get("breakdown") or {}).get("ServiceName") or {}
    top = list(breakdown.items())[:5]
    total = result.get("total_cost")
    lines = ["**Top cost drivers (last 30 days, demo FOCUS dataset):**", ""]
    if not top:
        lines.append("No cost rows were found in the demo dataset for this window.")
    for i, (name, cost) in enumerate(top, 1):
        lines.append(f"{i}. {name}: {_money(cost)} (simulated)")
    if total is not None:
        lines.append("")
        lines.append(f"Total demo spend across all services (30d): {_money(total)} (simulated)")
    return tool_name, result, "\n".join(lines)


def _handle_anomaly(_user_input: str) -> tuple[str, dict[str, Any], str]:
    from user_functions.anomaly_detection import analyze_timeseries_anomalies
    from user_functions.azure_cost_management import get_azure_cost_management_data

    cost_tool = "get_azure_cost_management_data"
    cost_result = get_azure_cost_management_data(
        group_by=["ServiceName"], granularity="Daily", days_back=60, include_amortized=True,
    )
    if cost_result.get("error"):
        return cost_tool, cost_result, f"Could not load demo daily costs: {cost_result['error']}"

    daily_costs = cost_result.get("daily_costs") or []
    if len(daily_costs) < 5:
        return (
            cost_tool,
            cost_result,
            "Not enough daily cost history in the demo dataset (need 5+ days) to run anomaly detection.",
        )

    values = [point["cost"] for point in daily_costs]
    tool_name = "analyze_timeseries_anomalies"
    result = analyze_timeseries_anomalies(values, method="level_shift")
    # Attach the upstream cost-source provenance so SSE provenance extraction
    # (services/provenance.py:get_provenance) has a source/as_of to surface,
    # since analyze_timeseries_anomalies itself is a pure numeric function
    # with no notion of a cost-management data source.
    if "provenance" not in result and cost_result.get("source"):
        result = {**result, "provenance": {
            "source": cost_result.get("source", "local-focus-demo"),
            "scope": "demo dataset",
            "window": f"last {len(daily_costs)} days",
            "currency": cost_result.get("currency", "USD"),
            "as_of": daily_costs[-1]["date"],
        }}

    anomaly_count = result.get("anomaly_count", 0)
    events = result.get("events") or []
    lines = [
        f"**Cost anomaly scan (last {len(daily_costs)} days, demo FOCUS dataset):**",
        "",
        f"- Method: {result.get('method_used', 'level_shift')}",
        f"- Anomalies found: {anomaly_count} / {result.get('total_points', len(values))} days",
    ]
    for event in events[:5]:
        idx = event.get("index")
        date = daily_costs[idx]["date"] if isinstance(idx, int) and 0 <= idx < len(daily_costs) else "?"
        lines.append(f"  - {date}: cost {_money(daily_costs[idx]['cost']) if isinstance(idx, int) and 0 <= idx < len(daily_costs) else '?'} (simulated) -- {event.get('description', 'anomalous point')}")
    if result.get("summary"):
        lines.append("")
        lines.append(str(result["summary"]))
    return tool_name, result, "\n".join(lines)


def _handle_forecast(_user_input: str) -> tuple[str, dict[str, Any], str]:
    from user_functions.forecast_tools import forecast_month_end

    tool_name = "forecast_month_end"
    result = forecast_month_end()
    if result.get("error"):
        return tool_name, result, f"Could not compute demo forecast: {result['error']}"

    points = result.get("forecasts") or []
    lines = ["**Month-end spend forecast (demo FOCUS dataset):**", ""]
    for point in points:
        month = point.get("month", "?")
        # _forecast_points() returns the projected total under the key "forecast".
        projected = point.get("forecast")
        actual = point.get("actual_to_date")
        bit = f"- {month}: projected {_money(projected)} (simulated)"
        if actual is not None:
            bit += f", actual-to-date {_money(actual)} (simulated)"
        if point.get("band_available") and point.get("lower_bound") is not None and point.get("upper_bound") is not None:
            bit += f", ~95% band {_money(point['lower_bound'])}-{_money(point['upper_bound'])} (simulated)"
        lines.append(bit)
    lines.append("")
    lines.append(f"Method: {result.get('confidence_method', 'n/a')}")
    return tool_name, result, "\n".join(lines)


def _handle_ai_cost(_user_input: str) -> tuple[str, dict[str, Any], str]:
    from user_functions.ai_cost_tools import analyze_azure_ai_costs

    tool_name = "analyze_azure_ai_costs"
    result = analyze_azure_ai_costs(days_back=30)
    if result.get("error"):
        return tool_name, result, f"Could not compute demo AI/token costs: {result['error']}"

    text = _render_generic(
        result,
        "**AI / token cost analysis (last 30 days, demo FOCUS dataset):**",
        money_keys={"total_cost", "payg_cost", "ptu_cost"},
    )
    return tool_name, result, text


def _handle_ptu(_user_input: str) -> tuple[str, dict[str, Any], str]:
    from user_functions.ai_cost_tools import analyze_ptu_payg_break_even

    tool_name = "analyze_ptu_payg_break_even"
    result = analyze_ptu_payg_break_even(days_back=30)
    if result.get("error"):
        return (
            tool_name,
            result,
            "Could not compute a demo PTU/PAYG break-even: "
            f"{result['error']} This is an honest limitation of the demo dataset, not a bug.",
        )

    text = _render_generic(
        result,
        "**PTU vs. PAYG break-even (last 30 days, demo FOCUS dataset):**",
        money_keys={"monthly_ptu_cost", "payg_cost_per_1k_tokens"},
    )
    return tool_name, result, text


def _handle_commitments(_user_input: str) -> tuple[str, dict[str, Any], str]:
    from user_functions.commitment_tools import analyze_commitment_savings

    tool_name = "analyze_commitment_savings"
    result = analyze_commitment_savings(days_back=90)
    if result.get("error"):
        return tool_name, result, f"Could not compute demo commitment savings: {result['error']}"

    coverage = result.get("commitment_coverage") or {}
    utilization = result.get("commitment_utilization") or {}
    lines = [
        "**Commitment / reservation savings (last 90 days, demo FOCUS dataset):**",
        "",
        f"- Data status: {result.get('data_status', 'unknown')}",
        f"- Coverage rate: {_pct(coverage.get('coverage_rate'))}",
        f"- Covered effective cost: {_money(coverage.get('covered_effective_cost'))} (simulated)",
        f"- Utilization rate: {_pct(utilization.get('rate'))} ({utilization.get('status', 'unknown')})",
    ]
    for note in (result.get("notes") or [])[:5]:
        lines.append(f"- Note: {note}")
    return tool_name, result, "\n".join(lines)


_HANDLERS: dict[str, Callable[[str], tuple[str, dict[str, Any], str]]] = {
    "cost_drivers": _handle_cost_drivers,
    "anomaly": _handle_anomaly,
    "forecast": _handle_forecast,
    "ai_cost": _handle_ai_cost,
    "ptu": _handle_ptu,
    "commitments": _handle_commitments,
}


def stream_demo_response(user_input: str, session_id: str) -> Generator[str, None, None]:
    """Deterministic offline replacement for ``runner.stream_response``.

    Mirrors the live function's signature/SSE event contract exactly
    (``format_tool_start`` / ``format_tool_result`` / ``format_streaming_sse`` /
    ``format_error`` / ``format_done``) so the existing frontend EventSource
    handling and provenance rendering work unchanged. Never calls out to
    Azure OpenAI / AI Foundry, and never silently falls back to canned text:
    unsupported prompts and tool failures are both reported honestly.
    """
    logger.info("demo_chat: handling session=%s input=%r", session_id, user_input)
    yield format_streaming_sse(DISCLAIMER, role="system")

    category = classify_prompt(user_input)
    if category is None:
        yield format_streaming_sse(_UNSUPPORTED_MESSAGE)
        yield format_done()
        return

    handler = _HANDLERS[category]
    tool_name = category
    try:
        yield format_tool_start(tool_name)
        tool_name, result, text = handler(user_input)
    except Exception as exc:  # noqa: BLE001 - must report, never crash the stream
        logger.exception("demo_chat: handler for category=%s failed", category)
        yield format_tool_result(tool_name, error=exc)
        yield format_error(
            "This demo calculation failed unexpectedly: "
            f"{exc}\n```\n{traceback.format_exc(limit=3)}\n```"
        )
        yield format_done()
        return

    yield format_tool_result(tool_name, result=result)
    yield format_streaming_sse(text)
    yield format_done()
