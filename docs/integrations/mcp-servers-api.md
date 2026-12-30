# MCP Servers API

For developers. To connect a server in the app, use the [Azure MCP guide](azure-mcp-identity.md).

All paths start with `/api/mcp-servers` and use Haris's normal sign-in and CSRF protection. The request and response
models are in [mcp_routes.py](../../src/backend/api/mcp_routes.py) and
[mcp_admin.py](../../src/backend/services/mcp_admin.py).

## Who may call what

- **Users** manage their own servers and can use connections an administrator published in their tenant and project.
- **Administrator endpoints** need an Entra user from the configured tenant. Password, demo and app-only sessions are
  refused.
- **Azure decides who may write.** Every write to a Foundry connection uses the caller's own token. The backend's
  identity is never a fallback, even when the caller's token fails.

The backend needs `ENTRA_API_CLIENT_ID`, `ENTRA_TENANT_ID`, `AZURE_CLIENT_ID`, `AZURE_AI_PROJECT_ENDPOINT` and
`FOUNDRY_PROJECT_RESOURCE_ID`. The last two must describe the same project. The caller needs read access to the
project, and `connections/read` and `connections/write` on it.

## Servers

| Endpoint | Purpose |
| --- | --- |
| `GET /` | Built-in servers and the caller's own servers, with their status |
| `POST /` | Add a server |
| `PUT /{key}`, `DELETE /{key}` | Change or remove a server |
| `POST /{key}/toggle` | Turn a server on or off |
| `POST /test` | Test settings without saving them |
| `POST /{key}/connect`, `POST /{key}/disconnect` | Test and connect, or disconnect, a saved server |
| `GET /foundry-connections` | Published connections the caller may use |

A server runs in the backend (`execution_mode: "local"`, the default) or in Foundry (`"foundry"`). A Foundry server
needs a published `project_connection_id`, 1 to 50 exact tool names and `streamable-http`. It has no credentials of its
own. Its stored approval mode is always `always`, but tools reviewed as read-only in `core/mcp_catalog.py` run without
asking. For a local server, `approval_mode` defaults to `always`.

Set `HARIS_REVIEWED_READS=ask` to require approval for catalog-reviewed reads. Explicit local `always` or `never`
settings and Foundry Toolbox approval rules are unaffected. Unknown values also require approval.

In `PUT`, a missing or `null` field keeps its value, except `project_connection_id: null`, which clears it. Send `""`
to clear a credential, `[]` to clear tools and `{}` to clear headers. To switch a server to `local`, clear all Foundry
fields in the same request.

## Connect a preset

`GET /connectors` lists the presets. The ARM preset fixes the address, audience, headers and reviewed tools, so a
request can't change them. For Microsoft Learn, turn on the built-in server instead.

`GET /admin/managed-identities` returns the project's identity. `GET /admin/existing-connections` returns matching
connections; `truncated: true` means the list is incomplete.

```http
POST /api/mcp-servers/admin/connect
Idempotency-Key: 74af015a-dde4-42bd-a05d-92259a83f23c
Content-Type: application/json
Authorization: Bearer <delegated-api-token>
```

```json
{
  "preset_id": "arm",
  "name": "Azure costs",
  "auth_type": "ProjectManagedIdentity",
  "project_connection_id": null,
  "allowed_tools": ["query_costs"],
  "expected_revision": null,
  "acknowledge_unverified": true
}
```

- `project_connection_id: null` creates a connection. An existing name continues with that one.
- `expected_revision` protects against publishing something that changed after your review.
- **Retry with the same key and the same body.** Use a new key only for a new decision.

| Field in the result | Meaning |
| --- | --- |
| `status` | `complete`, `partial` or `failed`. After `partial`, fix the cause and repeat the same request |
| `stage` | The last step: `authorize`, `resolve`, `verify_metadata`, `publish_remote`, `save_policy`, `save_owner_row` or `complete` |
| `next_request_ready` | The next chat can use the server. It doesn't prove that a tool call or cost query works |
| `discovery_status`, `cost_status` | Always `not_tested` here |
| `error` | `code`, `retryable` and `outcome_unknown` |

## Manage connections

These older endpoints still work. New clients should use `POST /admin/connect`.

| Endpoint | Purpose |
| --- | --- |
| `GET /admin/capabilities` | Whether setup is available to the caller. A hint, not a permission |
| `GET /admin/foundry-connections` | Drafts, approved and revoked connections |
| `POST /admin/foundry-connections` | Create a connection and save a draft. The name gets a random suffix |
| `POST /admin/foundry-connections/import` | Save an existing connection as a draft |
| `POST /admin/foundry-connections/{name}/test` | Check the settings. Discovers no tools |
| `PUT /admin/foundry-connections/{name}/approval` | Publish a subset of the reviewed tools, or revoke |

Importing, approving and revoking write a small policy to the connection's metadata in Azure and keep everything else.
Haris saves its own copy only after reading back the same policy. Approval can narrow the reviewed tools, never add
some. A revoked connection must be imported again. If creation fails halfway, the connection can exist in Azure
without a record in Haris: review it and import it.

Azure and Haris's storage don't share a transaction. Before each tool call Haris compares both, and blocks the call if
they differ or can't be read.

## Test results

A Foundry test reads the connection's address, asks Foundry to list the tools once, and never runs a tool. It takes at
most 25 seconds.

| Status | Meaning |
| --- | --- |
| `discovered` | Foundry listed exactly the allowed tools. The only status with `connected: true` |
| `configuration_validated` | The settings are right, but no tool list came back |
| `approval_required`, `authorization_required` | Someone must approve or grant access first |
| `target_mismatch`, `tool_mismatch` | The connection's address or tools differ from what was approved |
| `timeout`, `failed` | Try again, or check the server |

Even `discovered` doesn't prove that a tool can read your data.

## Errors

| Code | Meaning |
| --- | --- |
| 400, 422 | Invalid name, selection or request |
| 401, 403 | Not signed in with Entra, missing consent, or Azure refused the write |
| 404 | Unknown server or connection |
| 409 | The connection exists already, was revoked, or changed since your review |
| 502, 503 | Azure, the settings or the storage are unavailable. Nothing is allowed by default |

## Limits and storage

Haris keeps at most 100 connection records per project, including revoked ones, and 100 connect operations per user
and project. They are stored in the `mcpservers` Cosmos DB container, or in SQLite during development. With several
replicas you need Cosmos DB.

`HARIS_FOUNDRY_MCP_CONNECTIONS` is an older JSON list of connections. It still works, but a decision made in the app
always wins.

For `https://mcp.management.azure.com/`, the only allowed header is `{"x-mcp-toolset":"CostManagement"}`. The reviewed
tools are described by the
[publisher](https://github.com/Azure/Azure-Resource-Manager-MCP/blob/main/docs/CostManagementAndPricingTools.md).
