---
name: vm-rightsizing-skaelvox
description: "VM rightsizing using Skaelvox — uptime-aware SKU recommendations, RI break-even, ISF validation. Load for: rightsize VMs, VM rightsizing, Skaelvox, VM SKU, RI for VMs, VM uptime analysis, generation upgrade, v3 to v5, check quota."
version: 1.0.0
category: finops
---

# VM Rightsizing with Skælvox (Uptime-Aware)

## Overview

This skill delivers end-to-end VM rightsizing recommendations by combining two Skælvox signals: **utilization-based rightsizing** (`analyze_subscription`) with **actual VM uptime** (`check_vm_uptime`). Uptime data changes the recommendation fundamentally — a VM that only runs 4 hours a day should not get a Reserved Instance; one that runs 24/7 at low CPU should be both downsized AND placed on an RI.

> **Stay current:** VM SKU generations, RI term pricing, and ISF group mappings change with Azure capacity releases. If `microsoft_docs_search` (MS Learn MCP) is available, use it to verify before recommending a specific target SKU or RI term. Example: `microsoft_docs_search(query="Azure Ddsv5 series VM specs IOPS")` or `microsoft_docs_search(query="Azure Reserved Instance ISF instance size flexibility groups")`.

## ISF Compatibility Pre-Check (Step 0)

**ALWAYS validate ISF (Instance Size Flexibility) compatibility BEFORE recommending any VM SKU change.**

Call `skaelvox_vm_validate_isf_compatibility` before any resize recommendation. If the VM is covered by a Reserved Instance, changing the SKU family will invalidate the RI discount — the agent should only recommend resizing within the same SKU family, or flag the RI impact explicitly.

| Scenario | Action |
|----------|--------|
| VM has RI, ISF compatible | Resize within family — RI discount preserved |
| VM has RI, ISF incompatible | Warn user: resize will lose RI discount. Show break-even without RI. |
| VM has no RI | Resize freely — also evaluate new RI after resize |

## Core Workflow

### Step 1: Check VM Uptime (Skælvox)

Call `skaelvox_vm_check_vm_uptime` to get actual running hours per VM over the analysis period (default: last 30 days):

```
skaelvox_vm_check_vm_uptime(
    subscription_id="<sub-id>",
    lookback_days=30
)
```

**Uptime tiers — used to drive every downstream decision:**

| Uptime | Label | RI Eligible? | Action Signal |
|--------|-------|-------------|---------------|
| ≥ 90% (648+ h/mo) | Always-on | Yes | Rightsize + evaluate RI |
| 50–89% (360–647 h/mo) | Scheduled | Marginal | Rightsize + auto-shutdown |
| 10–49% (72–359 h/mo) | Intermittent | No | Rightsize + dev/test schedule |
| < 10% (< 72 h/mo) | Near-idle | No | Shutdown candidate |

### Step 2: Run Metrics-Based Rightsizing Analysis (Skælvox)

Call `skaelvox_vm_analyze_subscription` with `include_metrics=True` to get CPU/memory utilization and SKU recommendations:

```
skaelvox_vm_analyze_subscription(
    subscription_id="<sub-id>",
    include_metrics=True,
    same_family=True,
    skaelvox_leap=2
)
```

- Set `same_family=True` for conservative, non-disruptive downsizing within the same VM family
- Set `skaelvox_leap=2` to allow up to 2 generation jumps (e.g. v3 → v5) for better price-performance
- Use `skaelvox_leap=1` for compliance-sensitive or tightly benchmarked workloads

### Step 3: Cross-Reference — Combine Uptime + Utilization

Join the uptime data from Step 1 with the rightsizing recommendations from Step 2 to produce the **combined recommendation matrix**:

| VM Name | Current SKU | Avg CPU | Uptime | Recommendation | Est. Saving |
|---------|------------|---------|--------|----------------|-------------|
| vm-prod-web | Standard_D8s_v3 | 8% | 98% | Downsize → D4s_v5 + RI 1yr | $280/mo |
| vm-dev-build | Standard_D8s_v3 | 45% | 22% | Downsize → D4s_v5 + auto-shutdown | $310/mo |
| vm-batch-01 | Standard_D4s_v3 | 6% | 5% | Shutdown (idle) | $180/mo |
| vm-analytics | Standard_E8s_v4 | 72% | 96% | Upgrade → E8s_v5 (gen boost only) | $40/mo |

**Rules for combining:**
- If CPU < 5% AND uptime < 10% → shutdown candidate (highest priority)
- If CPU < 30% AND uptime ≥ 90% → downsize + evaluate RI
- If CPU < 30% AND uptime < 50% → downsize + add auto-shutdown schedule
- If CPU ≥ 70% AND current SKU is old generation → generation upgrade only (no downsize)
- Never recommend an RI for a VM with uptime < 80%

### Step 4: RI Break-Even Analysis (Skælvox — Always-On VMs only)

For VMs in the **Always-on** uptime tier, calculate RI break-even:

```
skaelvox_vm_calculate_break_even(
    vms=[
        {"vm_name": "vm-prod-web", "sku": "Standard_D4s_v5", "region": "eastus"},
        ...
    ],
    payg_discount=0.15
)
```

**Decision rule:** Only recommend an RI purchase when break-even point (BEP) ≤ 9 months.
- BEP ≤ 9 months → Recommend 1-year RI
- BEP ≤ 15 months → Recommend 1-year RI with caveat
- BEP > 15 months → Stay PAYG and focus on rightsizing first  
- For 3-year RI: only recommend when workload is proven stable for 12+ months

### Step 5: ISF Compatibility Check (before finalizing)

For any VM with an active RI, verify the recommended SKU change won't break the reservation discount:

```
skaelvox_vm_validate_isf_compatibility(
    current_sku="Standard_D8s_v3",
    target_sku="Standard_D4s_v5",
    region="eastus"
)
```

If ISF compatibility fails, adjust the recommendation to stay within the same ISF group, or flag the RI impact explicitly in the output.

## Output Format

Present the final recommendation as a prioritized action table with four columns: **Action**, **VM**, **Recommendation**, **Monthly Saving**. Group by action type:

1. **Shutdown (Idle)** — act first, zero risk, immediate save
2. **Downsize + Auto-Shutdown** — scheduled/intermittent VMs
3. **Downsize + RI** — always-on over-provisioned VMs
4. **Generation Upgrade** — well-utilized but old-generation VMs

After the table, provide:
- **Total monthly savings** (sum of all actions)
- **Annualized savings**
- **RI investment required** (if any RI purchases recommended)
- **RI payback period** (average BEP across RI candidates)

## Gotchas

- **RI before rightsize is a trap.** Always rightsize first, then evaluate RI on the new (smaller) SKU.
- **Uptime gaps vs low uptime.** A VM that was stopped for maintenance looks idle. Cross-check with cost data — if cost is present but uptime shows low, flag as needing investigation before shutting down.
- **Windows licensing.** For Windows VMs, factor in Azure Hybrid Benefit. Use `skaelvox_vm_get_vm_pricing(os_type="Windows")` with AHB to show real cost.
- **Spot for dev/test.** VMs with uptime < 30% and non-critical workloads are Spot candidates. Flag with a Spot indicator in the output table.
- **ISF groups.** SKU changes between v-series generations often preserve ISF within the same core count. Always check before recommending cross-family changes.

## RI Break-Even Rule

Only recommend a Reserved Instance when:
- Break-even payback period < 9 months (1-year RI) or < 18 months (3-year RI)
- VM uptime ≥ 90% (always-on — from Step 1 uptime check)

Call `skaelvox_vm_calculate_break_even` with the current SKU and the recommended RI term to compute the payback period.

| Break-Even | Recommendation |
|-----------|----------------|
| < 6 months | Strongly recommend RI |
| 6–9 months | Recommend RI |
| 9–12 months | Marginal — flag for review |
| > 12 months | Do not recommend RI |

## Generation Upgrade Guidance

Use `skaelvox_vm_show_generations` to identify generation upgrade opportunities.

Key migration path: **v3 → v5** (e.g., D4s_v3 → D4s_v5)
- 20–40% better price-performance
- Same or lower cost at same vCPU/memory
- Same ISF family — RI discount preserved

Set `skaelvox_leap=2` to allow up to 2 generation jumps. Use `skaelvox_leap=1` for compliance-sensitive or tightly benchmarked workloads.

## Full Skaelvox Tool Reference

| Tool | Purpose |
|------|--------|
| `skaelvox_vm_analyze_subscription` | Get all VMs, utilization metrics, and initial SKU recommendations |
| `skaelvox_vm_get_vm_pricing` | Current pricing for a specific VM SKU in a region |
| `skaelvox_vm_rank_skus` | Rank alternative SKUs by price-performance for a workload |
| `skaelvox_vm_calculate_break_even` | RI payback period for a given SKU and term (1yr/3yr) |
| `skaelvox_vm_validate_isf_compatibility` | Check if a SKU change preserves RI discount (ISF) |
| `skaelvox_vm_check_sku_availability` | Verify SKU availability in target region |
| `skaelvox_vm_compare_regions` | Compare pricing across Azure regions for a SKU |
| `skaelvox_vm_show_generations` | List VM generations and migration paths (v3→v5) |
| `skaelvox_vm_check_quota` | Verify subscription quota before recommending scale-up |
| `skaelvox_vm_check_deployment` | Validate deployment compatibility for a target SKU |
| `skaelvox_vm_check_vm_uptime` | Get actual running hours per VM over analysis period |
| `generate_resource_download` | Export rightsizing recommendations table to CSV or JSON for the user |

## Combined Skaelvox + ADX Workflow

For the most complete rightsizing analysis, combine:
- **Skaelvox** (forward-looking): SKU recommendations, pricing, break-even, ISF, quota
- **ADX** (historical): Cost baseline, MoM trends, actual spend by VM

```
Step 1: skaelvox_vm_check_vm_uptime → uptime tier per VM
Step 2: skaelvox_vm_analyze_subscription(include_metrics=True) → rightsizing candidates
Step 3: query_adx_database → historical cost per VM (ResourceId correlation)
Step 4: skaelvox_vm_validate_isf_compatibility → for each candidate
Step 5: skaelvox_vm_calculate_break_even → for always-on VMs (uptime ≥ 90%)
Step 6: Produce combined recommendation matrix
```

The ADX historical baseline is the "ACTUAL" evidence layer in the recommendation table.

## When Skaelvox Tools Are Unavailable

If Skaelvox MCP tools are unreachable (container scaling, network error):
1. Use `query_resource_graph` for VM inventory — SKU, size, location, power state
2. Use remote ARM MCP `query_costs` with full VM IDs from inventory and the supported filter schema. Use available ADX only as an authorized technical fallback, never a local cost-query wrapper.
3. Use `microsoft_learn_docs_search` to look up current VM pricing
4. **Capabilities lost without Skaelvox**: ISF validation, RI break-even calculation, generation upgrade paths, quota checks, deployment feasibility
5. State clearly in your response: "Note: Skaelvox VM optimization tools were unavailable. ISF/RI analysis could not be performed."
