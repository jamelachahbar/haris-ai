# Haris Preflight: IaC Cost Review (reference)

> **Preview:** Preflight cost reviews and scans are in preview. Estimates can
> be incomplete; review the evidence and unknowns before making decisions.

> New to Preflight? Start with [Preflight: start here](preflight-getting-started.md). This page is the detailed reference.

Haris Preflight prices every pull request that changes `infra/` and posts one
comment that answers: *what will this PR do to the monthly bill, how sure are
we, and is that within policy?* It replaces the earlier IaC cost check script,
which could not price Container Apps, AVM modules or diffs (removed).

## What a reviewer sees

- **Headline**: the monthly change against the target branch (baseline →
  this PR) for the environment with the largest change.
- **Verdict**: a GitHub alert (within policy, needs review, or over budget)
  driven by `infra/cost-policy.yml`. Needs-review PRs get the `cost-review`
  label.
- **Tiles**: baseline, this PR, likely range, coverage (priced of billable)
  and budget use.
- **Haris summary**: a deterministic, grounded sentence or two.
- **What this PR changes**: a `diff` block of the added, changed and removed
  billable resources. Red lines are the target branch and green lines are the
  PR, each with its monthly amount and change. Set `report.changes: table` in
  `cost-policy.yml` for one table row per resource instead.
- **Recommendations**: savings with trade-offs. Savings are alternatives and
  are not additive.
- Collapsed sections: environments, not priced, full breakdown, free
  resources and assumptions.

Elsewhere on the PR, each piece of information appears in one place:

| Where | What |
| --- | --- |
| PR comment | Verdict, the cost diff block and recommendations |
| `Haris Preflight` check (merge box, Checks tab) | Neutral while a PR needs review in `warn` mode; failing in `block` mode until `cost-approved` is added; green when within policy |
| Annotations on `main.bicep` | The monthly change of each changed resource, on the line the PR changed. Annotations notify nobody |
| One batched review | Only one-click suggested changes, and only on lines the PR changed |
| Job summary | Pricing evidence: every amount as meter × quantity × unit price, plus a diff per environment when environments differ |

## Principles

1. **Every number shows where it came from.** Each line has a basis:
   `exact` (fixed SKU or capacity × a unique retail meter), `assumed` (usage
   from `cost-policy.yml`), `observed` (usage measured from your telemetry,
   Tier 2), `unknown` (not priced) or `free` (no direct charge).
2. **Unknown is never zero.** Ambiguous or missing meters fail closed. Unknown
   items are listed and excluded from totals; a changed resource that cannot
   be priced puts the PR in review.
3. **Deterministic numbers, grounded words.** The engine is plain Python with
   no model calls. When Haris explains a report, `preflight.narrate.validate`
   rejects any money amount that is not in the report.
4. **Read-only.** Preflight never changes infrastructure. Suggestions are
   accepted by a person.

## How it works

`resolve → price → diff → policy → recommend → render`

- **Resolve** (`preflight/resolve.py`, `preflight/arm_eval.py`): compiles
  `main.bicep` with `az bicep build` and evaluates the ARM output offline:
  parameters files (azd `${VAR=default}` placeholders use their default),
  variables, user functions, conditions, copy loops and nested AVM
  deployments in inner or outer scope. Values only known at deployment time,
  such as `reference()`, stay unknown. Terraform `terraform show -json` plans
  are also accepted.
- **Price** (`preflight/pricers.py`): one pricer per resource type against
  the Azure Retail Prices API in the policy currency. Supported: Container
  Apps and Jobs, Container Registry (and replicas), Log Analytics,
  Application Insights, Key Vault, AI Services and Foundry deployments (tokens
  and PTU), Cosmos DB throughput, Virtual Machines, App Service plans and
  Storage capacity. Role assignments, identities, locks, diagnostic settings
  and similar types are free and hidden.
- **Diff**: the target branch is priced the same way; resources are matched
  by their deployment path.
- **Policy** (`preflight/engine.py`): review thresholds on the monthly change
  (absolute and percent) and budgets on the total, per environment.

## Budgets

A subscription budget can't be compared with the template's own total, because
the subscription runs more than this template. Preflight therefore checks
*forecast spend + this PR's monthly change* against the budget's own alert
thresholds:

```yaml
budget:
  name: HarisDemoBudget
  scope: subscription
  amount: 3750
  currency: USD                # must match `currency`, otherwise it's not compared
  forecast_monthly: 1800       # example; use your own Azure forecast
  as_of: 2026-01-15
  review_at_percent: 80        # needs review from here (first actual alert)
  over_at_percent: 100         # over budget from here (forecast alert)
  environments: [prod]         # environments that deploy into this scope
```

The forecast is a snapshot until Tier 2 reads it from Azure on every run.

## Configure `infra/cost-policy.yml`

```yaml
environments:
  prod:
    parameters: infra/environments/main.parameters.prod.json
    review_threshold_monthly: 100
    budget_monthly: 1200
review:
  mode: warn          # or block: failing status until the cost-approved label
usage:
  logAnalytics: {ingestion_gb_per_day: 1}
  aiFoundry: {input_tokens_per_day: 2000000, output_tokens_per_day: 200000}
  speechService: {monthly: 20, note: voice mode}
```

Usage keys match a module name (`logAnalytics`), deployment name
(`logAnalyticsDeployment`), resource name, or `type:<arm type>`. Fields:
`ingestion_gb_per_day`, `operations_per_month`, `input_tokens_per_day`,
`output_tokens_per_day`, `active_ratio` (Container Apps), `runs_per_month` and
`duration_minutes` (jobs), `capacity_gb` (storage), and `monthly` for an
owner-provided estimate.

## Run it locally

```powershell
cd src/backend
python -m haris_preflight --head ../.. --base <checkout-of-main> --out-dir preflight-out
python -m haris_preflight scan --root ../.. --policy infra/cost-policy.yml   # what main already deploys
python -m haris_preflight --self-check   # live check that every meter still matches
```

Haris vendors one release of [haris-preflight](https://github.com/jamelachahbar/haris-preflight)
in `src/backend/haris_preflight` (the tag is in its `VERSION` file) for chat and the MCP server.
Update it with `python scripts/sync_preflight.py <tag>`. The workflows use the Action
(`jamelachahbar/haris-preflight@v1`), not this copy. The Action is not public yet, so the workflows
in this repository are off until the `PREFLIGHT_WORKFLOWS` repository variable is `on`.

`--prices-fixture` runs offline with test prices; `--offline` skips prices.
Outputs: `comment.md`, `summary.md`, `report.json` (schema `preflight/v1`),
`check.json` (check run with annotations) and `review.json` (batched
suggestions, or `null`).

## Ask Haris

The standalone [`haris_preflight.mcp_server`](../../src/backend/haris_preflight/mcp_server.py)
exposes `estimate_iac_change` for local checkouts, `review_pull_request` for the
report embedded in a PR's Preflight comment, and `check_grounding` for checking
narrative amounts against a report. Offline estimates do not have live prices;
unknown items are not zero.

The repository-root [`.mcp.json`](../../.mcp.json) configures the Copilot harness;
[`.vscode/mcp.json`](../../.vscode/mcp.json) is editor-managed. On Windows, set up
the backend virtual environment (see [local development](../development/local-development.md))
and run `gh auth login` before starting the server. The launcher prepends
`%USERPROFILE%\.azure\bin` to PATH, so Azure-managed Bicep is tried first when
present. You may need a fresh Copilot chat, to start or enable `haris-preflight`,
and to approve its tool calls.

Separately, the Haris agent and FinOps MCP expose `review_iac_change`: pass a PR
URL or the `report.json` contents. For private repositories, set
`HARIS_GITHUB_TOKEN`. Answers should use only amounts from the report.

## Limitations and next steps

- Tier 1 uses public pay-as-you-go list prices; negotiated rates,
  reservations, savings plans and free grants are not applied.
- Container Apps with min replicas are priced at the active rate as an upper
  bound; scale-out and requests are usage-based.
- Tier 2 (planned): a read-only OIDC identity for ARM What-If, real current
  spend as the baseline, observed usage (`--observed`) from Log Analytics and
  Cost Management, budgets from Azure, and commitment coverage.
- Planned: compare each merged PR's estimate with billed cost after 30 days
  and report estimate accuracy alongside the Savings Ledger.
