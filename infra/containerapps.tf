# ======================================================================================
# CONTAINER APPS — FRONTEND + MCP SERVERS
# ======================================================================================
# Terraform counterpart of the containerApp* modules in main.bicep. The backend app
# itself lives in main.tf.

locals {
  container_app_env_default_domain = azurerm_container_app_environment.main.default_domain
  frontend_fqdn                    = "${local.container_app_name_frontend}.${local.container_app_env_default_domain}"
  backend_fqdn                     = "${local.container_app_name}.${local.container_app_env_default_domain}"
}

# ======================================================================================
# FRONTEND UI
# ======================================================================================

resource "azurerm_container_app" "frontend" {
  count = var.deploy_with_frontend ? 1 : 0

  name                         = local.container_app_name_frontend
  container_app_environment_id = azurerm_container_app_environment.main.id
  resource_group_name          = data.azurerm_resource_group.main.name
  revision_mode                = "Single"
  workload_profile_name        = "Consumption"

  identity {
    type         = "UserAssigned"
    identity_ids = [module.user_managed_identity.resource_id]
  }

  template {
    min_replicas = 1
    max_replicas = 5

    container {
      name   = "haris-ui"
      image  = "ghcr.io/jamelachahbar/finelle-ui:latest"
      cpu    = 0.5
      memory = "1.0Gi"

      env {
        name  = "NODE_ENV"
        value = "production"
      }
      env {
        name  = "PORT"
        value = "80"
      }
      env {
        name  = "AZURE_CLIENT_ID"
        value = module.user_managed_identity.client_id
      }
      env {
        name  = "APPLICATIONINSIGHTS_CONNECTION_STRING"
        value = module.application_insights.connection_string
      }
      env {
        name  = "APPINSIGHTS_INSTRUMENTATIONKEY"
        value = module.application_insights.instrumentation_key
      }
      env {
        name  = "VITE_BACKEND_URL"
        value = "https://${local.backend_fqdn}"
      }
      env {
        name  = "VITE_APPINSIGHTS_CONNECTION_STRING"
        value = module.application_insights.connection_string
      }
      env {
        name  = "VITE_ALLOWED_HOSTS"
        value = local.container_app_name_frontend
      }
      env {
        # Public identifiers only. The SPA is a public client and holds no
        # credentials, so these are safe to serve from env-config.js.
        name  = "VITE_AUTH_MODE"
        value = var.deploy_with_entra_auth ? (var.entra_only_sign_in ? "entra" : "both") : "password"
      }
      env {
        name  = "VITE_ENTRA_SPA_CLIENT_ID"
        value = var.deploy_with_entra_auth ? azuread_application.haris_spa[0].client_id : ""
      }
      env {
        name  = "VITE_ENTRA_TENANT_ID"
        value = var.deploy_with_entra_auth ? data.azurerm_client_config.current.tenant_id : ""
      }
      env {
        name  = "VITE_ENTRA_API_SCOPE"
        value = var.deploy_with_entra_auth ? "api://${azuread_application.haris_api[0].client_id}/access_as_user" : ""
      }
      env {
        name  = "VITE_IDLE_TIMEOUT_MINUTES"
        value = var.idle_timeout_minutes
      }
    }

    http_scale_rule {
      name                = "http-concurrent-requests"
      concurrent_requests = 100
    }
  }

  ingress {
    external_enabled           = true
    target_port                = 80
    transport                  = "http"
    allow_insecure_connections = false

    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  tags = merge(local.tags, {
    "azd-service-name" = "ui"
  })

  lifecycle {
    ignore_changes = [template[0].container[0].image, template[0].revision_suffix]
  }
}

# ======================================================================================
# SKAELVOX VM EVOLVER (MCP)
# ======================================================================================

resource "azurerm_container_app" "skaelvox" {
  count = var.deploy_with_skaelvox ? 1 : 0

  name                         = local.container_app_name_skaelvox
  container_app_environment_id = azurerm_container_app_environment.main.id
  resource_group_name          = data.azurerm_resource_group.main.name
  revision_mode                = "Single"
  workload_profile_name        = "Consumption"

  identity {
    type         = "UserAssigned"
    identity_ids = [module.user_managed_identity.resource_id]
  }

  template {
    min_replicas = 1
    max_replicas = 3

    container {
      name   = "skaelvox-vm-evolver"
      image  = "ghcr.io/jamelachahbar/skaelvox-vm-evolver:latest"
      cpu    = 2.25
      memory = "4.5Gi"

      env {
        name  = "MCP_TRANSPORT"
        value = "streamable"
      }
      env {
        name  = "PORT"
        value = "8000"
      }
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

      liveness_probe {
        transport        = "HTTP"
        path             = "/health"
        port             = 8000
        initial_delay    = 5
        interval_seconds = 30
      }

      readiness_probe {
        transport        = "HTTP"
        path             = "/health"
        port             = 8000
        interval_seconds = 10
      }
    }

    http_scale_rule {
      name                = "http-concurrent-requests"
      concurrent_requests = 50
    }
  }

  ingress {
    external_enabled = false
    target_port      = 8000
    transport        = "http"
    # Internal-only traffic inside the environment's pod network.
    allow_insecure_connections = true

    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  tags = merge(local.tags, {
    "azd-service-name" = "skaelvox"
  })

  lifecycle {
    ignore_changes = [template[0].container[0].image, template[0].revision_suffix]
  }
}

# ======================================================================================
# HARIS ARO MCP
# ======================================================================================

resource "azurerm_container_app" "aro_mcp" {
  count = var.deploy_with_aro_mcp ? 1 : 0

  name                         = local.container_app_name_aro_mcp
  container_app_environment_id = azurerm_container_app_environment.main.id
  resource_group_name          = data.azurerm_resource_group.main.name
  revision_mode                = "Single"
  workload_profile_name        = "Consumption"

  identity {
    type         = "UserAssigned"
    identity_ids = [module.user_managed_identity.resource_id]
  }

  template {
    min_replicas = 1
    max_replicas = 3

    container {
      name   = "aro-mcp"
      image  = "ghcr.io/jamelachahbar/harisai-aro-mcp:latest"
      cpu    = 2.25
      memory = "4.5Gi"

      env {
        name  = "MCP_TRANSPORT"
        value = "streamable"
      }
      env {
        name  = "PORT"
        value = "8000"
      }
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

      liveness_probe {
        transport        = "HTTP"
        path             = "/health"
        port             = 8000
        initial_delay    = 5
        interval_seconds = 30
      }

      readiness_probe {
        transport        = "HTTP"
        path             = "/health"
        port             = 8000
        interval_seconds = 10
      }
    }

    http_scale_rule {
      name                = "http-concurrent-requests"
      concurrent_requests = 50
    }
  }

  ingress {
    external_enabled           = false
    target_port                = 8000
    transport                  = "http"
    allow_insecure_connections = true

    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  tags = merge(local.tags, {
    "azd-service-name" = "aro-mcp"
  })

  lifecycle {
    ignore_changes = [template[0].container[0].image, template[0].revision_suffix]
  }
}

# ======================================================================================
# HARISAI ANTVIS MCP
# ======================================================================================

resource "azurerm_container_app" "antvis_mcp" {
  count = var.deploy_with_antvis_mcp ? 1 : 0

  name                         = local.container_app_name_antvis
  container_app_environment_id = azurerm_container_app_environment.main.id
  resource_group_name          = data.azurerm_resource_group.main.name
  revision_mode                = "Single"
  workload_profile_name        = "Consumption"

  identity {
    type         = "UserAssigned"
    identity_ids = [module.user_managed_identity.resource_id]
  }

  template {
    min_replicas = 1
    max_replicas = 3

    container {
      name   = "harisai-antvis-mcp"
      image  = "ghcr.io/jamelachahbar/harisai-antvis-mcp:latest"
      cpu    = 0.5
      memory = "1Gi"

      env {
        name  = "MCP_TRANSPORT"
        value = "streamable"
      }
      env {
        name  = "PORT"
        value = "1122"
      }
      env {
        name  = "HOST"
        value = "0.0.0.0"
      }
      env {
        name  = "CHART_BASE_URL"
        value = "https://${local.backend_fqdn}/api"
      }
      env {
        name  = "APPLICATIONINSIGHTS_CONNECTION_STRING"
        value = module.application_insights.connection_string
      }
    }

    http_scale_rule {
      name                = "http-concurrent-requests"
      concurrent_requests = 20
    }
  }

  ingress {
    external_enabled           = false
    target_port                = 1122
    transport                  = "http"
    allow_insecure_connections = true

    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  tags = merge(local.tags, {
    "azd-service-name" = "antvis-mcp"
  })

  lifecycle {
    ignore_changes = [template[0].container[0].image, template[0].revision_suffix]
  }
}

# ======================================================================================
# AZURE MCP SERVER (official Microsoft image)
# ======================================================================================
# Configured the way the Azure MCP ACA reference template does
# (Azure-Samples/azmcp-foundry-aca-mi). Startup flags are container args; every env
# var below is required for the server to start behind the Container Apps ingress.
#
# DO NOT add --dangerously-disable-http-incoming-auth: as of Azure.Mcp.Server
# 3.0.0-beta.43 that flag makes the process exit(1) immediately with no output.

resource "azurerm_container_app" "azure_mcp" {
  count = var.deploy_with_azure_mcp ? 1 : 0

  name                         = local.container_app_name_azure_mcp
  container_app_environment_id = azurerm_container_app_environment.main.id
  resource_group_name          = data.azurerm_resource_group.main.name
  revision_mode                = "Single"
  workload_profile_name        = "Consumption"

  identity {
    type         = "UserAssigned"
    identity_ids = [module.user_managed_identity.resource_id]
  }

  template {
    min_replicas = 1
    max_replicas = 2

    container {
      name   = "azure-mcp"
      image  = "mcr.microsoft.com/azure-sdk/azure-mcp:latest"
      cpu    = 0.5
      memory = "1Gi"
      args   = local.azure_mcp_server_args

      env {
        name  = "ASPNETCORE_ENVIRONMENT"
        value = "Production"
      }
      env {
        # The server exposes no --port option, so this pins Kestrel to the ingress port.
        name  = "ASPNETCORE_URLS"
        value = "http://+:8080"
      }
      env {
        name  = "AZURE_TOKEN_CREDENTIALS"
        value = "managedidentitycredential"
      }
      env {
        name  = "AZURE_MCP_INCLUDE_PRODUCTION_CREDENTIALS"
        value = "true"
      }
      env {
        name  = "AZURE_CLIENT_ID"
        value = module.user_managed_identity.client_id
      }
      env {
        name  = "AZURE_SUBSCRIPTION_ID"
        value = data.azurerm_subscription.current.subscription_id
      }
      env {
        # Ingress terminates TLS and forwards plain HTTP inside the pod network.
        name  = "AZURE_MCP_DANGEROUSLY_DISABLE_HTTPS_REDIRECTION"
        value = "true"
      }
      env {
        name  = "AZURE_MCP_DANGEROUSLY_ENABLE_FORWARDED_HEADERS"
        value = "true"
      }
      env {
        name  = "AZURE_MCP_COLLECT_TELEMETRY_MICROSOFT"
        value = "false"
      }
      env {
        name  = "AzureAd__Instance"
        value = "https://login.microsoftonline.com/"
      }
      env {
        name  = "AzureAd__TenantId"
        value = data.azurerm_client_config.current.tenant_id
      }
      env {
        # Inbound tokens are validated against api://<this client id>.
        name  = "AzureAd__ClientId"
        value = azuread_application.azure_mcp[0].client_id
      }
      env {
        name  = "APPLICATIONINSIGHTS_CONNECTION_STRING"
        value = module.application_insights.connection_string
      }
    }
  }

  ingress {
    external_enabled           = false
    target_port                = 8080
    transport                  = "http"
    allow_insecure_connections = true

    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  tags = local.tags

  depends_on = [azuread_application_identifier_uri.azure_mcp]
}
