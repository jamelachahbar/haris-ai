# Preflight Hub (Reference)

> New to Preflight? Read [Preflight: start here](preflight-getting-started.md) first.

The hub is the part of Haris that receives Preflight's reports, shows them on the **Preflight** page, adds measured usage
from Azure, and compares estimates with the bill after a merge.

## Settings

The [deployment settings](deployment-settings.md#preflight-hub) list the settings you need. A few rules to know:

- **Set `PREFLIGHT_REPO_SCOPES` when you allow `owner/*`**, or when teams must not see each other's usage. Without it,
  every allowed repository can use all of `PREFLIGHT_SUBSCRIPTIONS`. The first matching pattern wins.
- **`PREFLIGHT_VIEWERS`** hides other repositories completely (404). Invalid JSON hides all of them.
- Both also accept JSON, such as `{"contoso/*": ["<id>"]}`.

These settings have good defaults. The deployment template [doesn't pass them](deployment-settings.md#settings-the-template-doesnt-pass):

| Setting | Default | Meaning |
|---|---|---|
| `PREFLIGHT_OIDC_AUDIENCE` | `haris-preflight` | Audience of the GitHub token |
| `PREFLIGHT_BACKEND` | same as `MEMORY_BACKEND` | `cosmos` or `file` |
| `COSMOS_PREFLIGHT_CONTAINER` | `preflight` | Cosmos DB container, partition key `/repo` |
| `PREFLIGHT_VERIFY_AFTER_DAYS` | `14` | Days after a merge before Haris looks at it |
| `PREFLIGHT_VERIFY_UNRESOLVED_DAYS` | `45` | Days after which Haris stops trying |

### Azure roles

Haris uses its own managed identity, and only reads. Give it these roles on each subscription or resource group:

| Role | For |
|---|---|
| Reader | Finding resources, job runs, budgets |
| Monitoring Reader | Usage metrics |
| Log Analytics Reader | Log Analytics volume |
| Cost Management Reader | Verification |

If a role is missing, the report gets a note. The review doesn't fail.

## How GitHub signs in

The workflow needs `id-token: write` and passes `haris-url` to the Action. Haris checks the signature, issuer, audience,
expiry and repository of GitHub's token. No secret is stored.

| Report | Allowed from |
|---|---|
| `review` | A pull request workflow, for its own pull request |
| `merged` | A `pull_request` workflow that runs when that pull request closes |
| `scan` | Any workflow. For another repository only if the sender is in `PREFLIGHT_DELEGATED_REPORTERS` |

A review can't mark its own pull request as merged. Haris takes the repository and branch from the token, not from the
message.

## API

`ingest` and `context` accept only the GitHub token. All other endpoints need a signed-in user with Preflight access.
When `PREFLIGHT_MODE` is `off`, `ingest` and `context` return 404. The code is in
[preflight_routes.py](../../src/backend/api/preflight_routes.py).

| Endpoint | Purpose |
|---|---|
| `POST /api/preflight/ingest` | Receive a report |
| `POST /api/preflight/context` | Return measured usage and the budget |
| `GET /api/preflight/overview` | Totals, repositories and the 30 latest reviews |
| `GET /api/preflight/repos/{owner}/{name}` | One repository |
| `POST /api/preflight/verify/run` | Start the verification now. Only for `PREFLIGHT_ADMINS`, with verification on |

### Send a report

```json
{"kind": "review", "report": {"...": "report.json"}, "run_url": "https://github.com/.../runs/1",
 "pull_request": {"number": 26, "title": "...", "url": "...", "head_ref": "preflight/fix-scale-to-zero-nonprod",
                  "head_sha": "...", "base_ref": "main", "author": "octocat"}}
{"kind": "scan", "findings": {"...": "findings.json"}, "run_url": "..."}
{"kind": "merged", "pull_request": {"number": 26, "merged_at": "2026-11-14T09:00:00Z", "merge_sha": "..."}}
```

A request can be at most 4 MB; larger ones get 413. Haris keeps at most 300 changes, 500 findings and 50 environments,
and marks a shortened report as `truncated`. It drops unknown fields, invalid numbers and links outside GitHub.

### Get measured usage

The request lists `resources` (`address`, `type`, `name`, `module`, `location`, `environment`), `environments` and
`budget` (`name`, `scope`, `currency`). Example response:

```json
{"observed": {"logAnalytics": {"ingestion_gb_per_day": 1.8}, "containerAppAPI": {"active_ratio": 0.42}},
 "budget": {"name": "HarisDemoBudget", "amount": 3750, "currency": "USD", "forecast_monthly": 1800,
            "actual_monthly": 900, "as_of": "2026-01-15"},
 "notes": ["keyVault: no deployed resource found"]}
```

Haris measures the last 30 days:

| Resource | Measured |
|---|---|
| Log Analytics workspace | Billable GB per day |
| Container App | Share of hours with at least one replica. This can be higher than the real use |
| Container Apps job | Runs per month and their length |
| Foundry model deployment | Input and output tokens per day |
| Key Vault | Operations per month |
| Storage account | Used capacity |
| Azure Firewall, NAT gateway | Data processed |
| Front Door | Requests and outgoing data |

Haris finds resources by type and name. If none or several match, it adds a note and doesn't guess. A request can have at
most 100 resources and takes at most 20 seconds; whatever isn't ready by then becomes a note.

### Read the overview

- `last_review_at` is when the last review **arrived**. It says nothing about the connection itself.
- `pricing_coverage` counts priced and billable resources. `null` means unknown, not fully priced.
- `coverage` on a review counts only the changed resources. When `truncated` is true, the real number is higher.

## Verification

With `PREFLIGHT_VERIFY_ENABLED`, Haris checks merged pull requests every day at 03:00 UTC:

1. It compares the 14 days **before** the merge with days 7 to 21 **after** it, using the daily actual cost of the changed
   resources.
2. It waits another 72 hours, so the bill is complete.
3. It turns the difference into a monthly amount and compares that with the estimate.

| Status | Meaning |
|---|---|
| `pending` | Too early, or the cost data isn't complete. Haris tries again the next day |
| `verified` | Compared with the bill. Final |
| `unresolved` | Resources or costs weren't found in time. Final |

If the pull request came from a `preflight/fix-<rule>` branch and the cost went down, Haris saves the amount to the
Savings Ledger of `PREFLIGHT_LEDGER_OWNER_ID`. This works for USD only. The comparison shows a difference in cost; it
doesn't prove that the pull request caused it.
