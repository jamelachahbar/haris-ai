---
name: aro-optimization
description: "Multi-step Azure Red Hat OpenShift optimization requiring cluster-specific utilization, platform-artifact and rightsizing guidance. Not for a routine cluster cost total or unrelated Kubernetes/AKS lookup."
version: "1.0"
category: finops
---

# ARO Cluster Cost Optimization

## When to Use This Skill

Load this skill when the user mentions:
- ARO (Azure Red Hat OpenShift)
- OpenShift / OCP / OpenShift Container Platform
- Cluster cost, node pool, namespace
- Worker nodes, control plane costs

## Tools

This skill combines three tool categories:
- `aro_mcp_*` — ARO-specific cluster data (config, utilization, namespaces, node pools)
- `query_adx_database` or `query_costs` — cost data for the cluster resource group
- `query_resource_graph` — resource inventory (VMs, disks, NICs in the ARO resource group)

> **Stay current:** ARO worker node SKU availability, OpenShift version support lifecycle, and control plane pricing change with each ARO release. If `microsoft_docs_search` (MS Learn MCP) is available, use it to confirm supported OCP versions, available VM SKUs for worker nodes, or current ARO pricing. Example: `microsoft_docs_search(query="ARO Azure Red Hat OpenShift supported versions")` or `microsoft_docs_search(query="ARO worker node VM sizes")`.

## Core Workflow

### Step 1: Get Cluster Configuration
Use `aro_mcp_*` tools to retrieve cluster metadata:
- Cluster name, region, version
- Worker node count and VM SKU
- Node pool configuration (min/max autoscale settings)
- Control plane SKU (managed — not eligible for RI)

### Step 2: Identify Idle Namespaces
Query for namespaces with no running workloads:
- Namespaces with 0 running pods
- Namespaces created > 30 days ago with no recent activity
- Test/staging namespaces running during off-hours

### Step 3: Get Scoped Cost Data

Use remote ARM MCP `query_costs` first, scoped to the ARO managed resource group and grouped by service using the actual tool schema. For anomalies request Daily granularity and pass its actual result directly to the detector. No local cost-API query fallback.

ADX is optional for required FOCUS columns/history or an independent authorized
technical fallback, not a routine prerequisite. The known pattern below needs
no KQL reference. Preserve scope, metric and period; never fall back around a
human rejection.
```kql
Costs_v1_0
| where ChargePeriodStart >= ago(30d)
| where x_ResourceGroupName =~ "<aro-resource-group>"
| summarize MonthlyCost=sum(EffectiveCost) by ServiceName, x_ResourceGroupName
| order by MonthlyCost desc
```

### Step 4: Cross-Reference Resources (Resource Graph)
```kql
resources
| where resourceGroup =~ "<aro-resource-group>"
| where type =~ "microsoft.compute/virtualmachines"
| project name, type, properties.hardwareProfile.vmSize, tags
```

**Platform artifact rule:** ARO infrastructure resources (control plane VMs, API server, etcd nodes, router VMs) are managed by Red Hat and must NOT be flagged as waste or recommended for deletion. Identify them by their naming pattern (e.g., `master-*`, `worker-*` managed by ARO operator).

### Step 5: Produce Recommendations Table

| Priority | Finding | Resource | Monthly Cost | Savings | Action | CLI |
|----------|---------|----------|-------------|---------|--------|-----|

## RI Guidance for ARO

- **Worker nodes** (VMs): RI-eligible — apply RI to worker node VM SKU if uptime ≥ 90%
- **Control plane**: Fully managed by Red Hat — NOT RI-eligible
- Check with `skaelvox_vm_calculate_break_even` for worker node VMs

## Report Template

```
## ARO FinOps Report
**Cluster:** [name] | **Region:** [region] | **Workers:** [count × SKU]

**Configuration**
| Component | SKU | Count | Monthly Cost |
|-----------|-----|-------|-------------|

**Utilization + Idle Namespaces**
| Namespace | Running Pods | Last Activity | Est. Waste |
|-----------|-------------|---------------|-----------|

⚙️ **Platform Resources** (do not modify — ARO managed infrastructure)

**Recommendations**
| Priority | Action | Resource | Savings | CLI Command |
|----------|--------|----------|---------|-------------|

**Total Identified Savings** | **Grade** [A+ through C]
```

## Key Rules

- Never recommend deleting ARO-managed infrastructure (control plane, master nodes, router VMs)
- Private Endpoint NICs and ARO infrastructure NICs are platform artifacts — not waste
- Worker node VMs are user-managed and eligible for rightsizing/RI
- Always show the resource group scope when querying costs (ARO resources live in a managed RG)
