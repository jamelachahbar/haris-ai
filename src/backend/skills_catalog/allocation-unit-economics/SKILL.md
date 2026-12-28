---
name: allocation-unit-economics
description: "Cloud cost allocation, showback, virtual tags, shared-cost splitting, and cost per business unit. Load for allocation rules, team/product showback, shared platform costs, or unit economics."
version: "1.0"
category: finops
---

# Cost Allocation and Unit Economics

Use allocation tools for deterministic cost attribution. Outputs include
provenance; preserve its source, scope, window, currency, and as-of timestamp.

## Allocation workflow

1. For local demonstration data, use `allocate_costs(source="demo")`. This
   requires demo mode and an available local FOCUS dataset.
2. For current Azure spend, use `allocate_costs(source="live", days_back=30)`.
   This uses Azure Cost Management's per-resource breakdown. If the configured
   helper cannot return resource-level costs, report its explicit limitation;
   do not substitute aggregate totals or claim an ADX allocation. The existing
   ADX KPI path returns aggregates only.
3. Review `allocations[]`, `total_cost`, `cost_metric`, and `unallocated_cost`.
   Unmatched rows deliberately remain `Unallocated`; do not infer an owner.
4. Allocation rules load from `src/backend/config/allocation_rules.yaml` by
   default. Rules are evaluated in YAML order; first match wins. Each rule
   needs one or more case-insensitive Python regex fields:
   `resource_regex`, `resource_group_regex`, or `subscription_regex`. A rule
   assigns `team` and/or `product`. ARM resource IDs also supply resource-group
   and subscription values when row columns omit them.
5. Shared rules set `shared: true` and list `recipients`. Use
   `shared_split_method="evenly"` for equal shares or
   `shared_split_method="proportionally"` with a non-negative `weight` on
   every recipient. Allocation is deterministic and rounded to cents.

Example rule structure (replace values with an organization-approved mapping):

```yaml
shared_split_method: proportionally
rules:
  - resource_group_regex: "^rg-shared-platform$"
    shared: true
    recipients:
      - {team: commerce, product: storefront, weight: 3}
      - {team: analytics, product: insights, weight: 1}
  - resource_regex: "/virtualMachines/.*-commerce$"
    team: commerce
    product: storefront
```

## Unit cost workflow

Use `calculate_unit_costs(metrics_csv_path, metric_dimension, metric_column,
source=...)` only when the user has supplied a business-metrics CSV available
to the backend. Pass its exact backend-visible path, choose `team` or `product`
as the dimension, and name the numeric CSV column explicitly (for example,
`orders`). The CSV must also have a matching `team` or `product` column. The
tool sums repeated metric rows by that key and computes allocated cost divided
by the supplied quantity. A missing key produces a null unit cost; missing,
unreadable, malformed, or non-numeric inputs are errors. Never invent,
estimate, or derive business activity metrics from cloud cost data.

## Reporting

State the selected cost source/metric and its provenance. Call out any
unallocated spend and unmatched business-metric keys. Explain shared split
method when applicable. Do not present unit costs as business KPIs unless the
CSV's metric definition and time window are confirmed comparable to cost data.
