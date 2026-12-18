@description('Deployment stage: foundation creates ACR, Storage, ACA Environment, System-Assigned Identity & RBAC; app deploys the built image and HTTPS ingress')
@allowed([
  'foundation'
  'app'
])
param deployStage string = 'foundation'

@description('Name of the Azure Container App hosting the dual-track evaluation server')
param appName string = 'ca-foundry-eval'

@description('Azure region for Container Apps, ACR, and state Storage Account')
param location string = resourceGroup().location

@description('Allowed client IPv4 CIDRs for HTTPS ingress (default deny for all other IPs)')
param allowedClientCidrs array = []

@description('Existing Microsoft Foundry (Cognitive Services) account name in the same resource group')
param foundryAccountName string

@description('Existing Application Insights component name in the same resource group')
param appInsightsName string

@description('Existing Log Analytics workspace name in the same resource group')
param logAnalyticsWorkspaceName string

@description('Container image reference (used when deployStage == app)')
param containerImage string = 'mcr.microsoft.com/k8se/quickstart:latest'

@description('Microsoft Foundry project endpoint URL (used when deployStage == app)')
param projectEndpoint string = ''

@description('Evaluator model deployment name')
param evalModel string = 'gpt-5-mini-eval'

@description('Main agent dataset evaluation group ID')
param mainEvalId string = ''

@description('Child agent dataset evaluation group ID')
param childEvalId string = ''

@description('Main custom agent name')
param mainAgentName string = 'spec-planner'

@description('Child custom agent name')
param childAgentName string = 'code-implementer'

@description('256-bit Bearer token protecting OTLP, Hook, and Status endpoints')
@secure()
param serverBearerToken string = ''

@description('Separate read-only dashboard bearer token. Empty disables the dashboard.')
@secure()
param dashboardBearerToken string = ''

@description('Optional JSON list of verified historical Foundry run references; never include report contents.')
param dashboardHistory string = ''

@description('Resource tags')
param tags object = {
  workload: 'foundry-eval-server'
  architecture: 'aca-serverless-all-in-one'
  managedBy: 'bicep'
}

var uniqueSuffix = substring(uniqueString(resourceGroup().id, appName), 0, 8)
var acrName = toLower('crfoundryeval${uniqueSuffix}')
var storageAccountName = toLower('stfoundryeval${uniqueSuffix}')
var stateContainerName = 'foundry-eval-state'
var envName = 'cae-foundry-eval-${uniqueSuffix}'

// Built-in Azure RBAC role definition IDs
var acrPullRoleId = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '7f951dda-4ed3-4680-a7ca-43fe172d538d')
var storageBlobDataContributorRoleId = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'ba92f5b4-2d11-453d-a403-e96b0029c9fe')
var foundryUserRoleId = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '53ca6127-db72-4b80-b1b0-d745d6d5456d')
var cognitiveServicesUserRoleId = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'a97b65f3-24c7-4388-baec-2e87135dc908')
var readerRoleId = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'acdd72a7-3385-48ef-bd42-f606fba81ae7')
var monitoringMetricsPublisherRoleId = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '3913510d-42f4-4e42-8a64-420c390055eb')
var monitoringReaderRoleId = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '43d0d8ad-25c7-4714-9337-8ba259a9fe05')
var logAnalyticsReaderRoleId = subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '73c42c96-874c-492b-b04d-ab87d138a893')

resource foundryAccount 'Microsoft.CognitiveServices/accounts@2024-10-01' existing = {
  name: foundryAccountName
}

resource appInsights 'Microsoft.Insights/components@2020-02-02' existing = {
  name: appInsightsName
}

resource logAnalytics 'Microsoft.OperationalInsights/workspaces@2023-09-01' existing = {
  name: logAnalyticsWorkspaceName
}

resource acr 'Microsoft.ContainerRegistry/registries@2023-07-01' = {
  name: acrName
  location: location
  tags: tags
  sku: {
    name: 'Basic'
  }
  properties: {
    adminUserEnabled: false
    publicNetworkAccess: 'Enabled'
  }
}

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: storageAccountName
  location: location
  tags: tags
  sku: {
    name: 'Standard_LRS'
  }
  kind: 'StorageV2'
  properties: {
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
    publicNetworkAccess: 'Enabled'
  }
}

resource blobService 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = {
  parent: storage
  name: 'default'
}

resource stateBlobContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobService
  name: stateContainerName
  properties: {
    publicAccess: 'None'
  }
}

resource acaEnv 'Microsoft.App/managedEnvironments@2024-03-01' = {
  name: envName
  location: location
  tags: tags
  properties: {
    appLogsConfiguration: {
      destination: 'azure-monitor'
    }
    workloadProfiles: [
      {
        name: 'Consumption'
        workloadProfileType: 'Consumption'
      }
    ]
  }
}

resource acaEnvDiag 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'send-to-log-analytics'
  scope: acaEnv
  properties: {
    workspaceId: logAnalytics.id
    logs: [
      {
        category: 'ContainerAppConsoleLogs'
        enabled: true
      }
      {
        category: 'ContainerAppSystemLogs'
        enabled: true
      }
    ]
  }
}

var ipRestrictions = [for (cidr, idx) in allowedClientCidrs: {
  name: 'allow-client-${idx}'
  action: 'Allow'
  ipAddressRange: cidr
  description: 'Authorized developer client IPv4 CIDR'
}]

var stateBlobUrl = '${storage.properties.primaryEndpoints.blob}${stateContainerName}/state-snapshot.tar.gz'

resource containerApp 'Microsoft.App/containerApps@2024-03-01' = {
  name: appName
  location: location
  tags: tags
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    managedEnvironmentId: acaEnv.id
    workloadProfileName: 'Consumption'
    configuration: deployStage == 'foundation' ? {
      activeRevisionsMode: 'Single'
    } : {
      activeRevisionsMode: 'Single'
      registries: [
        {
          server: acr.properties.loginServer
          identity: 'system'
        }
      ]
      secrets: concat([
        {
          name: 'server-bearer-token'
          value: serverBearerToken
        }
      ], empty(dashboardBearerToken) ? [] : [
        {
          name: 'dashboard-bearer-token'
          value: dashboardBearerToken
        }
      ])
      ingress: {
        external: true
        allowInsecure: false
        targetPort: 4318
        transport: 'auto'
        ipSecurityRestrictions: ipRestrictions
      }
    }
    template: deployStage == 'foundation' ? {
      containers: [
        {
          name: 'foundry-eval-server'
          image: 'mcr.microsoft.com/k8se/quickstart:latest'
          resources: {
            cpu: json('0.25')
            memory: '0.5Gi'
          }
        }
      ]
      scale: {
        minReplicas: 0
        maxReplicas: 1
      }
    } : {
      volumes: [
        {
          name: 'replica-data'
          storageType: 'EmptyDir'
        }
      ]
      containers: [
        {
          name: 'foundry-eval-server'
          image: containerImage
          resources: {
            cpu: json('0.5')
            memory: '1Gi'
          }
          volumeMounts: [
            {
              volumeName: 'replica-data'
              mountPath: '/var/lib/foundry-eval/volume'
            }
          ]
          env: concat([
            {
              name: 'AZURE_AI_PROJECT_ENDPOINT'
              value: projectEndpoint
            }
            {
              name: 'EVAL_MODEL'
              value: evalModel
            }
            {
              name: 'APPINSIGHTS_RESOURCE_ID'
              value: appInsights.id
            }
            {
              name: 'APPLICATIONINSIGHTS_CONNECTION_STRING'
              value: appInsights.properties.ConnectionString
            }
            {
              name: 'MAIN_EVAL_ID'
              value: mainEvalId
            }
            {
              name: 'CHILD_EVAL_ID'
              value: childEvalId
            }
            {
              name: 'MAIN_AGENT_NAME'
              value: mainAgentName
            }
            {
              name: 'CHILD_AGENT_NAME'
              value: childAgentName
            }
            {
              name: 'FOUNDRY_EVAL_STATE_BLOB_URL'
              value: stateBlobUrl
            }
            {
              name: 'FOUNDRY_EVAL_SERVER_TOKEN'
              secretRef: 'server-bearer-token'
            }
            {
              name: 'PYTHONUNBUFFERED'
              value: '1'
            }
          ], empty(dashboardBearerToken) ? [] : [
            {
              name: 'FOUNDRY_EVAL_DASHBOARD_TOKEN'
              secretRef: 'dashboard-bearer-token'
            }
          ], empty(dashboardBearerToken) || empty(dashboardHistory) ? [] : [
            {
              name: 'FOUNDRY_EVAL_DASHBOARD_HISTORY'
              value: dashboardHistory
            }
          ])
          probes: [
            {
              type: 'Startup'
              httpGet: {
                path: '/healthz'
                port: 4318
              }
              initialDelaySeconds: 5
              periodSeconds: 3
              failureThreshold: 30
            }
            {
              type: 'Liveness'
              httpGet: {
                path: '/healthz'
                port: 4318
              }
              periodSeconds: 30
              failureThreshold: 3
            }
            {
              type: 'Readiness'
              httpGet: {
                path: '/healthz'
                port: 4318
              }
              periodSeconds: 15
              failureThreshold: 3
            }
          ]
        }
      ]
      scale: {
        minReplicas: 1
        maxReplicas: 1
      }
    }
  }
}

resource roleAcrPull 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(acr.id, containerApp.id, acrPullRoleId)
  scope: acr
  properties: {
    principalId: containerApp.identity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: acrPullRoleId
  }
}

resource roleBlobState 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(storage.id, containerApp.id, storageBlobDataContributorRoleId)
  scope: storage
  properties: {
    principalId: containerApp.identity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: storageBlobDataContributorRoleId
  }
}

resource roleFoundryUser 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(foundryAccount.id, containerApp.id, foundryUserRoleId)
  scope: foundryAccount
  properties: {
    principalId: containerApp.identity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: foundryUserRoleId
  }
}

resource roleCogServicesUser 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(foundryAccount.id, containerApp.id, cognitiveServicesUserRoleId)
  scope: foundryAccount
  properties: {
    principalId: containerApp.identity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: cognitiveServicesUserRoleId
  }
}

resource roleFoundryReader 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(foundryAccount.id, containerApp.id, readerRoleId)
  scope: foundryAccount
  properties: {
    principalId: containerApp.identity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: readerRoleId
  }
}

resource roleAppInsightsPublisher 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(appInsights.id, containerApp.id, monitoringMetricsPublisherRoleId)
  scope: appInsights
  properties: {
    principalId: containerApp.identity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: monitoringMetricsPublisherRoleId
  }
}

resource roleAppInsightsReader 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(appInsights.id, containerApp.id, monitoringReaderRoleId)
  scope: appInsights
  properties: {
    principalId: containerApp.identity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: monitoringReaderRoleId
  }
}

resource roleLogAnalyticsReader 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(logAnalytics.id, containerApp.id, logAnalyticsReaderRoleId)
  scope: logAnalytics
  properties: {
    principalId: containerApp.identity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: logAnalyticsReaderRoleId
  }
}

output appName string = containerApp.name
output appId string = containerApp.id
output principalId string = containerApp.identity.principalId
output acrName string = acr.name
output acrLoginServer string = acr.properties.loginServer
output storageAccountName string = storage.name
output stateBlobUrl string = stateBlobUrl
output appFqdn string = deployStage == 'app' ? containerApp.properties.configuration.ingress.fqdn : ''
output appUrl string = deployStage == 'app' ? 'https://${containerApp.properties.configuration.ingress.fqdn}' : ''
