targetScope = 'subscription'

@description('Principal ID of the managed identity that needs AKS runCommand access')
param principalId string

// Custom role: AKS OpenCost Probe
// Grants only the permissions needed to run commands inside AKS clusters
// (e.g., to probe OpenCost endpoints). Scoped at subscription level so it
// works regardless of which RG the AKS cluster lives in.
resource aksMcpCustomRole 'Microsoft.Authorization/roleDefinitions@2022-04-01' = {
  name: guid(subscription().id, 'haris-aks-opencost-probe')
  properties: {
    roleName: 'Haris AKS OpenCost Probe'
    description: 'Least-privilege role for Haris to probe OpenCost on AKS clusters. Grants runCommand/action to execute commands inside AKS clusters and read command results.'
    type: 'CustomRole'
    permissions: [
      {
        actions: [
          'Microsoft.ContainerService/managedClusters/runCommand/action'
          'Microsoft.ContainerService/managedClusters/commandResults/read'
        ]
        notActions: []
        dataActions: []
        notDataActions: []
      }
    ]
    assignableScopes: [
      subscription().id
    ]
  }
}

// Assign the custom role at subscription scope
resource aksRoleAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(subscription().id, principalId, aksMcpCustomRole.id)
  properties: {
    principalId: principalId
    roleDefinitionId: aksMcpCustomRole.id
    principalType: 'ServicePrincipal'
  }
}

output customRoleId string = aksMcpCustomRole.id
output roleAssignmentId string = aksRoleAssignment.id
