# Action execution as the signed-in user

> **Development-only:** Action Center and live action execution are experimental
> and not supported for production use or production workloads/data. This guide
> records the current implementation contract; it is not production approval.

## Identity contract

Haris Action Center keeps live Azure writes disabled unless the environment opts
in. When enabled, the approved action runs through the configured execution
identity:

| Variable | Default | Required value for OBO | Purpose |
|---|---:|---|---|
| `HARIS_ACTIONS_EXECUTE` | `false` | `true` | Enables the live Azure executor. Without this, approved proposals stay dry-run/audit only. |
| `HARIS_EXECUTION_IDENTITY` | `obo` | `obo` | Selects signed-in-user OBO execution. `managed_identity` is a legacy explicit opt-in and changes the security boundary. |
| `AZURE_CLIENT_ID` | empty | Backend UAMI client ID | Used as the federated assertion credential for the confidential API app. |
| `ENTRA_API_CLIENT_ID` | empty | Haris API app registration client ID | Confidential client that performs the OBO token exchange. |
| `ENTRA_TENANT_ID` | empty | Tenant ID | Must match the caller token tenant. |
| `ACTIONS_BACKEND` | `cosmos` when `COSMOS_ENDPOINT` is set, else `json` | `cosmos` | Selects the action store. Live execution rejects non-Cosmos stores. |
| `COSMOS_ENDPOINT` | deployment-dependent | Cosmos account endpoint | Required by the Cosmos action store. `COSMOS_DATABASE` defaults to `haris`. |
| `COSMOS_SAVINGS_LEDGER_CONTAINER` | `savings_ledger` | not set (default) | Stores action ledger and savings evidence. |
| `COSMOS_ACTION_AUDIT_CONTAINER` | `actions_audit` | not set (default) | Stores action execution audit records. |

The backend reads these names in `src/backend/services/actions/executor.py` and
`src/backend/services/actions/execution_identity.py`. OBO is the default mode:
the validated Entra API bearer is exchanged for Azure Service Management
`user_impersonation`; the API authenticates itself with a short-lived assertion
from the backend UAMI. No client secret or certificate is required.

## Infrastructure Prerequisites

Root Bicep (`harisActionsExecute` via
`azd env config set infra.parameters.harisActionsExecute <value>`; `actionExecutionIdentity`
via `azd env set HARIS_EXECUTION_IDENTITY obo|managed_identity`, mapped in
`infra/main.parameters.json`, default `obo`) and Terraform
(`actions_execute_enabled`, `action_execution_identity`) wire `HARIS_ACTIONS_EXECUTE` and
`HARIS_EXECUTION_IDENTITY` into the backend Container App (the weekly digest Job
inherits the identity setting but always runs with `HARIS_ACTIONS_EXECUTE=false`). They intentionally do
not grant write roles to the backend UAMI; the UAMI keeps its Reader and
Monitoring Reader assignments for read-only FinOps/MCP operations.

When Entra sign-in is enabled, root `infra/modules/entra-auth.bicep` and alternate
`infra/entra.tf` provision all three OBO prerequisites. Root Bicep passes the
backend UAMI principal output into the Entra module. Before enabling live writes,
verify the API app registration has:

- A federated identity credential on the **API app registration** trusting the
  backend UAMI: issuer `https://login.microsoftonline.com/<tenant-id>/v2.0`, subject
  UAMI object/principal ID (not client ID), audience `api://AzureADTokenExchange`.
- Delegated Azure Service Management required access: resource app ID
  `797f4846-ba00-4fd7-ba43-dac1f8f63013`, scope ID
  `41094075-9dad-400e-a0bd-54e686782033` (type `Scope`), scope
  `https://management.azure.com/user_impersonation`.
- Tenant admin consent: `AllPrincipals`, API **service principal object ID** as
  client, tenant ARM **service principal object ID** as resource,
  `user_impersonation` as scope, and null principal ID.

The FIC has stable name `haris-api-runtime-uami`; issuer uses deployment tenant,
and subject uses the UAMI principal ID. Microsoft Graph Bicep requires the full
`<API-app-uniqueName>/haris-api-runtime-uami` identifier in the resource's `name`,
even when declared inside the API app. A child-only name compiles but fails
deployment validation with a parent/child segment error.
Bicep retains the existing API app
`uniqueName` ordering (`apiApp -> spaApp -> apiAppPatch`) rather than introducing
a competing API patch. The ARM service principal is read as existing, not created.
FIC name and the grant's client/resource/consent identity allow reconciliation of
existing objects rather than duplicate creation. Permission arrays are IaC-owned;
add any additional approved API permissions/scopes to the same declarations,
not a parallel patch that could overwrite them.

Graph deployment rights are separate from Azure subscription RBAC. The Bicep
deployment identity needs `Application.ReadWrite.All` (or the applicable owned-app
permission), access to read the ARM service principal, and
`DelegatedPermissionGrant.ReadWrite.All` to create/update tenant consent, with an
appropriate Entra administrator role for delegated deployment. The root
preprovision hook only validates settings and preserves the deployed UI image;
it creates no disposable Entra app and does not check Graph or consent rights.
The alternate AzureAD Terraform grant resource documents `Directory.ReadWrite.All` for service-principal authentication
or Global Administrator for user authentication. Use an approved deploy identity.

For initial setup, an approved administrator must establish tenant consent.
On repeat root Bicep provisioning, set `ENTRA_MANAGE_ADMIN_CONSENT=false` only
after that consent exists to leave it untouched. Likewise,
`AZURE_MCP_MANAGE_APP_ROLE_GRANT=false` leaves an existing backend MCP grant
untouched. Neither flag removes app/SP management rights: Entra auth still
reconciles API/SPA apps, service principals and the API FIC; Azure MCP still
reconciles its app, identifier URI patch and service principal. Missing grants or
recreated apps/identities require privileged provisioning again (re-enable the
applicable flag or have an administrator establish the grant). ARM provisioning
and role-assignment rights are separate and unchanged. These flags do not make
`azd up` unprivileged. See [bootstrap and repeat provisioning](deployment-settings.md#bootstrap-and-repeat-provisioning).

Do not switch IaC engines on an existing environment without importing the API
app/SP and other existing resources. Terraform FIC import uses
`<application-object-id>/federatedIdentityCredential/<fic-id>`; consent import uses
`/oauth2PermissionGrants/<grant-id>`. Keep Bicep's existing resourceToken/uniqueNames
unchanged. Code-only image deployment (`azd deploy`) does not apply Graph IaC;
an authorized infrastructure deployment is required to reconcile these settings
on redeploy.

Keep the API app's public `access_as_user` scope for Haris UI sign-in. Do not
rename it to the ARM downstream scope.

## User RBAC required by action type

OBO means Azure authorizes the signed-in user, not the backend UAMI. Assign the
least-privileged role at the narrowest viable scope:

| Action type | Required Azure action | Example built-in role |
|---|---|---|
| `set_tag` | `Microsoft.Resources/tags/write` | Tag Contributor |
| `vm_resize` | `Microsoft.Compute/virtualMachines/write` | Virtual Machine Contributor |
| `vm_deallocate` | `Microsoft.Compute/virtualMachines/deallocate/action` | Virtual Machine Contributor |
| `delete_unattached_disk` | `Microsoft.Compute/disks/delete` | Disk Backup Reader plus a custom delete role, or another approved role containing disk delete |

`set_tag` supports subscription scopes, resource group scopes, and any resource
scope, including nested resources. The executor merges tags with
`TagsOperations.begin_update_at_scope`, so unrelated tags are preserved.

Example: grant Tag Contributor at resource-group scope:

```powershell
az role assignment create `
  --assignee "<user-upn-or-object-id>" `
  --role "Tag Contributor" `
  --scope "/subscriptions/<subscription-id>/resourceGroups/<resource-group-name>"
```

## Troubleshooting

| Error code | Likely cause | Fix |
|---|---|---|
| `azure_execution_error` | SDK or provider call failed before a clear ARM status was mapped. | Inspect recorded stage/request ID, correct the provider-side issue, and retry only after confirming no partial change occurred. |
| `invalid_action_target` | Proposal target is malformed or not the resource type required by the action. | Regenerate the proposal with a valid ARM ID; use VM IDs for VM actions, disk IDs for disk deletion, and a supported scope for tags. |
| `obo_token_exchange_failed` | Credential error while exchanging the user's API token for an ARM token. | Sign in again; verify API app FIC, Azure Service Management `user_impersonation`, and admin consent. |
| `execution_identity_unavailable` | `HARIS_EXECUTION_IDENTITY` invalid, OBO prerequisites missing, UAMI assertion unavailable, or read-only preflight executor attempted a write. | Set `HARIS_EXECUTION_IDENTITY=obo`; verify `AZURE_CLIENT_ID`, `ENTRA_API_CLIENT_ID`, `ENTRA_TENANT_ID`, FIC, and admin consent. |
| `execution_requires_entra_user` | Caller is not an Entra-authenticated user with an execution caller context. | Sign in with Microsoft and retry; password-only sessions cannot execute live Azure changes. |
| `user_lacks_write_on_scope` | ARM returned `AuthorizationFailed` for the signed-in user on the exact action/scope. | Assign the needed role/action to the user at the target scope or ask a scope owner to run a new proposal. |
| `azure_authorization_failed` | ARM denied the operation with 403 but not enough OBO detail was extracted. | Check user role assignments, deny assignments, locks, policy, and provider permissions at the target scope. |
| `azure_target_not_found` | Target resource was deleted, moved, renamed, or the user cannot see it at execution time. | Refresh inventory/proposal and verify the exact ARM ID. |
| `azure_conflict` | Target resource is busy, locked, in an incompatible state, or provider rejected a state transition. | Resolve locks/conflicting operations; for VM resize, deallocate first if the target size requires it. |
| `azure_throttled` | ARM/provider returned 429. | Wait for throttling to clear; retry only with the same approved proposal if the prior request did not submit or after reconciliation. |
| `azure_operation_outcome_unknown` | Failure happened after operation dispatch or during result polling/token refresh. | Reconcile the target resource state first. Do not replay until you know whether Azure applied the change. |

## Operational guardrails

- `HARIS_ACTIONS_EXECUTE=true` should only be set in environments with Cosmos
  action audit containers configured.
- Do not add Contributor/Owner/write roles to the backend UAMI for OBO. The UAMI
  is only the confidential-client assertion identity.
- VM resize can restart a VM; some sizes require deallocation.
- Disk deletion is irreversible unless the operator has retained backup/snapshot
  coverage outside Haris.
- Never log user bearer tokens, UAMI assertions, or downstream ARM access tokens.
- Tenant consent does not grant Azure write RBAC. Sign in through Microsoft Entra
  with `Haris.User`; password sessions remain ineligible, and OBO failures never
  fall back to the backend UAMI. A user still needs target-scope Azure RBAC.
- Scheduled jobs do not inherit a user's bearer or delegated write authority.
  Their live-action flag stays false; read-only preflight remains read-only.

An approved Entra administrator must authorize tenant-wide delegated consent.
App-management permission alone does not grant consent authority. Check for an
existing client/resource grant before adding consent; do not approve unrelated
permissions or grant backend write roles to bypass an OBO failure. Template
compilation does not verify tenant consent or a working user token exchange.

## First-party references

- [Graph Bicep federated credentials schema and rights](https://learn.microsoft.com/graph/templates/bicep/reference/federatedidentitycredentials?view=graph-bicep-1.0)
- [Graph Bicep delegated consent schema and rights](https://learn.microsoft.com/graph/templates/bicep/reference/oauth2permissiongrants?view=graph-bicep-1.0)
- [AzureAD Terraform consent resource and import](https://registry.terraform.io/providers/hashicorp/azuread/latest/docs/resources/service_principal_delegated_permission_grant)
- [Managed identity as an app federated credential](https://learn.microsoft.com/entra/workload-id/workload-identity-federation-config-app-trust-managed-identity)
- [On-behalf-of flow](https://learn.microsoft.com/entra/identity-platform/v2-oauth2-on-behalf-of-flow)
- [Remote MCP server OBO configuration](https://learn.microsoft.com/azure/developer/azure-mcp-server/how-to/deploy-remote-mcp-server-on-behalf-of)
- [ARM what-if limitations](https://learn.microsoft.com/azure/azure-resource-manager/bicep/deploy-what-if)
- [VM resize disruption](https://learn.microsoft.com/azure/virtual-machines/sizes/resize-vm)
