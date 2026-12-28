---
name: finops-for-ai
description: "Azure OpenAI and AI Foundry cost analysis. Load for: Azure OpenAI spend, Foundry costs, deployment or model breakdown, token pricing, cost per 1K tokens, PTU vs PAYG break-even, model mix optimization, or conversation cost estimate."
version: "1.0"
category: finops
---

# FinOps for AI

Use deterministic cost tools for Azure OpenAI and Azure AI Foundry. Tools query
FinOps Hub ADX when configured, otherwise Azure Cost Management directly (no approval, no
prior query needed), or local FOCUS CSV/Parquet only when
`HARIS_DEMO_MODE=true`. Missing fixtures or data produce explicit errors; never
fabricate spend or silently substitute public list prices.

## Triggers and safe defaults

- Load for AI service spend, model/deployment/meter costs, token unit rates, PTU
  vs pay-as-you-go (PAYG), model-routing cost suggestions, or a conversation
  estimate. Do not use for general Azure cost optimization or model design.
- Live analysis requires `ADX_CLUSTER_URL` and `ADX_DATABASE`, and reads
  `Costs_v1_0`. Demo files are read only after demo mode is explicitly enabled.
- Preserve each tool's `provenance` (source, scope, time window, currency, and
  timestamp). Disclose errors and unavailable token/meter fields.
- Treat calculated unit prices and conversation costs as historical estimates,
  not quotes. Do not invent token quantities, prices, currencies, or model
  mappings.

## Sequence

1. For an overview, call `analyze_azure_ai_costs(days_back)` directly; do not run `query_costs`
   first. Pass `arm_cost_result` only to reuse AI cost rows already returned this turn. Report its totals
   and breakdown by deployment, model, and meter, including token categories and
   PTU charges when present.
2. For unit cost, call `calculate_ai_cost_per_1k_tokens(days_back, model)`.
   Rates require observed non-PTU token quantity and cost; do not fill missing
   rates from external pricing.
3. For commitment comparison, call `analyze_ptu_payg_break_even(days_back)`
   only when both PTU charges and PAYG token-meter rates are available. State
   linear 30-day normalization and disclose that capacity and model fit are not
   evaluated. This is not a purchase recommendation.
4. For model mix, call `suggest_ai_model_mix_optimization(days_back)`. It
   re-prices your actual token mix on every Foundry list price for the same
   deployment type and returns the top alternatives per model. Use `providers`
   to restrict families and `min_price_ratio=0` only when the user asks for
   much smaller models. Label every result as a **suggestion** at list price;
   unit cost does not establish quality, latency, safety, or workload
   compatibility.
5. For a conversation, call `estimate_ai_conversation_cost(model,
   input_tokens, output_tokens, cached_input_tokens, days_back)` using user
   supplied counts. State when cached tokens use normal-input rate fallback.

Use the smallest useful window (default 30 days; maximum 365). If the requested
source is unconfigured or has no matching rows, state the exact missing source
