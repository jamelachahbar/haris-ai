"""
Tool output guard — caps oversized tool results before they reach the model.

Implemented as an agent-framework FunctionMiddleware so it runs automatically
after every tool call, no manual hook required.

Why this exists:
  Large KQL/ADX results (e.g. cost rows × resources × days) routinely exceed
  the model's context window and cause empty responses. We can't trust the
  agent to self-limit via prompt guidance, so we enforce a hard cap here.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any

from agent_framework import FunctionInvocationContext, function_middleware

from services.provenance import PROVENANCE_KEY, is_provenance_block

logger = logging.getLogger(__name__)

# Defaults sized for ~6K tokens of tool output — safe for any current model.
MAX_CHARS = int(os.getenv("TOOL_OUTPUT_MAX_CHARS", "24000"))
MAX_ROWS = int(os.getenv("TOOL_OUTPUT_MAX_ROWS", "50"))

_COST_KEYS = ("Cost", "EffectiveCost", "TotalCost", "BilledCost", "cost", "total_cost")


def _row_cost(row: Any) -> float:
    """Best-effort numeric cost lookup, handles {row: {...}} wrapping."""
    if not isinstance(row, dict):
        return 0.0
    inner = row.get("row") if isinstance(row.get("row"), dict) else row
    for key in _COST_KEYS:
        value = inner.get(key)
        if isinstance(value, (int, float)):
            return float(value)
    return 0.0


def _serialize(value: Any) -> str:
    try:
        return json.dumps(value, default=str)
    except (TypeError, ValueError):
        return str(value)


def _is_row_list(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and isinstance(value[0], dict)


def _has_provenance(value: Any) -> bool:
    return isinstance(value, dict) and is_provenance_block(value.get(PROVENANCE_KEY))


def _fits(value: Any) -> bool:
    return len(_serialize(value)) <= MAX_CHARS


def _shrink_with_provenance(value: dict, tool_name: str) -> dict:
    """Shrink a provenance-bearing dict while always retaining its provenance.

    1. Row cap: every top-level list-of-dicts field is capped at MAX_ROWS
       (top-N by cost, same ranking as bare lists).
    2. Char cap: row lists are trimmed from the tail until the serialized
       result fits MAX_CHARS.
    3. Fallback: the non-provenance payload is serialized and char-truncated
       into ``_truncated_payload``; provenance stays a structured dict.
    """
    provenance = value[PROVENANCE_KEY]
    body = {k: v for k, v in value.items() if k != PROVENANCE_KEY}
    row_keys = [k for k, v in body.items() if _is_row_list(v)]
    original_counts = {k: len(body[k]) for k in row_keys}
    changed = False

    # Stable sort: rows without a cost field keep their original order.
    for key in row_keys:
        if len(body[key]) > MAX_ROWS:
            body[key] = sorted(body[key], key=_row_cost, reverse=True)[:MAX_ROWS]
            changed = True
            logger.warning(
                "tool_output_guard: %s returned %d rows in '%s', kept top %d by cost (provenance kept)",
                tool_name, original_counts[key], key, MAX_ROWS,
            )

    def _assemble() -> dict:
        out = dict(body)
        if changed:
            kept = {k: len(body[k]) for k in row_keys}
            out["_truncated"] = True
            out["_original_row_count"] = sum(original_counts.values())
            out["_kept_row_count"] = sum(kept.values())
            if len(row_keys) > 1:
                out["_truncated_rows"] = {
                    k: {"original_row_count": original_counts[k], "kept_row_count": kept[k]}
                    for k in row_keys
                }
            out["_truncation_note"] = (
                f"Showing {out['_kept_row_count']} of {out['_original_row_count']} rows "
                f"ranked by cost (tool-output budget: {MAX_ROWS} rows / {MAX_CHARS:,} chars). "
                f"Provenance describes the full result. Narrow your query "
                f"(shorter window, fewer dimensions, top-N) for full results."
            )
        out[PROVENANCE_KEY] = provenance
        return out

    result = _assemble()
    if _fits(result):
        return result if changed else value

    # Trim row lists (largest first) from the tail until the result fits.
    for key in sorted(row_keys, key=lambda k: len(_serialize(body[k])), reverse=True):
        rows = sorted(body[key], key=_row_cost, reverse=True)
        changed = True
        lo, hi = 0, len(rows) - 1  # hi: current length is known not to fit
        while lo < hi:
            mid = (lo + hi + 1) // 2
            body[key] = rows[:mid]
            if _fits(_assemble()):
                lo = mid
            else:
                hi = mid - 1
        body[key] = rows[:lo]
        result = _assemble()
        if _fits(result):
            logger.warning(
                "tool_output_guard: %s exceeded %d chars, trimmed '%s' to %d rows (provenance kept)",
                tool_name, MAX_CHARS, key, lo,
            )
            return result

    # Fallback: payload is not row-shaped (or rows alone are oversized).
    payload_text = _serialize({k: v for k, v in value.items() if k != PROVENANCE_KEY})
    overhead = len(_serialize(provenance)) + 600
    budget = max(MAX_CHARS - overhead, 0)
    dropped = max(len(payload_text) - budget, 0)
    logger.warning(
        "tool_output_guard: %s returned %d chars, payload truncated to %d (provenance kept)",
        tool_name, len(payload_text), budget,
    )
    return {
        "_truncated": True,
        "_truncated_payload": payload_text[:budget],
        "_truncation_note": (
            f"[... truncated {dropped:,} chars of payload. "
            f"Result exceeded {MAX_CHARS:,}-char tool-output budget. "
            f"Provenance describes the full result. Narrow the query "
            f"(shorter window, fewer dimensions, top-N) for full results ...]"
        ),
        PROVENANCE_KEY: provenance,
    }


def _shrink_provenance_json(text: str, tool_name: str) -> str | None:
    """Handle tools that return a JSON string carrying provenance.

    Returns the shrunk JSON string, the original text if already within
    budget, or ``None`` when the text is not a provenance-bearing JSON object.
    """
    stripped = text.lstrip()
    if not stripped.startswith("{") or f'"{PROVENANCE_KEY}"' not in text:
        return None
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not _has_provenance(parsed):
        return None
    shrunk = _shrink_with_provenance(parsed, tool_name)
    return text if shrunk is parsed else json.dumps(shrunk, default=str)


def _shrink(value: Any, tool_name: str) -> Any:
    """Cap list-of-dicts at MAX_ROWS, else hard char-cap the serialized form.

    Results carrying a ``provenance`` block (dict or JSON-object string) are
    shrunk structurally so the provenance metadata is always retained.
    """
    if _has_provenance(value):
        return _shrink_with_provenance(value, tool_name)
    if isinstance(value, str):
        shrunk = _shrink_provenance_json(value, tool_name)
        if shrunk is not None:
            return shrunk

    # Case 1: list of dicts → keep top-N by cost (or first N if no cost field)
    if isinstance(value, list) and value and isinstance(value[0], dict):
        if len(value) <= MAX_ROWS:
            return value
        ranked = sorted(value, key=_row_cost, reverse=True)
        kept = ranked[:MAX_ROWS]
        logger.warning(
            "tool_output_guard: %s returned %d rows, kept top %d by cost",
            tool_name, len(value), MAX_ROWS,
        )
        return {
            "_truncated": True,
            "_original_row_count": len(value),
            "_kept_row_count": len(kept),
            "_truncation_note": (
                f"Showing top {MAX_ROWS} of {len(value)} rows ranked by cost. "
                f"Narrow your query (shorter window, fewer dimensions, top-N) for full results."
            ),
            "rows": kept,
        }

    # Case 2: anything else → enforce char budget on the serialized form
    if isinstance(value, str):
        text = value
        was_str = True
    else:
        try:
            text = json.dumps(value, default=str)
        except (TypeError, ValueError):
            text = str(value)
        was_str = False

    if len(text) <= MAX_CHARS:
        return value

    dropped = len(text) - MAX_CHARS
    logger.warning(
        "tool_output_guard: %s returned %d chars, truncated to %d",
        tool_name, len(text), MAX_CHARS,
    )
    truncated = (
        text[:MAX_CHARS]
        + f"\n\n[... truncated {dropped:,} chars. "
          f"Result exceeded {MAX_CHARS:,}-char tool-output budget. "
          f"Narrow the query (shorter window, fewer dimensions, top-N) for full results ...]"
    )
    return truncated if was_str else truncated


@function_middleware
async def cap_tool_output(context: FunctionInvocationContext, call_next):
    """Run tool, then shrink result if oversized. Never raises."""
    await call_next()
    try:
        tool_name = getattr(context.function, "name", "unknown")
        context.result = _shrink(context.result, tool_name)
    except Exception as exc:  # defensive — never let the guard break a tool call
        logger.exception("tool_output_guard failed (passing original result): %s", exc)
