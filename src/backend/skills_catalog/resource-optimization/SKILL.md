---
name: resource-optimization
description: "Right-size and optimize Azure resources using Advisor and utilization data. Load for: Advisor recommendations, idle resources, orphan disks, unattached IPs, resource waste, tag compliance, resource inventory, rightsizing."
version: 1.0.0
category: finops
---

# Resource Optimization Skill

## Overview

This skill guides the right-sizing, decommissioning, and optimization of Azure resources. It combines Azure Advisor recommendations with actual utilization data to produce a ranked, actionable optimization plan.

> **Stay current:** Azure Advisor recommendation categories, retirement timelines, and new SKU availability evolve frequently. If `microsoft_docs_search` (MS Learn MCP) is available, use it to verify retirement dates, migration paths, or the latest Advisor recommendation types before presenting findings. Example: `microsoft_docs_search(query="Azure Advisor cost recommendations 2025")` or `microsoft_docs_search(query="Azure Standard_A series retirement date")`.

## Core Workflow

### Step 1: Query Azure Advisor Recommendations
Use `query_resource_graph` against the `advisorresources` table for interactive analysis and bounded previews. For a user-requested JSON download, call `generate_advisor_recommendations_json(subscriptions=None)` directly; do not collect full rows or call `generate_azure_resource_json` with the complete Advisor list.

```kql
advisorresources
| where type == "microsoft.advisor/recommendations"
| where properties.category == "Cost"
| project Impact=properties.impact, ResourceId=id, Description=properties.shortDescription.problem, Savings=properties.extendedProperties.savingsAmount
| order by Impact asc
```

Filter results to prioritize by `Impact` — process **High** first, then **Medium**, then **Low**. The `Savings` column contains the estimated monthly savings in USD for each recommendation.

### Step 2: Cross-Reference With Utilization Data
Advisor recommendations may be stale. Validate with current utilization:
- Use `query_costs(resource_ids=["<full ARM resource ID>"])` to confirm recent spend is still elevated
- Use `query_adx_database` to check cost trends for the flagged resources
- For VMs, check CPU and memory utilization in the metrics data

### Step 3: Categorize and Prioritize
Group recommendations into categories and build a ranked action table:

| Priority | Category | Resource | Current Cost | Est. Savings | Impact | Effort |
|----------|----------|----------|-------------|-------------|--------|--------|
| 1 | Idle Resource | vm-dev-old | $150/mo | $150/mo | High | Low |
| 2 | Right-Size | sql-prod-db | $800/mo | $320/mo | High | Medium |
| 3 | Reserved Instance | vm-prod-web | $600/mo | $200/mo | High | Low |

### Step 4: Present as Ranked Action Table
Always present results as a prioritized table. Include resource name, current monthly cost, estimated savings, and recommended action.

## Right-Sizing VMs

A VM is a right-sizing candidate when:
- **CPU utilization** < 5% on average over 7 days → shutdown candidate
- **CPU utilization** < 30% on average over 7 days → resize candidate
- **Memory utilization** < 20% on average over 7 days → resize candidate (check both CPU and memory)

When recommending a resize, suggest the next smaller SKU in the same family. For example:
- `Standard_D8s_v3` (8 vCPUs) → `Standard_D4s_v3` (4 vCPUs) — saves ~50%

## Idle Resources

Resources with no activity for 90+ days are idle:
- **Storage accounts**: No read/write operations
- **App Services**: No HTTP requests
- **SQL Databases**: No query activity
- **Disks**: Unattached (managedBy is empty)

**KQL to find unattached disks:**
```kql
resources
| where type == "microsoft.compute/disks"
| where managedBy == ""
| extend diskSizeGB = toint(properties.diskSizeGB)
| project name, resourceGroup, diskSizeGB, sku.name, location
```

## Reserved Instance Opportunities

Resources running 24/7 in PAYG pricing are RI candidates:
- **Typical RI savings**: 30-40% for 1-year, 50-60% for 3-year commitment
- **Eligibility**: Resource must have been running for at least 30 days continuously
- **Rule of thumb**: If a resource runs >80% of the time, an RI pays off within 6 months

Identify RI candidates by finding resources with consistent daily costs over the past 90 days (low variance = steady-state workload).

## Azure Hybrid Benefit (AHB)

SQL Server and Windows Server VMs without AHB enabled are paying full licensing costs.
- **Windows VM**: AHB saves ~40% on the Windows license component
- **SQL Server**: AHB saves ~55% on the SQL license component

**KQL to find VMs without AHB:**
```kql
resources
| where type == "microsoft.compute/virtualmachines"
| where properties.licenseType !in ("Windows_Server", "Windows_Client", "RHEL_BYOS", "SLES_BYOS")
| where properties.storageProfile.osDisk.osType == "Windows"
| project name, resourceGroup, location, vmSize=properties.hardwareProfile.vmSize
```

## Spot VM Opportunities

Spot VMs offer 60-90% savings over PAYG for fault-tolerant workloads:
- **Best for**: Batch processing, CI/CD agents, dev/test, stateless web tiers
- **Not suitable for**: Production databases, stateful applications, SLA-bound services
- When recommending Spot, always note the eviction risk and recommend Azure Spot eviction handling best practices

## Common Patterns

- Always check resource tags for `environment` before recommending deletion — never recommend deleting production resources
- Group savings by resource group for team-level reporting
- Mention total estimated monthly savings prominently at the top of the response
- For large outputs (>10 resources), use a summarized table and offer to drill down per category
- When presenting a final recommendations list, offer to export it: call `generate_resource_download(data=<list>, file_format="csv", filename_prefix="resource_optimization")` and include the download link in the response

## References

- VM SKU families, right-sizing thresholds, and savings formulas: Load `references/vm-skus.md`

## Resource Graph Patterns

Use `query_resource_graph` for live resource state. These queries work against Azure Resource Graph:

### Idle VM Detection
```kql
resources
| where type =~ "microsoft.compute/virtualmachines"
| where properties.extended.instanceView.powerState.displayStatus =~ "VM deallocated"
    or properties.extended.instanceView.powerState.displayStatus =~ "VM stopped"
| project name, resourceGroup, location, properties.hardwareProfile.vmSize
| order by resourceGroup asc
```

### Orphan Disk Detection
```kql
resources
| where type =~ "microsoft.compute/disks"
| where isnull(properties.managedBy)
| project name, resourceGroup, location, properties.diskSizeGB, properties.diskState
```

### Orphan Public IP Detection
```kql
resources
| where type =~ "microsoft.network/publicipaddresses"
| where isnull(properties.ipConfiguration)
| project name, resourceGroup, location, properties.publicIPAllocationMethod
```

### Orphan NIC Detection
```kql
resources
| where type =~ "microsoft.network/networkinterfaces"
| where isnull(properties.virtualMachine)
| where name !contains "pe-" and name !contains "-aro-"
| project name, resourceGroup, location
```
Note: Exclude NICs with names containing `pe-` (Private Endpoints) or `-aro-` (ARO infrastructure) — these are platform artifacts, not waste.

### Tag Compliance
```kql
resources
| where isnull(tags) or array_length(bag_keys(tags)) == 0
| project name, type, resourceGroup, subscriptionId
| summarize UntaggedCount=count() by resourceGroup
| order by UntaggedCount desc
```

### Correlate with Cost Data
After identifying waste resources via Resource Graph, correlate `id` (ARM resource ID) with `ResourceId` in ADX or Cost Management to get cost impact. This is the utilization evidence layer for the Evidence Principle.

## Azure Advisor Query

Use this pattern to fetch all Cost category Advisor recommendations:

```kql
advisorresources
| where type == "microsoft.advisor/recommendations"
| where properties.category == "Cost"
| project
    Impact = properties.impact,
    ResourceId = id,
    Description = properties.shortDescription.problem,
    Savings = toreal(properties.extendedProperties.savingsAmount),
    Currency = properties.extendedProperties.savingsCurrency,
    Solution = properties.shortDescription.solution
| order by Impact asc, Savings desc
```

Process recommendations by Impact tier: **High** → **Medium** → **Low**.

Categories beyond Cost you can also query: `Security`, `HighAvailability`, `Performance`, `OperationalExcellence`.

## Report Templates

### Waste / Idle Resource Scan Template
```
## FinOps Health Scan

| Category | Status | Count | Est. Monthly Waste |
|----------|--------|-------|--------------------|  
| Idle VMs | High/Medium/Low | N | $X/mo |
| Orphan Disks | ... | ... | ... |
| Orphan IPs | ... | ... | ... |
| Untagged Resources | ... | ... | — |

**Health:** Healthy / Needs Attention / Action Required

**Findings**
[Detail per category. Mark PE/ARO NICs as infra artifacts — never flag as waste.]

**Clean Categories**
**Action Plan** | **FinOps Score** [A+ through C]
```

### Deep FinOps Scan Template
```
## Deep Waste Analysis

**Summary by Category**
| Category | Count | Monthly Waste | Priority |

High | Medium | Low findings

**Combined Savings**
| Resource | Type | Monthly Cost | Action | Savings | Effort |

[Offer CSV export: generate_azure_resource_csv(data)]
```
