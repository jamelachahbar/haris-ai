---
description: "Use for frontend work in this repository. Defines Haris AI architecture boundaries, execution commands, issue-based workflow, and Serena-first repo tracing requirements."
applyTo: "frontend/**"
---

# Haris AI project instructions

## Mission context

The UI in `frontend/` is the React frontend for the Haris AI chat product, with MCP app hosting behavior and UX constraints from Copilot guidance. Root `azure.yaml` and `infra/` are authoritative for deployment.

Keep UI work anchored to the current request or GitHub issue and `CONTRIBUTING.md`.

## Scope boundaries

- Primary app code: `frontend/src/**`
- Infra/deploy code: root `infra/**`, `azure.yaml`, and workflow files
- Docs/process: `CONTRIBUTING.md`, component guides, and repo docs

Do not modify infra/deploy artifacts when the task is purely frontend behavior unless acceptance criteria explicitly require it.

## Required context read order

1. Current request or GitHub issue and acceptance criteria
2. `CONTRIBUTING.md`
3. Root `AGENTS.md` and `frontend/AGENTS.md`
4. Relevant files in `frontend/src/**`

## Serena-first tracing workflow

Before any multi-file edit, run a code trace pass.

1. Find entrypoint(s) for the behavior.
2. Trace symbol references/implementations across files.
3. Map state ownership and side effects.
4. List files that are in-scope and out-of-scope.

If Serena MCP server is available, use Serena tracing tools first.
If Serena is not available, use built-in semantic/code usage tools.

Record the trace summary in the task response or pull request.

## Quality gates

Run from `frontend/`:

```powershell
npm ci
npm run lint
npm run build
npm run test
```

For application changes, run the relevant tests plus lint and build. For
documentation-only changes, validate links, paths, and changed structured files.

## Code standards

- Keep edits minimal and localized.
- Preserve existing UX conventions in `.github/copilot-instructions.md`.
- Maintain accessibility attributes and keyboard operability.
- Avoid introducing dead code, unused imports, and commented-out blocks.
- Add comments only for non-obvious logic.

## Completion checklist

- Acceptance criteria implemented
- Serena/fallback trace performed and summarized
- Lint/build pass
- Decisions and verification reported in the task response or pull request
- Commit message references the issue when one exists
