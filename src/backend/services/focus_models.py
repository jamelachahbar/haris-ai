"""
FOCUS™ canonical cost & usage model — FinOps Open Cost and Usage Specification.

This is the canonical ingestion schema for the platform (see
docs/PRD-SkillFactory-CostPlatform.md §6.6). Rather than inventing a bespoke
cost schema, we adopt FOCUS — the open, vendor-neutral standard that AWS,
Microsoft/Azure, Google Cloud, Oracle and others publish first-party exports to.
A FinOps engineer can export their billing in FOCUS format and upload it
("offline / snapshot" ingestion) with no live cloud connection.

Reference: https://focus.finops.org/focus-columns/

Design notes
------------
- We TYPE the core FOCUS columns (required + commonly-used recommended) but
  allow any extra columns through (``extra="allow"``). Azure exports carry ~60
  ``x_`` extension columns (x_ResourceGroupName, x_BilledCostInUsd, ...) — we
  keep them verbatim so no signal is lost, without having to enumerate them.
- Robust over strict: ``from_raw`` coerces real-world values (Decimal → float,
  pandas/py timestamps → ISO-8601 strings, ``Tags`` JSON-string → dict) and
  NEVER raises on a single bad row — the ingest layer collects per-row issues
  so one malformed line can't sink a whole upload.
- ``dedup_id`` is a deterministic hash of the row, so re-uploading the same
  FOCUS file is idempotent (upsert overwrites, no duplicate cost rows).
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)

# FOCUS spec versions we target. Provider-native exports are currently v1.2;
# the latest published spec is v1.4. We accept any and stamp what we saw.
SUPPORTED_FOCUS_VERSIONS = ("1.0", "1.1", "1.2", "1.3", "1.4")
DEFAULT_FOCUS_VERSION = "1.2"

# The FOCUS cost metrics — preserved DISTINCTLY (never collapsed to one number)
# so analysis can compute commitment savings (ListCost − EffectiveCost),
# amortized vs invoiced views, negotiated-rate deltas, etc.
COST_METRIC_COLUMNS = ("BilledCost", "EffectiveCost", "ListCost", "ContractedCost")


def _to_float(value: Any) -> float | None:
    """Coerce Decimal / numeric-string / number → float; None stays None."""
    if value is None or value == "":
        return None
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value))
    except (ValueError, TypeError):
        return None


def _to_iso(value: Any) -> str | None:
    """Coerce datetime/date (or ISO-ish string) → ISO-8601 string; None stays None."""
    if value is None or value == "":
        return None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    # pandas Timestamp / numpy datetime expose isoformat() or str() cleanly.
    iso = getattr(value, "isoformat", None)
    if callable(iso):
        try:
            return iso()
        except Exception:
            pass
    return str(value)


def _parse_tags(value: Any) -> dict[str, Any]:
    """FOCUS ``Tags`` arrives as a JSON string in Azure exports → dict.

    Already-dict values pass through; unparseable/empty values become ``{}``.
    """
    if value is None or value == "":
        return {}
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except (json.JSONDecodeError, ValueError):
            return {}
    return {}


class FocusRecord(BaseModel):
    """One FOCUS cost & usage row (core columns typed; extensions allowed).

    Build instances via ``FocusRecord.from_raw(row)`` which normalizes messy
    real-world values. The model itself is permissive so it never rejects an
    otherwise-usable row over a stray column.
    """

    # Keep unknown columns (Azure x_ extensions, future FOCUS columns) verbatim.
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    focus_version: str = Field(default=DEFAULT_FOCUS_VERSION)

    # --- Cost metrics (FOCUS keeps these separate on purpose) ---
    BilledCost: float | None = None
    EffectiveCost: float | None = None
    ListCost: float | None = None
    ContractedCost: float | None = None
    BillingCurrency: str | None = None

    # --- Timeframe ---
    ChargePeriodStart: str | None = None
    ChargePeriodEnd: str | None = None
    BillingPeriodStart: str | None = None
    BillingPeriodEnd: str | None = None

    # --- Account ---
    BillingAccountId: str | None = None
    BillingAccountName: str | None = None
    SubAccountId: str | None = None
    SubAccountName: str | None = None

    # --- Charge ---
    ChargeCategory: str | None = None
    ChargeClass: str | None = None
    ChargeDescription: str | None = None
    ChargeFrequency: str | None = None

    # --- Service ---
    ServiceName: str | None = None
    ServiceCategory: str | None = None
    ServiceSubcategory: str | None = None

    # --- Resource ---
    ResourceId: str | None = None
    ResourceName: str | None = None
    ResourceType: str | None = None
    Tags: dict[str, Any] = Field(default_factory=dict)

    # --- Location ---
    RegionId: str | None = None
    RegionName: str | None = None

    # --- SKU / pricing ---
    SkuId: str | None = None
    SkuMeter: str | None = None
    SkuPriceId: str | None = None
    ConsumedQuantity: float | None = None
    ConsumedUnit: str | None = None
    PricingQuantity: float | None = None
    PricingUnit: str | None = None

    # --- Provider / publisher ---
    ProviderName: str | None = None
    PublisherName: str | None = None
    InvoiceIssuerName: str | None = None

    # --- Commitment discount ---
    CommitmentDiscountId: str | None = None
    CommitmentDiscountType: str | None = None
    CommitmentDiscountCategory: str | None = None

    @classmethod
    def from_raw(cls, row: dict[str, Any], *, focus_version: str | None = None) -> "FocusRecord":
        """Normalize a raw FOCUS row (from Parquet/CSV/JSON) into a FocusRecord.

        Coerces Decimal→float, timestamps→ISO strings, and Tags JSON→dict for
        the known columns, and passes through every other column untouched.
        """
        data: dict[str, Any] = dict(row)

        for col in COST_METRIC_COLUMNS + ("ConsumedQuantity", "PricingQuantity"):
            if col in data:
                data[col] = _to_float(data[col])

        for col in (
            "ChargePeriodStart", "ChargePeriodEnd",
            "BillingPeriodStart", "BillingPeriodEnd",
        ):
            if col in data:
                data[col] = _to_iso(data[col])

        # Any remaining timestamp/Decimal values in extension (x_) columns must
        # still be JSON-serializable for Cosmos — coerce them defensively.
        for key, value in list(data.items()):
            if isinstance(value, Decimal):
                data[key] = float(value)
            elif isinstance(value, (datetime, date)):
                data[key] = value.isoformat()
            elif type(value).__name__ in ("Timestamp", "datetime64"):
                data[key] = _to_iso(value)

        if "Tags" in data:
            data["Tags"] = _parse_tags(data["Tags"])

        if focus_version:
            data["focus_version"] = focus_version

        return cls.model_validate(data)

    def dedup_id(self) -> str:
        """Deterministic id for idempotent upsert (stable across re-uploads).

        Hashes the FULL normalized row, not just a natural-key subset. Real
        FOCUS exports contain rows that share the obvious key columns
        (ChargePeriodStart, ResourceId, SkuId, costs, ...) yet are distinct
        line items differing only in e.g. ConsumedQuantity / PricingQuantity /
        SKU detail. A coarse key would silently collapse those on upsert and
        DROP real spend. Hashing the whole row guarantees:
          - same file re-uploaded  → identical rows → same ids → idempotent
          - distinct charges       → different ids  → no data loss
        """
        dumped = self.model_dump()
        # focus_version is injected at ingest time, not part of the source row's
        # identity — exclude it so version-stamping doesn't change the id.
        dumped.pop("focus_version", None)
        canonical = json.dumps(dumped, sort_keys=True, default=str)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def to_cosmos_doc(self, *, dataset_id: str, owner_id: str, tenant_id: str) -> dict[str, Any]:
        """Build the stored document for the cost_items container.

        Partitioned by ``datasetId`` so an uploaded snapshot is a single logical
        partition (cheap "analyze this file" queries). ``id`` is the dedup hash
        prefixed by dataset so re-uploading the same file overwrites in place.
        """
        doc = self.model_dump()
        doc["datasetId"] = dataset_id
        doc["ownerId"] = owner_id
        doc["tenantId"] = tenant_id
        doc["docType"] = "cost_item"
        doc["id"] = f"{dataset_id}:{self.dedup_id()}"
        return doc


__all__ = [
    "FocusRecord",
    "SUPPORTED_FOCUS_VERSIONS",
    "DEFAULT_FOCUS_VERSION",
    "COST_METRIC_COLUMNS",
]
