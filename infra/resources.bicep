// M0 の共通の土台。リソースグループスコープ。
// Azure Verified Modules（AVM）を直接呼ぶ。自作のラッパーモジュールは置かない。
// AVM に該当モジュールがないもの（Foundry のプロジェクト）だけ、素の resource で書く。
// すべてのキー認証・共有キー・管理者ユーザーは無効にし、Entra ID と RBAC だけで使う。
targetScope = 'resourceGroup'

param location string
param tags object
@minLength(8)
@maxLength(13)
@description('リソース名の一意なトークン。subscription と環境名とリージョンから決まる（uniqueString は13文字）。Storage（24文字）や ACR（5文字以上）の名前の制約に収める。')
param resourceToken string
@description('azd を実行した人のオブジェクト ID。空ならロールを付けない。')
param principalId string = ''
param principalType string = 'User'
param modelSkuName string
param modelCapacity int
param workerImage string

// 命名: 略称 + リソーストークン。
var abbrs = {
  logAnalytics: 'log-'
  applicationInsights: 'appi-'
  managedIdentity: 'id-'
  keyVault: 'kv-'
  storageAccount: 'st'
  cosmosAccount: 'cosmos-'
  serviceBus: 'sb-'
  containerRegistry: 'cr'
  containerAppsEnvironment: 'cae-'
  containerApp: 'ca-worker-'
  foundryAccount: 'aif-'
  foundryProject: 'proj-'
}

var workerIdentityName = '${abbrs.managedIdentity}${resourceToken}'
var keyVaultName = '${abbrs.keyVault}${resourceToken}'
var storageAccountName = '${abbrs.storageAccount}${resourceToken}'
var cosmosAccountName = '${abbrs.cosmosAccount}${resourceToken}'
var serviceBusNamespaceName = '${abbrs.serviceBus}${resourceToken}'
var containerRegistryName = '${abbrs.containerRegistry}${resourceToken}'
var foundryAccountName = '${abbrs.foundryAccount}${resourceToken}'
var foundryProjectName = '${abbrs.foundryProject}${resourceToken}'
var workerAppName = '${abbrs.containerApp}${resourceToken}'

// 固定の名前。後のマイルストーンのコードがこの名前を前提にする。
var memoryContainerName = 'memory'
var cosmosDatabaseName = 'agent'
var modelName = 'gpt-6-luna'
// gpt-6-luna の Global Standard、Japan East の提供バージョン（docs/design.md 13章）。
var modelVersion = '2026-09-22'

// ロールの割り当て先。worker の Managed Identity と、azd を実行した人（ローカル開発用）。
var workerPrincipal = {
  principalId: workerIdentity.outputs.principalId
  principalType: 'ServicePrincipal'
}
var developerPrincipals = empty(principalId)
  ? []
  : [
      {
        principalId: principalId
        principalType: principalType
      }
    ]
var dataPlanePrincipals = concat([workerPrincipal], developerPrincipals)

// AVM の roleAssignments は roleDefinitionIdOrName に名前か GUID を取る。
func assignRole(principals array, role string) array =>
  map(principals, p => {
    roleDefinitionIdOrName: role
    principalId: p.principalId
    principalType: p.principalType
  })

// 組み込みロール。GUID は Microsoft Learn で確認したもの（docs/design.md 13章）。
// Foundry User は旧名 Azure AI User。名前の変更中なので GUID で指定する。
var foundryUserRoleId = '53ca6127-db72-4b80-b1b0-d745d6d5456d'
// Foundry Agent Consumer。エージェントのエンドポイントを呼ぶだけの利用者に付ける（worker 用）。
var foundryAgentConsumerRoleId = 'eed3b665-ab3a-47b6-8f48-c9382fb1dad6'

// 監視
module logAnalytics 'br/public:avm/res/operational-insights/workspace:0.16.2' = {
  name: 'log-analytics'
  params: {
    name: '${abbrs.logAnalytics}${resourceToken}'
    location: location
    tags: tags
    dataRetention: 30
  }
}

module applicationInsights 'br/public:avm/res/insights/component:0.8.0' = {
  name: 'application-insights'
  params: {
    name: '${abbrs.applicationInsights}${resourceToken}'
    location: location
    tags: tags
    workspaceResourceId: logAnalytics.outputs.resourceId
    retentionInDays: 30
    disableIpMasking: false
    // テレメトリの送信も Entra ID に限る。送る側に Monitoring Metrics Publisher を付ける。
    disableLocalAuth: true
    roleAssignments: assignRole(dataPlanePrincipals, 'Monitoring Metrics Publisher')
  }
}

// worker の ID（D6: 手足の ID）
module workerIdentity 'br/public:avm/res/managed-identity/user-assigned-identity:0.6.0' = {
  name: 'worker-identity'
  params: {
    name: workerIdentityName
    location: location
    tags: tags
  }
}

// Key Vault（外部 SaaS の秘密情報）。ソフト削除は AVM の既定のまま。
// パージ保護は無効にする。有効にすると後から無効にできず、azd down のあと保存期間が過ぎるまで同じ環境名で作り直せない。
// 本番で使うときは true にする（docs/design.md 13章）。
module keyVault 'br/public:avm/res/key-vault/vault:0.15.0' = {
  name: 'key-vault'
  params: {
    name: keyVaultName
    location: location
    tags: tags
    sku: 'standard'
    enableRbacAuthorization: true
    enablePurgeProtection: false
    // 仮想マシンやディスク暗号化からの参照は使わない。
    enableVaultForDeployment: false
    enableVaultForTemplateDeployment: false
    enableVaultForDiskEncryption: false
    // M0 はネットワーク分離をしない。Entra ID の認証と RBAC で守る。
    publicNetworkAccess: 'Enabled'
    roleAssignments: assignRole(dataPlanePrincipals, 'Key Vault Secrets User')
  }
}

// Storage（4.5 の memory）。共有キーは無効。
module storage 'br/public:avm/res/storage/storage-account:0.33.4' = {
  name: 'storage'
  params: {
    name: storageAccountName
    location: location
    tags: tags
    kind: 'StorageV2'
    skuName: 'Standard_LRS'
    allowSharedKeyAccess: false
    defaultToOAuthAuthentication: true
    // 二重暗号化は使わない（AVM の既定は有効）。
    requireInfrastructureEncryption: false
    // AVM は networkAcls を省くと既定で Deny にする。M0 は Entra ID の認証だけで守るので Allow にする。
    publicNetworkAccess: 'Enabled'
    networkAcls: {
      defaultAction: 'Allow'
      bypass: 'AzureServices'
    }
    // 削除の保持期間は AVM の既定と同じ。memory は後から調べ直せない情報なので消し戻せるようにする。
    blobServices: {
      containerDeleteRetentionPolicyEnabled: true
      containerDeleteRetentionPolicyDays: 7
      deleteRetentionPolicyEnabled: true
      deleteRetentionPolicyDays: 6
      containers: [
        {
          name: memoryContainerName
        }
      ]
    }
    roleAssignments: assignRole(dataPlanePrincipals, 'Storage Blob Data Contributor')
  }
}

// Cosmos DB（NoSQL、serverless）。データベースだけ作る。
// コンテナーは、そのデータの形を決めるマイルストーンで、パーティションキーと一緒に作る。
module cosmos 'br/public:avm/res/document-db/database-account:0.21.2' = {
  name: 'cosmos'
  params: {
    name: cosmosAccountName
    location: location
    tags: tags
    capacityMode: 'Serverless'
    // serverless は1リージョンだけ。ゾーン冗長と自動フェイルオーバーは使わない。
    zoneRedundant: false
    enableAutomaticFailover: false
    // AVM の既定は継続バックアップ。serverless との組み合わせを Learn で確かめられなかったので、
    // どの構成でも使える定期バックアップにしておく（後から継続に移行できる）。
    backupPolicyType: 'Periodic'
    disableLocalAuthentication: true
    // AVM は networkRestrictions を省くと公開を無効にする。M0 は Entra ID の認証だけで守る。
    networkRestrictions: {
      publicNetworkAccess: 'Enabled'
      ipRules: []
      virtualNetworkRules: []
    }
    sqlDatabases: [
      {
        name: cosmosDatabaseName
      }
    ]
    // Cosmos DB のデータプレーンのロールは ARM の RBAC ではなく、アカウント内の SQL ロール。
    sqlRoleAssignments: map(dataPlanePrincipals, p => {
      roleDefinitionId: 'Cosmos DB Built-in Data Contributor'
      principalId: p.principalId
    })
  }
}

// Service Bus（Standard）。inbox と events のキュー（4.1 / 4.3 で決めた設定）。
module serviceBus 'br/public:avm/res/service-bus/namespace:0.17.2' = {
  name: 'service-bus'
  params: {
    name: serviceBusNamespaceName
    location: location
    tags: tags
    skuObject: {
      name: 'Standard'
    }
    // ゾーン冗長は Premium だけ。
    zoneRedundant: false
    disableLocalAuth: true
    publicNetworkAccess: 'Enabled'
    queues: [
      {
        // session = プロジェクト ID。同じプロジェクトの run が同時に1つしか走らないようにする。
        name: 'inbox'
        requiresSession: true
      }
      {
        // source と id から決めたメッセージ ID で重複検出する。窓は 10 分（既定と同じ値を明示）。
        name: 'events'
        requiresDuplicateDetection: true
        duplicateDetectionHistoryTimeWindow: 'PT10M'
      }
    ]
    roleAssignments: assignRole(dataPlanePrincipals, 'Azure Service Bus Data Owner')
  }
}

// Container Apps の環境と Container Registry（D7: worker 等を載せる先）
module containerRegistry 'br/public:avm/res/container-registry/registry:0.13.3' = {
  name: 'container-registry'
  params: {
    name: containerRegistryName
    location: location
    tags: tags
    // Basic で足りる。ゾーン冗長やネットワークルールは Premium の機能。
    acrSku: 'Basic'
    acrAdminUserEnabled: false
    publicNetworkAccess: 'Enabled'
    networkRuleSetDefaultAction: 'Allow'
    // イメージを引くのは worker の ID だけ。
    roleAssignments: assignRole([workerPrincipal], 'AcrPull')
  }
}

module containerAppsEnvironment 'br/public:avm/res/app/managed-environment:0.17.1' = {
  name: 'container-apps-environment'
  params: {
    name: '${abbrs.containerAppsEnvironment}${resourceToken}'
    location: location
    tags: tags
    // M0 は仮想ネットワークを使わないので、公開とゾーン非冗長にする。
    publicNetworkAccess: 'Enabled'
    zoneRedundant: false
    workloadProfiles: [
      {
        name: 'Consumption'
        workloadProfileType: 'Consumption'
      }
    ]
    // 送信先は Azure Monitor（診断設定）。従来の log-analytics は HTTP Data Collector API と
    // ワークスペースの共有キーを使い、API のサポートは 2026-09-14 に終わった（docs/design.md 13章）。
    appLogsConfiguration: {
      destination: 'azure-monitor'
    }
    diagnosticSettings: [
      {
        workspaceResourceId: logAnalytics.outputs.resourceId
      }
    ]
  }
}

// Foundry（AIServices アカウント + プロジェクト）とモデルのデプロイ（D3 / D9）
module foundry 'br/public:avm/res/cognitive-services/account:0.19.3' = {
  name: 'foundry'
  params: {
    name: foundryAccountName
    location: location
    tags: tags
    kind: 'AIServices'
    sku: 'S0'
    // プロジェクトを作るために必要。トークン認証には独自サブドメインが要る。
    allowProjectManagement: true
    customSubDomainName: foundryAccountName
    managedIdentities: {
      systemAssigned: true
    }
    // キー認証を無効にする。
    disableLocalAuth: true
    publicNetworkAccess: 'Enabled'
    // AVM の既定は送信を制限する。M0 は制限しない。
    restrictOutboundNetworkAccess: false
    deployments: [
      {
        name: modelName
        model: {
          format: 'OpenAI'
          name: modelName
          version: modelVersion
        }
        sku: {
          name: modelSkuName
          capacity: modelCapacity
        }
      }
    ]
    // Foundry User は開発者（azd を実行した人）だけ。worker は呼ぶだけなので、
    // プロジェクトのスコープの Foundry Agent Consumer を付ける（下の workerAgentConsumer）。
    roleAssignments: assignRole(developerPrincipals, foundryUserRoleId)
  }
}

// AVM のアカウントモジュールにプロジェクトがないので、素の resource で書く。
// プロジェクトの作成は、モデルのデプロイと同時に走らせると競合しうるので、モジュールの完了を待つ。
resource foundryAccount 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: foundryAccountName
}

resource foundryProject 'Microsoft.CognitiveServices/accounts/projects@2025-06-01' = {
  name: foundryProjectName
  parent: foundryAccount
  location: location
  tags: tags
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    displayName: foundryProjectName
    description: 'プロアクティブエージェントのプロジェクト'
  }
  dependsOn: [foundry]
}

// worker は hosted agent を呼ぶだけなので、Foundry Agent Consumer をプロジェクトのスコープで付ける。
// エージェント単位のスコープは、エージェントが Bicep の管理外（データプレーンで作る）なので使えない。
resource workerAgentConsumer 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(foundryProject.id, workerIdentityName, foundryAgentConsumerRoleId)
  scope: foundryProject
  properties: {
    roleDefinitionId: subscriptionResourceId(
      'Microsoft.Authorization/roleDefinitions',
      foundryAgentConsumerRoleId
    )
    principalId: workerIdentity.outputs.principalId
    principalType: 'ServicePrincipal'
  }
}

// worker（D7）。Service Bus の inbox の長さで 0 から増える。インバウンドの通信は受けない。
// イメージは azd deploy が入れ替える（azure.yaml の services.worker。azd-service-name のタグで対応づける）。
module workerApp 'br/public:avm/res/app/container-app:0.23.1' = {
  name: 'worker-app'
  params: {
    name: workerAppName
    location: location
    tags: union(tags, { 'azd-service-name': 'worker' })
    environmentResourceId: containerAppsEnvironment.outputs.resourceId
    workloadProfileName: 'Consumption'
    disableIngress: true
    activeRevisionsMode: 'Single'
    managedIdentities: {
      userAssignedResourceIds: [workerIdentity.outputs.resourceId]
    }
    // ACR からのイメージの取得は worker の Managed Identity（AcrPull）。パスワードは使わない。
    registries: [
      {
        server: containerRegistry.outputs.loginServer
        identity: workerIdentity.outputs.resourceId
      }
    ]
    containers: [
      {
        name: 'worker'
        image: workerImage
        resources: {
          cpu: json('0.25')
          memory: '0.5Gi'
        }
        env: [
          // DefaultAzureCredential が worker の Managed Identity を選ぶのに使う。
          { name: 'AZURE_CLIENT_ID', value: workerIdentity.outputs.clientId }
          { name: 'AZURE_SERVICEBUS_ENDPOINT', value: serviceBus.outputs.serviceBusEndpoint }
          { name: 'AZURE_STORAGE_BLOB_ENDPOINT', value: storage.outputs.primaryBlobEndpoint }
          { name: 'AZURE_MEMORY_CONTAINER_NAME', value: memoryContainerName }
          {
            name: 'AZURE_FOUNDRY_PROJECT_ENDPOINT'
            value: 'https://${foundryAccountName}.services.ai.azure.com/api/projects/${foundryProjectName}'
          }
        ]
      }
    ]
    scaleSettings: {
      // 眠っている間は課金されない。inbox にメッセージがあると 1 つ起き、プロジェクト（session）が
      // 増えると最大 3 つまで増える。
      minReplicas: 0
      maxReplicas: 3
      pollingInterval: 15
      rules: [
        {
          name: 'inbox-messages'
          custom: {
            type: 'azure-servicebus'
            metadata: {
              queueName: 'inbox'
              namespace: serviceBusNamespaceName
              messageCount: '1'
            }
            // KEDA が worker の Managed Identity でキューの長さを読む（Data Owner を付けてある）。
            identity: workerIdentity.outputs.resourceId
          }
        }
      ]
    }
  }
  dependsOn: [workerAgentConsumer]
}

// 出力。エンドポイント、名前、Managed Identity の clientId だけ。
output workerIdentityName string = workerIdentity.outputs.name
output workerIdentityClientId string = workerIdentity.outputs.clientId
output logAnalyticsWorkspaceName string = logAnalytics.outputs.name
output applicationInsightsName string = applicationInsights.outputs.name
output keyVaultName string = keyVault.outputs.name
output keyVaultEndpoint string = keyVault.outputs.uri
output storageAccountName string = storage.outputs.name
output storageBlobEndpoint string = storage.outputs.primaryBlobEndpoint
output memoryContainerName string = memoryContainerName
output cosmosAccountName string = cosmos.outputs.name
output cosmosEndpoint string = cosmos.outputs.endpoint
output cosmosDatabaseName string = cosmosDatabaseName
output serviceBusNamespaceName string = serviceBus.outputs.name
output serviceBusEndpoint string = serviceBus.outputs.serviceBusEndpoint
output containerRegistryName string = containerRegistry.outputs.name
output containerRegistryEndpoint string = containerRegistry.outputs.loginServer
output containerAppsEnvironmentName string = containerAppsEnvironment.outputs.name
output workerAppName string = workerApp.outputs.name
output foundryAccountName string = foundry.outputs.name
output foundryEndpoint string = foundry.outputs.endpoint
output foundryProjectName string = foundryProject.name
output foundryProjectEndpoint string = 'https://${foundryAccountName}.services.ai.azure.com/api/projects/${foundryProjectName}'
output foundryModelDeploymentName string = modelName
