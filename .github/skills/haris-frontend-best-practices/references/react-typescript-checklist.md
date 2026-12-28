# React + TypeScript checklist (Haris AI)

- Keep component props typed and narrow.
- Prefer `unknown` over `any`; decode API payloads at boundaries.
- Ensure effect cleanup for timers/listeners/subscriptions.
- Avoid repeated expensive parsing in render paths; memoize where warranted.
- Keep context updates scoped; avoid broad rerender cascades.
- Keep route-level code splitting for heavy panels.
- Preserve existing theme token usage and dark/light parity.
