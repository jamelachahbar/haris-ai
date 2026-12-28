"""Data model shared by every Preflight stage."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

# How a monthly amount was obtained. Ordered from most to least certain.
EXACT = "exact"        # fixed SKU/capacity x a unique retail meter
OBSERVED = "observed"  # usage measured from real telemetry or cost data (Tier 2)
ASSUMED = "assumed"    # usage taken from cost-policy usage or a documented default
UNKNOWN = "unknown"    # could not be priced; never counted as zero
FREE = "free"          # resource type with no direct charge
BASES = (EXACT, OBSERVED, ASSUMED, UNKNOWN, FREE)


def normalize_region(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.replace(" ", "").lower()


@dataclass
class Resource:
    address: str
    type: str
    name: str
    module: str
    location: str
    sku: dict = field(default_factory=dict)
    kind: str = ""
    properties: dict = field(default_factory=dict)
    conditional_unknown: bool = False
    tags: Any = None  # dict, Unknown, or None when the template sets none
    source: str = "arm"
    file: str = ""

    @property
    def short_type(self) -> str:
        return self.type.split("/", 1)[-1] if "/" in self.type else self.type


@dataclass
class Component:
    """One billable meter inside a priced resource."""

    label: str
    quantity: Decimal
    unit: str
    unit_price: Decimal | None
    meter: str = ""
    basis: str = EXACT
    note: str = ""

    @property
    def monthly(self) -> Decimal | None:
        if self.unit_price is None:
            return None
        return self.quantity * self.unit_price


@dataclass
class Priced:
    resource: Resource
    basis: str
    monthly: Decimal | None = None       # point estimate
    low: Decimal | None = None           # range when usage or idle state is uncertain
    high: Decimal | None = None
    components: list[Component] = field(default_factory=list)
    service: str = ""
    summary: str = ""                    # e.g. "2.75 vCPU · 5.5 GiB · min 1 replica"
    note: str = ""
    assumptions: list[str] = field(default_factory=list)
    # Monthly cost of this resource under a commitment, e.g. {"savings_plan_1y": ..., "reservation_3y": ...}.
    commitments: dict[str, Decimal] = field(default_factory=dict)

    @property
    def is_priced(self) -> bool:
        return self.monthly is not None

    def span(self) -> tuple[Decimal | None, Decimal | None]:
        low = self.low if self.low is not None else self.monthly
        high = self.high if self.high is not None else self.monthly
        return low, high


ADDED, CHANGED, REMOVED, UNCHANGED = "added", "changed", "removed", "unchanged"


@dataclass
class Change:
    address: str
    action: str
    before: Priced | None
    after: Priced | None

    @property
    def current(self) -> Priced:
        return self.after or self.before  # type: ignore[return-value]

    @property
    def delta(self) -> Decimal | None:
        b = self.before.monthly if self.before else Decimal(0)
        a = self.after.monthly if self.after else Decimal(0)
        if (self.before and self.before.monthly is None) or (self.after and self.after.monthly is None):
            return None
        return (a or Decimal(0)) - (b or Decimal(0))
