---
name: azure-waste-compute
description: "Detect compute waste patterns: orphaned Function Apps, VMSS without autoscale, Logic App polling waste, overprovisioned App Service Plans, overprovisioned managed disks. Load for: VM waste, compute waste, orphan functions, idle VMSS, app service waste, disk overprovisioning."
version: 1.0.0
category: finops
---

# Azure Waste Patterns — Compute

**Detection tools used in this skill:**
- `query_resource_graph` — find idle, orphaned, and misconfigured resources by querying live Azure state
- Remote ARM MCP `query_costs` — confirm actual spend for full resource IDs from inventory using the discovered schema. Include IDs in inventory queries. ADX fallback only if available; no local cost-API query fallback.
- `generate_resource_download` — export the findings table to CSV or JSON for the user to download

**Stay current with Microsoft Learn MCP:** If the `microsoft_docs_search` tool (MS Learn MCP) is available, use it to look up the latest VM SKU I/O limits, disk tier capabilities, or service retirement notices before making a savings recommendation.

**Guiding principle:** Never recommend deletion or resizing based on configuration alone. Always validate with cost data.

---

## Pattern 1: Orphaned Azure Function Apps (Idle with No Triggers)

**Waste type:** Unused Resource
**Services:** Azure Functions, Azure Storage, Application Insights
**Risk:** Premium/Dedicated plan = continuous compute charges even at zero invocations

**What to look for:** Function apps with no deployed functions OR no recent executions, still provisioned on Premium or Dedicated plans.

**Detection with Resource Graph:**
```kql
resources
| where type == "microsoft.web/sites"
| where kind contains "functionapp"
| extend plan = tostring(properties.serverFarmId)
| extend state = tostring(properties.state)
| project name, resourceGroup, subscriptionId, kind, state, plan, location
| order by resourceGroup asc
```

Then cross-reference with cost data:
```
query_costs(resource_ids=resource_ids_from_inventory, days_back=30)
```

**Action:** Delete function apps with no executions in 30+ days on Premium/Dedicated plans. For Consumption plan idle apps, delete the associated storage account too.

---

## Pattern 2: VMSS with Fixed Instance Count (No Autoscaling)

**Waste type:** Inefficient Configuration
**Services:** Azure Virtual Machine Scale Sets
**Risk:** Paying for peak capacity 24/7 — nights, weekends, and seasonal lulls at full rate

**What to look for:** Scale sets configured with manual scaling mode (fixed instance count) rather than autoscale policies, especially those with variable workloads.

**Detection with Resource Graph:**
```kql
resources
| where type == "microsoft.compute/virtualmachinescalesets"
| extend capacity = toint(properties.sku.capacity)
| extend autoscaleEnabled = tobool(properties.upgradePolicy.automaticOSUpgradePolicy.enableAutomaticOSUpgrade)
| project name, resourceGroup, capacity, location, sku = properties.sku.name
| order by capacity desc
```

Then check autoscale settings:
```kql
resources
| where type == "microsoft.insights/autoscalesettings"
| extend target = tostring(properties.targetResourceUri)
| project name, target, resourceGroup, location
```

VMs/Scale Sets **not** appearing in the autoscale settings query are candidates. Cross-reference with cost:
```
query_costs(resource_ids=resource_ids_from_inventory, days_back=30)
```

**Action:** Enable autoscaling with metric-based rules (CPU/memory thresholds). For predictable workloads, add schedule-based scale-in rules for off-hours.

---

## Pattern 3: Azure Logic Apps Generating Polling Charges Without Useful Work

**Waste type:** Unused Resource
**Services:** Azure Logic Apps
**Risk:** Polling triggers fire every N seconds — thousands of billable executions per day even when no events are found

**What to look for:** Logic Apps on Consumption plan with polling triggers that have been executing but producing no actual workflow runs. Logic Apps on Standard plan incurring hosting charges with no workflow activity.

**Detection with Resource Graph:**
```kql
resources
| where type == "microsoft.logic/workflows"
| extend state = tostring(properties.state)
| extend definition = properties.definition
| project name, resourceGroup, state, location, subscriptionId
| order by state asc
```

Check both `Enabled` (potential polling waste) and `Disabled` (potential Standard plan hosting waste). Then confirm spend:
```
query_costs(resource_ids=resource_ids_from_inventory, days_back=30)
```

**Action:**
- Consumption plan: Switch polling triggers to webhook/event-based triggers where possible. Disable or delete unused Logic Apps.
- Standard plan: Disable workflows and consolidate idle Logic Apps onto shared hosting plans. Only delete the hosting plan (not just the app) to stop charges.

---

## Pattern 4: App Service Plans Overprovisioned for Non-Production

**Waste type:** Inefficient Configuration
**Services:** Azure App Service
**Risk:** Premium/Standard App Service Plan charges 24/7 — stopping apps does NOT stop billing, only tier downgrade does

**What to look for:** App Service Plans at Standard or Premium tier hosting only non-production apps (identifiable by naming convention or RG tags), running outside business hours at full cost.

**Detection with Resource Graph:**
```kql
resources
| where type == "microsoft.web/serverfarms"
| extend tier = tostring(sku.tier)
| extend apps = toint(properties.numberOfSites)
| project name, resourceGroup, tier, apps, location, sku = sku.name
| where tier in ("Standard", "Premium", "PremiumV2", "PremiumV3")
| order by tier asc
```

Filter for resource groups containing dev/test naming patterns, then confirm spend:
```
query_costs(resource_ids=resource_ids_from_inventory, days_back=30)
```

**Action:** Downscale non-production App Service Plans to Basic tier during off-hours (schedule via Azure Automation or Logic App). Do NOT just stop the apps — you must change the plan tier to reduce costs.

---

## Pattern 5: Overprovisioned Managed Disks (Disk Performance Exceeds VM Limits)

**Waste type:** Overprovisioned Resource
**Services:** Azure Managed Disks, Virtual Machines
**Risk:** Premium SSD disks provisioned with more IOPS or throughput than the VM SKU can ever use — you pay for disk performance headroom that is physically impossible to consume

**What to look for:** VMs where the attached managed disk's maximum IOPS or throughput exceeds the VM's own I/O ceiling. Common patterns: B-series burstable VMs with Premium SSD attached; disk SKU bumped during an incident but never rolled back; dev/test VMs copied from production with production-grade disks.

**Detection with Resource Graph:**
```kql
resources
| where type =~ "microsoft.compute/virtualmachines"
| extend vmId = tolower(id)
| extend vmSize = tostring(properties.hardwareProfile.vmSize)
| extend vmFamily = case(
    vmSize matches regex @"^Standard_DS\d+_v2$", "DSv2",
    vmSize matches regex @"^Standard_B\d+s_v2$", "Bsv2",
    vmSize matches regex @"^Standard_D\d+ads_v5$", "Dadsv5",
    extract(@"^Standard_([A-Za-z]+)", 1, vmSize)
)
// FALLBACK TABLE — ~10 common SKUs. For complete data, use skaelvox_vm_rank_skus or microsoft_learn_docs_search.
// Last updated: April 2026. VM IOPS limits change — cross-check with Azure docs for accuracy.
| extend vmMaxIops = case(
    vmSize == "Standard_D2s_v5", 3750,  vmSize == "Standard_D4s_v5", 6400,
    vmSize == "Standard_D8s_v5", 12800, vmSize == "Standard_D16s_v5", 25600,
    vmSize == "Standard_E4s_v5", 6400,  vmSize == "Standard_E8s_v5", 12800,
    vmSize == "Standard_E16s_v5", 25600,
    vmSize == "Standard_F4s_v2", 6400,  vmSize == "Standard_F8s_v2", 12800,
    vmSize == "Standard_L8s_v3", 6400,
    0
)
| extend vmMaxThroughputMBps = case(
    vmSize == "Standard_D2s_v5", 85.0,  vmSize == "Standard_D4s_v5", 145.0,
    vmSize == "Standard_D8s_v5", 290.0, vmSize == "Standard_D16s_v5", 600.0,
    vmSize == "Standard_E4s_v5", 145.0, vmSize == "Standard_E8s_v5", 290.0,
    vmSize == "Standard_E16s_v5", 600.0,
    vmSize == "Standard_F4s_v2", 96.0,  vmSize == "Standard_F8s_v2", 192.0,
    vmSize == "Standard_L8s_v3", 200.0,
    0.0
)
| project vmId, vmName = name, vmSize, vmFamily, vmMaxIops, vmMaxThroughputMBps, resourceGroup, location, tags, subscriptionId
| join kind=inner (
    resources
    | where type =~ "microsoft.compute/disks"
    | extend diskManagedBy = tolower(coalesce(tostring(managedBy), tostring(properties.managedBy)))
    | extend diskSize = toint(properties.diskSizeGB)
    | extend diskSku = tostring(sku.name)
    | extend diskIopsConfigured = toint(properties.diskIOPSReadWrite)
    | extend diskMBpsConfigured = todouble(properties.diskMBpsReadWrite)
    | project diskManagedBy, diskId = id, diskName = name, diskSize, diskSku, diskIopsConfigured, diskMBpsConfigured
) on $left.vmId == $right.diskManagedBy
| extend diskTier = case(
    diskSku contains "PremiumV2", "Premium SSD v2",
    diskSku contains "Ultra", "Ultra SSD",
    diskSku contains "Premium", "Premium SSD",
    diskSku contains "StandardSSD", "Standard SSD",
    diskSku contains "Standard_LRS", "Standard HDD",
    "Unknown"
)
| extend diskMaxIops = case(
    diskTier == "Premium SSD", case(
        diskSize <= 32, 120,   diskSize <= 64, 240,    diskSize <= 128, 500,
        diskSize <= 256, 1100, diskSize <= 512, 2300,  diskSize <= 1024, 5000,
        diskSize <= 2048, 7500,diskSize <= 8192, 16000, diskSize <= 16384, 18000, 20000),
    diskTier == "Standard SSD", case(
        diskSize <= 8192, 500, diskSize <= 16384, 2000, diskSize <= 32767, 4000, 6000),
    diskTier == "Ultra SSD" and isnotnull(diskIopsConfigured), diskIopsConfigured,
    diskTier == "Premium SSD v2" and isnotnull(diskIopsConfigured), diskIopsConfigured,
    diskIopsConfigured
)
| extend diskMaxThroughputMBps = case(
    diskTier == "Premium SSD", case(
        diskSize <= 32, 25.0,   diskSize <= 64, 50.0,   diskSize <= 128, 100.0,
        diskSize <= 256, 125.0, diskSize <= 512, 150.0, diskSize <= 1024, 200.0,
        diskSize <= 2048, 250.0,diskSize <= 8192, 500.0, diskSize <= 16384, 750.0, 900.0),
    diskTier == "Standard SSD", case(
        diskSize <= 4096, 100.0, diskSize <= 8192, 400.0, diskSize <= 16384, 600.0, 750.0),
    diskTier == "Ultra SSD" and isnotnull(diskMBpsConfigured), diskMBpsConfigured,
    diskTier == "Premium SSD v2" and isnotnull(diskMBpsConfigured), diskMBpsConfigured,
    diskMBpsConfigured
)
| extend vmLimitsKnown = (vmMaxIops > 0 and vmMaxThroughputMBps > 0)
| extend iopsWaste = diskMaxIops - vmMaxIops
| extend throughputWaste = diskMaxThroughputMBps - vmMaxThroughputMBps
| extend isOverprovisioned = vmLimitsKnown and (diskMaxIops > vmMaxIops or diskMaxThroughputMBps > vmMaxThroughputMBps)
| where isOverprovisioned == true
| extend iopsOverPct = iif(vmMaxIops > 0, round(100.0 * todouble(iif(iopsWaste > 0, iopsWaste, 0)) / todouble(vmMaxIops), 1), 0.0)
| extend throughputOverPct = iif(vmMaxThroughputMBps > 0, round(100.0 * todouble(iif(throughputWaste > 0.0, throughputWaste, 0.0)) / todouble(vmMaxThroughputMBps), 1), 0.0)
| extend wastePercentage = iif(iopsOverPct > throughputOverPct, iopsOverPct, throughputOverPct)
| extend overDimension = case(
    (diskMaxIops > vmMaxIops) and (diskMaxThroughputMBps > vmMaxThroughputMBps), "Both",
    (diskMaxIops > vmMaxIops), "IOPS",
    "Throughput"
)
| extend potentialMonthlySavings = case(
    diskTier == "Premium SSD" and diskSize <= 64, 9.6 - 3.80,
    diskTier == "Premium SSD" and diskSize <= 128, 19.71 - 3.80,
    diskTier == "Premium SSD" and diskSize <= 256, 37.88 - 7.60,
    diskTier == "Premium SSD" and diskSize <= 512, 73.22 - 15.20,
    diskTier == "Premium SSD" and diskSize <= 1024, 135.17 - 30.40,
    0.0
)
| extend severity = case(
    potentialMonthlySavings * 12 >= 1200 or wastePercentage >= 75, "Critical",
    potentialMonthlySavings * 12 >= 300 or wastePercentage >= 50, "High",
    potentialMonthlySavings * 12 >= 100 or wastePercentage >= 25, "Medium",
    "Low"
)
| extend recommendation = case(
    diskTier == "Premium SSD" and vmSize contains "Standard_B",
        "Downgrade to Standard SSD — B-series VMs cannot utilize Premium SSD performance",
    diskTier == "Premium SSD" and wastePercentage > 50,
        "Downgrade to Standard SSD or smaller Premium tier",
    diskTier == "Premium SSD" and wastePercentage > 25,
        "Review workload I/O requirements — potential for tier optimization",
    "Monitor actual disk utilization metrics before acting"
)
| project
    severity, vmName, vmSize, vmFamily,
    vmMaxIops, vmMaxThroughputMBps,
    diskName, diskTier, diskSize,
    diskMaxIops, diskMaxThroughputMBps,
    overDimension, iopsWaste, throughputWaste, wastePercentage,
    potentialMonthlySavings, annualSavings = potentialMonthlySavings * 12,
    recommendation, resourceGroup, location, subscriptionId
| order by annualSavings desc
```

> **Note:** Run this via `query_resource_graph`. The fallback IOPS table covers ~10 common D/E/F/L-series v5/v2 SKUs. VMs with `vmMaxIops == 0` are excluded (unknown SKU — query `vmLimitsKnown == false` separately to see coverage gaps).

**Preferred workflow** (when Skaelvox is available):
1. Use `skaelvox_vm_rank_skus(vcpus=X, memory_gb=Y, region="...")` to get current VM IOPS/throughput capabilities
2. Cross-reference with disk IOPS from the Resource Graph query above
3. The fallback datatable above covers common SKUs when Skaelvox is unavailable

Confirm disk spend to prioritize action:
```
query_costs(resource_ids=resource_ids_from_inventory, days_back=30)
```

**Interpreting results:**
- `overDimension = "Both"` — worst case: disk exceeds VM ceiling on IOPS *and* throughput simultaneously; the extra performance is completely wasted
- `overDimension = "IOPS"` — disk has more burst IOPS than the VM can route; common with P30/P40 attached to D2s
- `severity = "Critical"` — annual waste ≥ $1,200 or ≥ 75% over VM limit; act immediately
- B-series VMs with Premium SSDs are nearly always wrong — B-series is burstable with very low I/O ceilings, Standard SSD is sufficient and far cheaper

**Action:**
1. For `severity = Critical/High`: evaluate switching disk tier from Premium SSD → Standard SSD for the VM in question. Requires stopping the VM, changing disk SKU, restarting.
2. For B-series + Premium SSD: this is almost always safe to downgrade — B-series VMs are burstable workloads (dev, small web apps) that do not need Premium storage
3. For cases where workload I/O is genuinely high: upsize the *VM* instead (to unlock a higher I/O ceiling) rather than paying for disk performance you cannot reach
4. Never downgrade a disk tier on a production database VM without checking actual disk queue depth metrics in Azure Monitor first
