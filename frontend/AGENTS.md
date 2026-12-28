# UI Agent Handbook

The repository-wide source of truth is [`../AGENTS.md`](../AGENTS.md). This
directory contains the React + TypeScript + Vite frontend under `src/`.
Use the root `.github/` agents, scoped instructions, and skills for frontend
work.

## Project Shape

Haris AI is a React + TypeScript + Vite frontend for an AI chat experience with MCP app rendering.

- `frontend/src/components/` — chat rendering, UX primitives, MCP app frame
- `frontend/src/pages/` — route-level screens (`chat`, `memory`, `sessions`, `skills`, `cost`)
- `frontend/src/contexts/` — auth/theme/tour state boundaries
- `frontend/src/hooks/` — chat and copilot orchestration hooks
- `frontend/src/services/` and `frontend/src/api/` — HTTP integration layer
- `frontend/src/utils/` — markdown, telemetry, UI block parsing

Deployment is owned by root [azure.yaml](../azure.yaml) and [infra/](../infra/).
Use the root [README](../README.md) for workspace setup.

## Primary Runtime Flow

1. `frontend/src/main.tsx` wires routes and auth-protected pages.
2. `frontend/src/App.tsx` applies Fluent theme and shell layout.
3. `frontend/src/components/ChatWindow.tsx` owns streaming state and event ingestion.
4. `frontend/src/components/ChatBubble.tsx` renders markdown + structured UI blocks.
5. `frontend/src/components/McpAppFrame.tsx` hosts MCP-provided HTML UI resources.

## Commands

Run these commands from `frontend/`:

Use Node.js 22.13+ within Node 22, the supported baseline for the locked Vitest
and jsdom engines. See [README.md](README.md) for release-line constraints.

```powershell
npm ci
npm run lint
npm run build
npm run test
npm run dev
```

`npm run test` runs Vitest unit tests. Focused commands and optional VS Code
discovery are in [docs/testing.md](docs/testing.md).

## Autonomous Task Protocol

For each task:

1. Read the current request or issue, `../CONTRIBUTING.md`, and this file.
2. Trace impact before editing:
   - locate entry components/routes
   - trace symbol usages and data flow
   - identify side-effect boundaries (SSE stream handling, auth, theme, MCP UI)
3. Implement smallest safe change.
4. For application changes, run relevant tests, lint, and build; smoke-test
   streaming or interaction changes locally. For documentation-only changes,
   validate links, paths, and structured examples without a full UI build.
5. Report decisions, trace evidence, and verification in the task response or pull request.

## Serena-First Trace Policy

If Serena MCP tools are available in the current client/runtime, use them first to:

- build symbol-level call/reference maps
- map cross-file impact before edits
- validate no orphan references after refactors

If Serena is unavailable, fall back to built-in semantic/code usage search tools.

Serena server configuration for this repo lives in `.vscode/mcp.json` with server id `haris-serena`.

## Agent Topology (No Loop)

The repo uses handoff-based orchestration instead of autonomous loops:

- `Haris AI Orchestrator`: coordinates execution and delegates by scope.
- `Haris AI Planner`: converts asks into task plans and acceptance criteria.
- `Haris AI Serena Tracer`: read-only impact mapping before implementation.
- `Haris AI Implementer`: general code execution with minimal change sets.
- `Haris AI Frontend Engineer`: specialist for `frontend/src/**`, AG-UI, and MCP UI rendering.
- `Haris AI Reviewer`: read-only acceptance and regression gate.

Standard flow: `Plan -> Trace -> Implement -> Review`.

Agents delegate to each other via `agents:` and `handoffs:` in their frontmatter.

VS Code discovers agents and MCP configuration from the monorepo root. Open the
repository root to load both backend and frontend context.

## Reusable Skills

- `.github/skills/haris-serena-repo-trace/SKILL.md`
- `.github/skills/haris-frontend-best-practices/SKILL.md`

## Guardrails

- Do not widen scope beyond the current request or issue.
- Keep chart-linked MCP UI behavior unchanged unless explicitly requested.
- Preserve accessibility and dark/light theme behavior.
- Prefer extraction + reuse over duplicating logic.
- Tests must exercise production code paths; do not reimplement logic in tests.
