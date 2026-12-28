---
name: forecasting-budgets
description: "Guidance for complex forecast interpretation, confidence limitations, or ambiguous budget analysis. Not for routine native forecast, historical monthly forecast or known budget-variance calls; use those dedicated tools directly."
version: "1.0.0"
category: finops
---

# Forecasting and Budgets

Use for spend projections or a comparison against a configured monthly budget. These tools calculate from local demo cost rows or live Azure Cost Management actuals; they do not invent missing costs or budgets.

Load only when interpretation/workflow guidance is missing. A routine forecast
call needs no skill, ADX query, KQL reference, or separate cost-history prefetch;
the forecast tool fetches its own history. Do not call both forecast tools for
the same projection. On technical failure, disclose the cause; an alternative
method changes the forecast semantics and must be labeled. Never use a fallback
to bypass a human rejection.

## Workflow

1. Choose source: when demo mode is enabled, tools read `src/backend/demo/data/*.csv|*.parquet`; otherwise they query Azure Cost Management daily actuals. Report source, scope, window, currency, and `as_of` from `provenance`.
2. Use `forecast_costs(days_forward)` only for Azure Cost Management's native actual-plus-forecast projection through a date. For a projection derived from historical daily costs, call `forecast_monthly_costs(months_ahead, history_months)` once; it returns monthly point estimates and approximate confidence bounds. `months_ahead` is 1-12 and includes the current month.
3. Do not call `forecast_confidence_bands` after `forecast_monthly_costs`; that would repeat the same cost-history query. Use it only when the user asks for bounds alone and does not want forecast totals. The historical method blends same-calendar-month daily rates (or the latest month when absent) with a least-squares trend; its approximate band uses trend residuals and requires at least two completed months. It is not a calibrated Holt-Winters model.
4. For budget variance, call `calculate_budget_variance` with monthly `budget_amount`, or use `HARIS_DEMO_MONTHLY_BUDGET` / one consistent budget value in demo rows. In live mode, an omitted amount resolves a unique monthly Azure Budget; specify `budget_name` if more than one applies. Describe the signed variance (actual minus budget) and remaining budget.
5. Quote returned values; distinguish current-month actual-to-date from projected month-end spend. State source limitations, and offer a data/configuration remedy for errors.

## Inputs

- Forecasts: optional Azure `scope`; `history_months` (1-12, default 6); `cost_field` (`EffectiveCost` by default, or `BilledCost`); `months_ahead` (1-12, forecast series only).
- Budget variance: `budget_amount` (monthly, non-negative); optional `scope` and `cost_field`. Live mode requires an explicit amount.
- Cost rows need dated `ChargePeriodStart`, `UsageDate`, `BillingPeriodStart`, or `BillingPeriod`, plus a supported cost column. Currency is read from `BillingCurrency`/`Currency`; if absent or mixed, provenance reports `unknown`.

## Output

Forecast tools return monthly totals, observed current-month spend, approximate lower/upper bounds (or null when insufficient history), provenance, and limitations. Budget variance returns monthly budget, actual-to-date, signed/percent variance, remaining amount, status, and provenance.

## Failures and limitations

- Demo mode with no local CSV/Parquet returns an actionable message to add data under `src/backend/demo/data/`.
- Forecast fails clearly when dated costs or a completed historical month are missing. One completed month allows a point forecast but not a confidence band.
- Missing or ambiguous budget configuration is an error; never infer a budget from spend. Live mode depends on Azure Cost Management credentials and read access to Azure Budgets.
- Forecast does not model known future changes or provide formal statistical calibration.

## Examples

- "Forecast next three monthly totals from historical spend, including the range" → one call to `forecast_monthly_costs(months_ahead=3, history_months=6)`.
- "Give me confidence bounds for the next three months without the point estimates" → `forecast_confidence_bands(months_ahead=3)`; disclose unavailable bands if fewer than two completed months exist.
- "Am I over my $5,000 monthly budget?" → `calculate_budget_variance(budget_amount=5000)`.

Budget creation and updates are not callable: no supported approval path exists. Use Azure Portal with authorized approval; read-only budget tools remain available.
