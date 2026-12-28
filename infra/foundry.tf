# ======================================================================================
# AI FOUNDRY
# ======================================================================================
# Terraform counterpart of the avm/ptn/ai-ml/ai-foundry Bicep module: an AIServices
# account, a Foundry project, and the model deployments the backend routes to.
#
# The project is created with azapi because azurerm's azurerm_ai_foundry_project maps
# to the older ML-hub shape, not the Cognitive Services project the Bicep pattern and
# the backend's projectEndpoint expect.

locals {
  ai_foundry_account_name = "ai${var.base_name}${local.resource_token}"
  ai_foundry_project_name = "proj-${var.base_name}${local.resource_token}"
  helper_deployment_name  = coalesce(trimspace(var.azure_openai_model_deployment_name), var.azure_openai_model_name)
}

resource "azurerm_cognitive_account" "ai_foundry" {
  name                          = local.ai_foundry_account_name
  location                      = var.location
  resource_group_name           = data.azurerm_resource_group.main.name
  kind                          = "AIServices"
  sku_name                      = "S0"
  custom_subdomain_name         = local.ai_foundry_account_name
  public_network_access_enabled = true
  local_auth_enabled            = true

  identity {
    type = "SystemAssigned"
  }

  tags = local.tags
}

resource "azapi_resource" "ai_foundry_project" {
  type      = "Microsoft.CognitiveServices/accounts/projects@2025-04-01-preview"
  name      = local.ai_foundry_project_name
  parent_id = azurerm_cognitive_account.ai_foundry.id
  location  = var.location

  identity {
    type = "SystemAssigned"
  }

  body = {
    properties = {
      displayName = local.ai_foundry_project_name
      description = "Haris agent project"
    }
  }

  tags = local.tags
}

# Deployments are serialised: the Cognitive Services control plane rejects concurrent
# deployment writes against the same account.
resource "azurerm_cognitive_deployment" "agent_model" {
  name                 = var.azure_ai_agent_model_deployment_name
  cognitive_account_id = azurerm_cognitive_account.ai_foundry.id

  model {
    format  = "OpenAI"
    name    = var.azure_ai_agent_model_deployment_name
    version = var.azure_ai_agent_model_version
  }

  sku {
    name     = var.azure_ai_agent_model_sku
    capacity = var.azure_ai_agent_model_capacity
  }

  version_upgrade_option = "OnceNewDefaultVersionAvailable"
  rai_policy_name        = "Microsoft.DefaultV2"
}

resource "azurerm_cognitive_deployment" "openai_model" {
  name                 = local.helper_deployment_name
  cognitive_account_id = azurerm_cognitive_account.ai_foundry.id

  lifecycle {
    precondition {
      condition     = lower(local.helper_deployment_name) != lower(var.azure_ai_agent_model_deployment_name)
      error_message = "Set azure_openai_model_deployment_name so the helper and agent deployment names differ."
    }
  }

  model {
    format  = "OpenAI"
    name    = var.azure_openai_model_name
    version = var.azure_openai_model_version
  }

  sku {
    name     = var.azure_openai_model_sku
    capacity = var.azure_openai_model_capacity
  }

  version_upgrade_option = "OnceNewDefaultVersionAvailable"
  rai_policy_name        = "Microsoft.DefaultV2"

  depends_on = [azurerm_cognitive_deployment.agent_model]
}

resource "azurerm_role_assignment" "ai_foundry_cognitive_user" {
  scope                = azurerm_cognitive_account.ai_foundry.id
  role_definition_name = "Cognitive Services User"
  principal_id         = module.user_managed_identity.principal_id
  principal_type       = "ServicePrincipal"
}

resource "azurerm_role_assignment" "ai_foundry_openai_user" {
  scope                = azurerm_cognitive_account.ai_foundry.id
  role_definition_name = "Cognitive Services OpenAI User"
  principal_id         = module.user_managed_identity.principal_id
  principal_type       = "ServicePrincipal"
}

locals {
  foundry_project_endpoint = "https://${azurerm_cognitive_account.ai_foundry.name}.services.ai.azure.com/api/projects/${local.ai_foundry_project_name}"
  effective_mcp_toolbox_url = var.mcp_toolbox_url != "" ? var.mcp_toolbox_url : (
    var.deploy_foundry_toolbox ? "${local.foundry_project_endpoint}/toolboxes/${var.foundry_toolbox_name}/mcp?api-version=v1" : ""
  )
}

# Foundry User (formerly Azure AI User): lets the backend identity call the Foundry Toolbox MCP endpoint.
resource "azurerm_role_assignment" "ai_foundry_toolbox_user" {
  count              = (var.deploy_foundry_toolbox || var.mcp_toolbox_url != "") ? 1 : 0
  scope              = azurerm_cognitive_account.ai_foundry.id
  role_definition_id = "/subscriptions/${data.azurerm_subscription.current.subscription_id}/providers/Microsoft.Authorization/roleDefinitions/53ca6127-db72-4b80-b1b0-d745d6d5456d"
  principal_id       = module.user_managed_identity.principal_id
  principal_type     = "ServicePrincipal"
}

resource "azurerm_role_assignment" "ai_foundry_ml_data_scientist" {
  scope                = azurerm_cognitive_account.ai_foundry.id
  role_definition_name = "AzureML Data Scientist"
  principal_id         = module.user_managed_identity.principal_id
  principal_type       = "ServicePrincipal"
}

# Native ARM MCP calls Azure as the Foundry project's system identity, not Haris' backend identity.
resource "azurerm_role_assignment" "ai_foundry_project_cost_reader" {
  count              = var.grant_project_cost_reader ? 1 : 0
  scope              = data.azurerm_subscription.current.id
  role_definition_id = "/subscriptions/${data.azurerm_subscription.current.subscription_id}/providers/Microsoft.Authorization/roleDefinitions/72fafb9e-0641-4937-9268-a91bfd8191a3"
  principal_id       = azapi_resource.ai_foundry_project.identity[0].principal_id
  principal_type     = "ServicePrincipal"
}

resource "azurerm_role_assignment" "backend_cost_reader" {
  count                = var.grant_backend_cost_reader ? 1 : 0
  scope                = data.azurerm_subscription.current.id
  role_definition_name = "Cost Management Reader"
  principal_id         = module.user_managed_identity.principal_id
  principal_type       = "ServicePrincipal"
}

# The Foundry Traces page queries Application Insights as the project identity.
resource "azurerm_role_assignment" "ai_foundry_project_trace_reader" {
  scope                = module.application_insights.resource_id
  role_definition_name = "Monitoring Reader"
  principal_id         = azapi_resource.ai_foundry_project.identity[0].principal_id
  principal_type       = "ServicePrincipal"
}
