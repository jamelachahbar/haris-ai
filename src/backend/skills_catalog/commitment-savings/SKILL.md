---
name: commitment-savings
description: Analyze commitment discount coverage, utilization, recommend-only options, and Azure Hybrid Benefit candidates from FOCUS cost data.
category: cost-optimization
tags:
  - reservations
  - savings-plans
  - commitment-coverage
  - utilization
  - azure-hybrid-benefit
---

# Commitment savings analysis

Use when asked about existing reservation or savings-plan coverage/utilization, possible future commitments, or Windows VM Azure Hybrid Benefit opportunities. Do not use to buy, modify, exchange, or cancel commitments.

## Workflow

1. Call `analyze_commitment_savings` for the requested period (default 90 days; maximum 365).
2. Report the returned `provenance` and `data_status`. Treat `no_data` as unknown—not as zero spend or proof that no commitments exist. Disclose live-source failures and any mixed-currency limitation.
3. Explain coverage (commitment-discounted usage cost / usage cost) separately from utilization (used / used-plus-unused commitment cost when FOCUS status fields exist). If utilization is unavailable, say the export lacks the required inventory/status evidence; never infer it from coverage.
4. In demo mode, present derived 1-year and 3-year options only as estimates for human review. Their break-even uses observed savings and historical commitment `BilledCost` as a purchase-cost proxy; without that price evidence, break-even is unavailable. In live mode, review `purchase_recommendations` from the Azure Consumption Reservation Recommendations API and the Cost Management `benefit_recommendations` response. The Consumption response does not include reservation purchase price, so do not invent break-even months; verify current prices and eligibility before any decision.
5. Review Azure Hybrid Benefit candidate Windows VM costs separately. FOCUS candidate identification is not proof of license eligibility; ask the customer to validate entitlements and eligible SKUs. Do not claim savings where the result has no savings estimate.

## Safe response

Summarize observed coverage and utilization, then list at most the available recommend-only options and Hybrid Benefit candidates. State data gaps. This tool is read-only and does not purchase or change anything; purchases require a separate explicit customer decision and authorized Azure workflow.

Example: “The snapshot shows 42% commitment coverage. Utilization is unavailable because commitment status rows were absent. The 1-year option is a modeled review estimate (not a quote); verify it in Azure before considering a purchase.”
