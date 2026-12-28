"""Shared local FOCUS data loading for deterministic FinOps capability tools."""

from __future__ import annotations

import csv
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def demo_mode_enabled() -> bool:
    return os.environ.get("HARIS_DEMO_MODE", "").strip().lower() in {"1", "true", "yes", "on"}


def load_demo_cost_rows() -> tuple[list[dict[str, Any]], str | None]:
    """Read the first available local FOCUS CSV or Parquet dataset."""
    data_dir = Path(__file__).resolve().parents[1] / "demo" / "data"
    if not data_dir.is_dir():
        return [], None

    files = sorted(
        (*data_dir.glob("*.parquet"), *data_dir.glob("*.csv")),
        key=lambda path: path.name.lower(),
    )
    for path in files:
        try:
            if path.suffix.lower() == ".csv":
                with path.open("r", encoding="utf-8-sig", newline="") as stream:
                    return [dict(row) for row in csv.DictReader(stream)], str(path)
            import pandas as pd

            frame = pd.read_parquet(path)
            return frame.to_dict(orient="records"), str(path)
        except (ImportError, OSError, ValueError, csv.Error) as exc:
            logger.warning("Skipping unreadable local FOCUS file %s (%s)", path.name, type(exc).__name__)

    return [], None


def demo_reference_now(rows: list[dict[str, Any]]) -> datetime:
    """Return the "as of" instant to use for demo date-window filtering.

    The committed demo FOCUS dataset covers a fixed historical window. If we
    filtered "last N days" relative to the real wall clock, every window
    query would silently return no rows once the dataset's dates fall out of
    the real-world recent past (e.g. a fixture dated June 2026 queried from a
    system clock already past that month). Anchor "now" to the dataset's own
    most recent ``ChargePeriodStart`` instead, matching the approach already
    used by ``services.cost_data_source.DemoCostDataSource``. Falls back to
    the real wall clock only when no parseable date is present.
    """
    latest: datetime | None = None
    for row in rows:
        value = row.get("ChargePeriodStart") if isinstance(row, dict) else None
        if value is None:
            continue
        try:
            parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            continue
        parsed = parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
        if latest is None or parsed > latest:
            latest = parsed
    return latest if latest is not None else datetime.now(timezone.utc)


def filter_demo_rows_by_scope(
    rows: list[dict[str, Any]], scope: str | None,
) -> list[dict[str, Any]]:
    """Filter local rows by a full ARM scope hierarchy or exact scope name."""
    if not scope:
        return rows
    normalized_scope = scope.strip().rstrip("/").casefold()
    parts = [part for part in scope.strip("/").split("/") if part]

    def values(row: dict[str, Any]) -> dict[str, str]:
        return {
            "".join(char for char in str(key).casefold() if char.isalnum()): str(value).strip()
            for key, value in row.items() if value not in (None, "")
        }

    def has_scope(row: dict[str, Any]) -> bool:
        indexed = values(row)
        resource_id = indexed.get("resourceid", "").casefold().rstrip("/")
        if len(parts) >= 2 and parts[0].casefold() == "subscriptions":
            subscription = parts[1].casefold()
            subscription_match = any(
                indexed.get(field, "").casefold() == subscription
                for field in ("subscriptionid", "subaccountid", "subscriptionname")
            )
            if len(parts) == 2:
                return subscription_match or (
                    resource_id == normalized_scope or resource_id.startswith(normalized_scope + "/")
                )
            if len(parts) >= 4 and parts[2].casefold() == "resourcegroups":
                resource_group_match = indexed.get("resourcegroupname", "").casefold() == parts[3].casefold()
                if len(parts) == 4:
                    return (
                        subscription_match and resource_group_match
                    ) or resource_id == normalized_scope or resource_id.startswith(normalized_scope + "/")
            if len(parts) >= 6 and parts[4].casefold() == "providers":
                return resource_id == normalized_scope or resource_id.startswith(normalized_scope + "/")
            return False
        if scope.strip().startswith("/"):
            return resource_id.startswith(normalized_scope)
        return any(
            indexed.get(field, "").casefold() == normalized_scope
            for field in ("subscriptionid", "subaccountid", "subscriptionname", "resourcegroupname")
        ) or resource_id == normalized_scope

    return [row for row in rows if has_scope(row)]


def provenance(
    source: str,
    scope: str,
    window: str,
    currency: str = "USD",
) -> dict[str, str]:
    return {
        "source": source,
        "scope": scope,
        "window": window,
        "currency": currency,
        "as_of": datetime.now(timezone.utc).isoformat(),
    }
