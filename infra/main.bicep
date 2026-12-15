// azd のエントリポイント。サブスクリプションスコープでリソースグループを作り、
// 実際のリソースは resources.bicep（リソースグループスコープ）に任せる。
targetScope = 'subscription'

@minLength(1)
@maxLength(40)
@description('azd の環境名。リソースグループ名と、リソース名の一意なトークンのもとになる。')
param environmentName string

@description('デプロイ先のリージョン。Foundry のモデルが Japan East の Global Standard にあるので、既定は japaneast。')
param location string = 'japaneast'

@description('azd を実行した人のオブジェクト ID。ローカル開発用に、データプレーンのロールを付ける。空なら付けない。')
param principalId string = ''

@description('principalId の種類。サービスプリンシパルで azd を動かすときは ServicePrincipal にする。')
@allowed(['User', 'ServicePrincipal'])
param principalType string = 'User'

@description('モデルのデプロイの種類。データの所在に要件があるときは DataZoneStandard に切り替える（design.md D3）。')
@allowed(['GlobalStandard', 'DataZoneStandard'])
param modelSkuName string = 'GlobalStandard'

@description('モデルのデプロイの容量。1 が毎分 1,000 トークンと 1 リクエスト。10 では、GitHub を読む往復の多い run が 1 分で上限を超える。300 の根拠は design.md 20.19。')
param modelCapacity int = 300

@description('worker のイメージ。初回の provision は、azd deploy がイメージを押すまでの仮のイメージを使う。azd deploy のあとは azd が SERVICE_WORKER_IMAGE_NAME に入れるので、再度 provision してもイメージは戻らない。')
param workerImage string = 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'

@description('ingest のイメージ。worker と同じ扱い（azd deploy のあとは SERVICE_INGEST_IMAGE_NAME に入る）。')
param ingestImage string = 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'

@description('triage のイメージ。worker と同じ扱い（SERVICE_TRIAGE_IMAGE_NAME）。')
param triageImage string = 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'

@description('dispatcher のイメージ。worker と同じ扱い（SERVICE_DISPATCHER_IMAGE_NAME）。')
param dispatcherImage string = 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'

@description('chat のイメージ。worker と同じ扱い（SERVICE_CHAT_IMAGE_NAME）。')
param chatImage string = 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'

@description('sim（模擬の職場の job）のイメージ。worker と同じ扱い（SERVICE_SIM_IMAGE_NAME）。同じ Dockerfile のイメージで、job の定義が起動コマンドを上書きする。')
param simImage string = 'mcr.microsoft.com/azuredocs/containerapps-helloworld:latest'

@minLength(36)
@maxLength(36)
@description('チャットアプリのサインインに使うアプリ登録の client ID。scripts/setup_chat_auth.py が作って azd env（AZURE_CHAT_CLIENT_ID）に入れる。空では通らない（認証なしで公開しないため）。')
param chatClientId string

@maxLength(36)
@description('ingest の /workplace を Easy Auth（Entra、認証なしも通す）で守るアプリ登録の client ID。空なら ingest に Easy Auth も SIM_WRITER_PRINCIPAL_ID も付けない（/workplace はどの要求も 403）。チャットの登録の使い回しを勧める（AZURE_CHAT_CLIENT_ID と同じ値）。設計書 21.16 の 1 と 21.17。')
param ingestAuthClientId string = ''

@description('ペルソナ用モデル（模擬の job が文面と判定に使う。エージェントの gpt-6-luna とは別のデプロイ）の名前。デプロイ名も同じ名前にする。Japan East の Global Standard にあることを Learn で確かめた（2026-12-15）。')
param simPersonaModelName string = 'gpt-6.2-sol'

@description('ペルソナ用モデルのバージョン。')
param simPersonaModelVersion string = '2026-11-17'

@description('ペルソナ用モデルのデプロイの容量（1 が毎分 1,000 トークン）。種類は modelSkuName と同じ。21.12 の見積もりは 1 日 100 万トークン強で、バーストで 429 にならない余裕だけ取る。')
param simPersonaModelCapacity int = 50

// 同じサブスクリプションで別のテンプレートが同じ環境名を使っても衝突しないよう、
// リソースグループ名とトークンにこのリポジトリの名前を入れる。
// 衝突すると、azd は既存のリソースグループのリソースを上書きする。
var projectName = 'proagent'
var resourceGroupName = 'rg-${projectName}-${environmentName}'
var resourceToken = toLower(uniqueString(subscription().id, projectName, environmentName, location))

// azd は azd-env-name タグでリソースグループを見つける。
var tags = {
  'azd-env-name': environmentName
}

module resourceGroupModule 'br/public:avm/res/resources/resource-group:0.4.4' = {
  name: 'resource-group'
  params: {
    name: resourceGroupName
    location: location
    tags: tags
  }
}

module resources 'resources.bicep' = {
  name: 'resources'
  scope: resourceGroup(resourceGroupName)
  dependsOn: [resourceGroupModule]
  params: {
    location: location
    tags: tags
    resourceToken: resourceToken
    principalId: principalId
    principalType: principalType
    modelSkuName: modelSkuName
    modelCapacity: modelCapacity
    workerImage: workerImage
    ingestImage: ingestImage
    triageImage: triageImage
    dispatcherImage: dispatcherImage
    chatImage: chatImage
    chatClientId: chatClientId
    simImage: simImage
    ingestAuthClientId: ingestAuthClientId
    simPersonaModelName: simPersonaModelName
    simPersonaModelVersion: simPersonaModelVersion
    simPersonaModelCapacity: simPersonaModelCapacity
  }
}

// 出力はエンドポイント、名前、Managed Identity の clientId だけにする。キーと接続文字列は出さない。
// azd は出力を環境変数（.azure/<env>/.env）に保存する。
output AZURE_LOCATION string = location
output AZURE_TENANT_ID string = tenant().tenantId
output AZURE_RESOURCE_GROUP string = resourceGroupName
output AZURE_WORKER_IDENTITY_NAME string = resources.outputs.workerIdentityName
output AZURE_WORKER_IDENTITY_CLIENT_ID string = resources.outputs.workerIdentityClientId
output AZURE_LOG_ANALYTICS_WORKSPACE_NAME string = resources.outputs.logAnalyticsWorkspaceName
output AZURE_APPLICATION_INSIGHTS_NAME string = resources.outputs.applicationInsightsName
output AZURE_KEY_VAULT_NAME string = resources.outputs.keyVaultName
output AZURE_KEY_VAULT_ENDPOINT string = resources.outputs.keyVaultEndpoint
output AZURE_APPS_KEY_VAULT_NAME string = resources.outputs.appsKeyVaultName
output AZURE_APPS_KEY_VAULT_ENDPOINT string = resources.outputs.appsKeyVaultEndpoint
output AZURE_STORAGE_ACCOUNT_NAME string = resources.outputs.storageAccountName
output AZURE_STORAGE_BLOB_ENDPOINT string = resources.outputs.storageBlobEndpoint
output AZURE_MEMORY_CONTAINER_NAME string = resources.outputs.memoryContainerName
output AZURE_COSMOS_ACCOUNT_NAME string = resources.outputs.cosmosAccountName
output AZURE_COSMOS_ENDPOINT string = resources.outputs.cosmosEndpoint
output AZURE_COSMOS_DATABASE_NAME string = resources.outputs.cosmosDatabaseName
output AZURE_SERVICEBUS_NAMESPACE string = resources.outputs.serviceBusNamespaceName
output AZURE_SERVICEBUS_ENDPOINT string = resources.outputs.serviceBusEndpoint
output AZURE_CONTAINER_REGISTRY_NAME string = resources.outputs.containerRegistryName
output AZURE_CONTAINER_REGISTRY_ENDPOINT string = resources.outputs.containerRegistryEndpoint
output AZURE_CONTAINER_APPS_ENVIRONMENT_NAME string = resources.outputs.containerAppsEnvironmentName
output AZURE_WORKER_APP_NAME string = resources.outputs.workerAppName
output AZURE_INGEST_IDENTITY_NAME string = resources.outputs.ingestIdentityName
output AZURE_TRIAGE_IDENTITY_NAME string = resources.outputs.triageIdentityName
output AZURE_INGEST_APP_NAME string = resources.outputs.ingestAppName
output AZURE_INGEST_URL string = resources.outputs.ingestUrl
output AZURE_TRIAGE_APP_NAME string = resources.outputs.triageAppName
output AZURE_DISPATCHER_IDENTITY_NAME string = resources.outputs.dispatcherIdentityName
output AZURE_DISPATCHER_APP_NAME string = resources.outputs.dispatcherAppName
output AZURE_CHAT_IDENTITY_NAME string = resources.outputs.chatIdentityName
output AZURE_CHAT_APP_NAME string = resources.outputs.chatAppName
output AZURE_CHAT_URL string = resources.outputs.chatUrl
output AZURE_FOUNDRY_OPENAI_ENDPOINT string = resources.outputs.foundryOpenAiEndpoint
output AZURE_FOUNDRY_ACCOUNT_NAME string = resources.outputs.foundryAccountName
output AZURE_FOUNDRY_ENDPOINT string = resources.outputs.foundryEndpoint
output AZURE_FOUNDRY_PROJECT_NAME string = resources.outputs.foundryProjectName
output AZURE_FOUNDRY_PROJECT_ENDPOINT string = resources.outputs.foundryProjectEndpoint
output AZURE_FOUNDRY_MODEL_DEPLOYMENT_NAME string = resources.outputs.foundryModelDeploymentName

// 模擬の職場（M8 単位 1。設計書 21.16 から 21.18）。SIM_ で始まる名前は sim/settings.py が読む名前で、
// azd env に入るので、手元の `python -m proactive_agent.sim seed` が load_azd_env でそのまま動く。
output AZURE_SIM_IDENTITY_NAME string = resources.outputs.simIdentityName
output AZURE_SIM_IDENTITY_CLIENT_ID string = resources.outputs.simIdentityClientId
output AZURE_SIM_IDENTITY_PRINCIPAL_ID string = resources.outputs.simIdentityPrincipalId
output AZURE_SIM_JOB_NAME string = resources.outputs.simJobName
output AZURE_SIM_COSMOS_ACCOUNT_NAME string = resources.outputs.simCosmosAccountName
output SIM_COSMOS_ENDPOINT string = resources.outputs.simCosmosEndpoint
output SIM_COSMOS_DATABASE string = resources.outputs.simCosmosDatabaseName
output SIM_INGEST_URL string = resources.outputs.simIngestUrl
output SIM_INGEST_AUDIENCE string = resources.outputs.simIngestAudience
output SIM_CHAT_URL string = resources.outputs.simChatUrl
output SIM_CHAT_AUDIENCE string = resources.outputs.simChatAudience
output SIM_PERSONA_DEPLOYMENT string = resources.outputs.simPersonaDeploymentName
