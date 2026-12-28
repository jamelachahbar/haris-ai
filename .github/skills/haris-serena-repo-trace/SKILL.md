---
name: haris-serena-repo-trace
description: "Trace Haris AI code flow and impact before edits. Use when tasks involve cross-file changes, regressions, refactors, or unclear ownership. Serena MCP first, fallback to built-in usage/search tools."
argument-hint: "Describe behavior/symbol to trace, expected flow, and change risk."
---

# Haris AI Serena trace workflow

Use this skill before implementing medium or large tasks.

## Goal

Build an evidence-based change map so edits stay localized and regressions are caught early.

## Inputs to collect

- Current request or GitHub issue and acceptance criteria
- Current implementation and relevant pull request context
- Target behavior/symbol(s)
- Known error or regression symptoms

## Step 1: Build entrypoint map

Start from route/page and identify first owner component/hook.

Typical Haris AI entrypoints:
- `/chat` -> `frontend/src/components/ChatWindow.tsx`
- `/memory` -> `frontend/src/pages/MemoryPanel.tsx`
- `/sessions` -> `frontend/src/pages/SessionsPanel.tsx`
- `/skills` -> `frontend/src/pages/SkillsPanel.tsx`
- `/mcp-servers` -> `frontend/src/pages/McpServersPanel.tsx`
- `/cost` -> `frontend/src/pages/CostPanel.tsx`

## Step 2: Trace symbol graph

Serena-first path:
- Find definition(s) of target symbol(s)
- Find references/usages across repo
- Capture call/callback chain
- Capture state owner and mutation points

Fallback path (if Serena unavailable):
- Semantic search for behavior and terms
- Code usage lookup for symbols
- Regex search for event/message names

## Step 3: Build impact classification

Classify files into:

- `Direct edit set`: must change
- `Indirect risk set`: likely regression risk, verify only
- `Out of scope`: explicitly untouched

For each direct file, record why it is included.

## Step 4: Define verification matrix

Map each changed area to checks:

- Build/type/lint checks
- Local UX checks (especially chat streaming/MCP iframe rendering)
- Regression checks for adjacent behavior

## Step 5: Record evidence

Before code edits, provide a concise trace note in the task response or pull request:

- traced symbols
- direct edit set
- indirect risk set
- verification matrix

## Output format

Return a short trace report:

```markdown
## Trace Report: <task-id>

Target behavior:
- ...

Direct edit set:
- path: reason

Indirect risk set:
- path: risk

Out of scope:
- ...

Verification:
- lint/build
- focused runtime checks
```

## Haris AI-specific pitfalls

- Streaming state can cause UI to render in prior message bubbles if message-commit timing is ignored.
- MCP app rendering has dual surfaces (inline chart-linked and standalone); verify both paths.
- Theme propagation impacts iframe-hosted experiences and core chat surfaces.
- `npm test` runs Vitest. Use focused tests for the affected behavior and report skipped cases explicitly.
