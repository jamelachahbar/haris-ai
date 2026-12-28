---
name: azure-cost-optimization
description: "Comprehensive multi-source optimization investigation combining spend, utilization, waste and commitment evidence. Load only for multi-step optimization guidance. Not for routine totals, top-N, breakdowns, trends or forecast calls."
version: 1.1.0
category: finops
---

# Azure Cost Optimization Skill

Load only for comprehensive optimization or a multi-step waste/right-sizing review.

## Data Routing

1. Remote ARM MCP `query_costs` first for spend and grouped totals.
2. ADX only for an unavailable/unsupported FOCUS formula, historical column or scope.
   Fetch `get_kql_reference` only for unknown schema/formulas.
3. Never use a local cost API fallback after ARM/ADX throttling or rejection. A human rejection is not a technical failure: do not retry or route around it.
4. Preserve scope, period, currency and cost basis.

## Workflow

1. Baseline and drivers: `query_costs(days_back=30, group_by=['ServiceName','ResourceGroupName'])`.
2. Filtered resource spend: use ARM-supported resource IDs or filters.
3. Utilization and waste: `query_resource_graph`, then Azure MCP Advisor tools.
4. Anomaly review: reuse dated rows or ARM MCP Daily costs and call the anomaly detector.
5. Rightsizing: `skaelvox_vm_*` with utilization evidence and ISF pre-check.
6. Commitments: `include_amortized=True` only when needed; distinguish cash savings
   from unused commitment capacity.
7. Export: use `generate_azure_resource_csv` or
   `generate_advisor_recommendations_json` only when requested.

## Evidence Principle

Use three evidence layers:

- ACTUAL: baseline cost from live tools.
- UTILIZATION: CPU, memory, idle state, unattached state or Advisor evidence.
- ESTIMATED: monthly/annual savings with a visible formula.

Never recommend action without utilization or scope evidence. Keep recommendations
separate from approved execution.

## Priorities

- Idle resources: shutdown or lifecycle policy first.
- Rightsizing: compare compatible SKU, utilization, restart and quota constraints.
- Commitments: only steady-state load and measured utilization justify purchase.
- Storage/data: verify retention, access and backup evidence before deletion.
- Unattached resources: verify ownership and dependency first.

## Response Contract

Lead with actual spend and estimated savings. Present resource, current cost,
evidence, action and estimated savings/month. Add at most three bullets. Report
blocked sources and never hide partial coverage.
