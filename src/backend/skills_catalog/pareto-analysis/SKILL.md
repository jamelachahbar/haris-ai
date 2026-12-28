---
name: pareto-analysis
description: "Explicit Pareto/80-20 cumulative-contribution analysis and dual-axis charts. Load only when cumulative percentages or Pareto methodology need guidance. Not for routine top-N services, cost rankings or ordinary breakdown charts."
version: "1.0"
category: finops
---

# Azure Cost Pareto Analysis

## When to Use This Skill

Load this skill when the user mentions:
- Pareto / pareto chart / pareto analysis
- 80/20 rule applied to Azure costs
- Explicit cumulative-contribution distribution as a dual-axis chart

Do not load for "top 5 costly services" or a normal breakdown chart. Those use
`query_costs` directly, followed by sorting and the requested chart if needed.

## Workflow (5 Steps)

### Step 1: Reuse Cost Data

Reuse a suitable service breakdown already obtained in this turn. No KQL
reference, ADX query, or additional skill is a prerequisite.

### Step 2: Query Costs Only If Needed

Call `query_costs(days_back=30, granularity='None', group_by=['ServiceName'])`
for the default last-30-day window. For an explicitly requested month-to-date
window, use the actual exposed tool's supported date/period parameters; if only
`days_back` is available, derive the day count from the current date and label
the actual returned window accurately. Never label a rolling 30-day result MTD.

Use ADX only when required columns/history are unsupported or Cost Management
is technically unavailable and an independent authorized ADX source exists.
Preserve scope, period, metric and currency; disclose any mismatch. Fetch
`get_kql_reference` only if a required ADX pattern is unknown. A human rejection
stops that action; it is not permission to try a different data source.

### Step 3: Compute Cumulative Percentages

In the response (not via a tool call — compute this from the query result):
1. Sum all service costs to get the total
2. For each service (sorted by cost descending), compute `% of Total` and running `Cumulative %`
3. Include services until Cumulative % crosses ~80%
4. The remaining services can be shown as "Other" or truncated

### Step 4: Generate Dual-Axis Pareto Chart

```
antvis_chart_generate_dual_axes_chart(
    data=<service_cost_data_with_cumulative_pct>,
    title="Azure Cost Pareto (Month-to-Date)",
    x_field="ServiceName",
    bar_field="Cost",
    bar_label="Cost (USD)",
    line_field="CumulativePct",
    line_label="Cumulative % (0–100%)"
)
```

Chart specs:
- Sort services by cost descending (most expensive left)
- Bars = Cost in USD
- Line = Cumulative % (0–100%)
- Color: red/orange for bars above 80% threshold, neutral below

### Step 5: Present Analysis

Follow the Pareto response format:
1. One-line summary: "Top N services account for ~X% of total spend"
2. Data table (see Golden Example below)
3. Chart (auto-rendered inline — do not output URLs)
4. ONE follow-up sentence max

## Golden Example Output

```
Azure Month-to-Date: top 4 services account for ~82% of total spend.

| Service | Cost (USD) | % of Total | Cumulative % |
|---|---:|---:|---:|
| Virtual Machines | $4,210.50 | 38.2% | 38.2% |
| Azure Kubernetes Service | $2,890.30 | 26.2% | 64.4% |
| SQL Database | $1,150.00 | 10.4% | 74.8% |
| Storage | $820.40 | 7.4% | 82.3% |

Virtual Machines and AKS together drive 64% of your spend — rightsizing VMs and reviewing AKS node pool auto-scaling are the highest-leverage optimisation moves.
```

## Rules

- ONE follow-up sentence after the chart — no multi-item action menus
- Do NOT output chart URLs — the UI renders charts automatically
- Always sort services by cost descending for correct Pareto shape
- The 80% threshold is a guideline — include N services that cross it, even if it's 2 or 10

## When AntVis Chart Tools Are Unavailable

If `generate_dual_axes_chart` fails or is not available:
1. Present the Pareto data as a Markdown table with these columns: Service | Cost (USD) | % of Total | Cumulative %
2. Mark the 80% threshold in the table
3. The analysis is the same — the chart is a visual enhancement, not the core deliverable
