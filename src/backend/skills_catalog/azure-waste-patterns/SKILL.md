---
name: azure-waste-patterns
description: "Orchestrate a full Azure waste scan across compute, network, and data patterns. Load for: full waste scan, comprehensive waste detection, orphaned resources, idle resources."
version: 2.0.0
category: finops
---

# Azure Waste Patterns — Orchestration

## When to Load This Skill
Load this skill when the user asks for a **comprehensive waste scan** or **all waste patterns**. For targeted scans, load the specific sub-skill instead.

## Sub-Skills

| Sub-Skill | Patterns | Load Trigger |
|-----------|----------|--------------|
| azure-waste-compute | Orphaned Function Apps, VMSS without autoscale, Logic App polling waste, overprovisioned App Service Plans, overprovisioned managed disks | "VM waste", "compute waste", "orphan functions", "idle VMSS", "disk overprovisioning" |
| azure-waste-network | Firewall Premium without premium features, idle Bastion, idle Load Balancers | "network waste", "orphan IPs", "idle load balancer", "firewall waste" |
| azure-waste-data | Overprovisioned Redis, excessive backup retention, suboptimal SQL MI tier, DTU tier thrashing | "data waste", "storage waste", "idle database", "Redis waste" |

## Full Scan Workflow

1. Load `azure-waste-compute` → run all compute patterns
2. Load `azure-waste-network` → run all network patterns
3. Load `azure-waste-data` → run all data patterns
4. Aggregate results into a single waste summary table
5. Cross-reference with cost data via `query_adx_database` or `query_costs`
6. Present consolidated report with total monthly waste estimate

## Expected Output Format

| Resource | Type | Waste Pattern | Est. Monthly Waste | Action |
|----------|------|---------------|-------------------|--------|
| ... | ... | ... | ... | ... |
