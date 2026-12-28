# Preflight hub (reference)

> New to Preflight? Start with [Preflight: start here](preflight-getting-started.md). This page is the detailed reference.

Haris collects what Haris Preflight reports from every repository: PR reviews, default-branch
scans and merges. It shows them in the Preflight panel, gives workflows Tier 2 context (observed
usage, live budgets), and checks estimates against billed cost after a change is deployed.

## Turning it on

| Setting | Meaning |
|---|---|
| `PREFLIGHT_MODE` | `off` (default), `preview` or `public`: who sees the Preflight panel and API. `off` (or unset) also turns the workflow endpoints (`/ingest`, `/context`) off: they answer 404. `preview` and `public` both accept workflow reports |
| `PREFLIGHT_ALLOWED_REPOS` | Comma-separated repositories allowed to report, e.g. `contoso/*,fabrikam/infra`. Empty disables ingest |
| `PREFLIGHT_DELEGATED_REPORTERS` | Central FinOps repositories whose org scans may report scans for other allowed repositories (reviews and merges are never delegated) |
| `PREFLIGHT_OIDC_AUDIENCE` | Audience workflows request their token for (default `haris-preflight`) |
| `PREFLIGHT_BACKEND` | `cosmos` or `file` (default: `MEMORY_BACKEND`); Cosmos container `COSMOS_PREFLIGHT_CONTAINER` (default `preflight`, partition `/repo`) |
| `PREFLIGHT_CONTEXT_PROVIDER` | `azure` to answer Tier 2 context with Haris' own read-only Azure access; `none` (default) |
| `PREFLIGHT_SUBSCRIPTIONS` | Comma-separated subscription ids Haris may look in for Tier 2 context and verification. Empty: no Azure lookups at all. Haris never looks outside them |
| `PREFLIGHT_REPO_SCOPES` | Optional JSON map from repository glob to a list of subscription ids or resource group ids, to narrow per repository, e.g. `{"contoso/web-*": ["/subscriptions/<id>/resourceGroups/rg-web"]}`. The first matching glob wins; entries outside `PREFLIGHT_SUBSCRIPTIONS` are dropped; a repository that matches no glob gets **no** Azure scope (Tier 2 answers with a note, verification stays `pending`/`unresolved`). Without the map, every allowed repository shares all of `PREFLIGHT_SUBSCRIPTIONS`: set the map whenever `PREFLIGHT_ALLOWED_REPOS` has wildcards (`owner/*`) or covers teams that must not see each other's usage and budgets |
| `PREFLIGHT_VERIFY_ENABLED` | `true` to run the post-merge verification daily at 03:00 UTC (default off; independent of `HARIS_SCHEDULER_ENABLED`) and allow the manual run |
| `PREFLIGHT_VERIFY_AFTER_DAYS` | Minimum age of a merge before it is considered (default `14`). Until the after window (days 7–21) has ended and billing has settled for 72 hours the verification stays `pending` |
| `PREFLIGHT_VERIFY_UNRESOLVED_DAYS` | Days after the merge after which a review that still doesn't resolve, or still has no cost data, is marked `unresolved` and no longer retried (default `45`) |
| `PREFLIGHT_LEDGER_OWNER_ID` | The Haris user (owner id, e.g. the Entra object id) whose Savings Ledger receives verified fix savings. Default: `DEFAULT_OWNER_ID` |
| `PREFLIGHT_ADMINS` | Comma-separated Haris user ids or usernames that may run the verification by hand |
| `PREFLIGHT_VIEWERS` | Optional JSON map from repository glob to the Haris user ids (`user_id`) that may see it, e.g. `{"contoso/web-*": ["<entra-object-id>"], "contoso/*": ["<finops-lead-id>"]}`. When set, the overview and repository endpoints only include repositories the signed-in user is listed for (any matching glob), and other repositories are 404. Invalid JSON shows no repository. Unset: every user with the `preflight` feature sees every repository |

### Azure roles for Haris' identity

Tier 2 and verification use Haris' own identity (the user-assigned managed identity in Azure,
`AZURE_CLIENT_ID`), never the workflow's. Grant it, on each subscription or resource group in
`PREFLIGHT_SUBSCRIPTIONS` / `PREFLIGHT_REPO_SCOPES`:

| Role | For |
|---|---|
| Reader | Resource Graph resolution, Container Apps Job executions, budgets (Consumption) |
| Monitoring Reader | Monitor metrics (Container Apps, Foundry deployments, Key Vault, Storage, Firewall, NAT, Front Door) |
| Log Analytics Reader | The `Usage` table query on Log Analytics workspaces |
| Cost Management Reader | Cost Management queries for verification |

All calls are reads. A missing role shows up as a note (for example
`logAnalytics: workspace query failed: no access (403)`), never as a failed review.

In the repository's workflow, give the job `id-token: write` and pass `haris-url` to the Action.
No secret is stored anywhere: GitHub signs a short-lived token for the run, and Haris checks the
signature, issuer, audience, expiry and repository.

## Private networks

GitHub-hosted runners can't reach a Haris that is private only. Run the Preflight jobs on runners
inside the network, publish only `/api/preflight/ingest` and `/api/preflight/context` through a
gateway, or leave the hub off. See [Preflight: start here](preflight-getting-started.md#if-haris-is-on-a-private-network).

## API

All workflow calls send `Authorization: Bearer <GitHub Actions OIDC token>` with audience
`PREFLIGHT_OIDC_AUDIENCE`. The repository is taken from the token's `repository` claim. A scan
may name another `repository` only when the token's repository is in
`PREFLIGHT_DELEGATED_REPORTERS` and the named repository is allowed.

The workflow endpoints are cookie-less and authenticated by the bearer token only, so they are
exempt from the CSRF middleware (`auth/csrf_middleware.py`); `POST /api/preflight/verify/run` is
cookie-authenticated and still needs the CSRF header. Request bodies are limited to 4 MB: a
larger `Content-Length` is refused with 413 before the body is read, and a body without one is
cut off at 4 MB.

### `POST /api/preflight/ingest`

```json
{"kind": "review", "report": {"...": "report.json"}, "run_url": "https://github.com/.../runs/1",
 "pull_request": {"number": 26, "title": "...", "url": "...", "head_ref": "preflight/fix-scale-to-zero-nonprod",
                  "head_sha": "...", "base_ref": "main", "author": "octocat"}}
{"kind": "scan", "findings": {"...": "findings.json"}, "run_url": "..."}
{"kind": "merged", "pull_request": {"number": 26, "merged_at": "2026-11-14T09:00:00Z", "merge_sha": "..."}}
```

Which tokens may send what:

- `review` and `merged` need a token from a `pull_request` or `pull_request_target` workflow.
  When the token's `ref` is `refs/pull/<n>/merge`, `pull_request.number` must be `<n>`.
- `merged` additionally needs `ref` = `refs/pull/<n>/merge` for that same PR (a `pull_request`
  workflow on `types: [closed]` has it). `merged_at` must be an ISO timestamp (else the time of
  receipt) and `merge_sha` hex (else dropped).
- A `review` never sets merge state: `merged`/`merged_at` in its body are ignored and a stored
  merge is kept.
- `head_ref` (and so `fix_rule`) comes from the token's `head_ref` claim, which GitHub sets for
  PR events; the body's `head_ref` is only used when the claim is absent.
- `scan` may come from any event (push, schedule, dispatch).

Reports are normalised on ingest: numbers must be finite (else `null`), nested values must be
objects or lists of objects (anything else is dropped), only known keys of `budget`, `pricing`,
`totals`, `environments`, changes and findings are kept, strings are capped, at most 300 changes,
500 findings and 50 environments are kept, and a document is trimmed (marked `truncated`) to stay
under 1 MB, well below the Cosmos DB 2 MB item limit. `pull_request.url` is always stored as
`https://github.com/<token repository>/pull/<number>`; `run_url` is kept only when it is a
`https://github.com/...` path, else dropped. The panel also only renders `https://` links.

Stored documents (partition `repo`). Cosmos DB forbids `/`, `\`, `?` and `#` in ids, so the
repository's `/` becomes `~` and parts are joined with `|`; the readable `repo` and `number` are
fields of each document:

- `review|{owner}~{name}|{number}`: latest review of a PR, compacted: totals, changed resources,
  budget, `fix_rule` when the branch is `preflight/fix-<rule>`, `merged`
- `scan|{owner}~{name}`: latest scan: totals, environments, findings
- `verification|{owner}~{name}|{number}`: estimate vs billed after merge, written by the
  verification job

Documents the file store kept under the earlier `review:{repo}#{number}` ids are re-keyed when
the store loads (Cosmos DB could never accept those ids).

### `POST /api/preflight/context`

Request: `{"resources": [{"address", "type", "name", "module", "location", "environment"}],
"environments": ["prod", "dev"], "budget": {"name", "scope", "currency"}}`

Response:

```json
{"observed": {"logAnalytics": {"ingestion_gb_per_day": 1.8}, "containerAppAPI": {"active_ratio": 0.42}},
 "budget": {"name": "HarisDemoBudget", "amount": 3750, "currency": "USD", "forecast_monthly": 1800,
            "actual_monthly": 900, "as_of": "2026-01-15"},
 "notes": ["keyVault: no deployed resource found"]}
```

`observed` uses the same keys and fields as `usage:` in `cost-policy.yml`; the CLI applies it
with `--observed` and marks those numbers `observed`. `budget` replaces the policy's snapshot.

With `PREFLIGHT_CONTEXT_PROVIDER=azure`, Haris resolves the request's resources with one Azure
Resource Graph query (ARM type and name, case-insensitive, inside the repository's scope; a
name that matches nothing or several resources is a note, never a guess; child types such as
`accounts/deployments` resolve through the parent named in `account/deployment`), then measures
the last 30 days, keyed by the resource `name` (else its `module`):

| ARM type | Source | `observed` fields |
|---|---|---|
| `microsoft.operationalinsights/workspaces` | `Usage \| where IsBillable == true` billable GB / 30 | `ingestion_gb_per_day` |
| `microsoft.app/containerapps` | Metric `Replicas`, hourly maximum: share of hours with at least one replica. An hour with any replica counts as fully active, a conservative (higher-cost) approximation | `active_ratio` |
| `microsoft.app/jobs` | The job's executions started in the window | `runs_per_month`, `duration_minutes` |
| `microsoft.cognitiveservices/accounts/deployments` | Metrics `ProcessedPromptTokens`, `GeneratedTokens` filtered by `ModelDeploymentName`, daily average | `input_tokens_per_day`, `output_tokens_per_day` |
| `microsoft.keyvault/vaults` | Metric `ServiceApiHit`, 30-day total | `operations_per_month` |
| `microsoft.storage/storageaccounts` | Metric `UsedCapacity`, latest | `capacity_gb` |
| `microsoft.network/azurefirewalls` / `natgateways` | Metric `DataProcessed` / `ByteCount`, 30-day total | `data_processed_gb` |
| `microsoft.cdn/profiles` (Front Door) | Metrics `RequestCount`, `ResponseSize`, 30-day totals | `requests_per_month`, `egress_gb` |

Bytes are converted with 1 GB = 1024³ bytes. If `budget.name` is set, the budget is read with
the Consumption Budgets API at `budget.scope` (when it is inside the repository's scope) or at
each subscription in scope. `budget.scope` must be exactly `/subscriptions/<guid>` or
`/subscriptions/<guid>/resourceGroups/<name>`: `.`/`..` or empty segments, extra segments or a
query are refused with a note and no call, and the URL is rebuilt from the parsed subscription
and resource group. Resource ids from Azure are checked the same way before Haris uses them. At most 100 resources and 20 seconds per request, 8 calls at a time;
whatever failed or timed out is a note and the rest is returned.

### `POST /api/preflight/verify/run`

Signed-in users with the `preflight` feature who are listed in `PREFLIGHT_ADMINS`, with
`PREFLIGHT_VERIFY_ENABLED=true`: runs the verification now and returns
`{"checked", "verified", "pending", "unresolved", "skipped", "ledger_entries", "errors"}`.

### `GET /api/preflight/overview` and `GET /api/preflight/repos/{owner}/{name}`

Signed-in users with the `preflight` feature (limited to their repositories when
`PREFLIGHT_VIEWERS` is set). Overview: totals (repositories, potential and
auto-fixable savings, estimated monthly, open cost decisions, realized savings, accuracy), one row
per repository, the 30 latest reviews and verifications. Repository: its scan, reviews and
verifications.

Overview adds projection-only metadata from the stored reports; it makes no additional Azure
or GitHub reads and does not change report ingestion, storage, authorization or store queries:

- Each repository row has `last_review_at: string | null`: the latest valid stored review
  `received_at` across **all reviews supplied to the overview**, not just the 30 displayed
  rows (the API currently requests up to 500 reviews). Missing or malformed receipts are
  ignored; no generated or current time is substituted. `scanned_at` remains the scan receipt.
- Each repository row has `pricing_coverage: {priced: int | null, billable: int | null}`:
  sums of the stored scan environments' explicit nonnegative integer counts, only when every
  environment has both counts and `priced <= billable`. No scan, empty/malformed environments,
  missing/invalid counts or environments beyond the stored 50-environment limit yield **both
  null**. Explicit valid zero counts may yield `0/0`; monthly totals never imply coverage.
- Each displayed review has `coverage: {changed: int, unpriced: int, truncated: bool}`.
  Counts cover only received normalized changed resources, **not the repository's estate**.
  Added/create changes require priced `after`; removed/delete changes require priced `before`;
  changed/update changes require both. A missing required pricing object, missing/non-finite
  monthly amount or `basis: unknown` makes that change unpriced, counted once even if both
  sides are unknown. Finite monthly zero is priced; an irrelevant absent side is not a gap.
  Malformed change rows are skipped, unchanged rows are excluded, and unrecognized actions are
  conservatively unpriced. Empty changes yield `changed: 0, unpriced: 0`: coverage unavailable,
  not evidence of full pricing. At most 300 changes are inspected; `truncated` is true if the
  document is marked truncated **or** its stored change count is at least 300. Truncated counts
  are lower bounds only. Full changes are not exposed in the overview. Repository-detail
  reviews expose the same `coverage` projection while retaining full stored `changes` and
  all other detail fields; coverage is not written back to storage.
- Each displayed review forwards `run_url: string`, revalidated as a safe
  `https://github.com/...` path (otherwise `""`), for that report's workflow diagnostics.

These fields describe accepted stored reports only, not connection health or rejected ingress;
no rejected tokens or unauthorized request details are retained.

### Verification documents

```json
{"id": "verification|{owner}~{name}|{number}", "docType": "verification", "repo": "...", "number": 26,
 "kind": "fix" | "change", "status": "pending" | "verified" | "unresolved",
 "estimated_monthly_delta": -650.43, "billed_monthly_delta": -611.2, "error_percent": 6.0,
 "realized_monthly_saving": 611.2, "window": {"before": ["..", ".."], "after": ["..", ".."]},
 "resources": [{"address": "...", "resource_id": "/subscriptions/...", "estimated": -216.81, "billed": -201.4}],
 "received_at": "...", "notes": []}
```

How the verification job fills them, for each merged review at least `PREFLIGHT_VERIFY_AFTER_DAYS`
old without a `verified` or `unresolved` verification:

- `resources`: the review's added, changed and removed resources, resolved inside the
  repository's scope (Resource Graph; removed resources from the before window's billing
  records, since they no longer exist). Changes on one resource id are measured once.
- `window` (inclusive days, UTC): `before` is the 14 days before the merge day, `after` is days
  7–21 after it (the first week of rollout is skipped). The doc stays `pending` until 72 hours
  after the after window ends.
- Cost Management actual cost, daily, grouped by `ResourceId` and filtered to those ids, at the
  narrowest allowed scope. A day without records is a zero-cost day; an added resource has no
  before cost and a removed one no after cost.
- `billed_monthly_delta` = (after daily average − before daily average) × 30.4167;
  `error_percent` = (billed − estimated) / |estimated| × 100, over the resolved resources.
- `kind` is `fix` when the PR came from `preflight/fix-<rule>`; then `realized_monthly_saving` =
  −billed delta when that is positive (else 0), and a Savings Ledger entry is saved for
  `PREFLIGHT_LEDGER_OWNER_ID`: `action_id` `preflight|{owner}~{name}|{number}` (id `ledger-` + that), the first resource as
  target, estimated vs realized (USD), the windows and `verification_method`
  `preflight-fix-billed-delta`. Non-USD reviews get the verification only.
- `unresolved` once nothing resolves, or cost data is still missing,
  `PREFLIGHT_VERIFY_UNRESOLVED_DAYS` after the merge; before that the doc stays `pending` with
  notes and is retried the next day. `verified` and `unresolved` are final.
