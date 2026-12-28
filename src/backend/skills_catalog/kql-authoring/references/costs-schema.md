# Costs_v1_0 Schema Reference

## Table Overview

`Costs_v1_0` is the primary FinOps cost table in Azure Data Explorer (ADX). It contains daily billing records for all Azure resources across all subscriptions connected to the FinOps hub.

**Always pre-filter on `ChargePeriodStart`** to avoid full-table scans. Default to `ago(30d)` when no time range is specified.

## Full Column Reference

| Column | Type | Nullable | Description |
|--------|------|----------|-------------|
| `ChargePeriodStart` | datetime | No | Charge period start date (UTC midnight boundary) |
| `EffectiveCost` | decimal | Yes | Actual cost after all discounts, reservations, and credits (USD). **Always use this for totals.** |
| `ListCost` | decimal | Yes | Pre-discount retail (list) price in USD |
| `PayGCost` | decimal | Yes | Pay-as-you-go price without any commitments |
| `ContractedCost` | decimal | Yes | Cost under negotiated EA/MCA agreement |
| `ResourceId` | string | No | Full ARM resource path |
| `ResourceName` | string | Yes | Short resource name (extracted from ResourceId) |
| `x_ResourceGroupName` | string | Yes | Resource group name (lowercase) |
| `ResourceType` | string | Yes | ARM resource type (e.g., `microsoft.compute/virtualmachines`) |
| `SubscriptionId` | string | No | Azure subscription GUID |
| `SubAccountName` | string | Yes | Human-readable subscription name |
| `ServiceName` | string | Yes | Azure service category (e.g., "Virtual Machines") |
| `ServiceFamily` | string | Yes | High-level service family (e.g., "Compute", "Storage") |
| `MeterName` | string | Yes | Billing meter name (granular SKU/tier) |
| `MeterId` | string | Yes | Billing meter GUID |
| `ResourceLocation` | string | Yes | Azure region (lowercase, e.g., "eastus2") |
| `Tags` | dynamic | Yes | JSON object of resource tags |
| `BillingAccountId` | string | Yes | EA enrollment or MCA billing account ID |
| `BillingPeriodStart` | datetime | Yes | Start of the billing period |
| `BillingPeriodEnd` | datetime | Yes | End of the billing period |
| `InvoiceSectionName` | string | Yes | MCA invoice section or EA department |
| `CostAllocationRuleName` | string | Yes | Name of applied cost allocation rule (if any) |

## Common Query Patterns

### 1. Total Cost by Resource Group (last 30 days)
```kql
Costs_v1_0
| where ChargePeriodStart >= ago(30d)
| summarize TotalCost=sum(EffectiveCost) by x_ResourceGroupName
| order by TotalCost desc
```

### 2. Top 10 Services by Spend
```kql
Costs_v1_0
| where ChargePeriodStart >= ago(30d)
| summarize TotalCost=sum(EffectiveCost) by ServiceName
| top 10 by TotalCost desc
```

### 3. Daily Cost Trend (for charts)
```kql
Costs_v1_0
| where ChargePeriodStart >= ago(30d)
| summarize DailyCost=sum(EffectiveCost) by Day=bin(ChargePeriodStart, 1d)
| order by Day asc
```

### 4. Cost by Subscription
```kql
Costs_v1_0
| where ChargePeriodStart >= ago(30d)
| summarize TotalCost=sum(EffectiveCost) by SubscriptionId, SubAccountName
| order by TotalCost desc
```

### 5. Cost Filtered by Tag (e.g., environment=production)
```kql
Costs_v1_0
| where ChargePeriodStart >= ago(30d)
| where tostring(Tags["environment"]) == "production"
| summarize TotalCost=sum(EffectiveCost) by x_ResourceGroupName, ServiceName
| order by TotalCost desc
```

### 6. Monthly Cost Trend (by service)
```kql
Costs_v1_0
| where ChargePeriodStart >= ago(90d)
| summarize MonthlyCost=sum(EffectiveCost) by Month=bin(ChargePeriodStart, 30d), ServiceName
| order by Month asc, MonthlyCost desc
```

## Important Notes

- `EffectiveCost` vs `ListCost`: Use `EffectiveCost` for actual cost analysis. `ListCost` is the retail price before any Azure agreements or discounts.
- `Tags` is `dynamic` — always use `tostring(Tags["key"])` before comparing to a string value.
- `x_ResourceGroupName` stores names in **lowercase** even if created with mixed case in the Azure Portal.
- `ChargePeriodStart` uses **UTC midnight** boundaries. Adjust queries if comparing to user-reported local times.
- Rows with negative `EffectiveCost` represent credits, refunds, or RI/SP benefit applications — these are normal and expected.
