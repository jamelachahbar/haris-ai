@description('Name of the Foundry (Cognitive Services) account to connect.')
param aiServicesName string

@description('Name of the Application Insights resource that receives Haris traces.')
param applicationInsightsName string

@description('Principal ID of the Foundry project managed identity that reads traces.')
param projectPrincipalId string

var monitoringReaderRoleId = '43d0d8ad-25c7-4714-9337-8ba259a9fe05' // Monitoring Reader built-in role

resource aiServicesAccount 'Microsoft.CognitiveServices/accounts@2025-04-01-preview' existing = {
  name: aiServicesName
}

resource applicationInsights 'Microsoft.Insights/components@2020-02-02' existing = {
  name: applicationInsightsName
}

resource appInsightsConnection 'Microsoft.CognitiveServices/accounts/connections@2025-04-01-preview' = {
  name: '${aiServicesName}-appinsights'
  parent: aiServicesAccount
  properties: {
    category: 'AppInsights'
    target: applicationInsights.id
    authType: 'ApiKey'
    isSharedToAll: true
    credentials: {
      key: applicationInsights.properties.ConnectionString
    }
    metadata: {
      ApiType: 'Azure'
      ResourceId: applicationInsights.id
    }
  }
}

output connectionName string = appInsightsConnection.name

// The Foundry Traces page queries Application Insights as the project identity.
resource projectTraceReader 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(replace(applicationInsights.id, 'Microsoft.Insights', 'microsoft.insights'), projectPrincipalId, monitoringReaderRoleId)
  scope: applicationInsights
  properties: {
    principalId: projectPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', monitoringReaderRoleId)
  }
}
