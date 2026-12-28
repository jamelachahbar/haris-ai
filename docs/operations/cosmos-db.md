# Cosmos DB Persistence

Haris can use Azure Cosmos DB for NoSQL for durable application state. Local
storage is useful for development, but replica-local files are not a shared
store for a multi-replica deployment.

## Deployment policy and readiness

`ENVIRONMENT=production` (or `prod`) and `staging` require Cosmos for durable
application records. `development`/`dev`, `local`, and `test` retain local SQLite,
file, and no-op behavior, including development Cosmos initialization fallback.
`APP_ENV` is a compatibility alias; invalid, empty, or conflicting environment
values fail closed. With neither variable, Azure Container Apps/App Service host
markers select strict policy; genuinely local runs retain development behavior.
Foundry/Cosmos endpoints, DEBUG, auth and demo flags do not select or downgrade
this policy. Root Bicep injects `ENVIRONMENT=production` into the shared API/job
environment, independently of the arbitrary resource environment name.

In strict mode missing selectors select Cosmos. Explicit SQLite, file, JSON,
memory, no-op, empty or unknown selections are rejected **before cached stores
can be returned**. Existing Cosmos aliases (`cosmos`, `cosmosdb`, `azure-cosmos`)
remain supported. Durable factory selectors are `MEMORY_BACKEND`,
`SESSION_STORE_BACKEND`, `MCP_STORE_BACKEND`, `SKILLS_BACKEND`, `COST_BACKEND`,
`SKILL_EVAL_BACKEND`, `ACTIONS_BACKEND`, `HARIS_JOB_RUNS_BACKEND`,
`HARIS_INSIGHTS_BACKEND`, and `PREFLIGHT_BACKEND`. Evidence shares the job-run
Cosmos container. Explicit SQLite history/evaluation paths are development-only.

Required memory (unless disabled), chat history, MCP, cost and runtime skill
stores are checked before API startup. Enabled action/savings, weekly generation/scheduler and Preflight
features add their required stores. A nonmutating container metadata read with a
five-second SDK timeout validates data-plane access once per container client;
constructor references alone are not readiness. Missing configuration, 403,
missing containers or unreachable required Cosmos fail startup explicitly with
sanitized errors; `/health` returns 503 without established readiness. Workers
start only when scheduler or weekly generation is enabled, and dispatch/one-shot
collection, anomaly, rightsizing and digest entrypoints validate persistence.
There is no local fallback or automatic resource creation in strict mode.

Cold shared-client construction also performs synchronous account discovery.
Production/staging give that SDK operation a five-second timeout budget, with
five-second ordinary connect/read limits, one transport/throttling retry and
one-second maximum retry backoff. In the verified Cosmos Python SDK 4.17.1,
account discovery instead starts with three-second connect/read limits and a
separate account-health policy (up to three retries); retry reads are capped by
the configured five-second read limit. The SDK checks its operation budget
between attempts, so this is **not a hard five-second wall-clock cancellation**:
an in-flight socket attempt or SDK retry sleep can finish after the budget.
Credential acquisition retains the shared credential's own timeout policy.
Development SDK defaults are unchanged. These are startup checks, not continuous
availability monitoring.

Runtime skill decisions must commit to the selected store. The serving catalog
is an in-memory snapshot, not a writable copy of the packaged files. A refresh
failure retains the last verified snapshot, not a successful write receipt.
Cost dataset factories cannot use no-op persistence in strict mode; incomplete
writes fail explicitly. Optional skill evaluation may disable itself on Cosmos
failure without interrupting turns, but cannot open SQLite, even when disabled.

The root Cosmos module provisions the `preflight` container (partition `/repo`),
which is the backend's default name, so no `COSMOS_PREFLIGHT_CONTAINER` setting is
needed. Container and database names all use the code defaults (database `haris`).
In strict environments the API refuses to
start when `PREFLIGHT_MODE` is not `off` and that container is missing, so on an
environment created before Preflight existed, run `azd provision` (not only
`azd deploy`) before enabling it. If you use a custom container name, provision it yourself and grant
the backend identity Cosmos data-plane access. Verify data-plane RBAC and a live
`/health` endpoint after deployment.

The durable job worker polls for queued runs with idle backoff from 1 second up
to `HARIS_WORKER_IDLE_MAX_SECONDS` (default 30), so an idle scheduler issues a
few cross-partition queries per minute rather than one per second.

## Configuration

The core memory, session, MCP configuration, and skill stores support
`MEMORY_BACKEND=cosmos`. Configure `COSMOS_ENDPOINT` and the database/container
settings for your environment. Feature-specific stores can have separate
selectors; do not assume one setting migrates every store.

The root [Cosmos infrastructure module](../../infra/modules/cosmos-memory.bicep)
defines the provisioned database, containers, and indexes. Use the root
[deployment configuration](../../azure.yaml), not the legacy frontend snapshot.
Review infrastructure changes before applying them to an existing account.

Use the configured managed identity and appropriate Cosmos data-plane RBAC.
Azure subscription Reader access alone does not grant document access. Apply
your organization's network and security policies; do not bypass them to make
a connection succeed.

## Memory and skills

The current chat continues to use the Foundry conversation. The following
records reuse existing containers; no new container, vector index, embeddings,
chat summaries or separate Foundry Memory service are required.

| Container | Partition key | Contents and isolation |
| --- | --- | --- |
| `memory` | `/ownerId` | Private profile notes, additionally scoped by tenant |
| `sessions` | `/session_id` | Owner- and tenant-checked messages, tool steps, feedback and review state |
| `skills` | `/ownerId` | Tenant proposals and active skills in a tenant-derived partition, with verified legacy reads |
| `skilleval` | `/ownerId` | Private loads by owner; separate team partitions for counters, markers and checks; internal key metadata in separate partitions |

**Profile.** When available, notes enter a new or recreated conversation and
subsequent turns after changes as ephemeral user context, not agent instructions
or part of the agent version. They cannot authorize actions. `forget(note)`
requires human confirmation of one exact, unchanged note. Removing a note does
not remove the original chat or a separately shared proposal.

**Past chats.** Initial calls and approval continuations record one `tool_step`
per completed call, separate from message lists and counts. Steps link to user
and available reply sequences and carry call ID, tool, position, timestamp,
sanitized arguments (at most 1,000 characters) and success or `tool_failed`.
They contain no tool results or raw exceptions. Recording is asynchronous and
best effort. Sanitizing removes secrets, not links, queries, resource names or
resource IDs. Treat even sanitized arguments and private feedback as sensitive.

`session_search` searches message text, not tool arguments. It accepts plain
words and double-quoted phrases, not query operators. It tries all terms, then
any term only if there were no matches. SQLite uses FTS5; Cosmos full-text
search needs the account capability and matching policy and index. Full-text
errors log a warning and fall back to substring matching within the same owner
and tenant. Ranking can differ. Search and `session_scroll` return up to 20
associated steps per chat for the messages shown, not a complete execution log.

**Shared guidance.** The [skill store](../../src/backend/services/skill_store.py)
uses the authenticated identity's tenant, not a configured fallback tenant, for
shared production data. Generated drafts remain private to their author until
explicitly shared. Shared proposals use `proposal::<uuid>`; active records
keep stable name-based IDs. A transaction checks the reviewed revision and, for
updates, the live base before promotion. Active versions override same-name
packaged guidance without replacing resources. Promotion and retirement expire
the local snapshot immediately; other replicas reload on access after 60 seconds
if storage is available. See [review and retirement](reusable-skills.md) for
`SKILL_ADMINS`, private draft sharing and conflict handling.

Stop older writers before the switch. The 256-slot tenant limit includes
reservations for distinct legacy active and proposed names. Do not mix old
file-based writers with the new store. Migrate records split across partitions
before attempting updates that require one transaction. If the stored count
diverges, reconcile it with the active catalog before further approvals. Never
infer success from a timeout or retry an uncertain publication automatically.

### Review and recovery

The [worker](../../src/backend/services/review_worker.py) reviews completed,
authenticated interactive turns under the original owner and tenant. After 10
stored user messages or 10 stored steps since success, a downvote on a reply
that loaded a skill (once per reply), or the [same steps again](reusable-skills.md#background-review),
it can run a review without delaying the stream. Demo, evidence-only and scheduled runs are excluded. A bounded queue
coalesces signals; it is not a durable job scheduler.

Each batch uses one tool-free model call with at most 34,000 input characters
including the prompt. Private notes, messages and redacted steps can reach the
configured model. Older messages are dropped first; whole skills and related
steps that do not fit are skipped. Only matching loaded versions are checked.
The worker can save up to three profile edits, one check per included skill
and at most one private draft for the session owner, never approval. Do not put private details in
shared drafts. The 20-step display limit is not the review budget.

The session holds a 120-second lease. The worker must renew it before writing;
only a successful finish advances the captured positions. After interruption,
restore store/model access, allow an abandoned lease to expire and continue the
same chat or scroll its messages as the owner to signal pending work. Do not
edit review positions or replay tools. Failed batches may have partial writes;
recovery is best effort, not exactly-once delivery. It cannot reconstruct lost
steps, unconfirmed replies or dropped counter updates.

### Metrics and signing

An Entra team uses the explicit tenant claim and an owner's object ID. A
verified password cookie uses the configured username as owner and the reserved
`haris:password:v1` team for skills and load history. This is one team per
deployment's data stores, **not** per replica, username or password. Do not share
stores between independent deployments. A username change creates a different
owner. The password caller has no Entra tenant, role or delegated permissions.
`DEFAULT_TENANT_ID` never confers membership. Password chat storage uses
`default`, not a custom ambient tenant. Chats previously stored under a custom
tenant are not automatically reassigned. Demo, job and unverified contexts cannot
select the password team. Local standalone `default/default` remains separate.

In each team, usage and checks are keyed by owner, chat and skill; votes also
include the confirmed reply sequence. Replays refresh last use, replace a check
or move a newer vote without adding a chat. Marker and counter changes commit
together. Only checks of the current skill version made with the current check rules
count on the [leaderboard](reusable-skills.md#skill-leaderboard).
Shared totals omit owner and chat IDs, chat text and feedback notes. Private
history and proposal attribution are separate.

Each team gets an independent random 256-bit HMAC key on first use. SQLite
persists it in `skill_eval_key` in the shared database. Cosmos point-reads a
`metric-key:v1` item in a team-specific `skilleval-internal-...` partition of
`skilleval`. The first create wins; a conflicting replica reads the winner.
Replicas cache the durable value. There is no new setting, container, Entra
secret or dependency on `AUTH_PASSWORD` or `DOWNLOAD_TOKEN_SECRET`. Rotating
those does not change metric IDs; [download links](download-exports.md) have
their own lifecycle.

Treat the database and backups as secret-bearing. Restrict direct read/write
access to the service and trusted operators. Partition separation is not an
RBAC boundary. Never log, project, export or edit key material. Restore keys,
markers and counters together and restart replicas after restore. Losing a key
can break deduplication; there is no automatic rekey. Validate with a synthetic
load and repeated scoreboard read, never by inspecting key values.

## Operational Considerations

- Provision required containers and indexes before starting Azure-hosted
  services. Runtime container creation is intended for local/emulator use or an
  explicit `COSMOS_CREATE_IF_MISSING` opt-in in development; strict deployments
  never create containers automatically.
- Preserve owner partition keys and authorization boundaries. A partition key is
  part of the persistence contract, not a substitute for application access control.
- Monitor request units, throttling, latency, and failed requests. Index changes
  can affect cost and performance even when queries remain functionally correct.
- Review backup, restore, retention, regional availability, and access logging
  for your deployment. Persistence support is not a disaster-recovery guarantee.
- Changing a backend selector does not automatically migrate existing data.
  Plan and validate any migration separately.

## Upgrade and rollback

Before upgrading, stop writers and take a consistent, restorable backup of the
affected stores. In development, `SKILL_EVAL_DB` selects **one shared SQLite
file** (default `skill_eval.sqlite` under `HARIS_HOME` or `~/.haris`). It holds
sessions, `tool_step`, feedback, memory, MCP server configuration, runtime skills
and evaluation data. Use a SQLite-aware backup that includes committed WAL data.
Protect the backup like the original database; do not delete or repoint the file
to reset the leaderboard.

SQLite initializes schemas in place. It adds review and step metadata and
migrates the older name-keyed `runtime_skills` table to `(tenant, id)`, retaining
rows and revisions so an update can coexist with the live version. Unowned
`skill_loads` rows stay under `default/default` in `skill_loads_v2`; collisions
keep the latest use. Existing scoped v2 loads retain their owner and tenant.
The old single-slot key and pre-upgrade metric partitions are retained but not
combined with the new keyed totals. Loads rebuild team usage, not ratings or
checks. Old chats may lack steps, reply IDs or version hashes. A private load
alone cannot establish a reply's skill evidence.
An unowned legacy SQLite session cannot be claimed; start a new chat.

Each team scoreboard view reconciles at most 32 private loads for **that caller**.
Cosmos reads one owner partition filtered to the exact team. Old and newer
load IDs can coexist: the same owner/chat/skill contributes once, even across
restarts, concurrent writers or repeated migration. Progress is cached per
process; partial totals are expected until owners return. Missing tenant tags,
unowned history and old password loads stamped only with a fallback tenant
are not proof of password membership. Never relabel rows based on a username.
The personal view can read previously verified password-scope v2 loads and grades
for that same password owner; it does not merge them into team metrics.

For a complete Entra upgrade without waiting for users, stop writers, back up
the stores and run a trusted maintenance process from `src/backend` with the
target backend explicitly configured. Supply `verified_roster` from an
independently verified list of owner object IDs and tenant IDs. Do not derive
membership from load documents, client input or `DEFAULT_TENANT_ID`.

```python
from services.skill_eval import get_skill_evaluator

evaluator = get_skill_evaluator()
for owner_id, tenant_id in verified_roster:
  evaluator.backfill_verified_owner(owner_id, tenant_id)
```

This is an offline Python method, not an API or agent tool. It rejects request
contexts and default or password teams. It streams bounded pages per roster
entry, never a cross-partition scan. Budget for reads and transactional writes;
retry the same roster after interruption. Verify aggregate totals before
resuming traffic. Do not mix old and new writers.

Cosmos does not repartition existing data. The `skills` store also reads valid
`category::name` records from `SKILLS_PARTITION_OWNER` (default `default`) for
the matching tenant. The password team reads the ones stamped `default`, which is
what password sessions wrote before teams existed; records stamped with a custom
`DEFAULT_TENANT_ID` stay hidden from it. Missing tenant metadata is accepted only for
the standalone default tenant in the default legacy partition. A legacy `proposed`
record with no action is a create, not an update.

These older records can be used, approved and retired where they are, but not
updated: Haris refuses the update and asks you to migrate the skill. The simplest
way is to retire it and propose it again under the same name, which stores it in the
team's own partition. Owner-private `tenant-skill-draft-` records stay private
until explicitly shared. Unverified records are skipped; resolve duplicate names
before approval. Files left by older installations are not imported as skills.

Upgrade API and clients together: old approval clients without `request_ids`
cannot resume a batch. Avoid mixed-version writers. There is no automatic
down-migration: older builds may not understand new keys, tenant visibility,
review state or proposal records. For rollback, stop writers, preserve newer
data for reconciliation, and restore a compatible application, configuration,
key and pre-upgrade data together. Restoring a backup alone loses later writes.

### Memory and MCP identity compatibility

Memory and MCP catalogs resolve owner **and tenant** on every operation, including
SQLite fallback. On first use, SQLite migrates unowned rows transactionally to the
reserved `default/default` standalone identity; it never assigns them to the first
signed-in caller. Existing metadata is retained. MCP catalog keys become composite
`(owner_id, tenant_id, key)` keys, so different identities may reuse the same slug.
Back up the SQLite database before upgrading; rerunning migration is idempotent.

Cosmos retains `/ownerId` partitioning. Reads additionally filter `tenantId`, and
new MCP document IDs bind the tenant. Legacy MCP IDs remain accessible only after
owner/tenant verification. Missing tenant metadata belongs to `default`, not the
current caller. No container or partition-key migration is performed.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Data appears missing after deployment | Effective endpoint/database, owner context, network reachability, and data-plane permissions before assuming deletion |
| HTTP 403 | Managed identity, data-plane role assignments, firewall, and organizational policies |
| HTTP 429 or slow requests | RU consumption, query scope, indexes, and retry diagnostics |
| Startup cannot find a container | Provisioned names and effective configuration; do not grant broad management permissions as a workaround |
| Search results differ | Full-text capability/index readiness versus substring fallback |

For implementation details, see the
[shared client helpers](../../src/backend/utils/cached_clients.py) and
[session store](../../src/backend/services/session_store_cosmos.py).