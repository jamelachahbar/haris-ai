"""
Provenance metadata for FinOps tool results.

Every cost/usage answer should be traceable to *where* the numbers came from.
``with_provenance`` attaches a small, deterministic ``provenance`` block to a
tool result without disturbing the existing result shape, and
``tool_output_guard`` preserves that block when it truncates oversized output.

Privacy: the raw query text is never stored. Only a SHA-256 hash of the
whitespace-normalized query is recorded, so secrets or PII embedded in a
query cannot leak through the provenance block.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

PROVENANCE_KEY = "provenance"
# Keys used when a non-dict result has to be wrapped to carry provenance.
ROWS_KEY = "rows"
RESULT_KEY = "result"

QUERY_HASH_PREFIX = "sha256:"
_REQUIRED_FIELDS = ("source", "as_of")
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class Provenance:
    """Where a tool result came from. All values are JSON-serializable."""

    source: str
    scope: str | None = None
    window: str | None = None
    currency: str | None = None
    as_of: str | None = None
    query_hash: str | None = None
    row_count: int | None = None
    cost_metric: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_query_hash(query: Any) -> str | None:
    """Deterministic, non-reversible fingerprint of a query.

    - ``str``: whitespace is collapsed and trimmed, so formatting-only changes
      hash identically. Case is preserved (KQL is case-sensitive).
    - ``Mapping``/``list``/other JSON-able: serialized with sorted keys.
    - ``None`` or empty input returns ``None``.

    Only the digest is returned; the query itself is never retained.
    """
    if query is None:
        return None
    if isinstance(query, str):
        canonical = _WHITESPACE_RE.sub(" ", query).strip()
    else:
        try:
            canonical = json.dumps(query, sort_keys=True, separators=(",", ":"), default=str)
        except (TypeError, ValueError):
            canonical = str(query)
    if not canonical:
        return None
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"{QUERY_HASH_PREFIX}{digest}"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _normalize_as_of(as_of: datetime | str | None) -> str:
    if as_of is None:
        return _utc_now_iso()
    if isinstance(as_of, datetime):
        if as_of.tzinfo is None:
            as_of = as_of.replace(tzinfo=timezone.utc)
        return (
            as_of.astimezone(timezone.utc)
            .replace(microsecond=0)
            .isoformat()
            .replace("+00:00", "Z")
        )
    return str(as_of)


def _infer_row_count(result: Any) -> int | None:
    if isinstance(result, list):
        return len(result)
    if isinstance(result, Mapping):
        rows = result.get(ROWS_KEY)
        if isinstance(rows, list):
            return len(rows)
    return None


def is_provenance_block(value: Any) -> bool:
    """True if ``value`` looks like a block produced by ``Provenance.to_dict``."""
    return isinstance(value, Mapping) and all(k in value for k in _REQUIRED_FIELDS) and isinstance(
        value.get("source"), str
    )


def build_provenance(
    result: Any = None,
    *,
    source: str,
    scope: str | None = None,
    window: str | None = None,
    currency: str | None = None,
    as_of: datetime | str | None = None,
    query: Any = None,
    row_count: int | None = None,
    cost_metric: str | None = None,
) -> Provenance:
    """Create a ``Provenance``; ``query_hash`` is derived from ``query``."""
    if not source:
        raise ValueError("provenance source is required")
    return Provenance(
        source=source,
        scope=scope,
        window=window,
        currency=currency,
        as_of=_normalize_as_of(as_of),
        query_hash=compute_query_hash(query),
        row_count=row_count if row_count is not None else _infer_row_count(result),
        cost_metric=cost_metric,
    )


def with_provenance(
    result: Any,
    *,
    source: str,
    scope: str | None = None,
    window: str | None = None,
    currency: str | None = None,
    as_of: datetime | str | None = None,
    query: Any = None,
    row_count: int | None = None,
    cost_metric: str | None = None,
) -> dict[str, Any]:
    """Return ``result`` with a ``provenance`` block attached.

    ``query_hash`` is computed from ``query``; the query itself is never
    included in the output. ``row_count`` is inferred from list/``rows``
    results when not supplied, and ``as_of`` defaults to now (UTC).

    Shape rules (the input object is never mutated):
    - ``dict`` without a ``provenance`` key (or with an existing provenance
      block, which is refreshed): shallow copy + ``provenance`` key. All
      existing keys are preserved.
    - ``dict`` whose ``provenance`` key holds unrelated data: wrapped as
      ``{"result": <dict>, "provenance": ...}`` so nothing is overwritten.
    - ``list``: ``{"rows": <list>, "provenance": ...}``.
    - anything else: ``{"result": <value>, "provenance": ...}``.
    """
    block = build_provenance(
        result,
        source=source,
        scope=scope,
        window=window,
        currency=currency,
        as_of=as_of,
        query=query,
        row_count=row_count,
        cost_metric=cost_metric,
    ).to_dict()

    if isinstance(result, Mapping):
        existing = result.get(PROVENANCE_KEY)
        if PROVENANCE_KEY not in result or existing is None or is_provenance_block(existing):
            return {**result, PROVENANCE_KEY: block}
        return {RESULT_KEY: dict(result), PROVENANCE_KEY: block}
    if isinstance(result, list):
        return {ROWS_KEY: result, PROVENANCE_KEY: block}
    return {RESULT_KEY: result, PROVENANCE_KEY: block}


def get_provenance(result: Any) -> dict[str, Any] | None:
    """Extract the provenance block from a result, if present and valid."""
    if isinstance(result, Mapping):
        block = result.get(PROVENANCE_KEY)
        if is_provenance_block(block):
            return dict(block)
    return None
