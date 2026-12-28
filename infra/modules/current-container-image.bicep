@description('True when the Container App is already deployed. azd sets SERVICE_<NAME>_RESOURCE_EXISTS before each provision.')
param exists bool

@description('Container App to read')
param name string

@description('Image to use when the Container App does not exist yet')
param bootstrapImage string

resource app 'Microsoft.App/containerApps@2024-03-01' existing = if (exists) {
  name: name
}

output image string = exists ? app!.properties.template.containers[0].image : bootstrapImage
