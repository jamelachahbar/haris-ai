# ======================================================================================
# AZURE MCP SERVER — ENTRA IDENTITY
# ======================================================================================
# Terraform counterpart of the Microsoft Graph Bicep extension resources in main.bicep.
# The azmcp server enforces inbound Entra auth, so it needs an app registration to
# validate tokens against and an app role the backend identity can hold.
#
# The deploying principal needs Application.ReadWrite.All (or Application
# Administrator) plus AppRoleAssignment.ReadWrite.All.
#
# Unlike the Bicep path, azuread CAN set identifier_uris to api://<client_id> here,
# because the provider resolves client_id during apply rather than at template compile
# time. No postprovision hook is needed for the Terraform flow.

resource "random_uuid" "azure_mcp_app_role" {
  count = var.deploy_with_azure_mcp ? 1 : 0
}

resource "azuread_application" "azure_mcp" {
  count = var.deploy_with_azure_mcp ? 1 : 0

  display_name     = "Azure MCP Server — ${var.project_name} ${var.environment_name}"
  description      = "Fronts the self-hosted Azure MCP Server. Callers present an app-role token; the server validates it."
  sign_in_audience = "AzureADMyOrg"
  owners           = [data.azurerm_client_config.current.object_id]

  app_role {
    id = random_uuid.azure_mcp_app_role[0].result
    # Application-only: the caller is the backend's managed identity, never a user.
    allowed_member_types = ["Application"]
    display_name         = "Mcp.Tools.ReadWrite.All"
    value                = "Mcp.Tools.ReadWrite.All"
    description          = "Allows an application to call Azure MCP Server tools."
    enabled              = true
  }
}

# azmcp rejects tokens whose audience is the bare client ID; it must be api://<client_id>.
resource "azuread_application_identifier_uri" "azure_mcp" {
  count = var.deploy_with_azure_mcp ? 1 : 0

  application_id = azuread_application.azure_mcp[0].id
  identifier_uri = "api://${azuread_application.azure_mcp[0].client_id}"
}

resource "azuread_service_principal" "azure_mcp" {
  count = var.deploy_with_azure_mcp ? 1 : 0

  client_id = azuread_application.azure_mcp[0].client_id
  owners    = [data.azurerm_client_config.current.object_id]
}

resource "azuread_app_role_assignment" "azure_mcp_backend" {
  count = var.deploy_with_azure_mcp && var.azure_mcp_manage_app_role_grant ? 1 : 0

  app_role_id         = random_uuid.azure_mcp_app_role[0].result
  principal_object_id = module.user_managed_identity.principal_id
  resource_object_id  = azuread_service_principal.azure_mcp[0].object_id
}

# ======================================================================================
# ENTRA ID SIGN-IN — HARIS UI + API
# ======================================================================================
# Terraform counterpart of infra/modules/entra-auth.bicep. Two app registrations:
#   - API app: exposes access_as_user and the Haris.User app role. The backend
#     validates inbound user JWTs against api://<client_id>.
#   - SPA app: public client for MSAL in the browser, pre-authorized on the API app
#     so sign-in never shows a consent prompt.
#
# Access is gated on Haris.User, which must be assigned per user in the Enterprise App.

resource "random_uuid" "haris_access_as_user" {
  count = var.deploy_with_entra_auth ? 1 : 0
}

resource "random_uuid" "haris_user_role" {
  count = var.deploy_with_entra_auth ? 1 : 0
}

resource "azuread_application" "haris_api" {
  count = var.deploy_with_entra_auth ? 1 : 0

  display_name     = "Haris — ${var.project_name} ${var.environment_name} API"
  description      = "Protected API for Haris. Validates delegated user tokens from the Haris SPA."
  sign_in_audience = "AzureADMyOrg"
  owners           = [data.azurerm_client_config.current.object_id]

  required_resource_access {
    resource_app_id = "797f4846-ba00-4fd7-ba43-dac1f8f63013"

    resource_access {
      id   = data.azuread_service_principal.haris_arm[0].oauth2_permission_scope_ids["user_impersonation"]
      type = "Scope"
    }
  }

  app_role {
    id = random_uuid.haris_user_role[0].result
    # User-assignable: this gates which people may sign in at all.
    allowed_member_types = ["User"]
    display_name         = "Haris.User"
    value                = "Haris.User"
    description          = "Grants a user access to Haris. Assign in the Enterprise App."
    enabled              = true
  }

  api {
    # MSAL and the backend validator both expect v2 tokens, whose issuer is
    # login.microsoftonline.com/<tid>/v2.0 rather than sts.windows.net.
    requested_access_token_version = 2

    oauth2_permission_scope {
      id                         = random_uuid.haris_access_as_user[0].result
      type                       = "User"
      value                      = "access_as_user"
      admin_consent_display_name = "Access Haris as the signed-in user"
      admin_consent_description  = "Allows the Haris UI to call the Haris API on behalf of the signed-in user."
      user_consent_display_name  = "Access Haris on your behalf"
      user_consent_description   = "Allows the Haris UI to call the Haris API as you."
      enabled                    = true
    }
  }
}

resource "azuread_application_identifier_uri" "haris_api" {
  count = var.deploy_with_entra_auth ? 1 : 0

  application_id = azuread_application.haris_api[0].id
  identifier_uri = "api://${azuread_application.haris_api[0].client_id}"
}

resource "azuread_application" "haris_spa" {
  count = var.deploy_with_entra_auth ? 1 : 0

  display_name     = "Haris — ${var.project_name} ${var.environment_name} SPA"
  description      = "Browser client for Haris. Public client; holds no credentials."
  sign_in_audience = "AzureADMyOrg"
  owners           = [data.azurerm_client_config.current.object_id]

  single_page_application {
    redirect_uris = var.deploy_with_frontend ? [
      "https://${local.frontend_fqdn}",
      "http://localhost:5173",
    ] : ["http://localhost:5173"]
  }

  required_resource_access {
    resource_app_id = azuread_application.haris_api[0].client_id

    resource_access {
      id   = random_uuid.haris_access_as_user[0].result
      type = "Scope"
    }
  }
}

# Separate resource rather than a pre_authorized_application block, so the scope on the
# API app exists before the authorization referencing it is applied.
resource "azuread_application_pre_authorized" "haris_spa" {
  count = var.deploy_with_entra_auth ? 1 : 0

  application_id       = azuread_application.haris_api[0].id
  authorized_client_id = azuread_application.haris_spa[0].client_id
  permission_ids       = [random_uuid.haris_access_as_user[0].result]
}

# Service principals are what appear under Enterprise Applications, which is where
# Haris.User gets assigned to people.
resource "azuread_service_principal" "haris_api" {
  count = var.deploy_with_entra_auth ? 1 : 0

  client_id = azuread_application.haris_api[0].client_id
  owners    = [data.azurerm_client_config.current.object_id]
}

resource "azuread_service_principal" "haris_spa" {
  count = var.deploy_with_entra_auth ? 1 : 0

  client_id = azuread_application.haris_spa[0].client_id
  owners    = [data.azurerm_client_config.current.object_id]
}

data "azuread_service_principal" "haris_arm" {
  count = var.deploy_with_entra_auth ? 1 : 0

  client_id = "797f4846-ba00-4fd7-ba43-dac1f8f63013"
}

resource "azuread_application_federated_identity_credential" "haris_api_runtime" {
  count = var.deploy_with_entra_auth ? 1 : 0

  application_id = azuread_application.haris_api[0].id
  display_name   = "haris-api-runtime-uami"
  audiences      = ["api://AzureADTokenExchange"]
  issuer         = "https://login.microsoftonline.com/${data.azurerm_client_config.current.tenant_id}/v2.0"
  subject        = module.user_managed_identity.principal_id
}

resource "azuread_service_principal_delegated_permission_grant" "haris_api_arm" {
  count = var.deploy_with_entra_auth && var.entra_manage_admin_consent ? 1 : 0

  service_principal_object_id          = azuread_service_principal.haris_api[0].object_id
  resource_service_principal_object_id = data.azuread_service_principal.haris_arm[0].object_id
  claim_values                         = ["user_impersonation"]
}
