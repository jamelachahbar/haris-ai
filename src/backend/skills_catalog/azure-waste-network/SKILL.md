---
name: azure-waste-network
description: "Detect network waste patterns: Azure Firewall Premium without premium features, idle Bastion deployments, idle Load Balancers with empty backends. Load for: network waste, orphan IPs, idle load balancer, firewall waste, bastion waste."
version: 1.0.0
category: finops
---

# Azure Waste Patterns — Network

**Detection tools used in this skill:**
- `query_resource_graph` — find idle, orphaned, and misconfigured resources by querying live Azure state
- Remote ARM MCP `query_costs` — confirm actual spend for full resource IDs from inventory using the discovered schema. Include IDs in inventory queries. ADX fallback only if available; no local cost-API query fallback.
- `generate_resource_download` — export the findings table to CSV or JSON for the user to download

**Guiding principle:** Never recommend deletion or resizing based on configuration alone. Always validate with cost data.

---

## Pattern 1: Azure Firewall Premium SKU Without Premium Features

**Waste type:** Overprovisioned Resource
**Services:** Azure Firewall
**Risk:** Premium SKU is ~40% more expensive than Standard SKU per hour — continuous charge regardless of traffic

**What to look for:** Firewalls on Premium SKU without TLS inspection, IDPS, or URL filtering policies configured. Common in dev/test environments.

**Detection with Resource Graph:**
```kql
resources
| where type == "microsoft.network/azurefirewalls"
| extend sku = tostring(properties.sku.tier)
| extend policyId = tostring(properties.firewallPolicy.id)
| project name, resourceGroup, sku, policyId, location
| where sku == "Premium"
```

For each Premium firewall, check if a Firewall Policy with Premium features is actually attached and configured. Then confirm cost:
```
query_costs(resource_ids=resource_ids_from_inventory, days_back=30)
```

**Action:** Downgrade from Premium to Standard SKU for any firewall not actively using TLS inspection, IDPS, or URL filtering. Microsoft supports zero-downtime SKU downgrade.

---

## Pattern 2: Idle Azure Bastion Deployments

**Waste type:** Idle Resource
**Services:** Azure Bastion
**Risk:** Continuous hourly charges regardless of connection activity — cannot be paused, only deleted

**What to look for:** Bastion hosts with no active sessions, especially in non-production environments deployed for occasional troubleshooting and never cleaned up.

**Detection with Resource Graph:**
```kql
resources
| where type == "microsoft.network/bastionhosts"
| extend sku = tostring(properties.sku.name)
| project name, resourceGroup, sku, location, subscriptionId
```

Cross-reference with cost to confirm spend:
```
query_costs(resource_ids=resource_ids_from_inventory, days_back=30)
```

Any Bastion host spending money in a non-production environment (identifiable by RG naming: `dev`, `test`, `staging`, `sandbox`) is a deletion candidate.

**Action:** Delete idle Bastion hosts in non-production environments. For production, schedule deletion during maintenance windows and restore on demand.

---

## Pattern 3: Idle Azure Load Balancers (No Backend Traffic)

**Waste type:** Idle Resource
**Services:** Azure Load Balancer
**Risk:** Base hourly charges continue even with empty backend pools — common after VM scale-down in non-prod

**What to look for:** Standard Load Balancers with empty backend address pools, especially in environments where VMs were stopped/deleted but the LB was not cleaned up.

**Detection with Resource Graph:**
```kql
resources
| where type == "microsoft.network/loadbalancers"
| extend backendPools = array_length(properties.backendAddressPools)
| extend sku = tostring(sku.name)
| project name, resourceGroup, sku, backendPools, location
| where backendPools == 0 or isnull(backendPools)
```

Then confirm actual spend on load balancers:
```
query_costs(resource_ids=resource_ids_from_inventory, days_back=30)
```

**Action:** Delete load balancers with empty backend pools and no current cost. For those with cost but empty pools, investigate whether backend VMs were scaled to zero — delete the LB if the workload is decommissioned.
