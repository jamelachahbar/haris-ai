# Action Execution as the Signed-In User

> [!WARNING]
> Action Center is experimental. Don't use it in production or on production resources. See
> [experimental features](../release/experimental-features.md).

Action Center can carry out an approved change in Azure, such as adding a tag or stopping a VM. Azure sees the change as
made by **the person who is signed in**, with that person's own permissions. This is called on-behalf-of (OBO).

Live changes are off by default. Until you turn them on, approving an action only records the decision.

## Safety rules

- **Don't give the backend's managed identity write roles.** It only proves which app is asking. If the user's sign-in
  can't be used, the action fails; Haris never falls back to the backend's identity.
- Users must sign in with Microsoft Entra and have the `Haris.User` role. Password users can't make live changes.
- Consent alone gives no Azure access. The user also needs a role on the target.
- Turn on live changes only where Cosmos DB stores the action and audit records.
- Scheduled jobs never make changes.
- Resizing can restart a VM. **Deleting a disk can't be undone**, so make a snapshot or backup first.
- Never log user tokens or Azure access tokens.

## Settings

| Setting | Value | Purpose |
| --- | --- | --- |
| `HARIS_ACTIONS_EXECUTE` | `true` (default `false`) | Allows live changes |
| `HARIS_EXECUTION_IDENTITY` | `obo` (default) | Uses the signed-in user. `managed_identity` is an old option that removes this protection |
| `AZURE_CLIENT_ID` | Backend managed identity's client ID | Proves the app's identity |
| `ENTRA_API_CLIENT_ID` | Haris API app's client ID | Exchanges the user's token |
| `ENTRA_TENANT_ID` | Tenant ID | Must be the user's tenant |
| `ACTIONS_BACKEND` | `cosmos` (default when `COSMOS_ENDPOINT` is set) | Required for live changes |
| `COSMOS_ENDPOINT` | Cosmos DB account address | Stores actions and audit records |

`COSMOS_SAVINGS_LEDGER_CONTAINER` and `COSMOS_ACTION_AUDIT_CONTAINER` have working defaults.

The deployment fills in the client IDs, the tenant and the Cosmos DB settings. To allow live changes:

```powershell
azd env set HARIS_ACTIONS_EXECUTE true
azd provision
```

Action Center itself must also be on, with `ACTION_CENTER_MODE`. That setting works differently; see
[settings the template doesn't pass](deployment-settings.md#settings-the-template-doesnt-pass).

## Infrastructure Prerequisites

When Entra sign-in is on, the deployment creates these three things. Check them before you allow live changes:

1. **Federated credential** `haris-api-runtime-uami` on the Haris **API app**:
   - issuer `https://login.microsoftonline.com/<tenant-id>/v2.0`
   - subject: the managed identity's **object ID**, not its client ID
   - audience `api://AzureADTokenExchange`
2. **API permission** on the same app: Azure Service Management, delegated, `user_impersonation`.
3. **Admin consent** for that permission, for the whole tenant.

**Who can deploy this.** The deployment needs Entra permissions in addition to Azure roles:
`Application.ReadWrite.All` and `DelegatedPermissionGrant.ReadWrite.All`, plus a suitable administrator role. Terraform
needs `Directory.ReadWrite.All`, or a Global Administrator. Being allowed to manage apps doesn't include giving consent.

**Later deployments.** Once consent exists, `ENTRA_MANAGE_ADMIN_CONSENT=false` leaves it as it is, and
`AZURE_MCP_MANAGE_APP_ROLE_GRANT=false` does the same for the Azure MCP role. The deployment still manages the apps. See
[bootstrap and repeat provisioning](deployment-settings.md#bootstrap-and-repeat-provisioning).

Good to know:

- `azd deploy` doesn't change Entra settings. Use `azd provision`.
- Add other API permissions in the same [Bicep file](../../infra/modules/entra-auth.bicep); a separate patch overwrites
  them.
- Keep the app's `access_as_user` scope. The UI signs in with it.
- Don't switch an existing environment between Bicep and Terraform without importing its resources first.

## Roles users need

Give the smallest role on the smallest scope:

| Action | Azure permission | Example role |
| --- | --- | --- |
| `set_tag` | `Microsoft.Resources/tags/write` | Tag Contributor |
| `vm_resize` | `Microsoft.Compute/virtualMachines/write` | Virtual Machine Contributor |
| `vm_deallocate` | `Microsoft.Compute/virtualMachines/deallocate/action` | Virtual Machine Contributor |
| `delete_unattached_disk` | `Microsoft.Compute/disks/delete` | A custom role with this permission |

`set_tag` works on subscriptions, resource groups and resources, and keeps existing tags.

```powershell
az role assignment create `
  --assignee "<user-upn-or-object-id>" `
  --role "Tag Contributor" `
  --scope "/subscriptions/<subscription-id>/resourceGroups/<resource-group-name>"
```

## Troubleshooting

> [!CAUTION]
> After `azure_operation_outcome_unknown`, check the resource in Azure first. The change may have been made. Don't run
> the action again until you know.

| Error | What to do |
| --- | --- |
| `execution_requires_entra_user` | Sign in with Microsoft instead of a password |
| `obo_token_exchange_failed` | Sign in again, then check the three prerequisites |
| `execution_identity_unavailable` | Check `HARIS_EXECUTION_IDENTITY`, the client and tenant IDs, and the prerequisites |
| `user_lacks_write_on_scope` | Give the user the role in the table above, on that target |
| `azure_authorization_failed` | Check roles, deny assignments, locks and policies |
| `invalid_action_target` | Create the proposal again with a valid resource ID |
| `azure_target_not_found` | The resource was deleted or moved, or the user can't see it. Create a new proposal |
| `azure_conflict` | Remove locks or wait for other operations. Some VM sizes need the VM stopped first |
| `azure_throttled` | Wait, make sure nothing was changed, then retry the same action |
| `azure_execution_error` | Check the recorded request ID, and make sure nothing was partly changed before you retry |

## More information

- [On-behalf-of flow](https://learn.microsoft.com/entra/identity-platform/v2-oauth2-on-behalf-of-flow)
- [Managed identity as a federated credential](https://learn.microsoft.com/entra/workload-id/workload-identity-federation-config-app-trust-managed-identity)
- [Consent in Terraform](https://registry.terraform.io/providers/hashicorp/azuread/latest/docs/resources/service_principal_delegated_permission_grant)
- [Resizing a VM](https://learn.microsoft.com/azure/virtual-machines/sizes/resize-vm)
