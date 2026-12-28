// =============================================================================
// Entra ID sign-in for the Haris UI and API.
//
// Two app registrations, per Microsoft's guidance for SPA + protected API:
//   - API app: exposes the access_as_user scope and the Haris.User app role.
//     The backend validates inbound JWTs against api://<apiAppId>.
//   - SPA app: public client, no credentials. MSAL in the browser signs the user
//     in and requests the API scope. Pre-authorized on the API app so users are
//     never shown a consent prompt.
//
// Access is gated on the Haris.User app role, which must be assigned in the
// Enterprise App. Without an assignment a valid tenant user still gets 403.
// =============================================================================

extension microsoftGraphV1

@description('Stable suffix keeping the app registration uniqueNames immutable across deploys.')
param resourceToken string

@description('Display name prefix, e.g. "Haris — dev".')
param appDisplayNamePrefix string

@description('Redirect URIs for the SPA. Must include every origin the UI is served from.')
param spaRedirectUris array

@description('Backend UAMI object/principal ID used for the API confidential-client assertion, not its client ID.')
param backendPrincipalId string

@description('Create the tenant-wide ARM consent grant. Needs an Entra admin role; set false once an admin has consented.')
param manageAdminConsent bool = true

var apiUniqueName = 'haris-api-${resourceToken}'
var spaUniqueName = 'haris-spa-${resourceToken}'
var armAppId = '797f4846-ba00-4fd7-ba43-dac1f8f63013'
var armUserImpersonationScopeId = '41094075-9dad-400e-a0bd-54e686782033'

var accessAsUserScopeId = guid(subscription().id, resourceToken, 'access_as_user')
var harisUserRoleId = guid(subscription().id, resourceToken, 'Haris.User')

var oauth2PermissionScopes = [
  {
    id: accessAsUserScopeId
    // Delegated: the token represents the signed-in user, not the SPA itself.
    type: 'User'
    value: 'access_as_user'
    adminConsentDisplayName: 'Access Haris as the signed-in user'
    adminConsentDescription: 'Allows the Haris UI to call the Haris API on behalf of the signed-in user.'
    userConsentDisplayName: 'Access Haris on your behalf'
    userConsentDescription: 'Allows the Haris UI to call the Haris API as you.'
    isEnabled: true
  }
]

var appRoles = [
  {
    id: harisUserRoleId
    allowedMemberTypes: ['User']
    displayName: 'Haris.User'
    value: 'Haris.User'
    description: 'Grants a user access to Haris. Assign in the Enterprise App.'
    isEnabled: true
  }
]

resource apiApp 'Microsoft.Graph/applications@v1.0' = {
  uniqueName: apiUniqueName
  displayName: '${appDisplayNamePrefix} API'
  description: 'Protected API for Haris. Validates delegated user tokens from the Haris SPA.'
  signInAudience: 'AzureADMyOrg'
  appRoles: appRoles
  api: {
    // MSAL and the backend validator both expect v2 tokens, whose issuer is
    // login.microsoftonline.com/<tid>/v2.0 rather than sts.windows.net.
    requestedAccessTokenVersion: 2
    // Declared here rather than in the patch below because Graph validates
    // preAuthorizedApplications against the scopes the app already has.
    oauth2PermissionScopes: oauth2PermissionScopes
  }
}

resource spaApp 'Microsoft.Graph/applications@v1.0' = {
  uniqueName: spaUniqueName
  displayName: '${appDisplayNamePrefix} SPA'
  description: 'Browser client for Haris. Public client; holds no credentials.'
  signInAudience: 'AzureADMyOrg'
  spa: {
    redirectUris: spaRedirectUris
  }
  requiredResourceAccess: [
    {
      resourceAppId: apiApp.appId
      resourceAccess: [
        {
          id: accessAsUserScopeId
          type: 'Scope'
        }
      ]
    }
  ]
}

// Second declaration of the API app's uniqueName. Graph resources are upserts keyed by
// uniqueName, so this patches the app above with values it cannot express on itself:
// an App ID URI derived from its own generated appId, and a pre-authorization for the
// SPA, which has to exist first. Deliberately one resource, not two — parallel patches
// of the same uniqueName would race and drop whichever landed first.
resource apiAppPatch 'Microsoft.Graph/applications@v1.0' = {
  uniqueName: apiUniqueName
  displayName: '${appDisplayNamePrefix} API'
  appRoles: appRoles
  identifierUris: ['api://${apiApp.appId}']
  requiredResourceAccess: [
    {
      resourceAppId: armAppId
      resourceAccess: [
        {
          id: armUserImpersonationScopeId
          type: 'Scope'
        }
      ]
    }
  ]
  api: {
    // MSAL and the backend validator both expect v2 tokens, whose issuer is
    // login.microsoftonline.com/<tid>/v2.0 rather than sts.windows.net.
    requestedAccessTokenVersion: 2
    oauth2PermissionScopes: oauth2PermissionScopes
    // Pre-authorized, so signing in never shows a consent prompt.
    preAuthorizedApplications: [
      {
        appId: spaApp.appId
        delegatedPermissionIds: [accessAsUserScopeId]
      }
    ]
  }

  resource runtimeTrust 'federatedIdentityCredentials@v1.0' = {
    // Graph requires the parent identifier even for a nested child resource.
    name: '${apiUniqueName}/haris-api-runtime-uami'
    audiences: ['api://AzureADTokenExchange']
    issuer: uri(environment().authentication.loginEndpoint, '${tenant().tenantId}/v2.0')
    subject: backendPrincipalId
  }
}

// Service principals are what actually appear under Enterprise Applications, which
// is where the Haris.User role gets assigned to people.
resource apiServicePrincipal 'Microsoft.Graph/servicePrincipals@v1.0' = {
  appId: apiApp.appId
}

resource spaServicePrincipal 'Microsoft.Graph/servicePrincipals@v1.0' = {
  appId: spaApp.appId
}

resource armServicePrincipal 'Microsoft.Graph/servicePrincipals@v1.0' existing = {
  appId: armAppId
}

resource armDelegatedConsent 'Microsoft.Graph/oauth2PermissionGrants@v1.0' = if (manageAdminConsent) {
  clientId: apiServicePrincipal.id
  resourceId: armServicePrincipal.id
  consentType: 'AllPrincipals'
  scope: 'user_impersonation'
  dependsOn: [apiAppPatch]
}

@description('Client ID of the API app. Backend validates tokens against this.')
output apiClientId string = apiApp.appId

@description('Audience the backend accepts.')
output apiAudience string = 'api://${apiApp.appId}'

@description('Scope the SPA requests.')
output apiScope string = 'api://${apiApp.appId}/access_as_user'

@description('Client ID of the SPA app. Public; safe to ship to the browser.')
output spaClientId string = spaApp.appId

@description('Object ID of the API service principal, for assigning Haris.User.')
output apiServicePrincipalId string = apiServicePrincipal.id
