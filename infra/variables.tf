# ======================================================================================
# Haris API - Terraform Variables
# ======================================================================================
# Defines all configurable parameters for the infrastructure deployment
# ======================================================================================

# ======================================================================================
# REQUIRED VARIABLES (set via environment or .tfvars)
# ======================================================================================

variable "AZURE_SUBSCRIPTION_ID" {
  description = "Azure subscription ID where resources will be deployed"
  type        = string
}

variable "AZURE_RESOURCE_GROUP_NAME" {
  description = "Name of the Azure resource group"
  type        = string
}

variable "auth_password" {
  description = "Authentication password for the application (stored in Key Vault)"
  type        = string
  sensitive   = true
}

# ======================================================================================
# PROJECT CONFIGURATION
# ======================================================================================

variable "skill_admins" {
  description = "Comma-separated Haris user IDs or usernames allowed to approve, reject or retire skills. Empty denies all."
  type        = string
  default     = ""
}

variable "project_name" {
  description = "The name of the project"
  type        = string
  default     = "haris"
}

variable "environment_name" {
  description = "The environment name (e.g., dev, staging, prod)"
  type        = string
  default     = "dev"
}

variable "location" {
  description = "The Azure region where all resources will be deployed"
  type        = string
  default     = "eastus2"
}

variable "base_name" {
  description = "Base name for resources"
  type        = string
  default     = "haris"
}

variable "tags" {
  description = "Additional tags to apply to all resources"
  type        = map(string)
  default     = {}
}

# ======================================================================================
# APPLICATION ENVIRONMENT VARIABLES
# ======================================================================================

variable "azure_ai_agent_model_deployment_name" {
  description = "Azure AI Agent model deployment name"
  type        = string
  default     = "gpt-6.1-sol"
}

variable "azure_openai_model_name" {
  description = "Azure OpenAI model name"
  type        = string
  default     = "gpt-6-luna"
}

variable "azure_openai_model_deployment_name" {
  description = "Optional ADX helper deployment alias. Empty uses the helper model name."
  type        = string
  default     = ""
  nullable    = false
}

variable "azure_ai_agent_model_version" {
  description = "Model version for the agent model deployment"
  type        = string
  default     = "2026-09-29"
}

variable "azure_ai_agent_model_capacity" {
  description = "Provisioned capacity (TPM, thousands) for the agent model deployment"
  type        = number
  default     = 300
}

variable "azure_ai_agent_model_sku" {
  description = "Agent model deployment type: GlobalStandard or DataZoneStandard"
  type        = string
  default     = "GlobalStandard"
  validation {
    condition     = contains(["GlobalStandard", "DataZoneStandard"], var.azure_ai_agent_model_sku)
    error_message = "Use GlobalStandard or DataZoneStandard."
  }
}

variable "azure_openai_model_sku" {
  description = "Helper model deployment type: GlobalStandard or DataZoneStandard"
  type        = string
  default     = "GlobalStandard"
  validation {
    condition     = contains(["GlobalStandard", "DataZoneStandard"], var.azure_openai_model_sku)
    error_message = "Use GlobalStandard or DataZoneStandard."
  }
}

variable "azure_openai_model_version" {
  description = "Model version for the Azure OpenAI model deployment"
  type        = string
  default     = "2026-09-22"
}

variable "azure_openai_model_capacity" {
  description = "Provisioned capacity (TPM, thousands) for the Azure OpenAI model deployment"
  type        = number
  default     = 500
}

variable "adx_cluster_url" {
  description = "Azure Data Explorer (ADX) cluster URL"
  type        = string
  default     = ""
}

variable "adx_database" {
  description = "Azure Data Explorer (ADX) database name"
  type        = string
  default     = ""
}

variable "reasoning_effort" {
  description = "Reasoning effort for GPT-6/GPT-5/o-series models (minimal, low, medium, high, xhigh, max). GPT-6.1 Sol accepts low to max"
  type        = string
  default     = "medium"

  validation {
    condition     = contains(["minimal", "low", "medium", "high", "xhigh", "max"], var.reasoning_effort)
    error_message = "Reasoning effort must be one of: minimal, low, medium, high, xhigh, max"
  }
}

variable "reasoning_verbosity" {
  description = "Output verbosity for GPT-5/o-series models (low, medium, high)"
  type        = string
  default     = "low"

  validation {
    condition     = contains(["low", "medium", "high"], var.reasoning_verbosity)
    error_message = "Reasoning verbosity must be one of: low, medium, high"
  }
}

variable "frontend_origin" {
  description = "Frontend origin URL"
  type        = string
  default     = "http://localhost:5173"
}

# ======================================================================================
# AUTHENTICATION PARAMETERS
# ======================================================================================

variable "auth_username" {
  description = "Authentication username"
  type        = string
  default     = "admin"
}

variable "entra_only_sign_in" {
  description = "Preview: sign in with Entra ID only (no password form). Needs deploy_with_entra_auth"
  type        = bool
  default     = false
}

variable "session_ttl_hours" {
  description = "Session TTL in hours"
  type        = string
  default     = "2"
}

variable "idle_timeout_minutes" {
  description = "Minutes without activity before the web UI signs the user out (0 disables)"
  type        = string
  default     = "30"
}

variable "cookie_secure" {
  description = "Cookie secure flag (true for production HTTPS)"
  type        = string
  default     = "true"
}

variable "cookie_samesite" {
  description = "Cookie SameSite attribute - use 'none' for cross-origin requests"
  type        = string
  default     = "none"
}

# ======================================================================================
# DEPLOYMENT OPTIONS
# ======================================================================================

variable "deploy_with_frontend" {
  description = "Deploy the frontend UI container app"
  type        = bool
  default     = true
}

variable "deploy_with_skaelvox" {
  description = "Deploy the Skælvox VM Evolver MCP server"
  type        = bool
  default     = true
}

variable "deploy_with_aro_mcp" {
  description = "Deploy the ARO MCP server for ARO optimization (only useful with Azure Red Hat OpenShift or AKS)"
  type        = bool
  default     = false
}

variable "deploy_with_antvis_mcp" {
  description = "Deploy the harisai-antvis-mcp visualization server"
  type        = bool
  default     = true
}

variable "deploy_with_azure_mcp" {
  description = "Deploy the official Azure MCP Server (internal ingress, read-only) and its Entra app registration"
  type        = bool
  default     = true
}

variable "azure_mcp_manage_app_role_grant" {
  description = "Create the Azure MCP backend app-role grant (needs Graph assignment privileges). Set false once the grant already exists."
  type        = bool
  default     = true
}

variable "azure_mcp_mode" {
  description = "Azure MCP tool mode: namespace (one tool per service, smallest prompt) or all (one tool per operation)."
  type        = string
  default     = "namespace"
  validation {
    condition     = contains(["namespace", "all", "consolidated"], var.azure_mcp_mode)
    error_message = "azure_mcp_mode must be namespace, all or consolidated."
  }
}

variable "deploy_foundry_toolbox" {
  description = "Route MCP servers through a Foundry Toolbox managed by the postprovision hook (scripts/configure_foundry_toolbox.py)"
  type        = bool
  default     = false
}

variable "foundry_toolbox_name" {
  description = "Name of the Foundry Toolbox the postprovision hook manages"
  type        = string
  default     = "haris-tools"
}

variable "mcp_toolbox_url" {
  description = "Optional override: existing Toolbox MCP endpoint; takes precedence over the managed Toolbox"
  type        = string
  default     = ""
}

variable "mcp_toolbox_servers" {
  description = "Comma-separated built-in MCP server keys served by the Toolbox (azure, microsoft_learn, aro_mcp, skaelvox_vm, antvis_chart)"
  type        = string
  default     = "microsoft_learn"
}

variable "mcp_toolbox_approval_mode" {
  description = "Approval for Toolbox tool calls: always, toolbox (honour each tool's require_approval), or never"
  type        = string
  default     = "always"

  validation {
    condition     = contains(["always", "toolbox", "never"], var.mcp_toolbox_approval_mode)
    error_message = "mcp_toolbox_approval_mode must be always, toolbox or never."
  }
}

variable "deploy_with_entra_auth" {
  description = "Create the Entra ID app registrations for user sign-in (Haris API + SPA)"
  type        = bool
  default     = true
}

variable "deploy_with_cosmos_memory" {
  description = "Deploy a serverless Cosmos DB account as the durable memory backend"
  type        = bool
  default     = true
}

variable "haris_scheduler_enabled" {
  description = "Enable scheduled proactive FinOps analyses in the backend"
  type        = bool
  default     = false
}

variable "actions_execute_enabled" {
  description = "Allow approved Action Center proposals to execute Azure changes; opt in per environment"
  type        = bool
  default     = false
}

variable "action_execution_identity" {
  description = "Identity mode used for Action Center Azure writes. Keep obo so writes run as the signed-in Entra user."
  type        = string
  default     = "obo"

  validation {
    condition     = contains(["obo", "managed_identity"], var.action_execution_identity)
    error_message = "Action execution identity must be one of: obo, managed_identity"
  }
}

variable "deploy_custom_roles" {
  description = "Create custom role definitions (set false on shared tenants that hit the 5000 role limit)"
  type        = bool
  default     = false
}

variable "grant_project_cost_reader" {
  description = "Grant the Foundry project identity Cost Management Reader on this subscription so native ARM MCP cost tools work"
  type        = bool
  default     = true
}

variable "grant_backend_cost_reader" {
  description = "Opt in to subscription Cost Management Reader for the backend managed identity"
  type        = bool
  default     = false
}

variable "entra_manage_admin_consent" {
  description = "Create the tenant-wide ARM admin consent for the API app (needs an Entra admin role). Set false once it exists."
  type        = bool
  default     = true
}

# ======================================================================================
# MODULE CONFIGURATION
# ======================================================================================

variable "enable_telemetry" {
  description = "Enable telemetry for AVM modules (helps Microsoft improve modules)"
  type        = bool
  default     = true
}
