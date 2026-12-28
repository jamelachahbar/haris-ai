---
name: azure-waste-data
description: "Detect data service waste patterns: overprovisioned Redis, excessive backup retention, suboptimal SQL MI tier, SQL DTU tier thrashing. Load for: data waste, storage waste, idle database, Redis waste, backup waste, SQL optimization."
version: 1.0.0
category: finops
---

# Azure Waste Patterns — Data Services

**Detection tools used in this skill:**
- `query_resource_graph` — find idle, orphaned, and misconfigured resources by querying live Azure state
- Remote ARM MCP `query_costs` — confirm actual spend for full resource IDs from inventory using the discovered schema. Include IDs in inventory queries. ADX fallback only if available; no local cost-API query fallback.
- `query_adx_database` — run Activity Log KQL queries (Pattern 4: DTU tier thrashing) when logs are routed to ADX
- `generate_resource_download` — export the findings table to CSV or JSON for the user to download

**Guiding principle:** Never recommend deletion or resizing based on configuration alone. Always validate with cost data.

---

## Pattern 1: Overprovisioned Azure Cache for Redis

**Waste type:** Overprovisioned Resource
**Services:** Azure Cache for Redis
**Risk:** Fixed hourly rate by tier regardless of actual memory/throughput usage — cannot pause billing

**What to look for:** Redis cache instances where actual memory usage is consistently far below the provisioned cache size. Premium-tier caches that don't require geo-replication or clustering.

**Detection with Resource Graph:**
```kql
resources
| where type == "microsoft.cache/redis"
| extend sku = tostring(properties.sku.name)
| extend capacity = toint(properties.sku.capacity)
| extend family = tostring(properties.sku.family)
| project name, resourceGroup, sku, family, capacity, location
| order by sku asc
```

Confirm spend and identify highest-cost instances:
```
query_costs(resource_ids=resource_ids_from_inventory, days_back=30)
```

**Note:** Downgrading between tiers (e.g., Premium → Standard) requires creating a new cache and migrating data — plan accordingly.

**Action:** For caches consistently under 50% memory utilization, resize to next smaller capacity within same tier. For Premium caches not using clustering or geo-replication, evaluate migration to Standard tier.

---

## Pattern 2: Azure Backup Data with Excessive Retention or Orphaned Recovery Points

**Waste type:** Excessive backup retention / Orphaned backup data
**Services:** Azure Backup, Recovery Services Vault
**Risk:** Backup storage grows silently — orphaned recovery points from deleted VMs/DBs continue generating storage charges

**What to look for:** Recovery Services Vaults containing backup items for resources that no longer exist. Retention policies set beyond actual recovery requirements.

**Detection with Resource Graph:**
```kql
resources
| where type == "microsoft.recoveryservices/vaults"
| project name, resourceGroup, location, subscriptionId, sku = sku.name
```

Then confirm storage spend:
```
query_costs(resource_ids=resource_ids_from_inventory, days_back=30)
```

**Action:**
1. For each vault with cost, review backup items for deleted source resources — remove orphaned recovery points
2. Review retention policies — reduce daily/weekly/monthly recovery point retention to match actual RTO/RPO requirements
3. Move older recovery points to vault-archive tier (80% cheaper than standard)

---

## Pattern 3: Suboptimal Azure SQL Managed Instance Service Tier

**Waste type:** Suboptimal service tier selection
**Services:** Azure SQL Managed Instance
**Risk:** Business Critical tier is 3-4x more expensive than General Purpose — many workloads don't need in-memory OLTP or read scale-out

**What to look for:** SQL Managed Instances on Business Critical tier where the workload does not require in-memory OLTP, Always On read scale-out, or faster local SSD storage. Also: legacy General Purpose instances that haven't been migrated to next-gen General Purpose (which allows more granular vCPU/memory/storage scaling).

**Detection with Resource Graph:**
```kql
resources
| where type == "microsoft.sql/managedinstances"
| extend tier = tostring(properties.sku.tier)
| extend vcores = toint(properties.vCores)
| extend storageSizeGB = toint(properties.storageSizeInGB)
| project name, resourceGroup, tier, vcores, storageSizeGB, location
| order by tier desc
```

Confirm spend — SQL Managed Instance is typically one of the highest per-resource costs:
```
query_costs(resource_ids=resource_ids_from_inventory, days_back=30)
```

**Action:** For Business Critical instances not using read scale-out or in-memory OLTP, evaluate downgrade to next-gen General Purpose. For legacy GP instances, migrate to next-gen GP to unlock granular scaling.

---

## Pattern 4: Azure SQL Databases with Frequent DTU Tier Switches

**Waste type:** Inefficient scaling strategy
**Services:** Azure SQL Database (DTU model)
**Risk:** Repeated same-day tier up/down switches suggest unstable threshold tuning — each switch incurs a service interruption and billing is charged at the higher tier for the full billing period in which the switch occurred

**What to look for:** SQL databases that have been switched between DTU tiers more than once on the same day. This pattern indicates that auto-scaling thresholds are set too aggressively, causing thrashing, or that engineers are manually toggling tiers during incidents and not reverting.

**Detection with Azure Activity Logs (Log Analytics / KQL):**
```kql
AzureActivity
| where OperationNameValue contains "MICROSOFT.SQL/SERVERS/DATABASES/WRITE"
| where ResourceProviderValue == "MICROSOFT.SQL"
| where ActivityStatusValue == "Success"
| extend Properties = parse_json(Properties)
| extend Changes = parse_json(Properties.changes)
| where isnotnull(Changes)
| project 
    TimeGenerated,
    ResourceId = tolower(_ResourceId),
    Caller,
    OperationName,
    Changes
| extend TierChange = Changes['sku.name']
| where isnotnull(TierChange)
| summarize 
    TierSwitchCount = count(),
    TierSwitches = make_list(pack('time', TimeGenerated, 'change', TierChange))
    by Date = format_datetime(TimeGenerated, 'yyyy-MM-dd'), ResourceId
| where TierSwitchCount > 1
| order by TierSwitchCount desc
```

> **Note:** This query requires a Log Analytics workspace with Azure Activity Logs collected. Identify database IDs through Resource Graph, confirm spend with remote ARM MCP `query_costs`, then use the appropriate Monitor/Log Analytics tool for activity data. Cost-query ADX is not the Log Analytics data plane.

Confirm current spend on SQL databases:
```
query_costs(resource_ids=resource_ids_from_inventory, days_back=30)
```

**What the results mean:**
- `TierSwitchCount > 1` on the same day = thrashing — the database is crossing its scaling threshold repeatedly
- Multiple callers = manual emergency rescaling by different engineers — a sign of missing auto-scaling policy
- Single caller (often a service principal) = automated scaling script with poorly tuned thresholds

**Action:**
1. For databases with 3+ switches/day: review DTU threshold settings — widen the gap between scale-up and scale-down triggers to prevent oscillation
2. For manual switches: implement auto-scaling via Azure Elastic Pool or migrate to vCore model with serverless tier (auto-pause at $0 when idle)
3. If switches are post-incident manual tiers never reverted: set a cost alert on the database to catch when it stays at elevated tier for >24 hours
4. Consider migrating DTU-model databases to vCore — vCore serverless allows true pay-per-use and eliminates manual tier management entirely
