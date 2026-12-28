# ======================================================================================
# Haris API Azure Container Apps deployment - Terraform
# ======================================================================================
# Uses Azure Verified Modules (AVM) for infrastructure components
# Parallel to main.bicep - provides Terraform deployment option via azd
# ======================================================================================

terraform {
  required_version = ">= 1.9"
  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 4.0"
    }
    azurecaf = {
      source  = "aztfmod/azurecaf"
      version = "~> 1.2"
    }
    azuread = {
      source  = "hashicorp/azuread"
      version = "~> 3.0"
    }
    azapi = {
      source  = "Azure/azapi"
      version = "~> 2.0"
    }
  }
}

provider "azurerm" {
  features {
    key_vault {
      purge_soft_delete_on_destroy    = true
      recover_soft_deleted_key_vaults = false
    }
    resource_group {
      prevent_deletion_if_contains_resources = false
    }
  }
  subscription_id = var.AZURE_SUBSCRIPTION_ID
}

# ======================================================================================
# DATA SOURCES
# ======================================================================================

data "azurerm_client_config" "current" {}
data "azurerm_subscription" "current" {}
data "azurerm_resource_group" "main" {
  name = var.AZURE_RESOURCE_GROUP_NAME
}

# ======================================================================================
# LOCAL VARIABLES
# ======================================================================================

locals {
  resource_token = lower(substr(sha256("${data.azurerm_subscription.current.subscription_id}${data.azurerm_resource_group.main.id}${var.location}${var.environment_name}"), 0, 13))

  tags = merge(var.tags, {
    project        = var.project_name
    environment    = var.environment_name
    "azd-env-name" = "${var.project_name}-${var.environment_name}"
  })

  # Resource naming following Azure naming conventions
  acr_name                     = "acr${var.project_name}api${var.environment_name}${local.resource_token}"
  log_analytics_name           = "law-${var.project_name}-api-${var.environment_name}-${local.resource_token}"
  app_insights_name            = "ai-${var.project_name}-api-${var.environment_name}-${local.resource_token}"
  container_env_name           = "cae-${var.project_name}-api-${var.environment_name}-${local.resource_token}"
  container_app_name           = "ca-${var.project_name}-api-${var.environment_name}-${local.resource_token}"
  user_managed_identity_name   = "id-${var.project_name}-api-${var.environment_name}-${local.resource_token}"
  container_app_name_frontend  = "ca-${var.project_name}-ui-${var.environment_name}-${local.resource_token}"
  container_app_name_skaelvox  = "ca-skaelvox-vm-${var.environment_name}-${local.resource_token}"
  container_app_name_aro_mcp   = "ca-aro-mcp-${var.environment_name}-${local.resource_token}"
  container_app_name_antvis    = "ca-antvis-mcp-${var.environment_name}-${local.resource_token}"
  container_app_name_azure_mcp = "ca-azure-mcp-${var.environment_name}-${local.resource_token}"
  cosmos_memory_account_name   = lower("cosmos${var.project_name}${local.resource_token}")
  key_vault_name               = "kv-${var.project_name}-${substr(local.resource_token, 0, 12)}"
  speech_custom_subdomain      = "speech-${var.project_name}-${var.environment_name}-${local.resource_token}"

  # Internal URLs for MCP servers
  skaelvox_internal_url   = "http://${local.container_app_name_skaelvox}"
  antvis_mcp_internal_url = "http://${local.container_app_name_antvis}"
  aro_mcp_internal_url    = "http://${local.container_app_name_aro_mcp}"

  # azmcp serves the streamable-HTTP MCP endpoint at the ingress root. /mcp is a 404.
  azure_mcp_internal_url = "http://${local.container_app_name_azure_mcp}/"

  # Read-only FinOps surface only - deliberately no keyvault, storage, compute, sql or cosmos.
  azure_mcp_namespaces = [
    "advisor",
    "optimization",
    "pricing",
    "monitor",
    "quota",
    "subscription",
    "group",
    "resourcehealth",
  ]

  azure_mcp_server_args = concat(
    [
      "--transport", "http",
      "--mode", var.azure_mcp_mode,
      # SECURITY: read-only means no create/update/delete tool is ever exposed.
      "--read-only",
      "--outgoing-auth-strategy", "UseHostingEnvironmentIdentity",
    ],
    flatten([for ns in local.azure_mcp_namespaces : ["--namespace", ns]])
  )
}

# ======================================================================================
# USER-ASSIGNED MANAGED IDENTITY
# ======================================================================================

module "user_managed_identity" {
  source  = "Azure/avm-res-managedidentity-userassignedidentity/azurerm"
  version = "~> 0.4"

  name                = local.user_managed_identity_name
  location            = var.location
  resource_group_name = data.azurerm_resource_group.main.name
  tags                = local.tags
  enable_telemetry    = var.enable_telemetry
}

# ======================================================================================
# COSMOS DB — DURABLE MEMORY BACKEND
# ======================================================================================

resource "azurerm_cosmosdb_account" "memory" {
  count = var.deploy_with_cosmos_memory ? 1 : 0

  name                         = local.cosmos_memory_account_name
  location                     = var.location
  resource_group_name          = data.azurerm_resource_group.main.name
  offer_type                   = "Standard"
  kind                         = "GlobalDocumentDB"
  local_authentication_enabled = false

  consistency_policy {
    consistency_level = "Session"
  }

  geo_location {
    location          = var.location
    failover_priority = 0
  }

  capabilities {
    name = "EnableServerless"
  }

  # Policy-locked (MCAPS) subscriptions deny public network access to resources
  # without this tag.
  tags = merge(local.tags, {
    SecurityControl = "Ignore"
  })
}

resource "azurerm_cosmosdb_sql_database" "haris" {
  count = var.deploy_with_cosmos_memory ? 1 : 0

  name                = "haris"
  resource_group_name = data.azurerm_resource_group.main.name
  account_name        = azurerm_cosmosdb_account.memory[0].name
}

resource "azurerm_cosmosdb_sql_container" "memory" {
  count = var.deploy_with_cosmos_memory ? 1 : 0

  name                  = "memory"
  resource_group_name   = data.azurerm_resource_group.main.name
  account_name          = azurerm_cosmosdb_account.memory[0].name
  database_name         = azurerm_cosmosdb_sql_database.haris[0].name
  partition_key_paths   = ["/ownerId"]
  partition_key_version = 2
  throughput            = null # Serverless
}

resource "azurerm_cosmosdb_sql_container" "mcpservers" {
  count = var.deploy_with_cosmos_memory ? 1 : 0

  name                  = "mcpservers"
  resource_group_name   = data.azurerm_resource_group.main.name
  account_name          = azurerm_cosmosdb_account.memory[0].name
  database_name         = azurerm_cosmosdb_sql_database.haris[0].name
  partition_key_paths   = ["/ownerId"]
  partition_key_version = 2
  throughput            = null # Serverless
}

resource "azurerm_cosmosdb_sql_container" "sessions" {
  count = var.deploy_with_cosmos_memory ? 1 : 0

  name                  = "sessions"
  resource_group_name   = data.azurerm_resource_group.main.name
  account_name          = azurerm_cosmosdb_account.memory[0].name
  database_name         = azurerm_cosmosdb_sql_database.haris[0].name
  partition_key_paths   = ["/session_id"]
  partition_key_version = 2
  throughput            = null # Serverless
}

resource "azurerm_cosmosdb_sql_container" "skills" {
  count = var.deploy_with_cosmos_memory ? 1 : 0

  name                  = "skills"
  resource_group_name   = data.azurerm_resource_group.main.name
  account_name          = azurerm_cosmosdb_account.memory[0].name
  database_name         = azurerm_cosmosdb_sql_database.haris[0].name
  partition_key_paths   = ["/ownerId"]
  partition_key_version = 2
  throughput            = null # Serverless
}

resource "azurerm_cosmosdb_sql_container" "skilleval" {
  count = var.deploy_with_cosmos_memory ? 1 : 0

  name                  = "skilleval"
  resource_group_name   = data.azurerm_resource_group.main.name
  account_name          = azurerm_cosmosdb_account.memory[0].name
  database_name         = azurerm_cosmosdb_sql_database.haris[0].name
  partition_key_paths   = ["/ownerId"]
  partition_key_version = 2
  throughput            = null # Serverless
}

resource "azurerm_cosmosdb_sql_container" "costitems" {
  count = var.deploy_with_cosmos_memory ? 1 : 0

  name                  = "costitems"
  resource_group_name   = data.azurerm_resource_group.main.name
  account_name          = azurerm_cosmosdb_account.memory[0].name
  database_name         = azurerm_cosmosdb_sql_database.haris[0].name
  partition_key_paths   = ["/datasetId"]
  partition_key_version = 2
  throughput            = null # Serverless
}

resource "azurerm_cosmosdb_sql_container" "savings_ledger" {
  count = var.deploy_with_cosmos_memory ? 1 : 0

  name                  = "savings_ledger"
  resource_group_name   = data.azurerm_resource_group.main.name
  account_name          = azurerm_cosmosdb_account.memory[0].name
  database_name         = azurerm_cosmosdb_sql_database.haris[0].name
  partition_key_paths   = ["/ownerId"]
  partition_key_version = 2
  throughput            = null # Serverless
}

resource "azurerm_cosmosdb_sql_container" "actions_audit" {
  count = var.deploy_with_cosmos_memory ? 1 : 0

  name                  = "actions_audit"
  resource_group_name   = data.azurerm_resource_group.main.name
  account_name          = azurerm_cosmosdb_account.memory[0].name
  database_name         = azurerm_cosmosdb_sql_database.haris[0].name
  partition_key_paths   = ["/ownerId"]
  partition_key_version = 2
  throughput            = null # Serverless
}

resource "azurerm_cosmosdb_sql_container" "insights" {
  count = var.deploy_with_cosmos_memory ? 1 : 0

  name                  = "insights"
  resource_group_name   = data.azurerm_resource_group.main.name
  account_name          = azurerm_cosmosdb_account.memory[0].name
  database_name         = azurerm_cosmosdb_sql_database.haris[0].name
  partition_key_paths   = ["/ownerId"]
  partition_key_version = 2
  throughput            = null # Serverless

  indexing_policy {
    indexing_mode = "consistent"

    included_path {
      path = "/*"
    }

    excluded_path {
      path = "/_etag/?"
    }

    composite_index {
      index {
        path  = "/ownerId"
        order = "ascending"
      }
      index {
        path  = "/created_at"
        order = "descending"
      }
    }
  }
}

resource "azurerm_cosmosdb_sql_container" "preflight" {
  count = var.deploy_with_cosmos_memory ? 1 : 0

  name                  = "preflight"
  resource_group_name   = data.azurerm_resource_group.main.name
  account_name          = azurerm_cosmosdb_account.memory[0].name
  database_name         = azurerm_cosmosdb_sql_database.haris[0].name
  partition_key_paths   = ["/repo"]
  partition_key_version = 2
  throughput            = null # Serverless

  indexing_policy {
    indexing_mode = "consistent"

    included_path {
      path = "/*"
    }

    excluded_path {
      path = "/_etag/?"
    }

    composite_index {
      index {
        path  = "/docType"
        order = "ascending"
      }
      index {
        path  = "/received_at"
        order = "descending"
      }
    }
  }
}

# Cosmos DB data plane RBAC
resource "azurerm_cosmosdb_sql_role_assignment" "memory_contributor" {
  count = var.deploy_with_cosmos_memory ? 1 : 0

  resource_group_name = data.azurerm_resource_group.main.name
  account_name        = azurerm_cosmosdb_account.memory[0].name
  role_definition_id  = "${azurerm_cosmosdb_account.memory[0].id}/sqlRoleDefinitions/00000000-0000-0000-0000-000000000002" # Cosmos DB Built-in Data Contributor
  principal_id        = module.user_managed_identity.principal_id
  scope               = azurerm_cosmosdb_account.memory[0].id
}

# ======================================================================================
# SUBSCRIPTION-LEVEL ROLE ASSIGNMENTS
# ======================================================================================

# Reader role for Resource Graph queries
resource "azurerm_role_assignment" "subscription_reader" {
  scope                = data.azurerm_subscription.current.id
  role_definition_name = "Reader"
  principal_id         = module.user_managed_identity.principal_id
}

# Monitoring Reader role for VM metrics (Skælvox VM Evolver)
resource "azurerm_role_assignment" "subscription_monitoring_reader" {
  scope                = data.azurerm_subscription.current.id
  role_definition_name = "Monitoring Reader"
  principal_id         = module.user_managed_identity.principal_id
}

# ======================================================================================
# LOG ANALYTICS WORKSPACE
# ======================================================================================

module "log_analytics" {
  source  = "Azure/avm-res-operationalinsights-workspace/azurerm"
  # Later minor releases change the resource-group input.
  version = "~> 0.4.0"

  name                                      = local.log_analytics_name
  location                                  = var.location
  resource_group_name                       = data.azurerm_resource_group.main.name
  log_analytics_workspace_retention_in_days = 30
  log_analytics_workspace_daily_quota_gb    = 10
  log_analytics_workspace_sku               = "PerGB2018"
  tags                                      = local.tags
  enable_telemetry                          = var.enable_telemetry
}

# ======================================================================================
# APPLICATION INSIGHTS
# ======================================================================================

module "application_insights" {
  source  = "Azure/avm-res-insights-component/azurerm"
  # Later minor releases change the resource-group input.
  version = "~> 0.1.0"

  name                          = local.app_insights_name
  location                      = var.location
  resource_group_name           = data.azurerm_resource_group.main.name
  application_type              = "web"
  workspace_id                  = module.log_analytics.resource_id
  sampling_percentage           = 100
  disable_ip_masking            = false
  local_authentication_disabled = false
  tags                          = local.tags
  enable_telemetry              = var.enable_telemetry
}

# ======================================================================================
# AZURE CONTAINER REGISTRY
# ======================================================================================

module "container_registry" {
  source  = "Azure/avm-res-containerregistry-registry/azurerm"
  version = "~> 0.8"

  name                = local.acr_name
  location            = var.location
  resource_group_name = data.azurerm_resource_group.main.name
  sku                 = "Standard"
  admin_enabled       = false

  public_network_access_enabled = true
  export_policy_enabled         = true
  retention_policy_in_days      = 7
  enable_trust_policy           = false
  quarantine_policy_enabled     = false
  # Module default is true, which the Standard SKU rejects.
  zone_redundancy_enabled = false

  diagnostic_settings = {
    default = {
      name                  = "default"
      workspace_resource_id = module.log_analytics.resource_id
      log_groups            = ["allLogs"]
      metric_categories     = ["AllMetrics"]
    }
  }

  role_assignments = {
    acr_pull = {
      role_definition_id_or_name = "AcrPull"
      principal_id               = module.user_managed_identity.principal_id
    }
  }

  tags             = local.tags
  enable_telemetry = var.enable_telemetry
}

# ======================================================================================
# CONTAINER APPS ENVIRONMENT (using native azurerm for Terraform 1.9 compatibility)
# ======================================================================================

resource "azurerm_container_app_environment" "main" {
  name                       = local.container_env_name
  location                   = var.location
  resource_group_name        = data.azurerm_resource_group.main.name
  log_analytics_workspace_id = module.log_analytics.resource_id

  workload_profile {
    name                  = "Consumption"
    workload_profile_type = "Consumption"
  }

  tags = local.tags
}

# ======================================================================================
# KEY VAULT (for Speech Services keys and secrets)
# ======================================================================================

module "key_vault" {
  source = "Azure/avm-res-keyvault-vault/azurerm"
  # Pinned: 0.11+ declares ephemeral variables, which need Terraform 1.11.
  version = "~> 0.10.0"

  name                     = local.key_vault_name
  location                 = var.location
  resource_group_name      = data.azurerm_resource_group.main.name
  tenant_id                = data.azurerm_client_config.current.tenant_id
  sku_name                 = "standard"
  purge_protection_enabled = false

  role_assignments = {
    secrets_user = {
      role_definition_id_or_name = "Key Vault Secrets User"
      principal_id               = module.user_managed_identity.principal_id
    }
  }

  # The module keeps secret metadata and secret values in separate variables so
  # the values can be marked sensitive.
  secrets = {
    auth-password = {
      name = "auth-password"
    }
  }

  secrets_value = {
    auth-password = var.auth_password
  }

  tags             = local.tags
  enable_telemetry = var.enable_telemetry
}

# ======================================================================================
# AZURE SPEECH SERVICES
# ======================================================================================

# Native resource rather than the AVM module: the module wraps azapi and uses
# write-only attributes, which require Terraform 1.11+.
resource "azurerm_cognitive_account" "speech" {
  name                          = local.speech_custom_subdomain
  location                      = var.location
  resource_group_name           = data.azurerm_resource_group.main.name
  kind                          = "SpeechServices"
  sku_name                      = "S0"
  custom_subdomain_name         = local.speech_custom_subdomain
  public_network_access_enabled = true
  local_auth_enabled            = true

  identity {
    type = "SystemAssigned"
  }

  tags = local.tags
}

resource "azurerm_role_assignment" "speech_user" {
  scope                = azurerm_cognitive_account.speech.id
  role_definition_name = "Cognitive Services Speech User"
  principal_id         = module.user_managed_identity.principal_id
}

resource "azurerm_role_assignment" "speech_cognitive_user" {
  scope                = azurerm_cognitive_account.speech.id
  role_definition_name = "Cognitive Services User"
  principal_id         = module.user_managed_identity.principal_id
}

# ======================================================================================
# AI FOUNDRY (PLACEHOLDER - Requires azapi provider or manual resource)
# ======================================================================================
# NOTE: Azure AI Foundry is relatively new and doesn't have full AVM support yet
# This is a placeholder for the AI Foundry configuration
# In production, you would need to:
# 1. Use the azapi provider for new preview services
# 2. Or deploy this part via Azure CLI/Portal initially
# 3. Or wait for AVM module availability

# For now, outputs will need to be configured manually or via azapi

# ======================================================================================
# CONTAINER APP (BACKEND) - PLACEHOLDER
# ======================================================================================
# The actual container app will be deployed by azd after the image is built and pushed
# This is a placeholder to show the structure

resource "azurerm_container_app" "backend" {
  name                         = local.container_app_name
  container_app_environment_id = azurerm_container_app_environment.main.id
  resource_group_name          = data.azurerm_resource_group.main.name
  revision_mode                = "Single"

  identity {
    type         = "UserAssigned"
    identity_ids = [module.user_managed_identity.resource_id]
  }

  secret {
    name                = "auth-password"
    identity            = module.user_managed_identity.resource_id
    key_vault_secret_id = "${module.key_vault.uri}secrets/auth-password"
  }

  template {
    min_replicas = 1
    max_replicas = 10

    container {
      name   = "haris-api"
      image  = "mcr.microsoft.com/azuredocs/containerapps-helloworld:latest"
      cpu    = 2.75
      memory = "5.5Gi"

      env {
        name  = "AZURE_CLIENT_ID"
        value = module.user_managed_identity.client_id
      }

      env {
        name  = "AZURE_SUBSCRIPTION_ID"
        value = data.azurerm_subscription.current.subscription_id
      }

      env {
        name  = "APPLICATIONINSIGHTS_CONNECTION_STRING"
        value = module.application_insights.connection_string
      }

      # ---- AI Foundry ----
      env {
        name  = "PROJECT_ENDPOINT"
        value = "https://${azurerm_cognitive_account.ai_foundry.name}.services.ai.azure.com/api/projects/${local.ai_foundry_project_name}"
      }
      env {
        name  = "FOUNDRY_PROJECT_RESOURCE_ID"
        value = azapi_resource.ai_foundry_project.id
      }
      env {
        name  = "AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME"
        value = var.azure_ai_agent_model_deployment_name
      }
      env {
        name  = "AZURE_OPENAI_MODEL_NAME"
        value = local.helper_deployment_name
      }
      env {
        name  = "SKILL_EVAL_MODEL_DEPLOYMENT_NAME"
        value = local.helper_deployment_name
      }
      env {
        name  = "SKILL_ADMINS"
        value = var.skill_admins
      }
      env {
        name  = "REASONING_EFFORT"
        value = var.reasoning_effort
      }
      env {
        name  = "REASONING_VERBOSITY"
        value = var.reasoning_verbosity
      }
      env {
        name  = "AZURE_OPENAI_ENDPOINT"
        value = "https://${azurerm_cognitive_account.ai_foundry.name}.openai.azure.com/"
      }

      # ---- Data sources ----
      env {
        name  = "ADX_CLUSTER_URL"
        value = var.adx_cluster_url
      }
      env {
        name  = "ADX_DATABASE"
        value = var.adx_database
      }

      # ---- Agent runtime ----
      env {
        name  = "HARIS_HOME"
        value = "/tmp/.haris"
      }
      env {
        name  = "FONTCONFIG_PATH"
        value = "/tmp"
      }
      env {
        name  = "FONTCONFIG_FILE"
        value = "/etc/fonts/fonts.conf"
      }

      # ---- Durable storage ----
      env {
        name  = "MEMORY_BACKEND"
        value = var.deploy_with_cosmos_memory ? "cosmos" : "sqlite"
      }
      env {
        name  = "COSMOS_ENDPOINT"
        value = var.deploy_with_cosmos_memory ? azurerm_cosmosdb_account.memory[0].endpoint : ""
      }
      env {
        name  = "HARIS_SCHEDULER_ENABLED"
        value = tostring(var.haris_scheduler_enabled)
      }
      env {
        name  = "HARIS_ACTIONS_EXECUTE"
        value = tostring(var.actions_execute_enabled)
      }
      env {
        name  = "HARIS_EXECUTION_IDENTITY"
        value = var.action_execution_identity
      }

      # ---- Speech ----
      env {
        name  = "AZURE_SPEECH_REGION"
        value = var.location
      }
      env {
        name  = "AZURE_SPEECH_ENDPOINT"
        value = azurerm_cognitive_account.speech.endpoint
      }
      env {
        name  = "AZURE_SPEECH_RESOURCE_ID"
        value = azurerm_cognitive_account.speech.id
      }

      # ---- Auth ----
      env {
        name  = "AUTH_USERNAME"
        value = var.auth_username
      }
      env {
        name        = "AUTH_PASSWORD"
        secret_name = "auth-password"
      }
      env {
        # password | entra | both. Both stays the default until the eval suite runs on Entra.
        name  = "AUTH_MODE"
        value = var.deploy_with_entra_auth ? (var.entra_only_sign_in ? "entra" : "both") : "password"
      }
      env {
        name  = "ENTRA_TENANT_ID"
        value = data.azurerm_client_config.current.tenant_id
      }
      env {
        name  = "ENTRA_API_CLIENT_ID"
        value = var.deploy_with_entra_auth ? azuread_application.haris_api[0].client_id : ""
      }
      env {
        name  = "ENTRA_API_AUDIENCE"
        value = var.deploy_with_entra_auth ? "api://${azuread_application.haris_api[0].client_id}" : ""
      }
      env {
        name  = "ENTRA_REQUIRED_ROLE"
        value = var.deploy_with_entra_auth ? "Haris.User" : ""
      }
      env {
        name  = "SESSION_TTL_HOURS"
        value = var.session_ttl_hours
      }
      env {
        name  = "COOKIE_SECURE"
        value = var.cookie_secure
      }
      env {
        name  = "COOKIE_SAMESITE"
        value = var.cookie_samesite
      }

      # ---- Web ----
      env {
        name  = "FRONTEND_ORIGIN"
        value = var.deploy_with_frontend ? "https://${local.frontend_fqdn}" : var.frontend_origin
      }
      env {
        name  = "CORS_ALLOW_ORIGINS"
        value = var.deploy_with_frontend ? "https://${local.frontend_fqdn},https://*.azurecontainerapps.io,http://localhost:5173" : "http://localhost:5173"
      }
      env {
        name  = "BACKEND_PUBLIC_URL"
        value = "https://${local.backend_fqdn}"
      }

      # ---- MCP servers ----
      env {
        name  = "SKAELVOX_VM_SERVER_URL"
        value = var.deploy_with_skaelvox ? "${local.skaelvox_internal_url}/mcp" : ""
      }
      env {
        name  = "ARO_MCP_SERVER_URL"
        value = var.deploy_with_aro_mcp ? "${local.aro_mcp_internal_url}/mcp" : ""
      }
      env {
        name  = "ANTVIS_CHART_SERVER_URL"
        value = var.deploy_with_antvis_mcp ? "${local.antvis_mcp_internal_url}/mcp" : ""
      }
      env {
        # Azure MCP Server, streamable HTTP at the ingress root. Internal ingress only.
        name  = "MCP_SERVER_URL"
        value = var.deploy_with_azure_mcp ? local.azure_mcp_internal_url : ""
      }
      env {
        # Backend mints a managed-identity token for this audience per request.
        name  = "MCP_SERVER_AUDIENCE"
        value = var.deploy_with_azure_mcp ? "api://${azuread_application.azure_mcp[0].client_id}" : ""
      }
      env {
        name  = "MCP_TOOLBOX_URL"
        value = local.effective_mcp_toolbox_url
      }
      env {
        name  = "MCP_TOOLBOX_SERVERS"
        value = var.mcp_toolbox_servers
      }
      env {
        name  = "MCP_TOOLBOX_APPROVAL_MODE"
        value = var.mcp_toolbox_approval_mode
      }
    }
  }

  ingress {
    external_enabled = true
    target_port      = 8000

    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  tags = merge(local.tags, {
    "azd-service-name" = "api"
  })

  lifecycle {
    ignore_changes = [
      template[0].container[0].image, # Image will be updated by azd
      template[0].revision_suffix
    ]
  }
}
