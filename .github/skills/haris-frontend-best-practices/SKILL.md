---
name: haris-frontend-best-practices
description: "Frontend implementation playbook for Haris AI React/TypeScript/Vite. Use for chat UX, AG-UI event handling, MCP iframe integration, accessibility, and performance-safe rendering. Triggers: ChatWindow, ChatBubble, McpAppFrame, streaming UI, rerender issues, frontend refactor."
argument-hint: "Describe component/flow, target behavior, and suspected regression surface."
---

# Haris AI frontend best practices

Use this skill for any non-trivial change in `frontend/src/**`. Run the
frontend commands from `frontend/`.

## What this skill enforces

- trace-first change planning
- accessibility-safe UI behavior
- AG-UI lifecycle correctness
- stable MCP app iframe embedding
- low-regression rendering updates

## Procedure

1. Run trace pass using `haris-serena-repo-trace`.
2. Build edit set and risk set.
3. Apply minimal component/hook changes.
4. Verify lint/build and runtime smoke.
5. Record evidence in the task response or pull request.

## Frontend guardrails

- Keep `ChatWindow` streaming state ownership explicit.
- Keep `ChatBubble` rendering pure; avoid hidden side effects.
- Keep `McpAppFrame` sandbox and event bridge behavior backward compatible.
- Preserve keyboard and screen-reader affordances.

## Verification matrix

- static: `npm run lint`
- build: `npm run build`
- runtime: `npm run dev` and exercise affected route

## References

- [React + TypeScript implementation checklist](./references/react-typescript-checklist.md)
- [AG-UI/MCP rendering safety checklist](./references/agui-mcp-safety-checklist.md)
