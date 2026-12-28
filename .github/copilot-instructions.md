# Haris Contributor Guidance

Haris is an Azure FinOps assistant with a FastAPI backend, Microsoft Agent
Framework orchestration, MCP tools, and a React/TypeScript frontend.
Read applicable directory instructions and load the relevant repository skill
before changing its area. Keep edits focused; preserve existing public names,
skill IDs, API payloads, and compatibility import paths.

## Owning Boundaries

- [main.py](../src/backend/main.py) configures the application and registers
  routes. [API routes](../src/backend/api/routes.py) validate requests and
  delegate to services; keep business logic out of controllers.
- [Harness runner](../src/backend/services/harness/runner.py) owns agent
  orchestration and tool assembly. It uses Microsoft Agent Framework with
  Foundry Conversations/Responses for conversation continuity.
  [agent_runner.py](../src/backend/services/agent_runner.py) is the compatibility
  facade, not a separate implementation.
- [User functions](../src/backend/user_functions/) own tool computation;
  [MCP handlers](../src/backend/mcp_handlers/) own server integration. Reuse
  discovered schemas and existing bounded-output helpers.
- [Configuration](../src/backend/core/config.py) resolves model-aware prompts
  and `PROMPT_PATH`. Preserve both XML filenames documented in the
  [prompt guide](../src/backend/agent_instructions/README.md).
- [Catalog skills](../src/backend/skills_catalog/) provide progressively loaded
  guidance through `SkillsProvider`, `load_skill`, and `read_skill_resource`.
  Use Python tools for computation and side effects, not catalog guidance.

## Safety And Reliability

- Reuse [cached credentials and clients](../src/backend/utils/cached_clients.py).
  Do not construct credentials per request or log secrets, cookies, tokens,
  connection strings, or environment dumps.
- Preserve authentication, CSRF, and
  [owner/tenant context](../src/backend/services/owner_context.py). Claim and
  validate session ownership; scope stored data and tool access to the caller.
  Never replace tenant-scoped authorization with a process-global shortcut.
- Require explicit human approval for protected tool execution and destructive
  or billable writes. Keep approval continuation and SSE contracts synchronized
  between the backend and frontend. Do not autoapprove production requests.
- Query actual data for environment-specific answers. Disclose blocked sources
  and partial results; bound query rows and tool outputs.
- Reuse [retry helpers](../src/backend/utils/retry_handler.py) for transient
  failures and [tracing helpers](../src/backend/utils/tracing.py) for correlation.
  Telemetry, memory, and evaluation paths must fail soft rather than interrupt
  the user request.

## Development And Verification

Backend requires Python 3.12 (see its
[pyproject.toml](../src/backend/pyproject.toml)). From `src/backend/`:

```powershell
uv sync --extra dev
uv run uvicorn main:app --reload --host 127.0.0.1 --port 8080
.\.venv\Scripts\pytest.exe tests/unit/<focused-test-file>.py -q
```

Invoke `pytest.exe` directly on this Windows setup; `python -m pytest` is not
reliable here. For tools or skills, also verify assembly, skill loading, and one
representative request when the authorized environment permits it. The
[HTTP eval suite](../src/backend/evals/README.md) has separate prerequisites
and is not an offline unit-test substitute.

From `frontend/`, use `npm ci`, `npm run lint`, and `npm run build` for UI work.
Preserve accessible keyboard/focus behavior, light/dark themes, AG-UI ordering,
structured-block extraction, human-controlled approvals, and MCP iframe
sandboxing. Follow frontend-scoped instructions for implementation details.

For local demo startup and port options, follow
[local development](../docs/development/local-development.md). Demo auth bypass
is loopback-only development behavior, not production authentication.

For documentation-only changes, check local links, source-backed commands and
configuration claims, and `git diff --check` on touched files. Do not install
packages, collect HTTP evals, or contact cloud services merely to verify prose.
Report what was checked and what remains unverified.

## Deployment And Public Documentation

Use root [azure.yaml](../azure.yaml) and root
[infrastructure](../infra/main.bicep), not nested frontend deployment snapshots.
The root deployment workflow distinguishes provisioning from code deployment:
`azd up` provisions and deploys, `azd provision` applies infrastructure/environment
changes, and `azd deploy` updates application images. Deployment is a separately
authorized operation; documentation edits do not require it.

Keep customer documentation actionable and current. Use issues and pull requests
for planned work; do not publish private deployment histories, raw evaluation
transcripts, lab acceptance snapshots, handoff logs, or speculative plans.
Keep [security reporting](../SECURITY.md),
[known limitations](../docs/release/known-limitations.md), and
[experimental restrictions](../docs/release/experimental-features.md) visible.
Never imply production certification, compliance, or support guarantees without
an approved policy. Remove superseded guidance instead of maintaining public
historical recipes.
