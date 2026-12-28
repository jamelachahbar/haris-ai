# Azure VM SKU Families Reference

## Overview

Use this reference when recommending VM right-sizing or SKU migrations. Always suggest the smallest SKU that meets the workload's requirements. When downsizing, stay within the same SKU family to preserve networking and storage capabilities.

---

## D-Series — General Purpose

**Best for**: Web servers, small-to-medium databases, dev/test, LOB apps  
**vCPU:Memory ratio**: 1:4

| SKU | vCPUs | RAM (GB) | Est. Price (East US, Linux) |
|-----|-------|----------|-----------------------------|
| Standard_D2s_v5 | 2 | 8 | ~$70/mo |
| Standard_D4s_v5 | 4 | 16 | ~$140/mo |
| Standard_D8s_v5 | 8 | 32 | ~$280/mo |
| Standard_D16s_v5 | 16 | 64 | ~$560/mo |
| Standard_D32s_v5 | 32 | 128 | ~$1,120/mo |

**Right-sizing tip**: Most over-provisioned workloads run on D8s or D16s. If CPU < 30% and memory < 40%, step down one size within the family.

### Older D-Series (migration candidates)
`Standard_D*s_v3` and `Standard_D*s_v4` are older generations — migrating to v5 provides ~15% better performance at the same price. Recommend v5 as part of any right-sizing exercise.

---

## E-Series — Memory Optimized

**Best for**: In-memory databases (Redis, SAP HANA), analytics workloads, SQL Server  
**vCPU:Memory ratio**: 1:8

| SKU | vCPUs | RAM (GB) | Est. Price (East US, Linux) |
|-----|-------|----------|-----------------------------|
| Standard_E2s_v5 | 2 | 16 | ~$95/mo |
| Standard_E4s_v5 | 4 | 32 | ~$190/mo |
| Standard_E8s_v5 | 8 | 64 | ~$379/mo |
| Standard_E16s_v5 | 16 | 128 | ~$758/mo |
| Standard_E32s_v5 | 32 | 256 | ~$1,517/mo |

**Right-sizing tip**: If a workload is on an E-series but memory utilization is consistently < 25%, it is likely over-provisioned for memory. Consider moving to D-series to cut costs by ~30-40%.

---

## B-Series — Burstable (Dev/Test Workloads)

**Best for**: Dev/test VMs, small web servers, low-traffic applications requiring occasional bursts  
**vCPU:Memory ratio**: 1:4 (varies)

| SKU | vCPUs | RAM (GB) | Est. Price (East US, Linux) |
|-----|-------|----------|-----------------------------|
| Standard_B1s | 1 | 1 | ~$7/mo |
| Standard_B2s | 2 | 4 | ~$30/mo |
| Standard_B4ms | 4 | 16 | ~$121/mo |
| Standard_B8ms | 8 | 32 | ~$242/mo |

**Right-sizing tip**: If a D-series VM is used for dev/test and only bursts occasionally, migrating to B-series can save 40-60%. **Do not use B-series for production sustained-CPU workloads** — CPU credits run out.

---

## F-Series — Compute Optimized

**Best for**: CI/CD build agents, batch processing, gaming servers, high-throughput compute  
**vCPU:Memory ratio**: 1:2

| SKU | vCPUs | RAM (GB) | Est. Price (East US, Linux) |
|-----|-------|----------|-----------------------------|
| Standard_F2s_v2 | 2 | 4 | ~$61/mo |
| Standard_F4s_v2 | 4 | 8 | ~$122/mo |
| Standard_F8s_v2 | 8 | 16 | ~$244/mo |
| Standard_F16s_v2 | 16 | 32 | ~$487/mo |
| Standard_F32s_v2 | 32 | 64 | ~$974/mo |

**Right-sizing tip**: F-series is appropriate when CPU is the bottleneck but memory is low. Avoid using D or E-series when most of the RAM is unused and CPU is the primary driver.

---

## Lsv3-Series — Storage Optimized

**Best for**: Cassandra, MongoDB, NoSQL, large-scale log analytics  
**vCPU:Memory ratio**: 1:8 + local NVMe SSD

| SKU | vCPUs | RAM (GB) | Local NVMe | Est. Price (East US, Linux) |
|-----|-------|----------|------------|-----------------------------|
| Standard_L8s_v3 | 8 | 64 | 1.9 TB | ~$560/mo |
| Standard_L16s_v3 | 16 | 128 | 3.8 TB | ~$1,120/mo |
| Standard_L32s_v3 | 32 | 256 | 7.6 TB | ~$2,240/mo |

---

## Right-Sizing Decision Guide

| Observation | Recommended Action |
|-------------|-------------------|
| CPU < 5%, memory < 20% for 7 days | Shutdown (idle VM) |
| CPU < 30%, memory < 40% for 7 days | Resize to next smaller SKU in same family |
| Memory < 25% on E-series | Switch to D-series (equivalent vCPUs) — saves ~35% |
| Non-prod running 24/7 on D/E-series | Switch to B-series + auto-shutdown schedule |
| On v3/v4, no right-sizing possible | Migrate to v5 first, then right-size |
| Consistent 24/7 uptime for 30+ days | Evaluate 1-year Reserved Instance (saves 30-40%) |

## Savings Formulas

**Right-sizing savings** (step-down within family):
```
Savings = CurrentSKUPrice - TargetSKUPrice
Savings% ≈ 50% (halving vCPUs in same family)
```

**Switch to B-series for dev/test**:
```
Savings ≈ 40-60% vs equivalent D-series
```

**Reserved Instance on current SKU**:
```
Annual RI savings = DailyPayGCost × 365 × 0.35   (≈35% for 1-year)
Annual RI savings = DailyPayGCost × 365 × 0.55   (≈55% for 3-year)
```

## Notes

- Prices are approximate East US Linux estimates; Windows adds the OS license cost (~$50-200/mo depending on size), which AHB eliminates.
- Always recommend AHB for Windows VMs before right-sizing — it's zero-effort and saves 40% on the license component.
- Use `query_resource_graph` to get current VM SKU: `resources | where type =~ "microsoft.compute/virtualmachines" | project name, vmSize=properties.hardwareProfile.vmSize`
