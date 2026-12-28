# Skælvox VM Evolver — Tool Reference

## analyze_subscription

Analyzes all VMs in a subscription for cost optimization, rightsizing, and generation upgrades.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `subscription_id` | string | required | Azure subscription GUID |
| `include_metrics` | bool | false | Include CPU/memory utilization signals |
| `same_family` | bool | false | Restrict to same VM family (safe downsize) |
| `skaelvox_leap` | int | 0 | Allow generation jumps (0=none, 1=1 gen, 2=2 gen, 3=3 gen) |
| `skaelvox_fallback` | bool | false | Fall back to older gen if preferred not available in region |
| `architecture_policy` | string | "block" | "allow" or "block" cross-architecture (x64/ARM/AMD) |
| `cpu_vendor_policy` | string | "block" | "allow" or "block" CPU vendor switching (Intel/AMD) |

**Common combos:**
- Conservative: `same_family=True, skaelvox_leap=1` — safe within-family downsize
- Modernize: `same_family=True, skaelvox_leap=3` — upgrade to v5/v6 generation
- Full optimization: `same_family=False, skaelvox_leap=2, include_metrics=True`
- ARM migration: `architecture_policy="allow", cpu_vendor_policy="allow", skaelvox_leap=3`

---

## check_vm_uptime

Returns actual running hours and power state history for all VMs in a subscription.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `subscription_id` | string | required | Azure subscription GUID |
| `lookback_days` | int | 30 | How many days of uptime history to analyze |
| `resource_group` | string | null | Scope to a specific resource group |
| `vm_names` | list | null | Scope to specific VM names |

**Returns per VM:**
- `running_hours` — total hours the VM was in "Running" power state
- `uptime_pct` — percentage of the lookback period the VM was running
- `power_state_changes` — number of start/stop events (high count = scheduled → add to auto-shutdown)
- `last_start` / `last_stop` — timestamps of most recent power state changes

---

## calculate_break_even

FinOps break-even analysis for Reserved Instances vs PAYG.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `vms` | list | required | List of `{vm_name, sku, region}` objects |
| `payg_discount` | float | 0.0 | Negotiated PAYG discount (0.0–1.0) |
| `os_type` | string | "Linux" | "Linux" or "Windows" |
| `ahb` | bool | false | Apply Azure Hybrid Benefit (Windows only) |
| `term` | string | "1yr" | "1yr" or "3yr" reservation term |

**Thresholds (FinOps.org 90% utilization methodology):**
- BEP ≤ 9 months → Recommend RI purchase
- BEP 9–15 months → Marginal — consider if workload is stable
- BEP > 15 months → Do not purchase RI, rightsize first

---

## validate_isf_compatibility

Checks if a SKU change preserves Reserved Instance discount (Instance Size Flexibility).

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `current_sku` | string | required | Current VM SKU name |
| `target_sku` | string | required | Target/recommended VM SKU name |
| `region` | string | required | Azure region |

Returns `compatible: true/false` and the ISF group name. If incompatible, returns alternative target SKUs within the same ISF group.

---

## check_quota

Check vCPU quota utilization for VM families in a region.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `subscription_id` | string | required | Azure subscription GUID |
| `region` | string | required | Azure region (e.g. "eastus") |
| `family` | string | null | VM family to check (e.g. "Dv5") — omit for all families |

Run before bulk rightsizing to prevent quota-related deployment failures.

---

## compare_regions

Compare VM pricing for a SKU across multiple regions.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `sku` | string | required | VM SKU name |
| `regions` | list | required | List of region names to compare |
| `price_type` | string | "payg" | "payg", "spot", "reservation_1yr", "reservation_3yr" |
| `os_type` | string | "Linux" | "Linux" or "Windows" |

Typical savings from region moves: 10–20% for same-generation SKUs. Best alternatives: Sweden Central, North Europe, East US 2.

---

## show_generations

Get VM generation upgrade paths and price-performance improvements.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `family` | string | required | VM family (e.g. "Dsv3", "Esv4") |
| `region` | string | null | Filter to SKUs available in region |

Shows v3→v5 / v4→v5 migration options with performance gains (typically 20–40% better perf at similar cost).
