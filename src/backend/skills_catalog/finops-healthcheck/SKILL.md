---
name: finops-healthcheck
description: "Subscription FinOps healthcheck: KPI scorecard, budget variance, spend concentration and tag coverage in one pass with at most one cost-query approval. Load for 'FinOps health', 'healthcheck', 'cost health review' or 'how healthy is my cloud spend'. Not for single KPIs, uploaded FOCUS files or management-group rollups."
version: "1.0"
category: finops
---

# FinOps Healthcheck

A repeatable health review of the configured subscription: rate optimization,
budget risk, spend concentration and allocation hygiene, ending with at most
three prioritized actions.

## Scope

Use the configured default scope. Do not call `subscription_list`,
`list_subscriptions`, `group_list` or `list_mcp_tools` first. Narrow to a
subscription or resource group only when the user names one.

## Tool sequence

Run these and nothing else unless the user asks for more:

| Step | Tool | Approval | Gives |
|---|---|---|---|
| 1 | `analyze_live_cost_kpis(days_back=30)` | no | Commitment Coverage (pricing-model split), Daily Burn Rate, Amortized − Invoiced |
| 2 | `calculate_budget_variance` | no | Budget vs actual and forecast risk |
| 3 | `query_costs` grouped by `ServiceName`, `granularity="None"`, last 30 days | one | Top services and concentration share |
| 4 | `query_resource_graph` | no | Tag coverage for `owner`, `costCenter`, `environment` |

Do not call `check_spend_by_pricing_model`; step 1 already provides the
pricing-model split. Do not pass a cost result into step 1; it reads Cost
Management itself.

Step 4 query (adapt the tag names only):

```kusto
Resources
| summarize total=count(),
    owner=countif(isnotempty(tostring(tags.owner)) or isnotempty(tostring(tags.Owner))),
    costCenter=countif(isnotempty(tostring(tags.costCenter)) or isnotempty(tostring(tags.CostCenter))),
    environment=countif(isnotempty(tostring(tags.environment)) or isnotempty(tostring(tags.Environment)))
```

## Interpretation

| Area | Green | Yellow | Red |
|---|---|---|---|
| Commitment coverage | ≥ 70% | 30–70% | < 30% |
| Budget variance | under budget, forecast under | forecast within 10% over | actual or forecast > 10% over |
| Top-5 service share | < 60% | 60–80% | > 80% |
| Required-tag coverage | ≥ 90% | 70–90% | < 70% |

Tag coverage counts resources, not cost, and some resource types cannot be
tagged; say so when it is red. Effective Savings Rate and Untagged Cost % need
FinOps Hub / ADX (`ListCost`, cost-row tags); name them as unavailable rather
than showing empty cards.

## Output

1. One-line verdict (healthy / needs attention / at risk) with the main reason.
2. A `kpi-strip` block with only computable KPIs, each with `status`, `detail`,
   `formula` and `thresholds`, plus budget, concentration and tag-coverage cards.
3. At most three actions, ordered by impact: commitments if coverage is red and
   usage is steady, rightsizing if compute dominates, tag policy if coverage is
   red, budget or anomaly review if forecast exceeds budget.

## Failure handling

If a step fails or is declined, keep the other results, mark that area
`[blocked]` with the reason, and do not retry a declined approval.
