---
name: kql-authoring
description: "Advanced KQL authoring/debugging for the Costs_v1_0 FOCUS table. Load only for explicit KQL requests or missing ADX-only schema/formula guidance. Not for routine cost totals, rankings, breakdowns, trends or forecasts."
version: 1.0.0
category: finops
---

# KQL Authoring Skill

## Loading Boundary

Use `query_costs` directly for supported cost questions. An ADX tool call alone
does not require this skill or `get_kql_reference`: reuse known patterns and
columns. Load this skill only when advanced KQL guidance is actually missing;
fetch a reference only if that specific schema/formula remains unknown.

## Primary Table: `Costs_v1_0`

**Always use `Costs_v1_0` for cost queries in ADX.** This is the authoritative FinOps cost table. Do not use alternative table names unless explicitly instructed.

All KQL queries must be executed via `query_adx_database`. When uncertain about schema or available columns, call `get_kql_reference("topic")` before writing the query (e.g., `get_kql_reference("cost by subscription")`).

## Key Column Reference

| Column | Type | Description |
|--------|------|-------------|
| `ChargePeriodStart` | datetime | Charge period start date (UTC) — always filter on this for date ranges |
| `EffectiveCost` | decimal | Actual cost after discounts, reservations, and credits — use for ALL cost totals |
| `BilledCost` | decimal | Cost as billed before amortization |
| `ServiceName` | string | Azure service category (e.g., "Virtual Machines", "Storage", "SQL Database") |
| `ResourceName` | string | Resource name |
| `ResourceId` | string | Full ARM resource ID path |
| `ResourceType` | string | Azure resource type (e.g., "microsoft.compute/virtualmachines") |
| `RegionName` | string | Azure region (e.g., "eastus2", "westeurope") |
| `SubAccountName` | string | Subscription name |
| `Tags` | dynamic | Resource tags as a JSON object |
| `x_ResourceGroupName` | string | Resource group name (lowercase) |
| `x_SkuMeterCategory` | string | Billing meter category |
| `x_SkuMeterName` | string | Billing meter name (granular, e.g., "D4s v3") |
| `BillingCurrency` | string | Currency code (e.g., "USD") |
| `PricingCategory` | string | Pricing tier (e.g., "On Demand", "Reservation", "SavingsPlan") |
| `CommitmentDiscountType` | string | Type of commitment discount applied |

For the full schema, load `references/costs-schema.md`.

## Mandatory Query Rules

### 0. Read-Only KQL Only
Never generate INSERT, UPDATE, DELETE, or DROP statements. Haris is a read-only analytics agent.

### 1. Always Pre-filter on `ChargePeriodStart`
Every query **must** start with a `ChargePeriodStart` filter to prevent full-table scans:
```kql
| where ChargePeriodStart >= ago(30d)
```
Use specific date ranges when the user specifies a time period. Default to 30 days when unspecified.

### 2. Use `bin(ChargePeriodStart, 1d)` for Daily Aggregations
When grouping by day, always normalize with `bin` or `startofday()`:
```kql
| summarize DailyCost=sum(EffectiveCost) by Day=bin(ChargePeriodStart, 1d)
```
This ensures partial days are bucketed correctly and results sort cleanly. Never group on raw datetime.

### 2a. Decompose After Repeated Failures
Correct a clear syntax/schema error once when the correction is known. For an unavailable service or unsupported query, use an equivalent authorized Cost Management path if available and disclose the change. Do not retry authorization/throttling failures through aliases. Never treat a human rejection as a query error or route around it.

### 3. Always Name Summarize Columns Explicitly
Never use `*` in summarize. Always name aggregation columns:
```kql
// CORRECT
| summarize TotalCost=sum(EffectiveCost), ResourceCount=dcount(ResourceId) by ServiceName

// WRONG
| summarize sum(EffectiveCost) by ServiceName
```

### 4. `EffectiveCost` is in USD
All cost values are in US dollars. When presenting to users, format as currency with 2 decimal places.

### 5. Use `get_kql_reference` When Uncertain
If unsure about column names, available tables, or query patterns, call `get_kql_reference("topic")` first before writing the query. For example: `get_kql_reference("cost by subscription")`.

## Handling Dynamic Columns (Tags)

`Tags` is a `dynamic` (JSON) column. To extract tag values:
```kql
// Extract a specific tag
| extend Environment = tostring(Tags["environment"])
| extend CostCenter = tostring(Tags["costcenter"])

// Filter by tag
| where tostring(Tags["environment"]) == "production"
```

Always use `tostring()` when comparing tag values — never compare dynamic directly to a string.

## Handling Nullable Numerics

`EffectiveCost` can be null for some records (credits, adjustments). Use `coalesce` for safe aggregation:
```kql
| summarize TotalCost=sum(coalesce(EffectiveCost, 0.0)) by x_ResourceGroupName
```

For conditional sums, use `sumif`:
```kql
| summarize ProdCost=sumif(EffectiveCost, tostring(Tags["environment"]) == "production") by ServiceName
```

## Common Query Patterns

### Cost by Resource Group (last 30 days)
```kql
Costs_v1_0
| where ChargePeriodStart >= ago(30d)
| summarize TotalCost=sum(EffectiveCost) by x_ResourceGroupName
| order by TotalCost desc
```

### Top N Services by Cost
```kql
Costs_v1_0
| where ChargePeriodStart >= ago(30d)
| summarize TotalCost=sum(EffectiveCost) by ServiceName
| top 10 by TotalCost desc
```

### Daily Cost Trend
```kql
Costs_v1_0
| where ChargePeriodStart >= ago(30d)
| summarize DailyCost=sum(EffectiveCost) by Day=bin(ChargePeriodStart, 1d)
| order by Day asc
```

### Cost by Subscription
```kql
Costs_v1_0
| where ChargePeriodStart >= ago(30d)
| summarize TotalCost=sum(EffectiveCost) by SubAccountName
| order by TotalCost desc
```

### Cost Breakdown by Service and Region
```kql
Costs_v1_0
| where ChargePeriodStart >= ago(30d)
| summarize TotalCost=sum(EffectiveCost) by ServiceName, RegionName
| order by TotalCost desc
| take 20
```

## Common Gotchas

1. **Tags are case-sensitive**: `Tags["Environment"]` and `Tags["environment"]` are different keys
2. **x_ResourceGroupName is lowercase** in ADX even if created with mixed case in Azure Portal
3. **ChargePeriodStart is UTC**: Adjust for local timezone if comparing with user-reported times
4. **EffectiveCost vs BilledCost**: Always use `EffectiveCost` (post-discount/amortized). `BilledCost` is pre-amortization
5. **bin() resets to midnight**: `bin(ChargePeriodStart, 1d)` creates UTC midnight boundaries — expected behavior

## References

- Full column reference and query patterns: Load `references/costs-schema.md`
