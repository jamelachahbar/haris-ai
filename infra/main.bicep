targetScope = 'resourceGroup'

metadata description = 'Haris api Azure Container Apps deployment'
metadata author = 'Haris Team'

// ==========================
// PARAMETERS
// ==========================

@description('The name of the project')
param projectName string = 'haris'

@description('The environment name (e.g., dev, staging, prod)')
param environmentName string = 'dev'

@description('The Azure region where all resources will be deployed')
param location string = 'eastus2'

@description('A unique token to ensure resource names are globally unique')
@maxLength(13)
param resourceToken string = toLower(uniqueString(subscription().id, resourceGroup().id, location, environmentName))

@description('Tags applied to all resources')
param tags object = {
  project: projectName
  environment: environmentName
  'azd-env-name': '${projectName}-${environmentName}'
}

@description('Base name for resources')
param baseName string = 'haris'

// ==========================
// APPLICATION ENVIRONMENT VARIABLES
// ==========================

@description('Agent model: deployment name and model name (both use this value)')
param azureAiAgentModelDeploymentName string = 'gpt-6.1-sol'

@description('Agent model version')
param azureAiAgentModelVersion string = '2026-09-29'

@description('Agent model deployment type: GlobalStandard (any region) or DataZoneStandard (US/EU data residency)')
@allowed(['GlobalStandard', 'DataZoneStandard'])
param azureAiAgentModelSku string = 'GlobalStandard'

@description('Agent model capacity in thousands of tokens per minute')
param azureAiAgentModelCapacity int = 300

@description('Underlying helper model for ADX queries')
param azureOpenAiModelName string = 'gpt-6-luna'

@description('Optional ADX helper deployment alias. Empty uses the helper model name.')
param azureOpenAiModelDeploymentName string = ''

@description('Helper model version')
param azureOpenAiModelVersion string = '2026-09-22'

@description('Helper model deployment type: GlobalStandard or DataZoneStandard')
@allowed(['GlobalStandard', 'DataZoneStandard'])
param azureOpenAiModelSku string = 'GlobalStandard'

@description('Helper model capacity in thousands of tokens per minute')
param azureOpenAiModelCapacity int = 500

@description('Azure Data Explorer (ADX) cluster URL')
param adxClusterUrl string = ''

@description('Azure Data Explorer (ADX) database name')
param adxDatabase string = ''

@description('Reasoning effort for GPT-6/GPT-5/o-series models (minimal, low, medium, high, xhigh, max). GPT-6.1 Sol accepts low to max')
param reasoningEffort string = 'medium'

@description('Output verbosity for GPT-5/o-series models (low, medium, high)')
param reasoningVerbosity string = 'low'

@description('Frontend origin URL')
param frontendOrigin string = 'http://localhost:5173'

// ==========================
// AUTHENTICATION PARAMETERS
// ==========================

@description('Authentication username')
param authUsername string = 'admin'

@description('Preview: sign in with Entra ID only (no password form). Needs deployWithEntraAuth')
param entraOnlySignIn bool = false

@description('Authentication password (should be set via Azure Key Vault or GitHub secret)')
@secure()
param authPassword string

@description('Session TTL in hours')
param sessionTtlHours string = '2'

@description('Minutes without activity before the web UI signs the user out (0 disables)')
param idleTimeoutMinutes string = '30'

@description('Cookie secure flag (true for production HTTPS)')
param cookieSecure string = 'true'

@description('Cookie SameSite attribute - use "none" for cross-origin requests between frontend/backend on different subdomains')
param cookieSamesite string = 'none'

@description('scaleMinReplicas for containerApp. Production keeps the default; Haris Preflight overrides it per environment.')
param containerAppScaleMinReplicas int = 1

@description('scaleMinReplicas for containerAppAntvisMcp. Production keeps the default; Haris Preflight overrides it per environment.')
param containerAppAntvisMcpScaleMinReplicas int = 1

@description('scaleMinReplicas for containerAppAroMcp. Production keeps the default; Haris Preflight overrides it per environment.')
param containerAppAroMcpScaleMinReplicas int = 1

@description('scaleMinReplicas for containerAppFrontend. Production keeps the default; Haris Preflight overrides it per environment.')
param containerAppFrontendScaleMinReplicas int = 1

@description('scaleMinReplicas for containerAppSkaelvox. Production keeps the default; Haris Preflight overrides it per environment.')
param containerAppSkaelvoxScaleMinReplicas int = 1

// ==========================
// VARIABLES
// ==========================

var acrName = 'acr${projectName}api${environmentName}${resourceToken}'
var logAnalyticsName = 'law-${projectName}-api-${environmentName}-${resourceToken}'
var appInsightsName = 'ai-${projectName}-api-${environmentName}-${resourceToken}'
var containerEnvName = 'cae-${projectName}-api-${environmentName}-${resourceToken}'
var containerAppName = 'ca-${projectName}-api-${environmentName}-${resourceToken}'
var userManagedIdentityName = 'id-${projectName}-api-${environmentName}-${resourceToken}'
var containerAppNameFrontend = empty(frontendProvisioning.name) ? 'ca-${projectName}-ui-${environmentName}-${resourceToken}' : frontendProvisioning.name
var containerAppNameSkaelvox = 'ca-skaelvox-vm-${environmentName}-${resourceToken}'
var containerAppNameAroMcp = 'ca-aro-mcp-${environmentName}-${resourceToken}'
var containerAppNameAntvisMcp = 'ca-antvis-mcp-${environmentName}-${resourceToken}'
var containerAppNameAzureMcp = 'ca-azure-mcp-${environmentName}-${resourceToken}'
// Service namespaces the Azure MCP Server exposes. Read-only FinOps surface only —
// deliberately no keyvault, storage, compute, sql or cosmos.
var azureMcpNamespaces = [
  'advisor'
  'optimization'
  'pricing'
  'monitor'
  'quota'
  'subscription'
  'group'
  'resourcehealth'
]
// Cosmos DB account for durable agent/user memory (lowercase alphanumeric, <=44 chars)
var cosmosMemoryAccountName = toLower('cosmos${projectName}${resourceToken}')
@sealed()
type frontendProvisioningType = {
  name: string
  image: string
  registryServer: string
  registryIdentity: string
}

@description('Set by the preprovision hook from the live target UI, not azd image tracking. Empty name permits only the public first-provision bootstrap.')
param frontendProvisioning frontendProvisioningType = {
  name: ''
  image: 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'
  registryServer: ''
  registryIdentity: ''
}

@description('Deploy the frontend UI container app')
param deployWithFrontend bool = true

@description('Deploy the Skælvox VM Evolver MCP server')
param deployWithSkaelvox bool = true

@description('Deploy the ARO MCP server for ARO optimization')
param deployWithAroMcp bool = false

@description('Deploy the harisai-antvis-mcp visualization server')
param deployWithAntvisMcp bool = true

@description('''Deploy the official Azure MCP Server (internal ingress, read-only).
Runs mcr.microsoft.com/azure-sdk/azure-mcp with startup flags passed as container
args. The server enforces inbound Entra auth; the app registration that fronts it
is created by this template, so no tenant-specific ID has to be supplied.''')
param deployWithAzureMcp bool = true

@description('Create the Azure MCP backend app-role grant (needs Graph assignment privileges). Set false once the grant already exists.')
param azureMcpManageAppRoleGrant bool = true

@description('Azure MCP tool mode: namespace (one tool per service, smallest prompt) or all (one tool per operation).')
@allowed(['namespace', 'all', 'consolidated'])
param azureMcpMode string = 'namespace'

@description('''Route MCP servers through a Foundry Toolbox. The postprovision hook
(scripts/configure_foundry_toolbox.py) creates or updates the Toolbox with `azd ai`;
this template points the backend at its MCP endpoint and grants Foundry User.''')
param deployFoundryToolbox bool = false

@description('Name of the Foundry Toolbox the postprovision hook manages.')
param foundryToolboxName string = 'haris-tools'

@description('''Optional override: an existing Toolbox MCP endpoint. Takes precedence over the
Toolbox the hook manages. Format:
https://<account>.services.ai.azure.com/api/projects/<project>/toolboxes/<name>/mcp?api-version=v1''')
param mcpToolboxUrl string = ''

@description('Comma-separated built-in MCP server keys served by the Toolbox (azure, microsoft_learn, aro_mcp, skaelvox_vm, antvis_chart).')
param mcpToolboxServers string = 'microsoft_learn'

@description('Approval for Toolbox tool calls: always, toolbox (honour each tool\'s require_approval), or never.')
@allowed(['always', 'toolbox', 'never'])
param mcpToolboxApprovalMode string = 'always'

@description('Approval for catalog-reviewed MCP reads: allow or ask.')
@allowed(['allow', 'ask'])
param harisReviewedReads string = 'allow'

@description('''Create the Entra ID app registrations for user sign-in (Haris API + SPA).
The API app exposes access_as_user and the Haris.User app role; the SPA app is a
public client for MSAL. Users still need Haris.User assigned in the Enterprise App.''')
param deployWithEntraAuth bool = true

@description('Create the tenant-wide ARM admin consent for the API app (needs an Entra admin role). Set false once it exists.')
param entraManageAdminConsent bool = true

@description('Deploy a serverless Cosmos DB account as the durable memory backend (MEMORY_BACKEND=cosmos)')
param deployWithCosmosMemory bool = true

@description('API calendar scheduling stays disabled; the weekly digest runs as a scheduled Job')
@allowed([false])
param harisSchedulerEnabled bool = false

@description('Opt in to independent cost, anomaly and Advisor evidence Jobs. Effective only when Weekly Insights and generation are enabled.')
param deployWithIndependentFinopsJobs bool = false

@description('Availability mode for Weekly Insights. Container Apps Jobs are omitted when off.')
@allowed([
  'off'
  'preview'
  'public'
])
param weeklyInsightsMode string = 'off'

@description('Allow Weekly Insights generation and deploy its scheduled Container Apps Jobs.')
param weeklyInsightsGenerationEnabled bool = false

@description('Allow Weekly Insights notifications.')
param weeklyInsightsNotificationsEnabled bool = false

var deployWeeklyInsightsJobs = weeklyInsightsMode != 'off' && weeklyInsightsGenerationEnabled
var deployEffectiveIndependentFinopsJobs = deployWithIndependentFinopsJobs && deployWeeklyInsightsJobs
var weeklyDigestJobNameValue = 'job-digest-${take(environmentName, 6)}-${resourceToken}'
var independentFinopsJobNamesValue = map(independentFinopsJobs, job => 'job-${job.prefix}-${take(environmentName, 6)}-${resourceToken}')

@description('Backend image for the first provision only, shared by the API and the scheduled Jobs; azd refreshes the Job images after API deployment')
param apiContainerImage string = 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'

@description('Set by azd before each provision. True keeps the image the API is already running instead of apiContainerImage.')
param apiAppExists bool = false

@description('Existing user-owned Action Center/Savings Ledger partition for the scheduled digest; empty renders savings unavailable')
param harisDigestActionOwnerId string = ''

@description('Allow approved Action Center proposals to execute Azure changes; opt in per environment')
param harisActionsExecute bool = false

@description('Identity mode used for Action Center Azure writes. Keep obo so writes run as the signed-in Entra user.')
@allowed([
  'obo'
  'managed_identity'
])
param actionExecutionIdentity string = 'obo'

// ==========================
// PREFLIGHT HUB (IaC cost reviews from GitHub). Off by default.
// See docs/operations/deployment-settings.md
// ==========================

@description('Entra object ids (comma-separated) that see features in preview mode, such as PREFLIGHT_MODE=preview')
param featurePreviewPrincipals string = ''

@description('Preflight hub availability. off hides the page and closes the endpoints GitHub sends to.')
@allowed([
  'off'
  'preview'
  'public'
])
param preflightMode string = 'off'

@description('Repositories allowed to send Preflight results, comma-separated globs such as owner/*. Empty accepts none.')
param preflightAllowedRepos string = ''

@description('Repositories allowed to report for other repositories (central FinOps scan repo), comma-separated')
param preflightDelegatedReporters string = ''

@description('Haris user ids or usernames (comma-separated) that may run Preflight verification by hand')
param preflightAdmins string = ''

@description('Comma-separated Haris user ids or usernames allowed to approve, reject or retire skills. Empty denies all.')
param skillAdmins string = ''

@description('Optional JSON map from repository glob to user ids that may see it, e.g. {"owner/*":["<object-id>"]}. Empty: every Preflight user sees every repository')
param preflightViewers string = ''

@description('Use measured Azure usage in reviews: none or azure (read-only, managed identity)')
@allowed([
  'none'
  'azure'
])
param preflightContextProvider string = 'none'

@description('Subscription ids (comma-separated) Haris may read for Preflight context and verification')
param preflightSubscriptions string = ''

@description('Optional JSON map from repository glob to scopes inside preflightSubscriptions, narrowing what each repo may read')
param preflightRepoScopes string = ''

@description('Compare estimates with the actual bill after merge and record verified savings')
param preflightVerifyEnabled bool = false

@description('Action Center/Savings Ledger partition that receives verified Preflight savings; empty skips the ledger')
param preflightLedgerOwnerId string = ''

@description('Create custom role definitions (set false on shared tenants that hit the 5000 role limit)')
param deployCustomRoles bool = false

@description('Grant the Foundry project identity Cost Management Reader on this subscription so native ARM MCP cost tools work')
param grantProjectCostReader bool = true

@description('Opt in to subscription Cost Management Reader for the backend managed identity')
param grantBackendCostReader bool = false

var helperDeploymentName = empty(trim(azureOpenAiModelDeploymentName)) ? azureOpenAiModelName : trim(azureOpenAiModelDeploymentName)
var effectiveHelperDeploymentName = helperDeploymentName =~ azureAiAgentModelDeploymentName ? fail('The helper and agent deployment names must differ. Set AZURE_OPENAI_MODEL_DEPLOYMENT_NAME.') : helperDeploymentName

// Computed frontend FQDN using Container Apps Environment default domain
var frontendFQDN = '${containerAppNameFrontend}.${containerAppsEnvironment.outputs.defaultDomain}'
// For internal ingress, use app name directly (Container Apps resolves internally)
// Format: http://<app-name> for internal communication within the same environment
var skaelvoxInternalUrl = 'http://${containerAppNameSkaelvox}'
var antvisMcpInternalUrl = 'http://${containerAppNameAntvisMcp}'
// azmcp serves the streamable-HTTP MCP endpoint at the ingress root. /mcp is a 404.
var azureMcpInternalUrl = 'http://${containerAppNameAzureMcp}/'
// ==========================
// USER-ASSIGNED MANAGED IDENTITY
// ==========================

module userManagedIdentity 'br/public:avm/res/managed-identity/user-assigned-identity:0.4.0' = {
  name: 'userManagedIdentityDeployment'
  params: {
    name: userManagedIdentityName
    location: location
    tags: tags
  }
}

// ==========================
// AZURE MCP SERVER — ENTRA IDENTITY
// ==========================

// The azmcp server enforces inbound Entra auth, so it needs an app registration
// to validate tokens against and an app role the backend identity can hold.
// Declaring these here keeps the deployment tenant-portable — nothing has to be
// created by hand or pasted into a parameters file.
//
// Provisioning still reconciles the app, identifier URIs and service principal
// through Graph; the preprovision hook does not check these permissions.
// App management needs Application.ReadWrite.All (or applicable owned-app rights
// and, for delegated deployment, an appropriate Entra role). Creating the backend
// app-role grant additionally needs AppRoleAssignment.ReadWrite.All. Disabling
// grant management after the grant exists does not disable the other Graph writes.
module azureMcp 'modules/azure-mcp.bicep' = if (deployWithAzureMcp) {
  name: 'azureMcpDeployment'
  params: {
    name: containerAppNameAzureMcp
    location: location
    tags: union(tags, {
      'azd-env-name': '${projectName}-${environmentName}'
    })
    environmentResourceId: containerAppsEnvironment.outputs.resourceId
    userAssignedIdentityResourceId: userManagedIdentity.outputs.resourceId
    userAssignedIdentityClientId: userManagedIdentity.outputs.clientId
    backendPrincipalId: userManagedIdentity.outputs.principalId
    manageBackendAppRoleGrant: azureMcpManageAppRoleGrant
    applicationInsightsConnectionString: applicationInsights.outputs.connectionString
    resourceToken: resourceToken
    appDisplayName: 'Azure MCP Server — ${projectName} ${environmentName}'
    namespaces: azureMcpNamespaces
    mode: azureMcpMode
  }
}

var azureMcpEntraClientId = deployWithAzureMcp ? azureMcp!.outputs.entraClientId : ''
var foundryProjectEndpoint = 'https://${aiFoundry.outputs.aiServicesName}.services.ai.azure.com/api/projects/${aiFoundry.outputs.aiProjectName}'
var effectiveMcpToolboxUrl = !empty(mcpToolboxUrl)
  ? mcpToolboxUrl
  : (deployFoundryToolbox ? '${foundryProjectEndpoint}/toolboxes/${foundryToolboxName}/mcp?api-version=v1' : '')
var azureMcpAudience = deployWithAzureMcp ? azureMcp!.outputs.audience : ''

// ==========================
// ENTRA ID SIGN-IN — HARIS UI + API
// ==========================

// OBO consent also requires DelegatedPermissionGrant.ReadWrite.All; see docs/operations/action-execution-obo.md.
module entraAuth 'modules/entra-auth.bicep' = if (deployWithEntraAuth) {
  name: 'entraAuthDeployment'
  params: {
    resourceToken: resourceToken
    appDisplayNamePrefix: 'Haris — ${projectName} ${environmentName}'
    backendPrincipalId: userManagedIdentity.outputs.principalId
    manageAdminConsent: entraManageAdminConsent
    spaRedirectUris: deployWithFrontend
      ? ['https://${frontendFQDN}', 'http://localhost:5173']
      : ['http://localhost:5173']
  }
}

var entraApiClientId = deployWithEntraAuth ? entraAuth!.outputs.apiClientId : ''
var entraApiAudience = deployWithEntraAuth ? entraAuth!.outputs.apiAudience : ''
var entraApiScope = deployWithEntraAuth ? entraAuth!.outputs.apiScope : ''
var entraSpaClientId = deployWithEntraAuth ? entraAuth!.outputs.spaClientId : ''

// ==========================
// COSMOS DB — DURABLE MEMORY BACKEND
// ==========================

// Serverless Cosmos DB account backing the agent/user memory store. Grants the
// backend managed identity data-plane access so notes persist across replicas
// and restarts (replacing the ephemeral /tmp SQLite store).
module cosmosMemory 'modules/cosmos-memory.bicep' = if (deployWithCosmosMemory) {
  name: 'cosmosMemoryDeployment'
  params: {
    name: cosmosMemoryAccountName
    location: location
    tags: tags
    principalId: userManagedIdentity.outputs.principalId
    databaseName: 'haris'
    containerName: 'memory'
    mcpContainerName: 'mcpservers'
    sessionsContainerName: 'sessions'
    skillsContainerName: 'skills'
    skillEvalContainerName: 'skilleval'
    costContainerName: 'costitems'
    savingsLedgerContainerName: 'savings_ledger'
    actionAuditContainerName: 'actions_audit'
    insightsContainerName: 'insights'
    preflightContainerName: 'preflight'
  }
}

// ==========================
// SUBSCRIPTION-LEVEL ROLE ASSIGNMENTS
// ==========================

// Reader role for Resource Graph queries and subscription listing
var readerRole = subscriptionResourceId(
  'Microsoft.Authorization/roleDefinitions',
  'acdd72a7-3385-48ef-bd42-f606fba81ae7' // Reader built-in role
)

// Monitoring Reader role for VM metrics (required by Skælvox VM Evolver)
var monitoringReaderRole = subscriptionResourceId(
  'Microsoft.Authorization/roleDefinitions',
  '43d0d8ad-25c7-4714-9337-8ba259a9fe05' // Monitoring Reader built-in role
)

module subscriptionReaderRole 'modules/subscription-role.bicep' = {
  name: 'subscriptionReaderRoleAssignment${uniqueString(resourceGroup().id)}'
  scope: subscription()
  params: {
    principalId: userManagedIdentity.outputs.principalId
    roleDefinitionId: readerRole
    roleAssignmentName: guid(subscription().id, userManagedIdentity.outputs.principalId, readerRole)
  }
}

module subscriptionMonitoringReaderRole 'modules/subscription-role.bicep' = {
  name: 'subscriptionMonitoringReaderRoleAssignment${uniqueString(resourceGroup().id)}'
  scope: subscription()
  params: {
    principalId: userManagedIdentity.outputs.principalId
    roleDefinitionId: monitoringReaderRole
    roleAssignmentName: guid(subscription().id, userManagedIdentity.outputs.principalId, monitoringReaderRole)
  }
}

// ARO MCP custom role + subscription-level role assignment
// Creates a least-privilege custom role with only:
//   - Microsoft.RedHatOpenShift/openShiftClusters/read
//   - Microsoft.RedHatOpenShift/openShiftClusters/listCredentials/action
//   - Microsoft.RedHatOpenShift/openShiftClusters/listAdminCredentials/action
// Assigned at subscription scope so it works for any ARO cluster in any RG
module aroMcpCustomRole 'modules/aro-custom-role.bicep' = if (deployWithAroMcp && deployCustomRoles) {
  name: 'aroMcpCustomRoleDeployment${uniqueString(resourceGroup().id)}'
  scope: subscription()
  params: {
    principalId: userManagedIdentity.outputs.principalId
  }
}

// AKS OpenCost Probe custom role + subscription-level role assignment
// Creates a least-privilege custom role with only:
//   - Microsoft.ContainerService/managedClusters/runCommand/action
//   - Microsoft.ContainerService/managedClusters/commandResults/read
// Required for the agent to probe OpenCost endpoints inside AKS clusters
module aksOpenCostProbeRole 'modules/aks-custom-role.bicep' = if (deployCustomRoles) {
  name: 'aksOpenCostProbeRoleDeployment${uniqueString(resourceGroup().id)}'
  scope: subscription()
  params: {
    principalId: userManagedIdentity.outputs.principalId
  }
}

// ==========================
// LOG ANALYTICS WORKSPACE
// ==========================

module logAnalytics 'br/public:avm/res/operational-insights/workspace:0.8.0' = {
  name: 'logAnalyticsDeployment'
  params: {
    name: logAnalyticsName
    location: location
    tags: tags
    skuName: 'PerGB2018'
    dataRetention: 30
    dailyQuotaGb: 10
    publicNetworkAccessForIngestion: 'Enabled'
    publicNetworkAccessForQuery: 'Enabled'
    useResourcePermissions: true
  }
}

// ==========================
// APPLICATION INSIGHTS
// ==========================

module applicationInsights 'br/public:avm/res/insights/component:0.4.1' = {
  name: 'applicationInsightsDeployment'
  params: {
    name: appInsightsName
    location: location
    tags: tags
    workspaceResourceId: logAnalytics.outputs.resourceId
    applicationType: 'web'
    kind: 'web'
    disableIpMasking: false
    disableLocalAuth: false
    samplingPercentage: 100
  }
}

// ==========================
// AZURE CONTAINER REGISTRY
// ==========================

module containerRegistry 'br/public:avm/res/container-registry/registry:0.7.0' = {
  name: 'containerRegistryDeployment'
  params: {
    name: acrName
    location: location
    tags: tags
    acrSku: 'Standard'
    acrAdminUserEnabled: false
    publicNetworkAccess: 'Enabled'
    exportPolicyStatus: 'enabled'
    trustPolicyStatus: 'disabled'
    retentionPolicyStatus: 'enabled'
    retentionPolicyDays: 7
    quarantinePolicyStatus: 'disabled'
    diagnosticSettings: [
      {
        name: 'default'
        workspaceResourceId: logAnalytics.outputs.resourceId
        logCategoriesAndGroups: [
          {
            categoryGroup: 'allLogs'
          }
        ]
        metricCategories: [
          {
            category: 'AllMetrics'
          }
        ]
      }
    ]
  }
}

var containerRegistryRole = subscriptionResourceId(
  'Microsoft.Authorization/roleDefinitions',
  '7f951dda-4ed3-4680-a7ca-43fe172d538d'
) // AcrPull built-in role

module registryUserAssignment 'br/public:avm/ptn/authorization/resource-role-assignment:0.1.2' = {
  name: 'container-registry-role-assignment-pull-user'
  params: {
    principalId: userManagedIdentity.outputs.principalId
    resourceId: containerRegistry.outputs.resourceId
    roleDefinitionId: containerRegistryRole
  }
}

// ==========================
// CONTAINER APPS ENVIRONMENT
// ==========================

module containerAppsEnvironment 'br/public:avm/res/app/managed-environment:0.8.0' = {
  name: 'containerAppsEnvironmentDeployment'
  params: {
    name: containerEnvName
    location: location
    tags: tags
    logAnalyticsWorkspaceResourceId: logAnalytics.outputs.resourceId
    zoneRedundant: false
    // Use default networking (no VNet integration)
    internal: false
    // Workload profiles for Consumption+Dedicated plan
    workloadProfiles: [
      {
        name: 'Consumption'
        workloadProfileType: 'Consumption'
      }
    ]
  }
}

// ==========================
// KEY VAULT (for Speech Services keys)
// ==========================

module keyVault 'br/public:avm/res/key-vault/vault:0.11.0' = {
  name: 'keyVaultDeployment'
  params: {
    name: 'kv-${projectName}-${take(resourceToken, 12)}'
    location: location
    tags: tags
    sku: 'standard'
    enablePurgeProtection: false
    enableRbacAuthorization: true

    // Some subscriptions enforce publicNetworkAccess='Disabled' on Key Vault by policy.
    // ARM accepts these values (the nested deployment reports Succeeded with
    // publicNetworkAccess='Enabled') but the resource provider silently reverts them,
    // and there is no VNet integration or private endpoint for the Container Apps
    // environment. They are kept so the template expresses the intended reachable
    // state in environments without that enforcement; the API's auth password is
    // passed directly as a Container Apps secret instead of via a vault reference.
    publicNetworkAccess: 'Enabled'
    networkAcls: {
      bypass: 'AzureServices'
      defaultAction: 'Allow'
    }

    roleAssignments: [
      {
        principalId: userManagedIdentity.outputs.principalId
        roleDefinitionIdOrName: 'Key Vault Secrets User'
        principalType: 'ServicePrincipal'
      }
    ]
    
    secrets: [
      {
        name: 'auth-password'
        value: authPassword
      }
    ]
  }
}

// ==========================
// AZURE SPEECH SERVICES
// ==========================

// Custom subdomain for Speech Services (required for managed identity auth)
var speechCustomSubdomain = 'speech-${projectName}-${environmentName}-${resourceToken}'

module speechService 'br/public:avm/res/cognitive-services/account:0.9.0' = {
  name: 'speechServiceDeployment'
  params: {
    name: 'speech-${projectName}-${environmentName}-${resourceToken}'
    location: location
    kind: 'SpeechServices'
    tags: tags
    sku: 'S0'
    
    // Custom subdomain is required for AAD/managed identity authentication
    customSubDomainName: speechCustomSubdomain
    
    // Public network access
    publicNetworkAccess: 'Enabled'
    
    // Network restrictions disabled for Speech SDK access
    restrictOutboundNetworkAccess: false
    
    // Use managed identity authentication (disable API keys)
    // This is the recommended approach for production
    disableLocalAuth: true
    
    // Role assignments for managed identity
    roleAssignments: [
      {
        principalId: userManagedIdentity.outputs.principalId
        roleDefinitionIdOrName: 'Cognitive Services Speech User'
        principalType: 'ServicePrincipal'
      }
      {
        principalId: userManagedIdentity.outputs.principalId
        roleDefinitionIdOrName: 'Cognitive Services User'
        principalType: 'ServicePrincipal'
      }
    ]
  }
}

// ==========================
// CONTAINER APP (BACKEND)
// ==========================

var apiEnvironment = [
          {
            name: 'ENVIRONMENT'
            value: 'production'
          }
          {
            name: 'AZURE_CLIENT_ID'
            value: userManagedIdentity.outputs.clientId
          }
          {
            name: 'AZURE_SUBSCRIPTION_ID'
            value: subscription().subscriptionId
          }
          {
            name: 'APPLICATIONINSIGHTS_CONNECTION_STRING'
            value: applicationInsights.outputs.connectionString
          }
          {
            name: 'PROJECT_ENDPOINT'
            value: 'https://${aiFoundry.outputs.aiServicesName}.services.ai.azure.com/api/projects/${aiFoundry.outputs.aiProjectName}'
          }
          {
            name: 'FOUNDRY_PROJECT_RESOURCE_ID'
            value: resourceId('Microsoft.CognitiveServices/accounts/projects', aiFoundry.outputs.aiServicesName, aiFoundry.outputs.aiProjectName)
          }
          {
            name: 'AZURE_AI_AGENT_MODEL_DEPLOYMENT_NAME'
            value: azureAiAgentModelDeploymentName
          }
          {
            name: 'AZURE_OPENAI_MODEL_NAME'
            value: effectiveHelperDeploymentName
          }
          {
            name: 'SKILL_EVAL_MODEL_DEPLOYMENT_NAME'
            value: effectiveHelperDeploymentName
          }
          {
            name: 'SKILL_ADMINS'
            value: skillAdmins
          }
          {
            name: 'REASONING_EFFORT'
            value: reasoningEffort
          }
          {
            name: 'REASONING_VERBOSITY'
            value: reasoningVerbosity
          }
          {
            name: 'AZURE_OPENAI_ENDPOINT'
            value: 'https://${aiFoundry.outputs.aiServicesName}.openai.azure.com/'
          }
          {
            name: 'ADX_CLUSTER_URL'
            value: adxClusterUrl
          }
          {
            name: 'ADX_DATABASE'
            value: adxDatabase
          }
          {
            name: 'FRONTEND_ORIGIN'
            value: deployWithFrontend ? 'https://${frontendFQDN}' : frontendOrigin
          }
          {
            name: 'CORS_ALLOW_ORIGINS'
            value: deployWithFrontend ? 'https://${frontendFQDN},https://*.azurecontainerapps.io,http://localhost:5173' : 'http://localhost:5173'
          }
          {
            name: 'HARIS_HOME'
            value: '/tmp/.haris'
          }
          {
            // Durable memory backend. When Cosmos is deployed, use it so agent
            // notes persist across replicas/restarts; otherwise fall back to the
            // ephemeral /tmp SQLite store.
            name: 'MEMORY_BACKEND'
            value: deployWithCosmosMemory ? 'cosmos' : 'sqlite'
          }
          {
            name: 'COSMOS_ENDPOINT'
            value: cosmosMemory.?outputs.endpoint ?? ''
          }
          {
            name: 'HARIS_INSIGHTS_BACKEND'
            value: deployWithCosmosMemory ? 'cosmos' : 'file'
          }
          {
            name: 'HARIS_JOB_RUNS_BACKEND'
            value: deployWithCosmosMemory ? 'cosmos' : 'file'
          }
          {
            name: 'HARIS_DIGEST_ACTION_OWNER_ID'
            value: harisDigestActionOwnerId
          }
          {
            name: 'HARIS_ALLOWED_COST_SCOPES'
            value: '/subscriptions/${subscription().subscriptionId}'
          }
          {
            name: 'HARIS_SCHEDULER_ENABLED'
            value: string(harisSchedulerEnabled)
          }
          {
            name: 'HARIS_INDEPENDENT_FINOPS_ENABLED'
            value: string(deployEffectiveIndependentFinopsJobs)
          }
          {
            name: 'WEEKLY_INSIGHTS_MODE'
            value: weeklyInsightsMode
          }
          {
            name: 'WEEKLY_INSIGHTS_GENERATION_ENABLED'
            value: string(weeklyInsightsGenerationEnabled)
          }
          {
            name: 'WEEKLY_INSIGHTS_NOTIFICATIONS_ENABLED'
            value: string(weeklyInsightsNotificationsEnabled)
          }
          {
            name: 'HARIS_ACTIONS_EXECUTE'
            value: string(harisActionsExecute)
          }
          {
            name: 'HARIS_EXECUTION_IDENTITY'
            value: actionExecutionIdentity
          }
          {
            name: 'FEATURE_PREVIEW_PRINCIPALS'
            value: featurePreviewPrincipals
          }
          {
            name: 'PREFLIGHT_MODE'
            value: preflightMode
          }
          {
            name: 'PREFLIGHT_ALLOWED_REPOS'
            value: preflightAllowedRepos
          }
          {
            name: 'PREFLIGHT_DELEGATED_REPORTERS'
            value: preflightDelegatedReporters
          }
          {
            name: 'PREFLIGHT_ADMINS'
            value: preflightAdmins
          }
          {
            name: 'PREFLIGHT_VIEWERS'
            value: preflightViewers
          }
          {
            name: 'PREFLIGHT_CONTEXT_PROVIDER'
            value: preflightContextProvider
          }
          {
            name: 'PREFLIGHT_SUBSCRIPTIONS'
            value: preflightSubscriptions
          }
          {
            name: 'PREFLIGHT_REPO_SCOPES'
            value: preflightRepoScopes
          }
          {
            name: 'PREFLIGHT_VERIFY_ENABLED'
            value: string(preflightVerifyEnabled)
          }
          {
            name: 'PREFLIGHT_LEDGER_OWNER_ID'
            value: preflightLedgerOwnerId
          }
          {
            name: 'FONTCONFIG_PATH'
            value: '/tmp'
          }
          {
            name: 'FONTCONFIG_FILE'
            value: '/etc/fonts/fonts.conf'
          }
          {
            name: 'AZURE_SPEECH_REGION'
            value: location
          }
          {
            name: 'AZURE_SPEECH_ENDPOINT'
            value: speechService.outputs.endpoint
          }
          {
            name: 'AZURE_SPEECH_RESOURCE_ID'
            value: speechService.outputs.resourceId
          }
          {
            name: 'AUTH_USERNAME'
            value: authUsername
          }
          {
            name: 'AUTH_PASSWORD'
            secretRef: 'auth-password'
          }
          {
            // password | entra | both. Both stays the default until the eval suite runs on Entra.
            name: 'AUTH_MODE'
            value: deployWithEntraAuth ? (entraOnlySignIn ? 'entra' : 'both') : 'password'
          }
          {
            name: 'ENTRA_TENANT_ID'
            value: tenant().tenantId
          }
          {
            name: 'ENTRA_API_CLIENT_ID'
            value: entraApiClientId
          }
          {
            name: 'ENTRA_API_AUDIENCE'
            value: entraApiAudience
          }
          {
            name: 'ENTRA_REQUIRED_ROLE'
            value: deployWithEntraAuth ? 'Haris.User' : ''
          }
          {
            name: 'SESSION_TTL_HOURS'
            value: sessionTtlHours
          }
          {
            name: 'COOKIE_SECURE'
            value: cookieSecure
          }
          {
            name: 'COOKIE_SAMESITE'
            value: cookieSamesite
          }
          {
            name: 'BACKEND_PUBLIC_URL'
            value: 'https://${containerAppName}.${containerAppsEnvironment.outputs.defaultDomain}'
          }
          {
            name: 'SKAELVOX_VM_SERVER_URL'
            // Internal ingress: use app name directly for intra-environment communication
            value: deployWithSkaelvox ? '${skaelvoxInternalUrl}/mcp' : ''
          }
          {
            name: 'ARO_MCP_SERVER_URL'
            // Internal ingress: use app name directly for intra-environment communication
            value: deployWithAroMcp ? 'http://${containerAppNameAroMcp}/mcp' : ''
          }
          {
            name: 'ANTVIS_CHART_SERVER_URL'
            // Internal ingress: use app name directly for intra-environment communication
            value: deployWithAntvisMcp ? '${antvisMcpInternalUrl}/mcp' : ''
          }
          {
            name: 'MCP_SERVER_URL'
            // Azure MCP Server, streamable HTTP. Internal ingress only.
            value: deployWithAzureMcp ? azureMcpInternalUrl : ''
          }
          {
            name: 'MCP_SERVER_AUDIENCE'
            // Backend mints a managed-identity token for this audience per request.
            value: deployWithAzureMcp ? azureMcpAudience : ''
          }
          {
            name: 'MCP_TOOLBOX_URL'
            value: effectiveMcpToolboxUrl
          }
          {
            name: 'MCP_TOOLBOX_SERVERS'
            value: mcpToolboxServers
          }
          {
            name: 'MCP_TOOLBOX_APPROVAL_MODE'
            value: mcpToolboxApprovalMode
          }
          {
            name: 'HARIS_REVIEWED_READS'
            value: harisReviewedReads
          }
]

// Without this, provisioning alone would replace the running API with the bootstrap image.
module currentApiImage 'modules/current-container-image.bicep' = {
  name: 'currentApiImage'
  params: {
    exists: apiAppExists
    name: containerAppName
    bootstrapImage: apiContainerImage
  }
}

module containerApp 'br/public:avm/res/app/container-app:0.11.0' = {
  name: 'containerAppDeploymentAPI'
  params: {
    name: containerAppName
    location: location
    tags: union(tags, {
      'azd-service-name': 'api'
    })
    environmentResourceId: containerAppsEnvironment.outputs.resourceId
    workloadProfileName: 'Consumption'
    // Keep the secure auth secret out of outputs and shared environment values.
    secrets: {
      secureList: [
        {
          name: 'auth-password'
          value: authPassword
        }
      ]
    }
    containers: [
      {
        name: 'haris-api'
        image: currentApiImage.outputs.image
        resources: {
          cpu: '2.75'
          memory: '5.5Gi'
        }
        env: apiEnvironment
      }
    ]

    // Ingress configuration for web access
    ingressExternal: true
    ingressTargetPort: 8000
    ingressTransport: 'http'
    ingressAllowInsecure: false

    // Enable sticky sessions so in-memory auth sessions are routed to the same replica
    stickySessionsAffinity: 'sticky'

    // CORS policy configuration
    corsPolicy: {
      allowedOrigins: deployWithFrontend ? [
        'https://${frontendFQDN}'
      ] : [
        'http://localhost:5173'
      ]
      allowedMethods: [
        'GET'
        'POST'
        'PUT'
        'DELETE'
        'OPTIONS'
      ]
      allowedHeaders: [
        '*'
      ]
      exposeHeaders: [
        '*'
      ]
      allowCredentials: true
      maxAge: 3600
    }

    // Registry configuration using user-assigned managed identity
    registries: [
      {
        server: containerRegistry.outputs.loginServer
        identity: userManagedIdentity.outputs.resourceId
      }
    ]

    // Scaling configuration
    scaleMinReplicas: containerAppScaleMinReplicas
    scaleMaxReplicas: 10
    scaleRules: [
      {
        name: 'http-concurrent-requests'
        http: {
          metadata: {
            concurrentRequests: '100'
          }
        }
      }
    ]

    // Enable user-assigned managed identity for secure access
    managedIdentities: {
      userAssignedResourceIds: [userManagedIdentity.outputs.resourceId]
    }
  }
}


// ==========================
// CONTAINER APP (FRONTEND)
// ==========================

resource weeklyDigestJob 'Microsoft.App/jobs@2024-03-01' = if (deployWeeklyInsightsJobs) {
  name: weeklyDigestJobNameValue
  location: location
  tags: tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${resourceId('Microsoft.ManagedIdentity/userAssignedIdentities', userManagedIdentityName)}': {}
    }
  }
  properties: {
    environmentId: containerAppsEnvironment.outputs.resourceId
    workloadProfileName: 'Consumption'
    configuration: {
      triggerType: 'Schedule'
      replicaTimeout: 1800
      replicaRetryLimit: 1
      scheduleTriggerConfig: {
        cronExpression: '0 7 * * 1'
        parallelism: 1
        replicaCompletionCount: 1
      }
      registries: [
        {
          server: containerRegistry.outputs.loginServer
          identity: userManagedIdentity.outputs.resourceId
        }
      ]
      secrets: [
        {
          name: 'auth-password'
          value: authPassword
        }
      ]
    }
    template: {
      containers: [
        {
          name: 'weekly-digest'
          image: currentApiImage.outputs.image
          command: [
            'python'
            '-m'
            'services.scheduler.weekly_digest'
          ]
          resources: {
            cpu: json('2.75')
            memory: '5.5Gi'
          }
          env: map(apiEnvironment, item => contains(['HARIS_ACTIONS_EXECUTE', 'HARIS_SCHEDULER_ENABLED'], item.name) ? {
            name: item.name
            value: 'false'
          } : item.name == 'HARIS_EXECUTION_IDENTITY' ? {
            name: item.name
            value: 'managed_identity'
          } : item)
        }
      ]
    }
  }
}

output weeklyDigestJobName string = deployWeeklyInsightsJobs ? weeklyDigestJob!.name : ''
output knownWeeklyDigestJobName string = weeklyDigestJobNameValue
output weeklyInsightsJobsDeployed bool = deployWeeklyInsightsJobs

var independentFinopsJobs = [
  {
    prefix: 'cost'
    entrypoint: 'services.scheduler.daily_cost_collection'
    cron: '0 5 * * *'
  }
  {
    prefix: 'anom'
    entrypoint: 'services.scheduler.daily_anomaly_scan'
    cron: '0 6 * * *'
  }
  {
    prefix: 'vm'
    entrypoint: 'services.scheduler.vm_rightsizing'
    cron: '0 6 * * 0'
  }
]

module finopsJobs 'modules/finops-job.bicep' = [for job in independentFinopsJobs: if (deployEffectiveIndependentFinopsJobs) {
  name: 'finops-${job.prefix}'
  params: {
    name: 'job-${job.prefix}-${take(environmentName, 6)}-${resourceToken}'
    location: location
    tags: tags
    environmentId: containerAppsEnvironment.outputs.resourceId
    identityId: userManagedIdentity.outputs.resourceId
    registryServer: containerRegistry.outputs.loginServer
    image: currentApiImage.outputs.image
    entrypoint: job.entrypoint
    cron: job.cron
    environment: apiEnvironment
    authPassword: authPassword
  }
}]

output independentFinopsJobNames array = deployEffectiveIndependentFinopsJobs
  ? independentFinopsJobNamesValue
  : []
output knownIndependentFinopsJobNames array = independentFinopsJobNamesValue
output independentFinopsJobsDeployed bool = deployEffectiveIndependentFinopsJobs

module containerAppFrontend 'br/public:avm/res/app/container-app:0.11.0' = if (deployWithFrontend) {
  name: 'containerAppDeploymentFrontend'
  params: {
    name: containerAppNameFrontend
    location: location
    tags: union(tags, {
      'azd-service-name': 'ui'
      'azd-env-name': '${projectName}-${environmentName}'
    })
    environmentResourceId: containerAppsEnvironment.outputs.resourceId
    workloadProfileName: 'Consumption'
    
    // Existing app: retain the verified ready image. New app: public bootstrap only.
    containers: [
      {
        name: 'haris-ai-ui'
        image: empty(frontendProvisioning.name) ? 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest' : frontendProvisioning.image
        resources: {
          cpu: '0.5'
          memory: '1.0Gi'
        }
        env: [
          {
            name: 'NODE_ENV'
            value: 'production'
          }
          {
            name: 'PORT'
            value: '80'
          }
          {
            name: 'AZURE_CLIENT_ID'
            value: userManagedIdentity.outputs.clientId
          }
          {
            name: 'APPLICATIONINSIGHTS_CONNECTION_STRING'
            value: applicationInsights.outputs.connectionString
          }
          {
            name: 'APPINSIGHTS_INSTRUMENTATIONKEY'
            value: applicationInsights.outputs.instrumentationKey
          }
          {
            name: 'VITE_BACKEND_URL'
            value: 'https://${containerApp.outputs.fqdn}'
          }
          {
            name: 'VITE_APPINSIGHTS_CONNECTION_STRING'
            value: applicationInsights.outputs.connectionString
          }
          {
            name: 'VITE_ALLOWED_HOSTS'
            value: containerAppNameFrontend
          }
          {
            // Public identifiers only. The SPA is a public client and holds no
            // credentials, so these are safe to serve from env-config.js.
            name: 'VITE_AUTH_MODE'
            value: deployWithEntraAuth ? (entraOnlySignIn ? 'entra' : 'both') : 'password'
          }
          {
            name: 'VITE_ENTRA_SPA_CLIENT_ID'
            value: entraSpaClientId
          }
          {
            name: 'VITE_ENTRA_TENANT_ID'
            value: deployWithEntraAuth ? tenant().tenantId : ''
          }
          {
            name: 'VITE_ENTRA_API_SCOPE'
            value: entraApiScope
          }
          {
            name: 'VITE_IDLE_TIMEOUT_MINUTES'
            value: idleTimeoutMinutes
          }
        ]
      }
    ]


    // Ingress configuration for web access
    ingressExternal: true
    ingressTargetPort: 80
    ingressTransport: 'http'
    ingressAllowInsecure: false

    // Always retain project ACR access for azd deploy, plus the verified live
    // registry when it differs. The hook rejects conflicting same-server identities.
    registries: concat(
      [
        {
          server: containerRegistry.outputs.loginServer
          identity: userManagedIdentity.outputs.resourceId
        }
      ],
      empty(frontendProvisioning.name) || toLower(frontendProvisioning.registryServer) == toLower(containerRegistry.outputs.loginServer)
        ? []
        : [
            {
              server: frontendProvisioning.registryServer
              identity: frontendProvisioning.registryIdentity
            }
          ]
    )

    // Scaling configuration
    scaleMinReplicas: containerAppFrontendScaleMinReplicas
    scaleMaxReplicas: 10
    scaleRules: [
      {
        name: 'http-concurrent-requests'
        http: {
          metadata: {
            concurrentRequests: '100'
          }
        }
      }
    ]
    
    // Enable user-assigned managed identity for Application Insights
    managedIdentities: {
      userAssignedResourceIds: concat(
        [userManagedIdentity.outputs.resourceId],
        empty(frontendProvisioning.name) || toLower(frontendProvisioning.registryIdentity) == toLower(userManagedIdentity.outputs.resourceId)
          ? []
          : [frontendProvisioning.registryIdentity]
      )
    }
  }
}

// ==========================
// CONTAINER APP (SKAELVOX VM EVOLVER)
// ==========================
// Skælvox VM Evolver - MCP server for Azure VM cost optimization
// Provides rightsizing, SKU availability, RI break-even analysis
// GitHub: https://github.com/jamelachahbar/skaelvox-vm-evolver

module containerAppSkaelvox 'br/public:avm/res/app/container-app:0.11.0' = if (deployWithSkaelvox) {
  name: 'containerAppDeploymentSkaelvox'
  params: {
    name: containerAppNameSkaelvox
    location: location
    tags: union(tags, {
      'azd-service-name': 'skaelvox'
      'azd-env-name': '${projectName}-${environmentName}'
    })
    environmentResourceId: containerAppsEnvironment.outputs.resourceId
    workloadProfileName: 'Consumption'
    
    // Container configuration - using pre-built image from GitHub Container Registry
    containers: [
      {
        name: 'skaelvox-vm-evolver'
        // Digest for :latest, inspected 2026-12-30.
        image: 'ghcr.io/jamelachahbar/skaelvox-vm-evolver@sha256:93b3d07e10dfb90dc7a50db116187a87168baf16dda2da14e62cf4fa4c5165a5'
        resources: {
          cpu: '2.25'
          memory: '4.5Gi'
        }
        env: [
          {
            name: 'MCP_TRANSPORT'
            value: 'streamable'
          }
          {
            name: 'PORT'
            value: '8000'
          }
          {
            name: 'AZURE_CLIENT_ID'
            value: userManagedIdentity.outputs.clientId
          }
          {
            name: 'AZURE_SUBSCRIPTION_ID'
            value: subscription().subscriptionId
          }
          {
            name: 'APPLICATIONINSIGHTS_CONNECTION_STRING'
            value: applicationInsights.outputs.connectionString
          }
        ]
        probes: [
          {
            type: 'Liveness'
            httpGet: {
              path: '/health'
              port: 8000
            }
            initialDelaySeconds: 5
            periodSeconds: 30
          }
          {
            type: 'Readiness'
            httpGet: {
              path: '/health'
              port: 8000
            }
            initialDelaySeconds: 5
            periodSeconds: 10
          }
        ]
      }
    ]

    // Ingress configuration - internal only (backend accesses via internal FQDN)
    ingressExternal: false
    ingressTargetPort: 8000
    ingressTransport: 'http'
    ingressAllowInsecure: true  // Allow HTTP for internal communication

    // Scaling configuration
    scaleMinReplicas: containerAppSkaelvoxScaleMinReplicas
    scaleMaxReplicas: 3
    scaleRules: [
      {
        name: 'http-concurrent-requests'
        http: {
          metadata: {
            concurrentRequests: '50'
          }
        }
      }
    ]
    
    // Enable user-assigned managed identity for Azure resource access
    managedIdentities: {
      userAssignedResourceIds: [userManagedIdentity.outputs.resourceId]
    }
  }
}

// ==========================
// CONTAINER APP (HARIS ARO MCP)
// ==========================
// Haris ARO MCP - MCP server for ARO optimization
// Provides rightsizing, SKU availability, RI break-even analysis
// GitHub: https://github.com/jamelachahbar/harisai-aro-mcp

module containerAppAroMcp 'br/public:avm/res/app/container-app:0.11.0' = if (deployWithAroMcp) {
  name: 'containerAppDeploymentAroMcp'
  params: {
    name: containerAppNameAroMcp
    location: location
    tags: union(tags, {
      'azd-service-name': 'aro-mcp'
      'azd-env-name': '${projectName}-${environmentName}'
    })
    environmentResourceId: containerAppsEnvironment.outputs.resourceId
    workloadProfileName: 'Consumption'
    
    // Container configuration - using pre-built image from GitHub Container Registry
    containers: [
      {
        name: 'aro-mcp'
        // Digest for :latest, inspected 2026-12-30.
        image: 'ghcr.io/jamelachahbar/harisai-aro-mcp@sha256:fc110709079baf092f102b786b4ca8f9c1650cecc96528291525e97d32db7e15'
        resources: {
          cpu: '2.25'
          memory: '4.5Gi'
        }
        env: [
          {
            name: 'MCP_TRANSPORT'
            value: 'streamable'
          }
          {
            name: 'PORT'
            value: '8000'
          }
          {
            name: 'AZURE_CLIENT_ID'
            value: userManagedIdentity.outputs.clientId
          }
          {
            name: 'AZURE_SUBSCRIPTION_ID'
            value: subscription().subscriptionId
          }
          {
            name: 'APPLICATIONINSIGHTS_CONNECTION_STRING'
            value: applicationInsights.outputs.connectionString
          }
        ]
        probes: [
          {
            type: 'Liveness'
            httpGet: {
              path: '/health'
              port: 8000
            }
            initialDelaySeconds: 5
            periodSeconds: 30
          }
          {
            type: 'Readiness'
            httpGet: {
              path: '/health'
              port: 8000
            }
            initialDelaySeconds: 5
            periodSeconds: 10
          }
        ]
      }
    ]

    // Ingress configuration - internal only (backend accesses via internal FQDN)
    ingressExternal: false
    ingressTargetPort: 8000
    ingressTransport: 'http'
    ingressAllowInsecure: true  // Allow HTTP for internal communication

    // Scaling configuration
    scaleMinReplicas: containerAppAroMcpScaleMinReplicas
    scaleMaxReplicas: 3
    scaleRules: [
      {
        name: 'http-concurrent-requests'
        http: {
          metadata: {
            concurrentRequests: '50'
          }
        }
      }
    ]
    
    // Enable user-assigned managed identity for Azure resource access
    managedIdentities: {
      userAssignedResourceIds: [userManagedIdentity.outputs.resourceId]
    }
  }
}

// ==========================
// CONTAINER APP (HARISAI-ANTVIS-MCP)
// ==========================
// Harisai AntV MCP - MCP server for chart generation using AntV
// Provides 24 chart generation tools for data visualization
// GitHub: https://github.com/jamelachahbar/harisai-antvis-mcp

module containerAppAntvisMcp 'br/public:avm/res/app/container-app:0.11.0' = if (deployWithAntvisMcp) {
  name: 'containerAppDeploymentAntvisMcp'
  params: {
    name: containerAppNameAntvisMcp
    location: location
    tags: union(tags, {
      'azd-service-name': 'antvis-mcp'
      'azd-env-name': '${projectName}-${environmentName}'
    })
    environmentResourceId: containerAppsEnvironment.outputs.resourceId
    workloadProfileName: 'Consumption'

    // Container configuration - using pre-built image from GitHub Container Registry
    containers: [
      {
        name: 'harisai-antvis-mcp'
        // Digest for :latest, inspected 2026-12-30.
        image: 'ghcr.io/jamelachahbar/harisai-antvis-mcp@sha256:c1646b13a0b1d39037493eba05e2153317924661d745f034712125b95e271f33'
        resources: {
          cpu: '0.5'
          memory: '1Gi'
        }
        env: [
          {
            name: 'MCP_TRANSPORT'
            value: 'streamable'
          }
          {
            name: 'PORT'
            value: '1122'
          }
          {
            name: 'HOST'
            value: '0.0.0.0'
          }
          {
            name: 'CHART_BASE_URL'
            value: 'https://${containerAppName}.${containerAppsEnvironment.outputs.defaultDomain}/api'
          }
          {
            name: 'APPLICATIONINSIGHTS_CONNECTION_STRING'
            value: applicationInsights.outputs.connectionString
          }
        ]
      }
    ]

    // Ingress configuration - internal (Haris backend proxies chart images via /api/charts)
    ingressExternal: false
    ingressTargetPort: 1122
    ingressTransport: 'http'
    ingressAllowInsecure: true  // Allow HTTP for internal communication

    // Scaling configuration
    scaleMinReplicas: containerAppAntvisMcpScaleMinReplicas
    scaleMaxReplicas: 3
    scaleRules: [
      {
        name: 'http-concurrent-requests'
        http: {
          metadata: {
            concurrentRequests: '20'
          }
        }
      }
    ]

    // Enable user-assigned managed identity for Azure resource access
    managedIdentities: {
      userAssignedResourceIds: [userManagedIdentity.outputs.resourceId]
    }
  }
}

// ==========================
// AI FOUNDRY
// ==========================

module aiFoundry 'br/public:avm/ptn/ai-ml/ai-foundry:0.4.0' = {
  name: 'aiFoundryDeployment'
  params: {
    // Required parameters
    baseName: baseName
    location: location
    aiFoundryConfiguration: {
      disableLocalAuth: false
      // Role assignments for the AI Foundry account
      roleAssignments: concat([
        {
          principalId: userManagedIdentity.outputs.principalId
          roleDefinitionIdOrName: 'Cognitive Services User'
          principalType: 'ServicePrincipal'
        }
        {
          principalId: userManagedIdentity.outputs.principalId
          roleDefinitionIdOrName: 'Cognitive Services OpenAI User'
          principalType: 'ServicePrincipal'
        }
      ], (deployFoundryToolbox || !empty(mcpToolboxUrl)) ? [
        {
          // Foundry User (formerly Azure AI User): lets the backend identity call the Foundry Toolbox MCP endpoint.
          principalId: userManagedIdentity.outputs.principalId
          roleDefinitionIdOrName: '53ca6127-db72-4b80-b1b0-d745d6d5456d'
          principalType: 'ServicePrincipal'
        }
      ] : [])
      
    }
    // // Configure existing AI Services
    // aiServicesConfiguration: {
    //   existingResourceId: existingAiServicesResourceId
    // }
    
    // // Configure existing Storage Account
    // storageAccountConfiguration: {
    //   existingResourceId: existingStorageAccountResourceId
    // }
    
    // // Configure existing Key Vault
    // keyVaultConfiguration: {
    //   existingResourceId: existingKeyVaultResourceId
    // }
    
    // // Configure existing Application Insights
    // applicationInsightsConfiguration: {
    //   existingResourceId: existingApplicationInsightsResourceId
    // }
    
    // Agent and helper models; name, version, SKU and capacity come from azd settings.
    aiModelDeployments: [
      {
        name: azureAiAgentModelDeploymentName
        model: {
          format: 'OpenAI'
          name: azureAiAgentModelDeploymentName
          version: azureAiAgentModelVersion
        }
        sku: {
          name: azureAiAgentModelSku
          // Thousands of tokens per minute. Agent turns with many tool calls exceeded 225 and the
          // resulting 429s interrupted approval continuations.
          capacity: azureAiAgentModelCapacity
        }
        versionUpgradeOption: 'OnceNewDefaultVersionAvailable'
        raiPolicyName: 'Microsoft.DefaultV2'
      }
      {
        name: effectiveHelperDeploymentName
        model: {
          format: 'OpenAI'
          name: azureOpenAiModelName
          version: azureOpenAiModelVersion
        }
        sku: {
          name: azureOpenAiModelSku
          capacity: azureOpenAiModelCapacity
        }
        versionUpgradeOption: 'OnceNewDefaultVersionAvailable'
        raiPolicyName: 'Microsoft.DefaultV2'
      }
    ]    
    // Tags
    tags: tags
  }
}

// ==========================
// AI PROJECT WORKSPACE ROLE ASSIGNMENT
// ==========================

// AzureML Data Scientist role for accessing AI Project workspace
var azureMLDataScientistRole = subscriptionResourceId(
  'Microsoft.Authorization/roleDefinitions',
  'f6c7c914-8db3-469d-8ca1-694a8f32e121' // AzureML Data Scientist
)

// Use the AI Services resource ID (where the project is nested)
// The AI Foundry module creates projects under the Cognitive Services account
var aiServicesResourceId = resourceId(
  'Microsoft.CognitiveServices/accounts',
  aiFoundry.outputs.aiServicesName
)

// Assign role to user-assigned managed identity on the AI Services account
// This grants access to the nested project
module aiServicesDataScientistRole 'br/public:avm/ptn/authorization/resource-role-assignment:0.1.2' = {
  name: 'ai-services-data-scientist-role'
  params: {
    principalId: userManagedIdentity.outputs.principalId
    resourceId: aiServicesResourceId
    roleDefinitionId: azureMLDataScientistRole
  }
}

// Native ARM MCP and the Foundry Traces page call Azure as the Foundry project's system identity.
module foundryProjectIdentity 'modules/foundry-project-identity.bicep' = {
  name: 'foundry-project-identity'
  params: {
    aiServicesName: aiFoundry.outputs.aiServicesName
    projectName: aiFoundry.outputs.aiProjectName
  }
}

var costManagementReaderRole = subscriptionResourceId(
  'Microsoft.Authorization/roleDefinitions',
  '72fafb9e-0641-4937-9268-a91bfd8191a3' // Cost Management Reader built-in role
)

module projectCostReaderRole 'modules/subscription-role.bicep' = if (grantProjectCostReader) {
  name: 'projectCostReaderRoleAssignment${uniqueString(resourceGroup().id)}'
  scope: subscription()
  params: {
    principalId: foundryProjectIdentity.outputs.principalId
    roleDefinitionId: costManagementReaderRole
    roleAssignmentName: guid(subscription().id, resourceGroup().id, 'foundry-project-cost-reader')
  }
}

module backendCostReaderRole 'modules/subscription-role.bicep' = if (grantBackendCostReader) {
  name: 'backendCostReaderRoleAssignment${uniqueString(resourceGroup().id)}'
  scope: subscription()
  params: {
    principalId: userManagedIdentity.outputs.principalId
    roleDefinitionId: costManagementReaderRole
    roleAssignmentName: guid(subscription().id, userManagedIdentity.outputs.principalId, costManagementReaderRole)
  }
}

// ==========================
// FOUNDRY TRACING CONNECTION
// ==========================

// Connects the Haris Application Insights resource to the Foundry account so
// agent traces exported by the API appear in the Foundry project Traces page.
module foundryTracingConnection 'modules/foundry-appinsights-connection.bicep' = {
  name: 'foundry-appinsights-connection'
  params: {
    aiServicesName: aiFoundry.outputs.aiServicesName
    applicationInsightsName: applicationInsights.outputs.name
    projectPrincipalId: foundryProjectIdentity.outputs.principalId
  }
}
// ==========================
// OUTPUTS
// ==========================

@description('The resource group name')
output resourceGroupName string = resourceGroup().name

@description('The resource group ID')
output RESOURCE_GROUP_ID string = resourceGroup().id

@description('The Container Registry login server')
output containerRegistryLoginServer string = containerRegistry.outputs.loginServer

@description('The Container Registry endpoint')
output AZURE_CONTAINER_REGISTRY_ENDPOINT string = containerRegistry.outputs.loginServer

@description('The Container Registry name')
output containerRegistryName string = containerRegistry.outputs.name

@description('The Container Apps Environment name')
output containerAppsEnvironmentName string = containerAppsEnvironment.outputs.name

@description('The Container App name')
output containerAppName string = containerApp.outputs.name

@description('The Container App FQDN')
output containerAppFQDN string = containerApp.outputs.fqdn

@description('The application URL')
output preflightMode string = preflightMode
output applicationUrl string = 'https://${containerApp.outputs.fqdn}'

@description('The Log Analytics Workspace name')
output logAnalyticsWorkspaceName string = logAnalytics.outputs.name

@description('The Log Analytics Workspace ID')
output logAnalyticsWorkspaceId string = logAnalytics.outputs.resourceId

@description('The Application Insights name')
output applicationInsightsName string = applicationInsights.outputs.name

@description('The Application Insights connection string')
output applicationInsightsConnectionString string = applicationInsights.outputs.connectionString

@description('The base64-encoded Application Insights connection string for safe Docker build arguments')
output applicationInsightsConnectionStringBase64 string = base64(applicationInsights.outputs.connectionString)

@description('The Application Insights instrumentation key')
output applicationInsightsInstrumentationKey string = applicationInsights.outputs.instrumentationKey

@description('The Key Vault name where Speech Services keys are stored')
output keyVaultName string = keyVault.outputs.name

@description('The Key Vault URI where Speech Services keys are stored')
output keyVaultUri string = keyVault.outputs.uri

@description('The user-assigned managed identity client ID')
output userManagedIdentityClientId string = userManagedIdentity.outputs.clientId

@description('The user-assigned managed identity principal ID')
output userManagedIdentityPrincipalId string = userManagedIdentity.outputs.principalId

@description('The Azure subscription ID')
output AZURE_SUBSCRIPTION_ID string = subscription().subscriptionId

@description('The AI Foundry account (AI Services) name')
output aiFoundryAccountName string = aiFoundry.outputs.aiServicesName

@description('The AI Project name')
output aiProjectName string = aiFoundry.outputs.aiProjectName

@description('The AI Project endpoint (Cognitive Services-based architecture)')
output projectEndpoint string = 'https://${aiFoundry.outputs.aiServicesName}.services.ai.azure.com/api/projects/${aiFoundry.outputs.aiProjectName}'

@description('The AI Project connection string (deprecated - use projectEndpoint for Cognitive Services-based projects)')
output projectConnectionString string = '${location}.api.azureml.ms;${subscription().subscriptionId};${resourceGroup().name};${aiFoundry.outputs.aiProjectName}'

output frontendUrl string = deployWithFrontend ? 'https://${frontendFQDN}' : 'http://localhost:5173'

@description('Internal URL of the Azure MCP Server (not reachable from outside the environment).')
output azureMcpInternalUrl string = deployWithAzureMcp ? azureMcpInternalUrl : ''

@description('Client ID of the Entra app registration fronting the Azure MCP Server')
output azureMcpEntraClientId string = azureMcpEntraClientId

@description('Foundry Toolbox MCP endpoint the backend uses (empty when Toolbox routing is off)')
output toolboxMcpEndpoint string = effectiveMcpToolboxUrl

@description('Foundry Toolbox the postprovision hook manages (empty when off)')
output managedToolboxName string = deployFoundryToolbox ? foundryToolboxName : ''

@description('Client ID of the Haris API app registration (backend token audience)')
output entraApiClientId string = entraApiClientId

@description('Audience the backend validates inbound user tokens against')
output entraApiAudience string = entraApiAudience

@description('Scope the SPA requests via MSAL')
output entraApiScope string = entraApiScope

@description('Client ID of the Haris SPA app registration (public, used by MSAL)')
output entraSpaClientId string = entraSpaClientId

@description('Tenant the app registrations live in')
output entraTenantId string = tenant().tenantId

@description('The Azure Speech Services name')
output speechServiceName string = speechService.outputs.name

@description('The Azure Speech Services endpoint')
output speechServiceEndpoint string = speechService.outputs.endpoint

@description('The Azure Speech Services resource ID')
output speechServiceResourceId string = speechService.outputs.resourceId

@description('The Azure Speech Services region')
output speechServiceRegion string = location
