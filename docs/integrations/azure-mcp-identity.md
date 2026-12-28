# Azure MCP Identity and Access

The Azure MCP integration provides configured Azure tools to Haris. Tool
discovery and a read-only tool configuration do not establish per-user Azure
authorization boundaries.

## Current Identity Boundary

The configured remote Azure MCP server uses its service identity for Azure
access. It does not currently exchange each Haris user's token for delegated
Azure access. Users can therefore receive data accessible to that integration
identity, subject to the application's controls and tool configuration, rather
than being limited automatically to their own Azure RBAC permissions.

Before enabling an integration, review its identity, allowed tools, Azure role
assignments, accessible subscriptions/scopes, and intended application audience.
Use least privilege. Do not treat a successful sign-in to Haris as proof of
per-user isolation in every downstream integration.

## Remote Server Authentication

The infrastructure module configures an Entra application and service-to-service
access for the remote server. Inbound authentication to the MCP endpoint and
the server's outbound Azure permissions are separate concerns. Review both.

The root [Azure MCP module](../../infra/modules/azure-mcp.bicep) is the source of
truth for the integration's current authentication configuration. Do not change
token version, issuer, audience, or permissions independently without validating
the caller and server together.

## Optional Foundry-Hosted MCP Execution

`HARIS_MCP_EXECUTION` defaults to `foundry` (allowed values: `foundry`, `local`).
With no nonblank `HARIS_FOUNDRY_MCP_SERVERS` configuration, Haris registers the
built-in Microsoft Learn server as a native MCP tool only when its endpoint is
exactly `https://learn.microsoft.com/api/mcp`, with no backend headers, Toolbox
routing, or authentication other than absent/`none`. Foundry calls this public
endpoint directly without a project connection. Its fixed read-only allowlist
is `microsoft_docs_search`, `microsoft_docs_fetch`, and
`microsoft_code_sample_search`.

Other MCP servers and local Python functions retain their existing local
execution paths. If Learn is absent or its endpoint/authentication changes,
Haris does not synthesize a replacement native entry. Learn routed through a
Foundry Toolbox remains on the existing local Toolbox path.

The optional `HARIS_FOUNDRY_MCP_SERVERS` backend environment variable replaces
automatic selection with an explicit set of native built-in servers. Other
servers stay local unless explicitly configured with a connection and allowlist.
Set it to `{}` to disable automatic native selection. Set
`HARIS_MCP_EXECUTION=local` for a global rollback to local execution; this takes
precedence even over malformed explicit native JSON.

For example, after creating an appropriate remote-tool connection in the same
Foundry project, configure a Microsoft Learn pilot from PowerShell before
starting the backend:

```powershell
$env:HARIS_FOUNDRY_MCP_SERVERS = '{"microsoft_learn":{"connection_id":"<existing-foundry-connection-name>","allowed_tools":["microsoft_docs_search"]}}'
```

Each key must match a built-in `MCP_SERVERS` key. Each value requires an existing
Foundry connection name or ID and a nonempty allowlist of exact MCP tool names.
Credentials belong in the Foundry connection, not this environment variable.
The configured server URL must be an HTTPS MCP endpoint reachable from Foundry.
The connection must authenticate to that server with the correct audience and
permissions; the backend's credentials are not forwarded or inherited.

Native servers are not also registered as local function wrappers. Their calls
always require explicit human approval, using Haris's existing approval UI.
Changing a native endpoint, connection, or tool allowlist invalidates a pending
approval. Built-in per-owner disable overrides still apply; if those overrides
cannot be read, native servers are disabled rather than enabled by default.

Beyond public Learn, this mode supports shared, administrator-configured service
integrations, not per-user OAuth/OBO propagation. Review the intended audience
and downstream identity permissions before enabling those integrations.
Approval does not replace authorization.
Custom user-added servers default to local execution. They may opt into native
execution only through the administrator policy below. Toolbox servers,
servers with backend-specific authentication headers, and caller-scoped
authentication remain on the local path. Selecting an unsupported native
configuration is rejected, not silently migrated. MCP
prompts and embedded MCP app/resource UI are not supported on the native path;
keep servers that need those features local. Remote servers must bound their
own outputs because native execution bypasses Haris's local output wrappers.

For a deployed backend, set these variables on the backend Container App through
your approved configuration process. Restart the backend and use a new chat
after changing them. Removing `HARIS_FOUNDRY_MCP_SERVERS` restores automatic public
Learn selection, not all-local execution, unless `HARIS_MCP_EXECUTION=local`
remains set. This is not a guarantee of compatibility with every model deployment;
validate the selected model, any configured connection, approval/rejection, and
one representative allowed tool before broader rollout.

### Administrator Policy for Custom Native Servers

Catalog ownership does not authorize changes to shared Foundry connections.
Setup requires a server-verified delegated Entra caller in the trusted tenant.
Azure authorizes each actual connection write using that caller's request-local
OBO credential. `HARIS_MCP_ADMIN_PRINCIPALS` and its legacy encoded transport do
not grant or deny backend setup authority. No permission-list matching or
unchanged write is used as an authorization probe.

Backend configuration uses existing Entra/OBO and project settings:

- `ENTRA_API_CLIENT_ID`, `ENTRA_TENANT_ID`, and `AZURE_CLIENT_ID` must support the
	existing federated OBO exchange. The API application needs the standard Entra
	delegated ARM `user_impersonation` permission and required consent; the existing
	federated credential lets the backend UAMI authenticate that API application.
	This is not a backend ARM permission fallback. Missing consent fails closed.
- `ENTRA_TENANT_ID` and the existing `AZURE_AI_PROJECT_ENDPOINT` (legacy
	`PROJECT_ENDPOINT`) pin the trusted tenant and runtime project.
- `FOUNDRY_PROJECT_RESOURCE_ID`: explicit ARM ID of that same project:
	`/subscriptions/<subscription-uuid>/resourceGroups/<group>/providers/Microsoft.CognitiveServices/accounts/<account>/projects/<project>`.
	There is no request field for selecting another project, subscription or identity.

Admin setup requires a server-verified delegated Entra bearer token matching
the configured tenant and a pinned project. Password cookies, breakglass,
demo sessions, app-only tokens, usernames, UI flags, and the backend managed
identity do not grant admin authority. Ordinary authenticated users may select
only published connections in their trusted tenant/project.

The delegated caller needs project-scoped
`Microsoft.CognitiveServices/accounts/projects/read`,
`Microsoft.CognitiveServices/accounts/projects/connections/read` and, for
create/import/approve/revoke, `Microsoft.CognitiveServices/accounts/projects/connections/write`.
Only Azure's actual write result establishes write authority; a successful GET
does not. No `listsecrets` permission is used. Test validates metadata using OBO
reads only. Separately, the **project system-assigned
managed identity** needs the downstream resource permissions (for example Cost
Management read access at the intended Azure scopes). Backend management RBAC
does not grant that downstream access or authorize a Haris user as an admin.
This flow neither creates identities nor assigns RBAC or consent. Admin ARM
transport never uses the backend managed identity, even after an OBO failure,
and does not depend on Action Center's execution mode or broaden its scopes.
Neither downstream ARM managed-identity support nor a successful live cost query
is established by metadata validation; verify both in the intended environment before
rollout. The template does not broaden backend or project-identity roles for this
feature, and it never assigns permissions to an unrestricted user.

Management reads verify that the ARM project's endpoint matches the configured
data-plane endpoint and its system-assigned identity belongs to the trusted
tenant. Connection metadata must match `RemoteTool`, `ProjectManagedIdentity`,
target URL and supplied audience. Runtime data-plane target readback uses
`include_credentials=False`; admin operations use only delegated ARM reads/writes.
Use the unified Connect API below for new ARM setup. Its server-owned preset
pins the publisher-advertised API audience, not the ARM management audience or
an OAuth `/.default` scope. The backend separately requests
`https://management.azure.com/.default` for delegated management operations;
this token scope is never substituted for the connection audience.

Legacy manual create/import APIs remain compatible for existing clients. Create
accepts a 1-80 character base and appends `-` plus 12 random hexadecimal
characters; import accepts an exact existing name of 1-100 characters. Both
use ASCII letters/digits/underscore/hyphen, starting alphanumeric. Creation
GETs before PUT, proceeds only after 404, and saves an unpublished draft only
after matching readback. Existing names return 409 rather than being overwritten.
Connect instead uses a deterministic operation-scoped name and publishes the
explicitly reviewed policy as part of the compound request.

**Import/register, approve, and revoke are connection metadata writes**, not
read-only operations. After verifying the existing connection, they PATCH
`properties.metadata` plus its unchanged `authType`, using the installed
management SDK's update contract (`2025-06-01`). Connection metadata is a custom
string map. Unrelated metadata is preserved; target, audience, credentials,
network and sharing fields are never submitted for update. There is no
credential read/copy or secret-list call. The namespaced JSON policy contains
version, state, reviewed tool/header caps, tenant/project scope, connection ID,
audience, URL, revision nonce, and actor IDs. Every explicit decision gets a
fresh revision. Matching remote readback is required before local persistence.

A Reader may see setup but a write 403 cannot change shared drafts, publish or
revoke policy. A revoked
record, whether it retains full metadata or is a bare tombstone, can be
reimported only after the same trusted project, identity, connection target,
authentication and audience checks. Reimport saves a new unpublished draft
with the supplied reviewed tool cap; explicit approval is still required.
Existing draft or approved records return 409 without replacement.
A failed/partial create can leave an external connection behind without
a Haris record; an administrator must review it and explicitly import it.
GET-before-PUT is not atomic conditional creation: a concurrent actor could
create the same suffixed name between requests. The suffix reduces collision
risk but does not eliminate that race. There is no external delete endpoint.

Decisions persist in a separate SQLite table or a dedicated bounded document in
the existing `mcpservers` Cosmos container. A deterministic tenant/project
partition shares approvals across users without changing ordinary owner CRUD.
Cosmos writes use ETags; SQLite writes are transactional. At most 100 records
(including tombstones) are retained per project. There is no tombstone deletion
API. Multi-replica deployments require the Cosmos backend for shared durability.

Legacy `HARIS_FOUNDRY_MCP_CONNECTIONS` remains supported as an optional JSON
mapping. For example:

```json
{
	"arm-cost-management": {
		"url": "https://mcp.management.azure.com/",
		"allowed_tools": ["query_costs"]
	}
}
```

Durable decisions override this mapping by name: approved records replace its
cap, drafts suppress it, and revoked tombstones prevent resurrection. New
revocation requires a verified remote metadata write, including for legacy
names. A missing/unavailable connection or denied write leaves local policy
unchanged; it cannot create a tombstone without Azure write authority.
With a configured trusted tenant, missing/wrong caller tenant exposes no choices;
unavailable or invalid durable storage fails closed, without falling back to
legacy grants. Without a trusted tenant configured, only the legacy policy is
available; admin setup is disabled.

New admin setup supports only reviewed ARM CostManagement and Microsoft Learn
read-only presets. ARM names are `query_costs`, `query_aks_costs`, `forecast_costs`,
`list_dimensions`, `list_budgets`, `get_budget`, `list_alerts`,
`list_benefit_utilization`, `get_benefit_recommendations`,
`list_reservation_transactions`, and `get_retail_prices`, from the publisher's
[tool documentation](https://github.com/Azure/Azure-Resource-Manager-MCP/blob/main/docs/CostManagementAndPricingTools.md).
Learn uses the three names listed above. Unknown endpoints/names, wildcards,
generic resource actions and writes such as `create_budget` are rejected.
Legacy ARM aliases `cost_query`, `get_budgets`, `get_cost_forecast`, and
`get_cost_details` remain accepted for existing configurations only; they are
not verified remote names and are not offered by new admin setup. Nothing
silently expands a cap to all server tools.

For `https://mcp.management.azure.com/`, the only permitted nonempty static
header dictionary is `{"x-mcp-toolset":"CostManagement"}`. Other endpoints
cannot supply static headers. ARM endpoint variants with paths, queries,
credentials, fragments, explicit ports, or a trailing DNS dot are rejected.
Bearer tokens, backend Entra audiences/scopes, wildcard tools, and write tools
such as `create_budget` are rejected in native mode. Native custom servers
require `streamable-http`, an explicit nonempty tool allowlist, and always-on
human approval. Approval does not confer per-user downstream authorization.

Missing, malformed, or revoked administrator policy fails closed at save,
test, and runtime. Policy changes alter runtime fingerprints and invalidate
pending native approvals. New records include `publication_revision`; runtime
reads must match the remote marker to the stored approved cap and revision
before cached tools or pending approvals can execute. A remote draft/revoke,
missing required proof, malformed marker, drift or failed read denies execution,
including after a successful cloud update followed by local-save failure.
Markerless legacy approvals remain compatible; a remote marker on a legacy
record is never ignored. Checks are bounded snapshots: another actor can change
the connection after readback and before execution. Azure and local storage do
not form an atomic transaction.
`HARIS_MCP_EXECUTION=local` suppresses native-only
custom entries; it never converts them into unauthenticated backend calls.
Existing local custom servers and the Learn-first default are unchanged.

### Unified Connect API

The authenticated catalog API now offers a server-owned preset contract and a
single explicit ARM Connect action. The existing create/import/approval APIs
remain compatible. No frontend or infrastructure change is required by these
backend endpoints. All paths below start with `/api/mcp-servers`.

1. `GET /connectors` returns `{connectors: ConnectorPreset[]}`. Each preset has
	`id`, `name`, `description_short`, `endpoint`, `auth_methods`, nullable
	`audience` and `audience_provenance`, `identity_compatibility`,
	`reviewed_tool_cap: string[]`, `default_tools: string[]`, `headers`,
	`connection_kind`, nullable `builtin_key`, and `already_added: boolean`.
	`arm` supports only `ProjectManagedIdentity`, fixed CostManagement headers,
	and the exact reviewed read-only tool names listed above. Its audience is
	`api://22bfbae3-f4e7-485f-be43-8cee15065084`, from the publisher's
	[protected-resource metadata](https://mcp.management.azure.com/.well-known/oauth-protected-resource).
	This constant identifies the advertised API resource, not a tenant-owned app
	or proof of managed-identity support. `identity_compatibility` is `unverified`.
	No arbitrary URL fetch or audience override occurs. `learn` has auth `none`,
	null audience, `connection_kind: builtin`, and compatibility `not_applicable`.
	When already enabled, reuse its existing `builtin_key`; otherwise use the
	existing built-in toggle. Do not create a Learn project connection or custom row.
2. `GET /admin/managed-identities` uses delegated ARM reads and returns
	`{identities: [{id, name, identity_type: "SystemAssigned", principal_id,
	tenant_id, resource_id}]}`. Only the pinned, endpoint-verified project system
	identity is returned. No query parameters are supported: any query parameter,
	including search or identity selectors, returns 422. No credentials are returned.
3. `GET /admin/existing-connections` uses delegated ARM collection reads and
	returns `{existing_connections: ExistingConnection[], truncated: boolean}`.
	Choices contain only `project_connection_id`, `name`, `preset_id: "arm"`,
	`endpoint`, `auth_type: "ProjectManagedIdentity"`, `audience`,
	`project_principal_id`, `status: draft|approved|revoked|untracked`, nullable
	`publication_revision`, and `metadata_status: "verified"`. Only actual
	matching RemoteTool connections in the verified project qualify. This verifies
	configuration, not downstream access or policy freshness. No credentials or
	arbitrary remote metadata are exposed. Reads never mutate remote connections.
	Enumeration stops after 100 examined connections or three bounded pages;
	`truncated: true` means incomplete choices, not absence. Continuations must
	retain the ARM host/project collection path and approved pagination parameters.
	Failed reads return errors, never a fallback local-only list.
4. `POST /admin/connect` accepts the request below with required UUID
	`Idempotency-Key`. Preserve this key and exact request when retrying partial
	operations. Use a new key only for a newly reviewed intent. Provide the exact
	existing ID to resume a draft, including IDs up to 100 characters; no suffixed
	replacement is created. Null requests creation using a deterministic,
	operation-scoped ID of 33 characters. `name` is a display name of 1-80
	characters. Project, identity, tenant, URL, audience, headers and credentials
	are forbidden request fields. `expected_revision` is optional and nullable;
	supply the listed revision to detect stale review. `allowed_tools` must be a
	nonempty, unique reviewed subset. Acknowledgement is required because safe
	delegated Foundry discovery is unavailable.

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
  "project_connection_id": "existing-arm-draft",
  "allowed_tools": ["query_costs"],
  "expected_revision": null,
  "acknowledge_unverified": true
}
```

The service reserves the owner/tenant/project-scoped intent, chosen connection
and prepared publication revisions durably before mutation. At most 100 operation
reservations are retained per owner/project; exhaustion fails closed and needs
operator attention. No automatic cleanup or token persistence occurs. SQLite
uses transactions; Cosmos uses conditional creates/ETags in the existing store.
There is no cross-system transaction, rollback deletion, or automatic consent.

Existing drafts resume after current identity, target, audience and publication
checks. Explicit import first writes meaningful draft metadata through user OBO,
then publishes the reviewed cap and saves local policy. Already approved,
proof-matching connections can be referenced with a narrower owner subset
without rewriting shared policy. Unknown write outcomes reconcile the prepared
marker through GET; retries never generate a new publication revision. Revoked,
retargeted, changed-identity, changed-revision or edited/disabled owner configurations
return conflict instead of silently republishing or enabling them. Owner creation
is deterministic and atomic for concurrent compound requests; pre-existing
duplicate rows require manual review rather than automatic deletion.

Success is HTTP 200 with `ConnectResult`:

```json
{
  "stage": "complete",
  "status": "complete",
  "operation_id": "74af015a-dde4-42bd-a05d-92259a83f23c",
  "project_connection_id": "existing-arm-draft",
  "server_key": "native_<sha256>",
  "publication_revision": "0123456789abcdef0123456789abcdef",
  "metadata_status": "verified",
  "discovery_status": "not_tested",
  "cost_status": "not_tested",
  "next_request_ready": true,
  "error": null
}
```

`stage` is `authorize|resolve|verify_metadata|publish_remote|save_policy|save_owner_row|complete`;
`status` is `complete|partial|failed`. Connection ID, server key and publication
revision are nullable until known. Metadata is `verified|unverified`; discovery
supports `not_tested|verified|failed`, but Connect only returns `not_tested`.
Cost status is always `not_tested`. Service errors use the same result envelope
with HTTP 401/403/409/422/502/503 and
`error: {code: string, retryable: boolean, outcome_unknown: boolean}`. Request-schema,
missing-header and authentication-dependency errors can use standard FastAPI
validation/authentication responses before service execution. Never interpret
403 as absence or retry a changed body under the same key. On partial results,
retain identifiers and retry the unchanged request/key after resolving access or
storage availability. A conflict requires fresh configuration review.

`next_request_ready` means an enabled owner reference and valid native policy are
registered for the next assembly, with native execution enabled. It is false
under `HARIS_MCP_EXECUTION=local`; it does not mean an agent/version was created,
MCP tools were listed, downstream authorization works, or a cost query succeeded.
Cache invalidation follows durable owner registration; normal next-request
assembly fingerprints the new reference. No eager agent/model or cost request
runs during Connect. Runtime still requires matching remote policy proof and
human approval for every native MCP call.

`GET /` remains owner-scoped and adds `origin: local|native|builtin`,
`configuration_status`, `discovery_status`, `cost_status`, nullable
`tested_fingerprint`/`tested_at`, and custom-row `next_request_ready`.
No persistent fingerprinted discovery evidence exists for this workflow, so
test fields remain null and discovery remains `not_tested`. Built-in enabled
state no longer implies `auth_connected`. Green configuration must not be
rendered as MCP-connected. Actual delegated discovery, project-MI compatibility,
downstream permissions, and a representative approved read remain separate
live acceptance gates; this endpoint neither probes them with backend MI nor
broadens Actions OBO scopes.

### Admin Setup API

All paths below start with `/api/mcp-servers`. Existing auth and CSRF middleware
remain in effect. Except capabilities, all require trusted delegated setup
readiness and a pinned project; unverified/wrong-tenant callers fail before
store/SDK access. Azure enforces actual write permissions.

| Method and Path | Request | Success |
| --- | --- | --- |
| `GET /admin/capabilities` | none; authenticated | 200 `{can_manage, creation_enabled, reason}` |
| `GET /admin/foundry-connections` | none | 200 `{connections: ConnectionRecord[]}` including drafts/revocations, never untracked project entries |
| `POST /admin/foundry-connections` | `ConnectionSetup` | 201 draft; generated connection name |
| `POST /admin/foundry-connections/import` | `ConnectionSetup`; `name` is existing connection name | 201 draft after delegated metadata write and readback |
| `POST /admin/foundry-connections/{name}/test` | no body | 200 `NativeTestResult` after verified metadata; no approval/publication |
| `PUT /admin/foundry-connections/{name}/approval` | `{approved: true, allowed_tools: string[]}` or `{approved: false}` | 200 updated record or revocation tombstone |

```typescript
type ConnectionSetup = {
	name: string; // create base 1-80; import exact name 1-100; ASCII alphanumeric/_/-, starts alphanumeric
	url: string; // exact canonical reviewed HTTPS endpoint
	audience: string; // downstream https:// or api:// resource, not scope/credentials
	auth_type?: "ProjectManagedIdentity"; // default; no alternate identity selection
	allowed_tools: string[]; // 1-50 distinct reviewed read-only names
	headers?: Record<string, string>; // default {}; ARM restriction below
};
type RevocationRecord = {
	project_connection_id: string; status: "revoked";
	actor_tenant_id: string; actor_object_id: string; updated_at: string;
};
type ConnectionRecord = ConnectionSetup & {
	auth_type: "ProjectManagedIdentity"; headers: Record<string, string>;
	project_connection_id: string; status: "draft" | "approved" | "revoked";
	project_principal_id: string;
	actor_tenant_id: string; actor_object_id: string; updated_at: string;
	publication_revision?: string | null; // backend-verified remote publication nonce
};
```

The list/approval response can contain `RevocationRecord` without setup metadata
for a tombstoned legacy name. Reimport it before testing or reapproving. Approval
requires fresh matching metadata and a nonempty subset of the stored reviewed
cap. It is an explicit administrator decision, not proof of successful discovery
or downstream data access. Admin test currently validates configuration only,
not discovery or effective downstream authorization.
Changing a cap after import requires administrative review outside this initial
API; approval may narrow it but cannot expand it.

Capabilities reasons are `setup_available`, `authorization_required`, or
`project_configuration_required`. Both `can_manage` and `creation_enabled` are
advisory local readiness, not proof of consent or effective write permission.
Capabilities performs no cloud write and grants no right. Missing project
configuration disables writes, including revocation.

Validation errors return 422, invalid selections/names 400, missing managed or
external records 404, existing connections/readback drift/concurrent policy
updates 409, delegated authorization/consent/write denial 401/403, upstream management failures 502, and unavailable configuration or
policy storage 503. Errors contain safe messages, not upstream bodies or tokens.

Admin **Verify connection** returns `status=configuration_validated`, `ok=false`,
`connected=false`, and no tools after delegated metadata validation. `ok` denotes
verified discovery, not metadata validity. Delegated Foundry Responses probing
is not implemented; admin test never uses backend model quota or backend
identity as a fallback. Regular user test/connect retains its existing guarded
Foundry discovery and configured-name checks. Live setup operations occur only
on explicit requests; no startup task provisions or discovers connections.

For new setup, send the reviewed tool subset and explicit
`acknowledge_unverified: true` through `POST /admin/connect` above. The legacy
approval endpoint remains an explicit delegated metadata write, not proof of
discovery or cost access; neither setup path approves model tool execution.

### Custom Server API Contract

Existing authentication and CSRF controls still apply. The MCP Servers page
provides administrator connection management and ordinary-user selection of
approved connections; the API contract below remains the authorization boundary.

`POST /api/mcp-servers/` accepts the existing create fields plus:

| Field | JSON Type | Default / Rules |
| --- | --- | --- |
| `execution_mode` | `"local"` or `"foundry"` | `"local"` |
| `project_connection_id` | string or null | null; native requires an approved existing connection name, maximum 256 characters |
| `allowed_tools` | string array | `[]`; native requires 1-50 distinct exact names, maximum 128 characters each |
| `headers` | object of string values | `{}`; at most one entry, subject to the static-header policy |

Existing create fields are `name` (required string, 1-120 characters), `url`
(required nonempty string), `transport` (default `streamable-http`), `auth_mode`
(default `none`), `bearer_token`, `entra_audience`, `entra_scope`,
`timeout_seconds` (nullable), `approval_mode` (local default `never`), and
`enabled` (default true). For native create, omitted `approval_mode` becomes
`always`; explicitly supplying `never` or `auto` is rejected. Native auth must
be `none` with no backend credential fields.

`PUT /api/mcp-servers/{key}` accepts partial updates using the same fields.
Omission preserves values. Null also preserves values, except
`project_connection_id: null` explicitly clears the reference and therefore
fails while native mode remains selected. Use empty strings to clear legacy
credential fields, `[]` to clear tools, and `{}` to clear headers. Switching a
record to local requires clearing all native fields in the same update.

Create returns HTTP 201; update returns HTTP 200. Both return the custom
record shape below, also used in `GET /api/mcp-servers/`'s `custom` array:

```typescript
type CustomServer = {
	key: string; name: string; url: string; transport: string;
	auth_mode: string; enabled: boolean; approval_mode: string | null;
	execution_mode: "local" | "foundry";
	project_connection_id: string | null;
	allowed_tools: string[]; headers: Record<string, string>;
	has_token: boolean; has_entra: boolean; bearer_token: null;
	entra_audience: string | null; entra_scope: string | null;
	auth_connected: boolean; auth_principal: string | null;
	auth_connected_at: string | null; timeout_seconds: number | null;
	builtin: false; created_at: string; updated_at: string;
};
```

`GET /api/mcp-servers/foundry-connections` is authenticated and read-only.
It reads only the effective approved policy (durable decisions plus legacy
mapping), never lists project connections or retrieves secrets. HTTP 200 response:

```typescript
type FoundryConnections = {
	execution_enabled: boolean;
	connections: Array<{
		project_connection_id: string;
		url: string;
		allowed_tools: string[] | null;
	}>;
};
```

Choices are sorted by connection name. ARM choices expose the fixed cap
intersected with any administrator cap. For other endpoints, null means no
administrator cap, not permission to omit the user's explicit tool allowlist.
An absent policy returns an empty array; a malformed policy returns HTTP 503
with `{"detail":"Native MCP administrator connection policy is invalid"}`.

`POST /api/mcp-servers/test` accepts `url` (required), `transport`, `auth_mode`,
`bearer_token`, `entra_audience`, `entra_scope`, the four new fields, optional
`approval_mode` (native: omitted/null or `always`), and optional
`timeout_seconds` (integer, 1-25). It does not accept or persist a server name.
`POST /api/mcp-servers/{key}/connect` accepts the existing
`{"bearer_token": string | null}` body. For native records, omit the token;
the endpoint delegates to the same Foundry tester without updating local
auth-handshake state. Missing/foreign records return HTTP 404. Native validation
failures return HTTP 400 `{"detail":string}` before any project lookup;
request schema/type/bound violations return HTTP 422.

Native test/connect always return HTTP 200 for a validated probe result:

```typescript
type NativeTestResult = {
	ok: boolean; connected: boolean;
	execution_mode: "foundry"; test_kind: "foundry_discovery";
	status: "discovered" | "configuration_validated" | "approval_required"
		| "authorization_required" | "target_mismatch" | "tool_mismatch"
		| "timeout" | "failed";
	tool_count: number; tools: string[]; error?: string;
};
```

Only `discovered` sets `ok` and `connected` true. Every other status returns
false, `tools: []`, `tool_count: 0`, and a safe actionable error. Local `/test`
retains `ok`, optional `error`, and successful `tool_count`/`tools`, adding
`connected`, `execution_mode: "local"`, `test_kind: "local_discovery"`, and
`status: "discovered" | "failed"`. Local `/connect` is unchanged.

### Native Test Safety and Limits

The probe uses a cached project client/credential, retrieves only the approved
connection's target metadata with `include_credentials=False`, and compares
the canonical target to the approved URL before requesting discovery. This
matters because a project connection can override the native tool's server URL.

It sends one direct project Responses request with only this MCP tool,
`require_approval=always`, `tool_choice=none`, `store=false`, and at most 64
output tokens. It never submits approval, invokes a tool directly, or
creates/updates an agent or agent version. The probe is capped at 25 seconds,
with bounded SDK timeouts and no retries; an already-running metadata request
may finish after the caller times out, but subsequent discovery is stopped at
the phase deadline. Results are limited to 50 names of at most 128 characters.

Success requires a real, error-free `mcp_list_tools` output for the probe
server with exactly the configured allowed names. Model text or configuration
validation alone is not connection evidence. An SDK/model that does not return
listing output yields `configuration_validated`, `connected=false`, and
`execution not verified`. Approval/consent/authentication requirements do not
count as connected; no upstream error body, consent URL, or credential is
returned or logged by the native tester.

Offline tests use fake clients. Live ARM tool availability, Foundry discovery behavior
with `tool_choice=none`, identity consent, model compatibility, and actual tool
execution remain unverified. A successful discovery test still does not verify
tool execution, downstream RBAC, per-user identity propagation, or data access.
Native prompts and MCP app/resource UI remain unsupported.

## Connect ARM MCP from the Haris UI

Open **MCP Servers** → **Available connectors** → **Azure Resource Manager** →
**Add MCP server**. The setup wizard has four stages:

1. **Configure:** choose **Managed identity**, select the verified Foundry
	project's system-assigned identity, and choose the Azure Resource Manager
	preset. Enter a descriptive display name for the Haris server entry. Then
	select a tracked connection or create one. For a new connection, the wizard
	generates the separate Foundry connection identifier. The preset supplies the
	endpoint and audience; don't copy IDs from another tenant or project. If
	identity verification fails, check the delegated ARM consent prerequisites
	above and the caller's project read access.
2. **Test:** **Preset validated** means Haris verified the project endpoint and
	system-assigned identity metadata with the signed-in user's delegated ARM
	token. It does **not** create or test the Foundry connection, discover MCP
	tools, or prove that cost data is readable.
3. **Select tools:** choose only the reviewed read-only tools needed for the
	workflow. The selection becomes the published allowlist.
4. **Review and connect:** acknowledge that discovery and cost access are not
	tested, then select **Connect**. A successful **Added to Haris** result means
	the Foundry connection, reviewed project policy, and owner-scoped Haris entry
	were saved. It still does not mean an MCP tool call succeeded.

After setup, verify the full path with a representative Haris chat request.
ARM tools execute as the Foundry project's system-assigned identity, not as the
signed-in user. Grant that identity **Cost Management Reader** on every
subscription it must query; the deployment grants it only on its own subscription.
The wizard does not grant Azure RBAC roles. Keep the operation ID for support,
and remove tenant, principal, connection, and operation identifiers before
sharing screenshots or logs outside the tenant.

## Delegated Action Execution Is Separate

Action Center has a separate signed-in-user OBO execution path. It is
experimental, development-only, and disabled by default; it does not change the
Azure MCP server's identity boundary. See
[action execution prerequisites](../operations/action-execution-obo.md).

The [federated credential template](entra-haris-obo-federated-credential.json)
contains placeholders. Replace the tenant ID and backend managed identity
principal/object ID for your non-production environment. The subject is not the
managed identity's client ID. A federated credential alone does not grant
delegated consent or Azure resource permissions.

## References

- [azd remote-MI connection REST implementation](https://github.com/Azure/azure-dev/blob/f0e10865bda9bf15c23db2ff44382d0983d3c718/cli/azd/extensions/azure.ai.connections/internal/cmd/raw_connection.go)
- [Azure MCP OBO template](https://github.com/Azure-Samples/azmcp-obo-template)
- [On-behalf-of flow](https://learn.microsoft.com/entra/identity-platform/v2-oauth2-on-behalf-of-flow)
- [Workload identity federation](https://learn.microsoft.com/entra/workload-id/workload-identity-federation)
