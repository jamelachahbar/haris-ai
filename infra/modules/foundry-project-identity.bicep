@description('Name of the Foundry (Cognitive Services) account that owns the project.')
param aiServicesName string

@description('Name of the Foundry project.')
param projectName string

resource project 'Microsoft.CognitiveServices/accounts/projects@2025-04-01-preview' existing = {
  name: '${aiServicesName}/${projectName}'
}

output principalId string = project.identity.principalId
