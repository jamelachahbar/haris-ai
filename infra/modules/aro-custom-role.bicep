targetScope = 'subscription'

@description('Principal ID of the managed identity that needs ARO access')
param principalId string

// Custom role: ARO MCP Cluster Reader
// Grants only the permissions the ARO MCP server needs to connect to the cluster
// Scoped at subscription level so it works regardless of which RG the ARO cluster lives in
resource aroMcpCustomRole 'Microsoft.Authorization/roleDefinitions@2022-04-01' = {
  name: guid(subscription().id, 'haris-aro-mcp-cluster-reader')
  properties: {
    roleName: 'Haris ARO MCP Cluster Reader'
    description: 'Least-privilege role for the Haris ARO MCP server. Allows reading ARO cluster info and retrieving kubeadmin credentials for OpenShift API, Prometheus metrics, and Kubernetes resource access.'
    type: 'CustomRole'
    permissions: [
      {
        actions: [
          'Microsoft.RedHatOpenShift/openShiftClusters/read'
          'Microsoft.RedHatOpenShift/openShiftClusters/listCredentials/action'
          'Microsoft.RedHatOpenShift/openShiftClusters/listAdminCredentials/action'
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
resource aroRoleAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(subscription().id, principalId, aroMcpCustomRole.id)
  properties: {
    principalId: principalId
    roleDefinitionId: aroMcpCustomRole.id
    principalType: 'ServicePrincipal'
  }
}

output customRoleId string = aroMcpCustomRole.id
output roleAssignmentId string = aroRoleAssignment.id
