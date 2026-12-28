"""Generate a repeatable June 2026 FOCUS 1.2 Azure cost snapshot.

Run from src/backend: python -m demo.generate [--output-dir <directory>]
Default outputs: demo/data/focus-1.2.parquet and demo/data/focus-1.2.csv.
"""

from __future__ import annotations

import argparse
import json
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

SUBSCRIPTIONS = ("demo-dev", "demo-prod", "demo-research")
SERVICES = (
    ("Virtual Machines", "Compute", "Hours"),
    ("Azure Kubernetes Service", "Compute", "Hours"),
    ("Azure Functions", "Compute", "Executions"),
    ("Azure OpenAI Service", "AI and Machine Learning", "Tokens"),
    ("Azure Blob Storage", "Storage", "GB-Month"),
    ("Azure Files", "Storage", "GB-Month"),
    ("Azure SQL Database", "Databases", "Hours"),
    ("Azure Cosmos DB", "Databases", "RU"),
    ("Azure Database for PostgreSQL", "Databases", "Hours"),
    ("Azure Cache for Redis", "Databases", "Hours"),
    ("Azure App Service", "Compute", "Hours"),
    ("Azure Container Registry", "Containers", "GB"),
    ("Azure Monitor", "Management and Governance", "GB"),
    ("Azure Log Analytics", "Management and Governance", "GB"),
    ("Azure Key Vault", "Security", "Operations"),
    ("Azure Firewall", "Networking", "Hours"),
    ("Azure Load Balancer", "Networking", "Hours"),
    ("Azure CDN", "Networking", "GB"),
    ("Azure Data Factory", "Analytics", "Runs"),
    ("Azure Synapse Analytics", "Analytics", "Hours"),
)
COMMITTED_SERVICES = frozenset({0, 1, 2})
UNTAGGED_SERVICES = frozenset({5, 13})
START = date(2026, 6, 1)
DAYS = 30
ANOMALY_DAY = date(2026, 6, 15)
ANOMALY_COST = 900
DEFAULT_DATA_PATH = Path(__file__).resolve().parent / "data" / "focus-1.2.parquet"


def _row(
    day: date, subscription: str, service_index: int, *,
    list_cost: int, effective_cost: int, billed_cost: int,
    category: str = "Usage", quantity: int = 1,
) -> dict:
    service, service_category, unit = SERVICES[service_index]
    return {
        "BillingCurrency": "USD",
        "BillingAccountId": "demo-billing-account",
        "BillingPeriodStart": "2026-06-01T00:00:00Z",
        "BillingPeriodEnd": "2026-07-01T00:00:00Z",
        "SubAccountId": subscription,
        "SubAccountName": subscription,
        "ChargePeriodStart": f"{day.isoformat()}T00:00:00Z",
        "ChargePeriodEnd": f"{(day + timedelta(days=1)).isoformat()}T00:00:00Z",
        "ChargeCategory": category,
        "ChargeDescription": f"{service} {category.lower()}",
        "ServiceName": service,
        "ServiceCategory": service_category,
        "ProviderName": "Microsoft",
        "PublisherName": "Microsoft",
        "RegionId": "eastus",
        "ResourceId": f"/subscriptions/{subscription}/resourceGroups/demo/providers/Microsoft.Demo/service-{service_index:02d}",
        "ResourceName": f"service-{service_index:02d}",
        "x_ResourceGroupName": "demo",
        "SkuId": f"demo-sku-{service_index:02d}",
        "ConsumedQuantity": quantity,
        "ConsumedUnit": unit,
        "PricingQuantity": quantity,
        "PricingUnit": unit,
        "CommitmentDiscountId": f"demo-reservation-{subscription}" if service_index in COMMITTED_SERVICES else None,
        "CommitmentDiscountType": "Reservation" if service_index in COMMITTED_SERVICES else None,
        "Tags": json.dumps({"Environment": subscription}, sort_keys=True)
        if service_index not in UNTAGGED_SERVICES else "{}",
        "ListCost": list_cost,
        "ContractedCost": list_cost - int(service_index in COMMITTED_SERVICES and category == "Usage"),
        "EffectiveCost": effective_cost,
        "BilledCost": billed_cost,
    }


def generate_focus_dataframe() -> pd.DataFrame:
    """Produce 1,804 stable line items with distinct billed/amortized costs."""
    rows = []
    for offset in range(DAYS):
        day = START + timedelta(days=offset)
        for subscription in SUBSCRIPTIONS:
            for index in range(len(SERVICES)):
                list_cost = 10 + index
                committed = index in COMMITTED_SERVICES
                effective_cost = list_cost - 2 if committed else list_cost
                rows.append(_row(
                    day, subscription, index, list_cost=list_cost,
                    effective_cost=effective_cost,
                    billed_cost=0 if committed else effective_cost,
                    quantity=13000 if index == 3 else 1,
                ))
            if day == START:
                # Upfront reservation invoice, amortized across usage rows above.
                rows.append(_row(
                    day, subscription, 0, list_cost=0, effective_cost=0,
                    billed_cost=120, category="Purchase", quantity=0,
                ))
            if day == ANOMALY_DAY and subscription == "demo-prod":
                rows.append(_row(
                    day, subscription, 3, list_cost=ANOMALY_COST,
                    effective_cost=ANOMALY_COST, billed_cost=ANOMALY_COST,
                    quantity=900000,
                ))
    return pd.DataFrame.from_records(rows)


def load_demo_dataframe(path: str | Path | None = None) -> pd.DataFrame:
    """Load a previously generated snapshot; never create or regenerate it."""
    data_path = Path(path) if path is not None else DEFAULT_DATA_PATH
    if not data_path.is_file():
        raise FileNotFoundError(
            f"Demo FOCUS dataset not found at {data_path}. "
            "Run `python -m demo.generate` from src/backend first."
        )
    if data_path.suffix == ".parquet":
        return pd.read_parquet(data_path)
    if data_path.suffix == ".csv":
        return pd.read_csv(data_path)
    raise ValueError(f"Unsupported demo data format: {data_path.suffix}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_DATA_PATH.parent)
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    df = generate_focus_dataframe()
    df.to_parquet(args.output_dir / "focus-1.2.parquet", index=False)
    df.to_csv(args.output_dir / "focus-1.2.csv", index=False)
    print(f"Wrote {len(df)} FOCUS 1.2 rows to {args.output_dir}")


if __name__ == "__main__":
    main()
