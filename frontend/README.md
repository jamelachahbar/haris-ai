# Haris Frontend

This directory contains the React, TypeScript, and Vite frontend service for
the Haris AI monorepo. The root [README](../README.md), [`azure.yaml`](../azure.yaml),
and [`infra/`](../infra/) are authoritative for workspace setup and deployment.

## Local Development

Supported baseline: Node.js 22.13 or newer within Node 22. The locked Vitest
requires Node 22.12+ and jsdom requires Node 22.13+ on that release line; Node 18
and 20 are not supported for the complete frontend test toolchain. For other
Node release lines, check the engines in [package-lock.json](package-lock.json).

Run from `frontend/`:

```bash
npm ci
npm run dev
```

Run the backend separately from `src/backend`; see the root README for its
configuration and startup steps.

## Validation

```bash
npm run lint
npm run build
npm test
```

`npm test` runs the existing Vitest unit tests. See the
[unit test guide](docs/testing.md) for focused commands and optional
VS Code discovery, and the [tool approval guide](docs/approvals.md)
for the human-controlled streaming contract.

The build uses the TypeScript 7 compiler (`tsc` via `@typescript/native`).
The `typescript` dependency exposes the TypeScript 6 API used by ESLint.

## Feature Availability

Action Center, Weekly Insights, and Savings Ledger use backend-provided
capabilities and are hidden by default. These features are experimental and
development-only; do not enable or use them in production or with production
data. UI visibility is not authorization; the backend enforces each feature gate. See
[`docs/release/experimental-features.md`](../docs/release/experimental-features.md)
for the current rollout posture and release requirements.
