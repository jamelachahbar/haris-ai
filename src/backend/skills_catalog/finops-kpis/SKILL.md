---
name: finops-kpis
description: "FinOps KPI analysis for live Azure spend or explicitly uploaded FOCUS cost data. Load for live ARM/ADX KPIs, ESR, commitment coverage, uploaded cost scorecards, cost efficiency, FinOps health and KPI dashboards. Do not substitute uploaded FOCUS for live Azure spend."
version: "1.0"
category: finops
---

# FinOps KPI Analysis (FOCUS)

Analyze the FinOps health of either live Azure cost data or an explicitly uploaded FOCUS cost dataset using
FinOps-Foundation-aligned KPIs. Numbers come from the `analyze_cost_kpis`
tool (deterministic, computed once in the backend) — your job is to
**interpret and prioritize**, not to recompute.

## When to Use This Skill

Load when the user asks about cost KPIs, FinOps health/scorecard, savings
rate, commitment coverage, tagging/allocation quality, or "how good is my
cloud cost management".

## Pick the right data source FIRST

Two KPI tools, same calculator — choose by what the user means:

- **Live Azure spend** ("my FinOps KPIs", "how healthy is my cloud spend",
  "cost scorecard for last 30 days") → **`analyze_live_cost_kpis(days_back)`**.
  This is the default for real, current spend. Call it directly: without ADX it
  reads amortized and actual Cost Management data by pricing model itself (no
  approval), which fills Commitment Coverage, Daily Burn Rate and
  Amortized − Invoiced. Effective Savings Rate and Untagged Cost % need FinOps
  Hub / ADX (`ListCost`, tags). Show only `computable` KPIs as cards.
- **An uploaded FOCUS file** ("KPIs for my upload", "the file I uploaded",
  "this dataset") → `list_cost_datasets()` then **`analyze_cost_kpis(dataset_id)`**.

Do not substitute uploaded FOCUS data when live source is unavailable. If `analyze_live_cost_kpis` reports that the live source is unavailable and the user
has not asked about a file, keep the live request blocked and state what live source is missing.

## Workflow

1. **Choose the source** (above).
2. **Compute KPIs** — call the matching tool. Both return:
   - `kpis[]` — each with `value`, `display`, `status` (green/yellow/red/info/na), `formula`, `category`, `reference`, `thresholds`, `detail`.
   - `needs_more_data[]` — well-known KPIs you CANNOT compute from FOCUS alone.
3. **Present** — lead with status, then the number, grouped by FinOps domain. Use a compact table. Quote the exact `display` values; never invent or recompute.
4. **Prioritize** — call out the red/yellow KPIs and the single highest-leverage fix.
5. **Be honest about gaps** — briefly note what's in `needs_more_data` and what data would unlock it.

## Core KPIs (computable from FOCUS)

| KPI | Formula | Healthy |
|---|---|---|
| **Effective Savings Rate** | 1 − (Σ EffectiveCost / Σ ListCost) | 🟢 ≥20% · 🟡 5–20% · 🔴 <5% |
| **Commitment Coverage** | Σ committed EffectiveCost / Σ EffectiveCost | 🟢 ≥70% · 🟡 30–70% · 🔴 <30% |
| **Untagged Cost %** | Σ untagged EffectiveCost / Σ EffectiveCost | 🟢 ≤5% · 🟡 5–20% · 🔴 >20% |
| **Amortized − Invoiced** | Σ EffectiveCost − Σ BilledCost | informational |
| **Daily Burn Rate** | Σ EffectiveCost / day count | informational |
| **Credits & Refunds** | Σ EffectiveCost where ChargeCategory ∈ (Credit, Refund) | informational |

## Interpretation guidance

- **Low ESR + low commitment coverage** → the #1 lever is reservations / savings plans on steady-state workloads. Say so explicitly.
- **High untagged %** → allocation/chargeback is unreliable; recommend a tagging push before unit-economics work.
- **ESR healthy but coverage low** → savings are coming from negotiated rates, not commitments — still room to commit.
- Always tie a recommendation to the specific red/yellow KPI driving it.

## KPIs that need MORE data (state honestly, don't fake)

- **Budget vs Actual Variance** — needs budget figures (not in cost data).
- **Tagging Policy Compliance** — needs the org's required-tag policy.
- **Unit Cost (per transaction/user)** — needs business usage telemetry (the denominator); ask the user to supply it.
- **Commitment Utilization** — needs commitment inventory (used vs purchased), not just charges.

## Response format

1. One-line headline: overall posture (e.g. "Cost posture: needs attention — savings rate is near zero").
2. **Render the scorecard inline** — emit the tool's KPI array as a generative-UI block on its own line:
   `<!--ui:kpi-strip-->{"title":"FinOps KPIs","kpis":[ ...exact kpis array from the tool... ]}<!--/ui-->`
   The frontend renders the same 🟢🟡🔴 status cards used in the Cost panel. (If for any reason you can't emit the block, fall back to a markdown KPI table with status emoji.)
3. Top 1–2 prioritized actions, each tied to a KPI (as normal text above/below the block).
4. One line on what's not measurable yet and why.

Keep it tight and decision-oriented. Cite a `reference` URL only if the user asks how a KPI is defined.

## References

- Microsoft FinOps toolkit KPI catalog: https://github.com/microsoft/finops-toolkit/blob/dev/src/queries/KPI.md
- FinOps Foundation KPIs: https://www.finops.org/kpi/
- FOCUS spec: https://focus.finops.org/
