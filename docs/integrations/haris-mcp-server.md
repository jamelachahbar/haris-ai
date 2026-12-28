# Haris MCP Server

Haris can expose FinOps capabilities through an MCP server. This is separate
from the external MCP integrations that Haris consumes.

## Local Stdio

From the backend directory:

```powershell
uv run python -m mcp_server
```

Example VS Code MCP entry for a local checkout:

```json
{
  "servers": {
    "haris-finops": {
      "type": "stdio",
      "command": "uv",
      "args": [
        "--directory",
        "${workspaceFolder}/src/backend",
        "run",
        "python",
        "-m",
        "mcp_server"
      ]
    }
  }
}
```

Run the process under an appropriately restricted local identity. Stdio does not
use the optional HTTP bearer-token configuration below.

## HTTP Transport

The FastAPI application can mount Streamable HTTP at `/mcp` with
`HARIS_MCP_HTTP_ENABLED=true` and a non-empty `HARIS_MCP_HTTP_TOKEN`. Requests
require `Authorization: Bearer <token>`; missing token configuration fails closed.
Store and transmit the token securely and use HTTPS outside loopback.

A shared token is not per-user identity propagation. Do not expose this endpoint
to an audience that should have different downstream data permissions without
an appropriate authorization design.

## Capabilities and Restrictions

The server provides `ask_finops`, `get_kpis`, `list_insights`, and
`propose_action`, subject to configuration and feature policy. A proposal does
not execute or approve an action.

Action Center and Weekly Insights remain experimental and development-only.
Preview allowlists require a user identity that shared-token MCP does not
provide, so preview mode does not enable its insight/proposal tools. A `public`
feature mode is not production approval. See
[experimental features](../release/experimental-features.md).

For proactive scheduling, persistence, refresh behavior, and worker safety, use
the [weekly digest guide](../operations/weekly-digest-job.md). Do not run a second
calendar scheduler alongside scheduled jobs without reviewing ownership and
duplicate-dispatch behavior.