---
name: haris-backend-development
description: >
  Use this skill whenever working on the Haris Python backend, FastAPI
  routes, Agent Framework runner, local or MCP tools, catalog skills, Cosmos DB
  persistence, Azure configuration, deployment, tests, or backend debugging.
  Also use it for requests to add a tool, add a skill, change agent behavior,
  fix profile memory, session review, skill approvals or the leaderboard,
  troubleshoot a backend endpoint, or
  review backend code in VS Code with GitHub Copilot.
---

# Haris Backend Development

Use this skill for backend changes in `src/backend/`. It combines the local
architecture with disciplined Copilot coding-agent workflow patterns inspired
by the community `github/awesome-copilot` collection: inspect locally, make a
small testable change, validate immediately, and keep evidence attached to the
change.

## Scope

Owns:

- FastAPI routes, dependencies, models, and middleware.
- Agent Framework construction, instructions, context providers, and runners.
- Local Python tools in `user_functions/`.
- MCP discovery and tool wrappers in `mcp_handlers/` and `services/`.
- Catalog skills in `skills_catalog/`.
- SQLite/Cosmos durable stores and owner/tenant boundaries.
- Azure configuration, Bicep-facing environment variables, and deployment checks.
- Unit, integration, and focused smoke tests.

Do not broaden a backend task into frontend, infrastructure, or unrelated cleanup
unless the backend contract requires it.

## Repository Anchors

Start from the nearest concrete anchor:

| Concern | Primary location |
|---|---|
| Agent lifecycle and tool assembly | `src/backend/services/harness/runner.py`, `tool_registry.py`; `services/agent_runner.py` is a compatibility facade |
| Agent instructions | `src/backend/agent_instructions/haris_agent.xml` and `haris_agent-gpt4.xml` |
| Catalog and approvals | `src/backend/skills_catalog/`, `services/skill_catalog.py`, `services/skill_store.py`, `api/skill_factory_routes.py` |
| Private evidence and review | `src/backend/services/tool_steps.py`, `session_review.py`, `review_worker.py` |
| FastAPI route | `src/backend/api/<name>_routes.py` |
| Stateless agent tool | `src/backend/user_functions/` |
| Cached Azure clients | `src/backend/utils/cached_clients.py` |
| Owner and tenant context | `src/backend/services/owner_context.py` |
| Cosmos stores | `src/backend/services/*_cosmos.py` |
| Infrastructure | `infra/main.bicep`, `infra/modules/` |
| Backend tests | `src/backend/tests/unit/`, `src/backend/tests/integration/` |

Before editing, state one local hypothesis about the controlling code path and
one cheap check that could disprove it. Then make the smallest reversible edit.

## Standard Workflow

1. **Check state**: inspect `git status`, current branch, and nearby tests. Never
   revert unrelated user changes.
2. **Trace ownership**: follow the request from route to service to store/tool.
   If a file only forwards data, step to the nearest function that computes or
   mutates it.
3. **Preserve contracts**: keep existing public names, response shapes,
   environment variables, and fallback behavior unless the task explicitly
   changes them.
4. **Edit narrowly**: use `apply_patch`; avoid drive-by formatting and comments
   that merely narrate obvious code.
5. **Validate immediately**: after the first substantive edit, run the narrowest
   relevant test, type check, lint, or compile command before reading broadly or
   making adjacent edits.
6. **Check failures locally**: repair the same slice and rerun the same command.
   Only widen scope after the focused check is green or clearly blocked.
7. **Finish with evidence**: report changed files, commands run, results, and
   any deployment or environment limitation.

## Agent, Tools, and Skills

### Agent construction

- Add local Python tools to `_build_tools_list()` in `services/harness/tool_registry.py` only when
  they are stable, typed, and safe to expose to the model.
- Keep tools stateless where possible. Put business logic in a service or user
  function, not in a route handler or tool wrapper.
- Preserve MCP tool schemas discovered from the server. Do not hand-copy a
  schema that the MCP server already publishes.
- Use `retry_with_exponential_backoff` for transient Azure/Foundry calls.
- Use cached clients from `utils/cached_clients.py`; do not create an Azure
  credential or SDK client per request.
- Bound tool output and return actionable errors. Never leak tokens, keys,
  cookies, connection strings, or full environment dumps.
- For writes, require explicit user intent in the agent instructions and make
  the tool idempotent where practical.

### Catalog skills

A catalog skill is guidance loaded by `SkillsProvider`, not a Python tool.
Create `src/backend/skills_catalog/<lowercase-name>/SKILL.md` with:

- Clear trigger conditions and non-triggers.
- Required tool sequence and safe defaults.
- Expected inputs and output shape.
- Failure and partial-result behavior.
- One or two concise examples grounded in this repo.

Keep secrets and customer data out of guidance, reasons and examples. Match the
folder name in YAML `name`, supply `description` and a nonempty body. For a
packaged change, update `src/backend/skills_catalog.manifest.json` for the skill
and resources (SHA-256 after CRLF to LF normalization). Only verified entries
load. Never write runtime content into the package.

- Build one tenant snapshot with `SkillsProvider(skills=...)`, not `skill_paths`.
  Active overrides keep the packaged path and resources. Skip invalid entries,
  keep the last good snapshot on failure and invalidate locally on promotion or
  retirement. Other replicas refresh on access after 60 seconds.
- Route `propose_new_skill` and `propose_skill_update` through the factory and
  shared authoring validation. Check names and descriptions before creating.
  Fail on model errors; never substitute a template or activate a draft.
- Verify the authenticated tenant and enforce `SKILL_ADMINS` server-side for
  promote, reject, retire and leaderboard improvement. Empty denies all four.
  Only the owner can explicitly `/share` an eligible private create or update
  draft (`confirm_share: true`). Sharing creates a new tenant proposal, not approval.
- Review the exact text, reason and update diff against the original. Bind
  decisions to category, name, proposal ID and specific ETag; retire by active
  revision. Reject stale bases and require fresh review on `409`. Retirement of
  an override restores the built-in. See [review contracts](../../../docs/operations/reusable-skills.md).

### Agent instructions

Preserve both model-specific prompts and `PROMPT_PATH`. Change instructions only
when a skill or tool description cannot express the behavior. Keep routing deterministic:

- Query actual Azure data for environment-specific questions.
- Call the documented reference tool before generating KQL where required.
- Disclose blocked or partial data sources.
- Confirm destructive or billable writes before execution.
- Keep responses concise and aligned with the existing output contract.

## FastAPI Rules

- Routes validate input and delegate to services.
- Use Pydantic request/response models for public JSON contracts.
- Preserve authentication and CSRF dependencies on protected routes.
- For `POST /api/approval-response`, require explicit consent for the whole
  batch and exact ordered, unique `request_ids`. Never replay a stale decision.
- For feedback, bind `message_id` to the server's terminal `reply_id` and
  `reply_seq`. Legacy `message_index` is the assistant ordinal, not UI order.
- Return consistent HTTP errors with useful, non-sensitive details.
- Keep synchronous Azure SDK calls off async hot paths when they can block; use
  the existing project pattern rather than inventing a second execution model.
- Add a route test for new status codes, auth behavior, and response shape.

## Cosmos DB Rules

- Use the existing shared `CosmosClient` and `get_cosmos_container()` helper.
- Use managed identity/RBAC in Azure; never introduce account keys into source or
  committed environment files.
- Scope private records by owner and tenant. Sessions use `/session_id`, not
  `/ownerId`. Keep profile notes in `memory`, tenant guidance in `skills` and
  private loads separate from tenant metrics within `skilleval`.
- Make event writes idempotent with deterministic IDs and `create_item`/409 or
  `upsert_item` as appropriate.
- Add composite indexes for equality-filter plus `ORDER BY` queries. Put the
  filtered property first in the order, matching the local Cosmos guidance.
- Preserve local `SKILL_EVAL_DB` for sessions, memory, MCP, runtime skills and
  evaluation. Never fall back to local storage in production or staging.
- Test Cosmos stores with a fake container; do not require live Azure credentials
  for unit tests.

## Memory, Review and Leaderboard

- Keep Foundry conversation continuity. Send available profile changes as
  ephemeral user context (`EPHEMERAL_KEY`) on start, recreation or change,
  never as instructions, agent version input or authorization. `forget(note)`
  requires confirmation of a unique unchanged note.
- Capture one sanitized `tool_step` per completed call across both streams,
  outside message counts. Cap arguments at 1,000 characters; no results or raw
  errors. Test `session_search` and `session_scroll` on both stores: words and
  quoted phrases, all then any, warning and scoped substring fallback. No vectors.
- Keep review off the stream path. Trigger after 10 stored user messages or
  steps, or once per downvoted skill-used reply. Exclude demo, evidence and job
  runs. Renew the session lease before writes; advance only on success. One
  no-tool call per batch, 30,000 input characters, up to three profile edits,
  one check per included version and at most one proposal. Skip oversized skills
  with their evidence. Treat all inputs as data, never authority.
- Trace successful `load_skill` through `record_load`, and committed feedback
  through `schedule_rating`. Count distinct chats per skill and move changed
  votes per reply. `GET /api/skill-eval/scoreboard` ranks by chats; current
  checks exclude `unclear`. Test the [filter boundaries](../../../docs/operations/reusable-skills.md#skill-leaderboard).
  `POST /api/skill-eval/improve` creates an update proposal only.
- Keep raw IDs, chat text and feedback out of team metrics. Preserve keyed
  replacement of checks and atomic marker/counter writes. Verify signing key
  presence only; see [persistence and rotation](../../../docs/operations/cosmos-db.md#metrics-and-signing).

## Testing Matrix

Choose the smallest applicable set from the repository root:

```powershell
# Skill lifecycle and loading
src\backend\.venv\Scripts\pytest.exe src/backend/tests/unit/test_skill_factory_routes.py src/backend/tests/unit/test_skill_store.py src/backend/tests/unit/test_skills_provider.py -q

# Reviews, metrics and feedback
src\backend\.venv\Scripts\pytest.exe src/backend/tests/unit/test_review_worker.py src/backend/tests/unit/test_skill_eval_isolation.py src/backend/tests/unit/test_session_feedback_routes.py -q

# Bicep change
az bicep build --file infra\main.bicep --stdout | Out-Null

# FastAPI smoke check
Invoke-WebRequest http://127.0.0.1:8080/health -UseBasicParsing
```

Use `pytest.exe` directly on Windows. For documentation-only changes, check
links, structured examples, frontmatter and `git diff --check` offline.

## Deployment Rules

- `azd deploy` updates images; it does not synchronize Bicep environment
  variables. Use `azd provision` after infrastructure or environment-variable
  changes.
- Before deployment, compile Bicep and run focused tests.
- Verify `/health` after deployment.
- Check required store readiness separately from optional tenant metrics. Use
  an authorized scoreboard request only when live checks are in scope.
- Never claim production success from a local build alone.

## Failure Handling

| Symptom | First check | Likely action |
|---|---|---|
| Skill never appears | Manifest, active tenant revision and snapshot | Check validation warnings and refresh time |
| Scoreboard is empty | Tenant context, active catalog and optional evaluator | Check `SKILL_EVAL_BACKEND` and store availability |
| Missing counts or checks | Successful loads, confirmed reply evidence and key presence | Check worker failures; do not infer historical counts |
| Cosmos returns 403 | Data-plane RBAC | Check Cosmos Built-in Data Contributor on backend UAMI |
| Cosmos query fails | Filter/order/index shape | Align composite index and `ORDER BY` prefix |
| Tool missing | Tool assembly/cache | Inspect `_build_tools_list()` and clear MCP/agent cache |
| 401/403 from UI | Auth cookie and CSRF header | Check `withCredentials`, proxy, and auth dependency |
| Azure deploy appears unchanged | Provision versus deploy | Run `azd provision` for Bicep/env changes |
| Tests fail during import | Interpreter/environment | Use project venv; avoid changing unrelated dependencies |

## Output Contract

For completed work, report:

1. Root cause or controlling path.
2. Files changed, with the public contract preserved or explicitly changed.
3. Focused validation commands and results.
4. Deployment steps if infrastructure or environment variables changed.
5. Remaining risk or unverified external dependency.

## Post-Run Reflection

After a substantial backend task, record one concise learning in the session or
repository memory when it is reusable: a failed command, a framework quirk, a
Cosmos query/index rule, or a repository convention. Do not record secrets or
one-off customer data.

## References

- [Cosmos DB best practices](../cosmosdb-best-practices/SKILL.md)
- [Cosmos NoSQL query generation](../cosmosdb-nosql-query-generation/SKILL.md)
- [Cosmos NoSQL query editor](../cosmosdb-nosql-query-editor/SKILL.md)
- [GitHub Awesome Copilot](https://github.com/github/awesome-copilot)
- [VS Code Copilot customization](https://code.visualstudio.com/docs/copilot/copilot-customization)
