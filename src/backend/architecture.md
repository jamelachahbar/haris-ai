# Backend Architecture

The backend is a FastAPI application. Routes enforce authentication and feature
access, then delegate work to services, stateless agent tools, and configured
MCP clients. The browser-facing streaming contract is shared through
[`contracts/sse-contract.schema.json`](../../contracts/sse-contract.schema.json).

## Streaming failures

SSE contract version `1.0` adds optional `tool_result.status` (`completed` or
`failed`). Older consumers can still use the content field. The chat progress
surface preserves failed steps through subsequent assistant text and approval
continuations, with a terminal “Finished with errors” summary.

Model throttling is formatted consistently by the harness and route fallbacks.
Only genuine Retry-After seconds/HTTP dates or millisecond retry headers produce
a displayed delay; no whole-run retry is introduced after tools have executed.
Explicit MCP `isError` results count as failed tool steps. Error diagnostics
include only allowlisted status/category/retry metadata, not arbitrary server
payloads. Unknown MCP causes use a generic recovery message rather than guessing
permissions from unrelated numbers or timestamps.

## Boundaries

| Area | Responsibility |
|---|---|
| `main.py`, `api/` | App lifecycle, middleware, route registration, request validation |
| `auth/`, `services/owner_context.py` | Session/CSRF checks and per-request owner/tenant context |
| `services/` | Agent orchestration, feature policy, conversation flow, stores, and jobs |
| `user_functions/` | Read-oriented FinOps tools such as ADX, Resource Graph, and cost analysis |
| `mcp_handlers/` | Connections to configured external MCP servers |
| `tests/unit/`, `tests/integration/` | Isolated behavior tests and explicitly marked external-service tests |

## Runtime Flow

```mermaid
flowchart LR
    UI[React frontend] --> API[FastAPI routes]
    API --> AUTH[Auth and feature policy]
    AUTH --> SERVICES[Service layer]
    SERVICES --> TOOLS[Local FinOps tools and MCP clients]
    TOOLS --> SOURCES[Foundry, ADX, Cost Management, Resource Graph]
    SERVICES --> STORE[SQLite locally or configured Cosmos stores]
    SERVICES --> SSE[SSE response contract]
    SSE --> UI
```

Action Center, Weekly Insights, and Savings Ledger are default-off features.
Their backend policy is authoritative; UI visibility is not an authorization
boundary. See [feature release readiness](../../docs/release/experimental-features.md)
for configuration and rollout constraints.

For setup and deployment, follow the root [README](../../README.md) and
[`azure.yaml`](../../azure.yaml); the root `infra/` directory owns shared
deployment infrastructure.
