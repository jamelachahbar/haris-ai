targetScope = 'subscription'

@description('Principal ID of the managed identity')
param principalId string

@description('Role definition ID for the role assignment')
param roleDefinitionId string

@description('Unique name for the role assignment')
param roleAssignmentName string

resource roleAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: roleAssignmentName
  properties: {
    principalId: principalId
    roleDefinitionId: roleDefinitionId
    principalType: 'ServicePrincipal'
  }
}

output roleAssignmentId string = roleAssignment.id
