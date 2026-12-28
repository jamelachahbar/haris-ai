---
description: "Use for React/TypeScript frontend changes in frontend/src/. Covers route boundaries, streaming chat surfaces, MCP app UI hosting, and verification expectations."
applyTo: "frontend/**"
---

# Haris AI frontend conventions

## Architecture hotspots

- `frontend/src/main.tsx`: route bootstrapping and protected navigation
- `frontend/src/App.tsx`: shell/theme providers
- `frontend/src/components/ChatWindow.tsx`: streaming lifecycle and event handling
- `frontend/src/components/ChatBubble.tsx`: rendering of markdown, steps, MCP UI surfaces
- `frontend/src/components/McpAppFrame.tsx`: iframe host for MCP-provided HTML resources

## Change safety rules

- Streaming UX changes must preserve message ordering and "in-progress" rendering behavior.
- Keep chart-linked MCP UI behavior stable unless the task explicitly targets it.
- Avoid introducing expensive rerenders in `ChatWindow` and `ChatBubble`.
- Maintain dark/light theme support and existing token usage.

## Serena trace checklist for frontend tasks

1. Trace from route/page to component leaf.
2. Trace props and callback ownership through component boundaries.
3. Trace context dependencies (`AuthContext`, `ThemeContext`, `CopilotContext`).
4. Confirm side effects cleanup (`useEffect` subscriptions, timers, event listeners).

Prefer Serena MCP traces when available; otherwise use built-in code usage search.

## Verification

```powershell
npm run lint
npm run build
```

For chat/streaming tasks, also perform a quick local runtime smoke test with `npm run dev`.
