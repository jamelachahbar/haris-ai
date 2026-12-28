---
name: azure-mcp-toolkit
description: "Workflow guidance for advanced Azure Advisor/Optimization, Monitor, pricing, quota and health investigations. Load only when tool/source selection or interpretation is unclear. Not for routine cost queries, price lookups, subscription lists or a known single-tool call."
version: "1.0"
category: azure-platform
---

# Azure MCP Server Toolkit

This skill covers the Microsoft **Azure MCP Server** (`azmcp`), configured as
the built-in `azure` server through `MCP_SERVER_URL`. It is not the remote
**Azure Resource Manager MCP server** at `https://mcp.management.azure.com/`.
Azure MCP's `arm` namespace, if exposed, is also not a second connection to the
remote ARM MCP service.

## Server Boundaries

| Source | Relevant capabilities | Do not confuse with |
|---|---|---|
| Azure MCP Server (`azmcp`) | Advisor, Optimization recommendations, Pricing, Monitor/Log Analytics, quota, health and inventory namespaces | Remote ARM MCP cost queries or Haris local functions |
| Remote ARM MCP | Resource Graph/schema/resource/deployment tools; `query_costs`, `query_aks_costs`, `get_retail_prices`, price-sheet tools | Azure MCP `pricing_get`, `advisor_*`, `optimization_*` or `monitor_*` |
| Haris local tools | `query_adx_database`, anomaly computation, historical `forecast_monthly_costs`, uploaded-data analysis | Tools supplied by either MCP server |

Official references: [Azure MCP tool catalog](https://learn.microsoft.com/azure/developer/azure-mcp-server/tools/)
and [ARM MCP tools](https://learn.microsoft.com/azure/azure-resource-manager/management/azure-resource-manager-mcp-tools).
Tool availability depends on server version, configured toolsets, owner settings,
and approval policy. Use the actual discovered source/name/schema, not this
reference inventory, as proof a tool is callable. Do not assume a forecast or
budget wrapper is remote ARM MCP merely because its name resembles an ARM tool.

## When to Use This Skill

Load when a multi-step investigation needs missing tool/source-selection
guidance. A known price, quota, health, subscription or Advisor lookup uses its
dedicated tool directly. Do not preload this catalog for a keyword match or
routine cost request; `query_costs` is the default for supported live spend.

## Calling convention

Haris runs Azure MCP in `namespace` mode by default (`AZURE_MCP_MODE`). The
Advisor, Optimization, Pricing, Quota, Resource Health and Monitor areas are
each one tool (`advisor`, `optimization`, `pricing`, `quota`,
`resourcehealth`, `monitor`). The operation names below are that tool's
`command` values, and parameter names are kebab-case:

```json
{"intent": "cost recommendations by impact", "command": "advisor_recommendation_list", "parameters": {"category": "Cost"}}
```

`subscription_list`, `group_list` and `group_resource_list` stay direct tools.
Call with `learn=true` and an empty `intent` only when a command or parameter
is missing here; Advisor and Monitor return large catalogs. A wrong command
returns the valid command names. If a tool with the exact operation name is
exposed (`all` mode), call it directly.

Required parameters for common commands:

| Command | Required | Useful optional |
|---|---|---|
| `advisor_recommendation_summary` | none | `category`, `impact`, `group-by` |
| `advisor_recommendation_list` | none | `category`, `impact`, `resource-types`, `minimum-savings` |
| `advisor_metadata_get` | `recommendation-type-id` | |
| `optimization_recommendation_explain` | none | `resource-id`, `target-sku` |
| `pricing_get` | none | `sku`, `region`, `service`, `currency`, `price-type`, `include-savings-plan` |
| `quota_usage_check` | `region`, `resource-types` | |
| `quota_region_availability_list` | `resource-types` | |
| `resourcehealth_availability-status_get` | none | `resourceId`, `resource-group` |
| `monitor_workspace_log_query` | `workspace`, `table`, `query` | `hours`, `limit` |
| `monitor_metrics_query` | `resource`, `metric-namespace`, `metric-names` | `start-time`, `end-time`, `interval`, `aggregation` |

## Azure MCP Reference Inventory

### Advisor — recommendations and their catalog
| Tool | Use for |
|---|---|
| `advisor_recommendation_list` | Individual active recommendation records. Filter by category, impact, resource type, resource group, subscription, Service Health tracking ID, or free-text problem search. |
| `advisor_recommendation_summary` | Aggregate counts — by category, impact, lifecycle status, subcategory, most-common type, impacted resource type, retirement date. Use this for "what are the themes", never list-then-count yourself. |
| `advisor_metadata_list` / `advisor_metadata_get` | The recommendation-type catalog: what a `recommendationTypeId` means, its impact, subcategory, retirement dates. Use to explain a type the user names. |
| `advisor_remediation_get` | Retrieves remediation guidance for a recommendation; guidance is not execution approval. |
| `advisor_insight_list`, `advisor_recommendation_prevalidate`, `advisor_servicegroupintelligence_get` | Insight summaries, read-only recommendation prevalidation, and service-group intelligence when exposed. |

### Optimization — rightsizing with evidence
| Tool | Use for |
|---|---|
| `optimization_recommendation_list` | Top cost-saving recommendations for the subscription. |
| `optimization_recommendation_alternatives` | Alternative SKUs a resource could resize to (can exclude processor families). |
| `optimization_recommendation_explain` | Why a resource was flagged, with its utilization data. Use before presenting any resize as a recommendation. |

### Pricing
| Tool | Use for |
|---|---|
| `pricing_get` | Azure **retail/list** prices — per-SKU, per-region, consumption vs savings plan, cross-region comparison, storage tier $/GB. |

### Monitor / Log Analytics
| Tool | Use for |
|---|---|
| `monitor_workspace_list`, `monitor_table_list`, `monitor_table_type_list` | Discover workspaces and their tables before querying. |
| `monitor_workspace_log_query` | KQL against an Analytics table in a workspace. |
| `monitor_workspace_log_search` | Search a **Basic or Auxiliary** table (these do not support full KQL). |
| `monitor_resource_log_query` | Logs scoped to one resource. |
| `monitor_metrics_query`, `monitor_metrics_batchquery`, `monitor_metrics_definitions` | Platform metrics. Check definitions first to get valid metric names; batch when comparing several resources. |
| `monitor_activitylog_list` | Control-plane activity for a resource — who changed what, when. |
| `monitor_healthmodels_list` / `monitor_healthmodels_get` / `monitor_healthmodels_inspect`, `monitor_webtests_get` | Health models and availability web tests. |
| `monitor_traces_*`, `monitor_ingestion_validate` | Trace investigation and ingestion validation when exposed; these are Azure MCP Monitor tools, not billing queries. |

### Quota and capacity
| Tool | Use for |
|---|---|
| `quota_usage_check` | Current usage vs limit for a resource type in a region. |
| `quota_region_availability_list` | Which regions support a set of resource types. |

### Resource and service health
| Tool | Use for |
|---|---|
| `resourcehealth_availability-status_get` | Availability status for one resource, a resource group, or the whole subscription. |
| `resourcehealth_health-events_list` | Service health events — active incidents, planned maintenance, recent issues. |

### Inventory
| Tool | Use for |
|---|---|
| `group_list`, `group_resource_list` | Resource groups, and what is inside one. |
| `subscription_list` | Subscriptions available to the identity. |

## Routing — prefer the specialist tool

These overlap with tools Haris already has. Choose deliberately:

| Question | Use | Not |
|---|---|---|
| What am I **spending**? | Remote ARM MCP `query_costs` first; available ADX fallback | `pricing_get` — list price, not actual spend; local cost-query wrappers are not a fallback |
| What does a SKU **cost** on paper? | `pricing_get` | Cost Management |
| Advisor recommendations, themes, counts | `advisor_recommendation_summary` / `_list` | `query_resource_graph` on advisorresources — only fall back to this if the Advisor tools error |
| VM rightsizing with ISF, RI break-even, quota-for-deployment | `skaelvox_vm_*` | `optimization_recommendation_*` |
| Generic resize candidates + utilization evidence | `optimization_recommendation_explain` | — |
| Live resource config, tags, waste scans | `query_resource_graph` | `group_resource_list` (that is a flat inventory, no filtering power) |
| Cost KQL over `Costs_v1_0` | `query_adx_database` | `monitor_workspace_log_query` — different data plane entirely |

## Workflow — Advisor review

1. `advisor_recommendation_summary` for the shape: counts by category and impact.
2. `advisor_recommendation_list` filtered to the top category, ordered by impact.
3. For any cost recommendation you intend to push, `optimization_recommendation_explain` to get the utilization behind it.
4. If the user asks "what does this type mean", `advisor_metadata_get` with the `recommendationTypeId` — never guess.
5. Present prioritized, with the evidence. State the savings figure's source (Advisor's own estimate vs your calculation).

## Workflow — pre-deployment capacity check

1. `quota_region_availability_list` — is the resource type offered in the target regions?
2. `quota_usage_check` — is there headroom in that region?
3. `pricing_get` — compare list price across the candidate regions.

## Rules

- **Deployment restrictions.** Haris may expose only a configured read-only
  subset. Honor the discovered catalog and approval policy; a tool existing in
  official documentation does not make it enabled here. Never claim a write
  happened, or bypass a disabled tool by switching servers.
- **Subscription scope.** Most tools take a subscription. If the user has more
  than one and has not said which, call `subscription_list` and ask rather than
  silently picking the default.
- **Basic/Auxiliary tables** reject full KQL — use `monitor_workspace_log_search`
  for those, `monitor_workspace_log_query` for Analytics tables.
- **Metric names** must come from `monitor_metrics_definitions`. Invented metric
  names fail silently with empty series.
- Retail pricing is **not** the customer's negotiated price. Never present
  `pricing_get` output as the actual bill.
