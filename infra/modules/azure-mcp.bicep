// =============================================================================
// Azure MCP Server — Entra identity + internal container app.
//
// The server enforces inbound Entra auth. Callers present a token whose audience
// is api://<appId> and whose roles claim carries Mcp.Tools.ReadWrite.All; the
// backend's managed identity holds that app role.
//
// SECURITY POSTURE (staging). Review before promoting to production:
//   - internal ingress only, never reachable from the internet
//   - --read-only, so no mutating tool is exposed at all
//   - --namespace filtered to the FinOps surface; no keyvault, storage or compute
//   - outgoing calls use the shared user-assigned identity, so every caller gets
//     the same Azure access. Per-user scoping needs the On-Behalf-Of flow, which
//     requires Entra sign-in on the frontend first — see
//     docs/integrations/azure-mcp-identity.md.
//
// DO NOT add --dangerously-disable-http-incoming-auth: as of Azure.Mcp.Server
// 3.0.0-beta.43 that flag makes the process exit(1) immediately with no output.
// =============================================================================

extension microsoftGraphV1

@description('Name of the container app hosting the Azure MCP Server.')
param name string

@description('Location for the container app.')
param location string

@description('Tags to apply.')
param tags object = {}

@description('Resource ID of the Container Apps managed environment.')
param environmentResourceId string

@description('Resource ID of the user-assigned managed identity the server runs as.')
param userAssignedIdentityResourceId string

@description('Client ID of that identity.')
param userAssignedIdentityClientId string

@description('Principal (object) ID of the backend identity granted the app role.')
param backendPrincipalId string

@description('Create the backend app-role grant. Set false when an administrator has already granted it.')
param manageBackendAppRoleGrant bool = true

@description('Application Insights connection string.')
param applicationInsightsConnectionString string

@description('Stable suffix keeping the app registration uniqueName immutable across deploys.')
param resourceToken string

@description('Display name of the app registration.')
param appDisplayName string

@description('Service namespaces to expose. Read-only FinOps surface only.')
param namespaces array

@description('Tool exposure mode. namespace groups each service into one tool (about 2K tokens of definitions); all exposes every operation (about 22K).')
@allowed(['namespace', 'all', 'consolidated'])
param mode string = 'namespace'

var appRoleId = guid(subscription().id, resourceToken, 'Mcp.Tools.ReadWrite.All')
var appUniqueName = 'azmcp-server-${resourceToken}'

var appRoles = [
  {
    id: appRoleId
    // Application-only: the caller is the backend's managed identity, never a user.
    allowedMemberTypes: ['Application']
    displayName: 'Mcp.Tools.ReadWrite.All'
    value: 'Mcp.Tools.ReadWrite.All'
    description: 'Allows an application to call Azure MCP Server tools.'
    isEnabled: true
  }
]

var baseArgs = [
  '--transport'
  'http'
  '--mode'
  mode
  // SECURITY: read-only means no create/update/delete tool is ever exposed.
  '--read-only'
  '--outgoing-auth-strategy'
  'UseHostingEnvironmentIdentity'
]
var namespaceArgs = [for ns in namespaces: ['--namespace', ns]]
var serverArgs = flatten(concat([baseArgs], namespaceArgs))

resource entraApp 'Microsoft.Graph/applications@v1.0' = {
  uniqueName: appUniqueName
  displayName: appDisplayName
  description: 'Fronts the self-hosted Azure MCP Server. Callers present an app-role token; the server validates it.'
  signInAudience: 'AzureADMyOrg'
  appRoles: appRoles
}

// Second declaration of the same uniqueName. Graph resources are upserts keyed by
// uniqueName, so this patches the app above with an App ID URI derived from its own
// generated appId — which a single declaration cannot express, since it would have
// to reference itself. Without it the audience is the bare client ID and azmcp 401s.
//
// Deliberately does not set api.requestedAccessTokenVersion: the verified-working
// token here is v1, and moving to v2 changes both the aud claim and the issuer.
resource entraAppIdentifierUri 'Microsoft.Graph/applications@v1.0' = {
  uniqueName: appUniqueName
  displayName: appDisplayName
  appRoles: appRoles
  identifierUris: ['api://${entraApp.appId}']
}

resource entraServicePrincipal 'Microsoft.Graph/servicePrincipals@v1.0' = {
  appId: entraApp.appId
}

resource appRoleGrant 'Microsoft.Graph/appRoleAssignedTo@v1.0' = if (manageBackendAppRoleGrant) {
  appRoleId: appRoleId
  principalId: backendPrincipalId
  resourceId: entraServicePrincipal.id
}

module containerApp 'br/public:avm/res/app/container-app:0.11.0' = {
  name: 'containerAppDeploymentAzureMcp'
  params: {
    name: name
    location: location
    tags: tags
    environmentResourceId: environmentResourceId
    workloadProfileName: 'Consumption'

    containers: [
      {
        name: 'azure-mcp'
        // Digest for :latest, inspected 2026-12-30.
        image: 'mcr.microsoft.com/azure-sdk/azure-mcp@sha256:746b5ebc469b9827d5a0a08ff64dd8ca7a8792b8210aecc83639fcc73d76bac1'
        args: serverArgs
        resources: {
          cpu: '0.5'
          memory: '1Gi'
        }
        env: [
          {
            name: 'ASPNETCORE_ENVIRONMENT'
            value: 'Production'
          }
          {
            // The server exposes no --port option, so this is what pins Kestrel to
            // the ingress target port.
            name: 'ASPNETCORE_URLS'
            value: 'http://+:8080'
          }
          {
            name: 'AZURE_TOKEN_CREDENTIALS'
            value: 'managedidentitycredential'
          }
          {
            name: 'AZURE_MCP_INCLUDE_PRODUCTION_CREDENTIALS'
            value: 'true'
          }
          {
            name: 'AZURE_CLIENT_ID'
            value: userAssignedIdentityClientId
          }
          {
            name: 'AZURE_SUBSCRIPTION_ID'
            value: subscription().subscriptionId
          }
          {
            // Ingress terminates TLS and forwards plain HTTP inside the environment,
            // so the server must not try to redirect to HTTPS.
            name: 'AZURE_MCP_DANGEROUSLY_DISABLE_HTTPS_REDIRECTION'
            value: 'true'
          }
          {
            name: 'AZURE_MCP_DANGEROUSLY_ENABLE_FORWARDED_HEADERS'
            value: 'true'
          }
          {
            name: 'AZURE_MCP_COLLECT_TELEMETRY_MICROSOFT'
            value: 'false'
          }
          {
            name: 'AzureAd__Instance'
            value: environment().authentication.loginEndpoint
          }
          {
            name: 'AzureAd__TenantId'
            value: tenant().tenantId
          }
          {
            // Inbound tokens are validated against api://<this client id>.
            name: 'AzureAd__ClientId'
            value: entraApp.appId
          }
          {
            name: 'APPLICATIONINSIGHTS_CONNECTION_STRING'
            value: applicationInsightsConnectionString
          }
        ]
      }
    ]

    ingressExternal: false
    ingressTargetPort: 8080
    ingressTransport: 'http'
    ingressAllowInsecure: true

    scaleMinReplicas: 1
    scaleMaxReplicas: 2

    managedIdentities: {
      userAssignedResourceIds: [userAssignedIdentityResourceId]
    }
  }
}

@description('Client ID of the app registration fronting the server.')
output entraClientId string = entraApp.appId

@description('Token audience callers request (<audience>/.default).')
output audience string = 'api://${entraApp.appId}'

@description('Name of the container app.')
output containerAppName string = containerApp.outputs.name
