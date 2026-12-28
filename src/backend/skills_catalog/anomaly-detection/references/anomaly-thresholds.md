# Anomaly Detection Thresholds & KQL Patterns

## Threshold Reference

| Variance from 30-day Rolling Baseline | Severity | Response |
|---------------------------------------|----------|----------|
| 10–20% | Informational | Monitor; may be normal growth |
| 20–50% | Significant | Investigate within 48 hours |
| 50–100% | Critical | Investigate immediately; notify stakeholders |
| > 100% | Severe | Escalate; check for billing errors or unauthorized resources |

**Rolling baseline** = average daily cost over the previous 30 days, recalculated each day.

## KQL Patterns for Cost Anomaly Detection

### 1. Daily Cost Time Series (baseline query for all anomaly detection)
```kql
Costs_v1_0
| where ChargePeriodStart >= ago(30d)
| summarize DailyCost=sum(EffectiveCost) by Day=bin(ChargePeriodStart, 1d)
| order by Day asc
```

### 2. Rolling 7-Day Average with Deviation
```kql
Costs_v1_0
| where ChargePeriodStart >= ago(30d)
| summarize DailyCost=sum(EffectiveCost) by Day=bin(ChargePeriodStart, 1d)
| order by Day asc
| extend RollingAvg=series_stats_dynamic(DailyCost)
```

### 3. Cost Change vs Prior Period (week-over-week)
```kql
let recent7 = Costs_v1_0
    | where ChargePeriodStart >= ago(7d)
    | summarize RecentCost=sum(EffectiveCost) by ServiceName;
let prior7 = Costs_v1_0
    | where ChargePeriodStart >= ago(14d) and ChargePeriodStart < ago(7d)
    | summarize PriorCost=sum(EffectiveCost) by ServiceName;
recent7
| join kind=leftouter prior7 on ServiceName
| extend Change=RecentCost - coalesce(PriorCost, 0.0)
| extend ChangePct=iff(PriorCost > 0, (Change / PriorCost) * 100.0, 100.0)
| where ChangePct > 20
| project ServiceName, RecentCost, PriorCost, Change, ChangePct
| order by ChangePct desc
```

### 4. Top Cost Movers by Resource Group
```kql
let recent = Costs_v1_0 | where ChargePeriodStart >= ago(7d) | summarize RecentCost=sum(EffectiveCost) by x_ResourceGroupName;
let prior = Costs_v1_0 | where ChargePeriodStart >= ago(14d) and ChargePeriodStart < ago(7d) | summarize PriorCost=sum(EffectiveCost) by x_ResourceGroupName;
recent
| join kind=leftouter prior on x_ResourceGroupName
| extend Change = RecentCost - coalesce(PriorCost, 0.0)
| extend ChangePct = iff(PriorCost > 0, (Change / PriorCost) * 100.0, 100.0)
| where ChangePct > 20
| order by ChangePct desc
```

### 5. New Resources Created This Week (correlate with anomaly timing)
```kql
resources
| where properties.createdTime >= ago(7d)
| project name, type, resourceGroup, location, createdTime=properties.createdTime
| order by createdTime desc
```

### 6. Cost by Subscription with Anomaly Flag
```kql
Costs_v1_0
| where ChargePeriodStart >= ago(30d)
| summarize DailyCost=sum(EffectiveCost) by Day=bin(ChargePeriodStart, 1d), SubscriptionId
| order by SubscriptionId asc, Day asc
```

## Common Anomaly Root Causes & KQL Lookups

| Root Cause | Detection Query |
|------------|-----------------|
| Forgotten dev VM | `resources \| where type == "microsoft.compute/virtualmachines" \| where tostring(Tags["environment"]) in ("dev","test")` |
| Unattached disk | `resources \| where type == "microsoft.compute/disks" \| where managedBy == ""` |
| RI expiry | Compare cost trend — steady increase starting on a specific date |
| Data egress | Filter by `MeterName contains "Bandwidth"` or `ServiceName == "Bandwidth"` |
| New subscription | Group by `SubscriptionId` and look for first-time appearances |
