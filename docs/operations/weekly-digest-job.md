# Weekly FinOps digest Job

> **Development-only:** Weekly Insights and the related digest/evidence jobs are
> experimental, may change, and are not supported for production use or
> production data. This document describes the current implementation; it is
> not authorization to enable production jobs.

The azd Bicep template defines `job-digest-<environment-prefix>-<token>` only
when `weeklyInsightsMode` is `preview` or `public` **and**
`weeklyInsightsGenerationEnabled=true`. It runs **Monday 07:00 UTC** (`0 7 * * 1`),
with one replica, a 1,800-second timeout and one replica retry. The API's
in-process calendar scheduler stays disabled.

The Job shares the backend image, API environment/secretRefs, registry and
existing user-assigned managed identity. `HARIS_ACTIONS_EXECUTE=false` is
enforced in both its environment and CLI. It runs no action worker, creates no
actions, and requests no new Azure roles. Its writes are limited to existing
durable digest/run storage and configured notifications.

`python -m services.scheduler.weekly_digest` dispatches the existing durable
weekly run, keyed by tenant, authorized scope and ISO week. A completed week
is skipped. Failed runs can be retried; fenced leases prevent overlapping
replicas from generating twice. This command processes only its own run, not
other queued jobs. Individual unavailable sections remain visible in the
persisted Markdown digest; all sections unavailable fails generation. Storage
and configuration failures also exit nonzero. Notification failures retain the
existing persisted-digest success semantics.

Any future production consideration would require Cosmos storage so the API and
scheduled Job share run/insight state across replicas. Local file storage is
development-only; satisfying this requirement would not by itself make the
experimental feature production-ready.
The Job uses `DEFAULT_TENANT_ID` when explicitly set, otherwise `ENTRA_TENANT_ID`
(then `AZURE_TENANT_ID`, finally the existing `default` fallback). Use the same
tenant and authorized cost scope as the API's digest consumers.

Digest artifacts are scope-owned, but Action Center and Savings Ledger records
are user-owned. Set Bicep `harisDigestActionOwnerId` (environment
`HARIS_DIGEST_ACTION_OWNER_ID`) to an existing authorized user's owner partition
to include realized savings, eligible pending estimates and existing action
links. Without it the savings section explicitly renders
`unavailable:action_owner_not_configured`; it never queries other user partitions
or reports missing savings as zero.

Sections include the existing cost review, week-over-week spend, Savings Ledger,
top VM rightsizing recommendations (SKU, observed CPU/memory p95, savings,
confidence and existing action links), and past-week anomalies from a 45-day
daily cost baseline with service/resource-group/resource drivers and correlated
Activity Log changes. Pending estimates include only eligible `proposed`
records, excluding approved/verified history, failed, dismissed, malformed and
superseded records. Missing metrics are explicit, never inferred utilization.

## Image lifecycle and manual trigger

Both settings default off, so fresh deployments contain no Weekly Insights
Container Apps Job. The three independent FinOps jobs additionally require
`deployWithIndependentFinopsJobs=true`. On `azd provision`, the postprovision
reconciliation hook deletes only these known job resources when their effective
deployment gates are false; stored reports, run history, and evidence are not
deleted. It does not cancel or reverse already-started work. Image sync skips
cleanly when no jobs are deployed.

Both deployment hooks resolve outputs from the hook's `AZURE_ENV_NAME`, so a
non-default `azd` environment does not use another environment's job resources.
They read the resource group from Bicep's `resourceGroupName` output.
The hooks resolve `az` and `azd` launchers from `PATH`, including Windows `az.cmd`.

For a future authorized rollout, no image setting is needed: an existing
environment provisions Jobs with the API image that is already running, and a new
one starts from a public placeholder until the first `azd deploy api`.
Root azd `postdeploy` synchronizes the digest and enabled evidence
Jobs to the exact deployed API image after API deployment; it does **not** start
an execution.
The image-only ARM PATCH preserves the complete operational template, including
environment entry shape and secretRefs, rather than allowing CLI image updates
to normalize them. It checks the persisted template, configuration and identity
and fails on drift. The hook skips when deployment outputs show no jobs are
deployed. Non-azd deployments must keep all images synchronized.

After provisioning and deploying are separately authorized, trigger manually:

```powershell
if ((azd env get-value weeklyInsightsJobsDeployed) -ne 'true') { throw 'Weekly Insights jobs are not deployed.' }
$job = azd env get-value weeklyDigestJobName
$rg = azd env get-value resourceGroupName
az containerapp job start --name $job --resource-group $rg
az containerapp job execution list --name $job --resource-group $rg -o table
```

Starting again in the same completed ISO week is an idempotent no-op.

## Generate an updated report

Insights offers **Generate updated report** on the latest weekly report.
Authenticated `POST /api/insights/{insight_id}/refresh` creates an immutable
successor for the current real ISO week, with a fresh evidence window. The server
derives tenant, scope, caller and version; the client cannot override them.
Each persisted parent allocates one successor per caller. Double-clicks, concurrent
requests and retries of the same request return the same durable run. The weekly
limit is five versions including the original. Use the newly completed report
as parent for another explicit refresh; old weeks cannot be refreshed.

Original cron runs, original reports and scheduled notification idempotency
remain unchanged. Refresh never sends weekly notifications. Refreshed reports
are personal within the authorized tenant/cost scope; the inbox combines the
shared original reports with only the signed-in caller's revisions. Savings and
existing action links read only that caller's action partition, not a scheduler
default or another user's data. Password and Entra owners remain separate.

The response is 202 with a durable run/status URL, 404 for an inaccessible parent,
409 for old weeks or the version limit, and 503 for storage failure. Existing
status/retry routes also isolate personal revisions. Partial evidence persists
with explicit unavailable reasons; every section unavailable fails the run.
No actions, VM changes or tag changes are generated by refreshing.

## Independent evidence jobs (opt-in)

`deployWithIndependentFinopsJobs=false` is the Bicep default. These jobs are
deployed only when Weekly Insights mode is not `off`, generation is enabled, and
the independent-jobs opt-in is true. Enabling the independent opt-in defines
three additional ACA Jobs and sets `HARIS_INDEPENDENT_FINOPS_ENABLED=true` on
the API and workers.
All share the existing backend image, UAMI, registry and durable stores.
Job names use at most six environment characters and a token bounded to
13 characters, keeping every name below ACA's 32-character limit.

| Job | CLI module | UTC schedule | Responsibility |
|---|---|---|---|
| Cost collection | `services.scheduler.daily_cost_collection` | Daily 05:00 | Collect bounded daily costs once for authorized scope; persist reusable evidence |
| Anomaly analysis | `services.scheduler.daily_anomaly_scan` | Daily 06:00 | Consume persisted daily costs; do not requery Cost Management |
| VM rightsizing | `services.scheduler.vm_rightsizing` | Sunday 06:00, also manual | Persist read-only Azure Advisor VM findings |
| Weekly digest | `services.scheduler.weekly_digest` | Monday 07:00 (unchanged) | Compose persisted findings and owner-bound Savings Ledger evidence |

**Clock order is not a dependency guarantee.** Consumers must inspect successful
input, its source window and freshness. Missing/stale evidence is unavailable,
not zero spend or a fresh optimization result. Current collection/analysis
failure is separate from the last successful evidence; historical findings
must remain labeled with their timestamp/age. Independent run histories,
fenced leases, idempotency and durable backoff prevent one failing stage from
repeating all other queries. Manual refresh uses the supported coordinator
boundary to obtain fresh findings before composition, rather than restoring
full inline digest analysis.

Advisor remains the VM recommendation source. The jobs do not manufacture
utilization, uptime, SKU comparisons or reservation advice from cost data.
No new action proposals, Azure writes or permissions are introduced.
`HARIS_ACTIONS_EXECUTE=false`, `HARIS_SCHEDULER_ENABLED=false` and managed-identity
execution are enforced for scheduled workers; no interactive OBO token is
invented. Production requires shared Cosmos persistence, not a replica-local
SQLite file.

Activation is a separate deployment decision: review the pinned backend/UI
release, authorized tenant/cost scope, shared storage, and resource definitions
before enabling the gate in a non-production environment. Review preprovision
checks and infrastructure previews before applying changes; provisioning is not
an incidental code-release step.

### Trigger and agent-output boundary

ACA remains the scheduler. Digest synthesis should reuse the existing Haris
live-agent execution/capture boundary against durable evidence, with deterministic
numeric evidence authoritative and an isolated run context. The inbox remains
one versioned digest surface, not one inbox per job. Report sections and technical
evidence are collapsible; raw JSON is not the primary reading experience.

The read-only profile reuses the existing `haris-agent` version and live
`Agent.run`/`AgentSession` adapter, disables model tools at the final SDK wire
boundary, and supplies bounded persisted section context. Haris writes original
interpretation, prioritization and next-investigation guidance, not a choice
between canned paragraphs. Quantitative values and resource/SKU names use
declared fact references resolved by the server; cross-section/unknown facts
and unreferenced quantitative claims are rejected. Missing/stale sections
require explicit status references. Deterministic evidence cards remain
authoritative. AI-authored qualitative narrative is not mechanically provable; only {{fact:...}} and {{status:...}} placeholder values and their references are server-validated against supplied evidence. Qualitative recommendations require human review.
The captured artifact is persisted at `details.synthesis`; its final Markdown
is also exposed as `details.agent_response.content` for the shared renderer.
No live Foundry call or deployed release acceptance is claimed by offline tests.

Collectors additionally acquire an atomic tenant/scope lease independent of
run IDs (local file transaction or Cosmos point-read/ETag CAS in the existing
partition). Renewals fence evidence publication; release atomically retains
the shared service cooldown. A synchronous SDK thread is drained under both
leases after its deadline, rather than allowing another worker to overlap a
still-running request; late evidence is rejected before publication. Worker
termination relies on expiring leases. Storage outages are explicit typed
failures, distinct from absent evidence. Immutable evidence IDs include attempt
and content identity; conflicting chunk/document content fails before manifest
publication. Identical cached costs retain their actual retrieval timestamp,
and cache copies cannot refresh it or mutate the stored result.

[Foundry routines](https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/routines)
are preview trigger-to-one-agent-invocation resources, not multi-stage
orchestration. They reuse the Responses/Invocations runtime and record input,
output and trace. Their default agent identity (or fixed creator identity)
does not mean dispatch as an arbitrary signed-in Haris user. Future routine or
Logic App integration must call the authorized durable dispatch boundary and
ingest captured results into Haris; it cannot bypass run idempotency, owner
isolation or the inbox persistence contract. No such resources are created here.

### Cost Query Throttling

Cost Management can return HTTP 429 even when the API is healthy. Respect
`Retry-After` when supplied and inspect the durable run's retry and freshness
state. Do not repeatedly trigger generation to bypass throttling, treat stale
evidence as a fresh result, or infer missing Azure permissions from a 429 alone.

SDK retries are disabled for the application's Cost Management query operation
because the application owns server-directed waits, per-call sleep budgets, and
the shared scope cooldown. Bounded application retries still handle transient
failures without hidden SDK sends bypassing those controls.
