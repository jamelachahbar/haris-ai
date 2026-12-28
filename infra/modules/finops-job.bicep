@description('Short Container Apps Job name, at most 32 characters')
@maxLength(32)
param name string
param location string
param tags object
param environmentId string
param identityId string
param registryServer string
param image string
param entrypoint string
param cron string
param environment array
@secure()
param authPassword string

resource job 'Microsoft.App/jobs@2024-03-01' = {
  name: name
  location: location
  tags: tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${identityId}': {}
    }
  }
  properties: {
    environmentId: environmentId
    workloadProfileName: 'Consumption'
    configuration: {
      triggerType: 'Schedule'
      replicaTimeout: 1800
      replicaRetryLimit: 1
      scheduleTriggerConfig: {
        cronExpression: cron
        parallelism: 1
        replicaCompletionCount: 1
      }
      registries: [
        {
          server: registryServer
          identity: identityId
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
          name: 'finops-worker'
          image: image
          command: [
            'python'
            '-m'
            entrypoint
          ]
          resources: {
            cpu: json('2.75')
            memory: '5.5Gi'
          }
          env: map(environment, item => contains(['HARIS_ACTIONS_EXECUTE', 'HARIS_SCHEDULER_ENABLED'], item.name) ? {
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

output jobName string = job.name
