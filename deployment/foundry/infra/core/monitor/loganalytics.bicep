metadata description = 'Creates a Log Analytics workspace.'
param name string
param location string = resourceGroup().location
param tags object = {}

@description('Optional. Foundry Project managed identity that reads traces from this workspace.')
param projectMIPrincipalId string = ''

resource logAnalytics 'Microsoft.OperationalInsights/workspaces@2021-12-01-preview' = {
  name: name
  location: location
  tags: tags
  properties: any({
    retentionInDays: 30
    features: {
      searchVersion: 1
    }
    sku: {
      name: 'PerGB2018'
    }
  })
}

resource readerRoleAssignment 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!empty(projectMIPrincipalId)) {
  scope: logAnalytics
  name: guid(logAnalytics.id, projectMIPrincipalId, '73c42c96-874c-492b-b04d-ab87d138a893')
  properties: {
    principalId: projectMIPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '73c42c96-874c-492b-b04d-ab87d138a893')
  }
}

output id string = logAnalytics.id
output name string = logAnalytics.name
