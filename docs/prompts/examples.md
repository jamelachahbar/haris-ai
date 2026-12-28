# Prompt Examples

Use these as starting points in live mode with configured data sources and
appropriate permissions. Specify the subscription/resource group, date range,
currency, and cost basis when they matter. Local demo mode supports only its
documented synthetic-data categories.

## Understand Spend

- "What are my top five cost drivers over the last 30 days? Include the date range and currency."
- "Break down last month's cost by service and resource group."
- "Compare the last 30 complete days with the previous 30. Explain missing data and scope differences."
- "Summarize month-to-date spend for resource group rg-example. Separate actual spend from forecasts."

## Investigate Changes

- "Show daily costs for the last 60 days and highlight unusual changes."
- "Which services contributed most to the increase last week?"
- "Investigate this cost spike. Distinguish observed correlation from a confirmed cause."
- "Identify persistent low-value spend and explain what additional evidence is needed."

## Review Optimization Options

- "List VM rightsizing candidates using available performance metrics. Flag missing CPU or memory evidence."
- "Find unattached managed disks. Show ownership and dependency checks needed before considering deletion."
- "Review reservation and savings-plan coverage before recommending a commitment."
- "Compare optimization options without making any resource changes."

## Communicate Results

- "Create a bar chart of the top ten services by cost, with a short summary."
- "Prepare a FinOps summary with scope, evidence dates, limitations, and next investigation steps."
- "Export the supporting results if export is available. Do not include credentials or sensitive data."

Prompts do not grant permissions, authorize execution, or enable experimental
features. Review recommendations before acting; estimated savings are not
guaranteed outcomes.

## Charts and Anomalies

| Goal | Prompt |
| --- | --- |
| Trend | "Plot daily cost for the last 30 complete days. Label currency and missing observations." |
| Compare periods | "Compare two complete months by service, using the same scope and cost basis." |
| Spot unusual days | "Show a calendar heatmap of my daily spend for the last 90 days with anomaly days outlined; hovering a day shows its cost and top service." |
| Find a change | "Check for a sustained level shift in daily spend, allowing for weekday seasonality." |
| Explain a spike | "Rank the services contributing to this spike. Check changes around that date without assuming causation." |

Charts need suitable data and a configured visualization tool; see
[AntV setup](../integrations/antv-charts.md). Missing billing observations are not
zero spend, and an anomaly is a signal to investigate, not proof of waste.

## VM and Resource Reviews

| Goal | Prompt |
| --- | --- |
| Resize a VM | "Compare smaller sizes in the same VM family. Check CPU, memory, disk/network limits, and restart requirements. Do not make changes." |
| Modernize | "Compare newer VM generations and AMD or ARM options. Identify compatibility tests and regional availability checks." |
| Find unused resources | "Review empty load balancers, unused public IPs, and unattached disks. Include ownership and dependency checks; do not delete anything." |
| Review commitments | "Assess rightsizing alongside reservations and savings plans. Separate cash reduction from released or unused commitment capacity." |

Cost alone cannot establish utilization or application compatibility. Use a
representative metrics window, check quota and target availability, and review
licensing and commitments before estimating savings. See
[savings measurement](../operations/savings-measurement.md) for interpreting results.
