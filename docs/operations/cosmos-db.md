# Cosmos DB Persistence

Haris stores notes, chats, skills, settings and results in Azure Cosmos DB for NoSQL. For local development it can use
SQLite and files instead.

## What each environment uses

| `ENVIRONMENT` | Storage |
| --- | --- |
| `production`, `prod`, `staging` | Cosmos DB only. Haris refuses to start if it can't read a store it needs |
| `development`, `dev`, `local`, `test` | SQLite or files are allowed |
| Not set | Cosmos DB only when running in Azure Container Apps or App Service, otherwise development |

- The root Bicep sets `ENVIRONMENT=production`. `APP_ENV` is an older name for the same setting. Invalid or conflicting
  values stop the start.
- In production and staging, Haris never falls back to local storage and never creates containers. Choosing SQLite,
  files or memory there is an error.
- `/health` returns 503 until the required stores have been read once. This is a start-up check, not monitoring.
- Start-up allows about five seconds per store. A slow network can take a little longer.

Each store has its own selector: `MEMORY_BACKEND`, `SESSION_STORE_BACKEND`, `MCP_STORE_BACKEND`, `SKILLS_BACKEND`,
`COST_BACKEND`, `SKILL_EVAL_BACKEND`, `ACTIONS_BACKEND`, `HARIS_JOB_RUNS_BACKEND`, `HARIS_INSIGHTS_BACKEND` and
`PREFLIGHT_BACKEND`. Changing one doesn't move existing data.

## Set it up

1. Deploy with the root [azure.yaml](../../azure.yaml). The
   [Cosmos module](../../infra/modules/cosmos-memory.bicep) creates the database `haris`, its containers and indexes.
2. The deployment gives the backend's managed identity access to the data. Azure **Reader** access doesn't include that.
3. Check that `/health` returns 200.

For your own account, set `COSMOS_ENDPOINT` and `COSMOS_DATABASE`, create the containers and indexes first, and give the
identity a Cosmos DB data role. In development only, `COSMOS_CREATE_IF_MISSING` lets Haris create the containers. If you deployed before a feature existed, run `azd provision` before you turn it on. For example, Preflight
needs the `preflight` container.

## What is stored

| Container | Partition key | Contents |
| --- | --- | --- |
| `memory` | `/ownerId` | Private notes, per user and tenant |
| `sessions` | `/session_id` | Messages, tool steps, feedback and review progress |
| `skills` | `/ownerId` | Skill drafts and active team skills |
| `skilleval` | `/ownerId` | Skill use and ratings, and the team's internal key |

**Notes** are given to the model as information, never as instructions, and can't approve anything. Removing a note
needs your confirmation and doesn't remove the original chat.

**Tool steps** record which tool ran and with what input, up to 1,000 characters. Results aren't stored. Secrets are
removed, but links, queries and resource names are not, so treat this data as sensitive. Recording is best effort.

**Chat search** looks in message text and accepts words and "quoted phrases". Cosmos DB needs its full-text feature for
this; without it, Haris uses a simpler search, and the order of results can differ.

**Skills** belong to the signed-in user's tenant. Other running copies of the app see a change within about a minute. A
team can have 256 skills. See [Reusable skills](reusable-skills.md).

### Review and recovery

[Background reviews](reusable-skills.md#background-review) run after a chat turn. If one is interrupted, continue the
same chat after two minutes and Haris tries again. Don't edit the stored review position. Reviews are best effort: a
failed one may have saved part of its work.

### Metrics and signing

- **Teams.** With Entra sign-in, your team is your tenant. With password sign-in, everyone who uses the deployment's
  stores is one team. `DEFAULT_TENANT_ID` never makes someone a member.
- **Password users.** Changing the username creates a new user, who doesn't see the old one's data. Don't share stores
  between separate deployments.
- **Team totals** contain no user IDs, chat IDs, chat text or comments.
- **The signing key.** Each team gets a random key on first use, stored in the database. Changing `AUTH_PASSWORD` or
  `DOWNLOAD_TOKEN_SECRET` doesn't affect it.

> [!CAUTION]
> The database and its backups contain secrets. Allow only the service and trusted operators to read them; partitions
> are not an access boundary. Never log, export or edit the keys. Restore keys and counters together, then restart the
> app.

## Run it safely

- Watch request units, throttling, latency and failed requests. Index changes can raise cost.
- Plan backup, restore and retention yourself. Using Cosmos DB isn't a disaster-recovery plan.
- Keep the partition keys as they are. They don't replace the app's own access checks.

## Upgrade and rollback

**Before you upgrade**, stop everything that writes, and make a backup you can restore. Upgrade the API and the UI
together, and don't run old and new versions side by side.

**In development**, one SQLite file holds everything: `skill_eval.sqlite` in `HARIS_HOME` or `~/.haris`, or the path in
`SKILL_EVAL_DB`. Use a SQLite backup that includes the WAL file. Deleting the file deletes your chats and notes too.

**What happens to old data:**

- Records without an owner go to the local `default` user, never to the first person who signs in. A chat without an
  owner can't be continued.
- Old team skills keep working and can be retired, but not updated. Retire the skill and propose it again under the same
  name. Haris looks for old skills under the owner in `SKILLS_PARTITION_OWNER` (default `default`).
- Old records whose team can't be verified stay hidden. Never relabel them based on a username.
- Skill use from before the upgrade is counted as each user opens the leaderboard, at most 32 records at a time.

To count everything at once for an Entra team, stop all writers, make a backup, and run this from `src/backend`. Take
the user and tenant IDs from a list you have verified yourself, not from the stored records. It can be repeated safely.

```python
from services.skill_eval import get_skill_evaluator

evaluator = get_skill_evaluator()
for owner_id, tenant_id in verified_roster:
    evaluator.backfill_verified_owner(owner_id, tenant_id)
```

**To roll back**, stop all writers, keep a copy of the newer data, and restore the old app, settings, keys and data
together. Older versions can't read all new records, and anything written after the backup is lost.

## Troubleshooting

| Problem | Check |
| --- | --- |
| Data seems to be missing | The endpoint and database, the signed-in user, the network and the data role. Don't assume it was deleted |
| 403 | The managed identity, its data role, and the firewall |
| 429 or slow requests | Request units, indexes and retries |
| "Container not found" at start | Run `azd provision` and check the names. Don't fix it with broader permissions |
| Search results differ | Whether the account has full-text search |

In the code: [shared clients](../../src/backend/utils/cached_clients.py) and
[chat store](../../src/backend/services/session_store_cosmos.py).
