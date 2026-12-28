# ======================================================================================
# Haris API - Terraform Outputs
# ======================================================================================
# Exposes resource attributes for azd and other tooling
# ======================================================================================

# ======================================================================================
# MANAGED IDENTITY
# ======================================================================================

output "userManagedIdentityClientId" {
  description = "Client ID of the user-assigned managed identity"
  value       = module.user_managed_identity.client_id
}

output "userManagedIdentityPrincipalId" {
  description = "Principal ID of the user-assigned managed identity"
  value       = module.user_managed_identity.principal_id
}

output "userManagedIdentityResourceId" {
  description = "Resource ID of the user-assigned managed identity"
  value       = module.user_managed_identity.resource_id
}

# ======================================================================================
# CONTAINER REGISTRY
# ======================================================================================

output "containerRegistryName" {
  description = "Name of the Azure Container Registry"
  value       = module.container_registry.name
}

output "containerRegistryLoginServer" {
  description = "Login server of the Azure Container Registry"
  value       = module.container_registry.login_server
}

output "AZURE_CONTAINER_REGISTRY_ENDPOINT" {
  description = "Container Registry endpoint for azd"
  value       = module.container_registry.login_server
}

# ======================================================================================
# APPLICATION INSIGHTS
# ======================================================================================

output "applicationInsightsConnectionString" {
  description = "Application Insights connection string"
  value       = module.application_insights.connection_string
  sensitive   = true
}

output "AZURE_APPLICATION_INSIGHTS_CONNECTION_STRING" {
  description = "Application Insights connection string for azd"
  value       = module.application_insights.connection_string
  sensitive   = true
}

output "applicationInsightsConnectionStringBase64" {
  description = "Base64 Application Insights connection string for UI builds"
  value       = base64encode(module.application_insights.connection_string)
  sensitive   = true
}

output "applicationInsightsInstrumentationKey" {
  description = "Application Insights instrumentation key"
  value       = module.application_insights.instrumentation_key
  sensitive   = true
}

# ======================================================================================
# CONTAINER APP
# ======================================================================================

output "containerAppFQDN" {
  description = "FQDN of the backend container app"
  value       = azurerm_container_app.backend.ingress[0].fqdn
}

output "containerAppName" {
  description = "Name of the backend container app"
  value       = azurerm_container_app.backend.name
}

# This Terraform stack does not create the Bicep-only FinOps jobs.
output "weeklyDigestJobName" { value = "" }
output "knownWeeklyDigestJobName" { value = "" }
output "weeklyInsightsJobsDeployed" { value = false }
output "independentFinopsJobNames" { value = "[]" }
output "knownIndependentFinopsJobNames" { value = "[]" }
output "independentFinopsJobsDeployed" { value = false }

output "backendUrl" {
  description = "Full URL of the backend API"
  value       = "https://${azurerm_container_app.backend.ingress[0].fqdn}"
}

# ======================================================================================
# KEY VAULT
# ======================================================================================

output "keyVaultName" {
  description = "Name of the Key Vault"
  value       = module.key_vault.name
}

output "keyVaultUri" {
  description = "URI of the Key Vault"
  value       = module.key_vault.uri
}

# ======================================================================================
# COSMOS DB
# ======================================================================================

output "cosmosAccountName" {
  description = "Name of the Cosmos DB account"
  value       = var.deploy_with_cosmos_memory ? azurerm_cosmosdb_account.memory[0].name : ""
}

output "cosmosEndpoint" {
  description = "Endpoint of the Cosmos DB account"
  value       = var.deploy_with_cosmos_memory ? azurerm_cosmosdb_account.memory[0].endpoint : ""
}

output "cosmosDatabaseName" {
  description = "Name of the Cosmos DB database"
  value       = var.deploy_with_cosmos_memory ? azurerm_cosmosdb_sql_database.haris[0].name : ""
}

# ======================================================================================
# SPEECH SERVICES
# ======================================================================================

output "speechServiceName" {
  description = "Name of the Speech Service"
  value       = azurerm_cognitive_account.speech.name
}

output "speechServiceEndpoint" {
  description = "Endpoint of the Speech Service"
  value       = azurerm_cognitive_account.speech.endpoint
}

output "AZURE_SPEECH_ENDPOINT" {
  description = "Speech Service endpoint for azd"
  value       = azurerm_cognitive_account.speech.endpoint
}

output "AZURE_SPEECH_REGION" {
  description = "Speech Service region for azd"
  value       = var.location
}

output "speechServiceResourceId" {
  description = "Resource ID of the Speech Service"
  value       = azurerm_cognitive_account.speech.id
}

output "AZURE_SPEECH_RESOURCE_ID" {
  description = "Speech Service resource ID for azd"
  value       = azurerm_cognitive_account.speech.id
}

# ======================================================================================
# CONTAINER APPS ENVIRONMENT
# ======================================================================================

output "containerAppsEnvironmentId" {
  description = "Resource ID of the Container Apps Environment"
  value       = azurerm_container_app_environment.main.id
}

output "containerAppsEnvironmentDefaultDomain" {
  description = "Default domain of the Container Apps Environment"
  value       = azurerm_container_app_environment.main.default_domain
}

# ======================================================================================
# RESOURCE GROUP & SUBSCRIPTION
# ======================================================================================

output "resourceGroupName" {
  description = "Name of the resource group"
  value       = data.azurerm_resource_group.main.name
}

output "AZURE_RESOURCE_GROUP_NAME" {
  description = "Resource group name for azd"
  value       = data.azurerm_resource_group.main.name
}

output "AZURE_SUBSCRIPTION_ID" {
  description = "Subscription ID for azd"
  value       = data.azurerm_subscription.current.subscription_id
}

output "AZURE_CLIENT_ID" {
  description = "Managed identity client ID for azd"
  value       = module.user_managed_identity.client_id
}

# ======================================================================================
# AI FOUNDRY (PLACEHOLDER)
# ======================================================================================
# These outputs would be populated once AI Foundry resources are deployed
# For now, they're empty strings to maintain compatibility with azd

output "projectEndpoint" {
  description = "AI Foundry project endpoint"
  value       = "https://${azurerm_cognitive_account.ai_foundry.name}.services.ai.azure.com/api/projects/${local.ai_foundry_project_name}"
}

output "PROJECT_ENDPOINT" {
  description = "AI Foundry project endpoint for azd"
  value       = "https://${azurerm_cognitive_account.ai_foundry.name}.services.ai.azure.com/api/projects/${local.ai_foundry_project_name}"
}

output "projectConnectionString" {
  description = "AI Foundry project connection string"
  value       = "${var.location}.api.azureml.ms;${data.azurerm_subscription.current.subscription_id};${data.azurerm_resource_group.main.name};${local.ai_foundry_project_name}"
}

output "aiProjectName" {
  description = "Name of the AI Foundry project"
  value       = local.ai_foundry_project_name
}

output "aiFoundryAccountName" {
  description = "Name of the AI Foundry account"
  value       = azurerm_cognitive_account.ai_foundry.name
}

output "AI_SERVICES_NAME" {
  description = "AI Foundry account name for azd"
  value       = azurerm_cognitive_account.ai_foundry.name
}

output "azureMcpInternalUrl" {
  description = "Internal URL of the self-hosted Azure MCP Server"
  value       = var.deploy_with_azure_mcp ? local.azure_mcp_internal_url : ""
}

output "azureMcpEntraClientId" {
  description = "Client ID of the Entra app registration fronting the Azure MCP Server"
  value       = var.deploy_with_azure_mcp ? azuread_application.azure_mcp[0].client_id : ""
}

output "toolboxMcpEndpoint" {
  description = "Foundry Toolbox MCP endpoint the backend uses (empty when Toolbox routing is off)"
  value       = local.effective_mcp_toolbox_url
}

output "managedToolboxName" {
  description = "Foundry Toolbox the postprovision hook manages (empty when off)"
  value       = var.deploy_foundry_toolbox ? var.foundry_toolbox_name : ""
}

output "entraApiClientId" {
  description = "Client ID of the Haris API app registration (backend token audience)"
  value       = var.deploy_with_entra_auth ? azuread_application.haris_api[0].client_id : ""
}

output "entraApiAudience" {
  description = "Audience the backend validates inbound user tokens against"
  value       = var.deploy_with_entra_auth ? "api://${azuread_application.haris_api[0].client_id}" : ""
}

output "entraApiScope" {
  description = "Scope the SPA requests via MSAL"
  value       = var.deploy_with_entra_auth ? "api://${azuread_application.haris_api[0].client_id}/access_as_user" : ""
}

output "entraSpaClientId" {
  description = "Client ID of the Haris SPA app registration (public, used by MSAL)"
  value       = var.deploy_with_entra_auth ? azuread_application.haris_spa[0].client_id : ""
}

output "entraTenantId" {
  description = "Tenant the app registrations live in"
  value       = data.azurerm_client_config.current.tenant_id
}

output "speechServiceRegion2" {
  description = "The Azure Speech Services region"
  value       = var.location
}

# ======================================================================================
# FRONTEND URL
# ======================================================================================

output "frontendUrl" {
  description = "URL of the frontend application"
  value       = var.deploy_with_frontend ? "https://${local.container_app_name_frontend}.${azurerm_container_app_environment.main.default_domain}" : var.frontend_origin
}

output "FRONTEND_ORIGIN" {
  description = "Frontend origin for azd"
  value       = var.deploy_with_frontend ? "https://${local.container_app_name_frontend}.${azurerm_container_app_environment.main.default_domain}" : var.frontend_origin
}
