# AG-UI and MCP safety checklist (Haris AI)

- Validate AG-UI step lifecycle ordering in UI surfaces.
- Do not render standalone MCP UI in prior bubbles during active stream.
- Keep chart-linked and standalone MCP UI paths both tested.
- Preserve iframe sandbox constraints and origin checks.
- Keep host <-> iframe postMessage handling explicit and typed.
- Ensure fallback rendering remains functional when MCP resource calls fail.
- Verify no regressions in approvals, typing indicators, and thinking/progress surfaces.
