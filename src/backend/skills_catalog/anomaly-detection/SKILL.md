---
name: anomaly-detection
description: "Multi-step cost anomaly investigation: detector selection, driver attribution, baseline interpretation, and resource-change correlation. Not for routine cost rankings, budget reads, or a known daily-series-plus-detector recipe."
version: 1.2.0
category: finops
---

# Anomaly Detection Skill

Load only for investigation needing method, driver, correlation or report guidance.
A known daily-series-plus-detector request needs no skill.

## Fast Workflow

1. Reuse daily rows already obtained. Otherwise call ARM MCP `query_costs` with
   `granularity="Daily"` and the requested complete-day window. ADX is fallback only.
2. Pass the successful result to
   `robust_analyze_timeseries_anomalies(adx_output=arm_result, method="ensemble", generate_chart=True)`.
3. Honor an explicit method; otherwise use `ensemble`.
4. Use `rank_anomaly_drivers` for per-resource/service/subscription attribution
   only when `cost_impact_summary.available` is true.
5. Use `correlate_changes_with_anomalies` only after rank output identifies resource IDs.

## Source Rules

- Never call a local live Cost Management fallback after ARM/ADX throttling.
- Never analyze an error or total-only result.
- Preserve scope, currency, cost basis and complete-day window.
- Exclude today's partial day.
- ADX needs read-only query approval and is not a default path.
- A human rejection is not a technical failure.

## Method Selection

- Default: `ensemble`; fewer than 14 points: `level_shift`.
- Clear spike: `hybrid`; noisy series: `isolation_forest`.
- Seasonal pattern: `seasonal`; persistent leak: `persist`; volatility: `volatility`.

The wrapper returns `detection_confidence` and cost impact for every method.

## Chart and Response

- The anomaly tool emits the annotated chart inline.
- Do not call a separate chart tool for the same data.
- Lead with anomaly count and confidence.
- Add findings and correlated changes only when tool output supports them.
- Do not claim causation from correlation.

## Failure Handling

Report source, scope, window and why data is unavailable or partial. Missing
driver history means unranked, not no resource impact.
