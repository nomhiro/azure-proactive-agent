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
param ingestImage string
param triageImage string
param dispatcherImage string
param chatImage string
@minLength(36)
@maxLength(36)
@description('チャットアプリのサインインに使う Entra のアプリ登録の client ID（scripts/setup_chat_auth.py が作り、azd env の AZURE_CHAT_CLIENT_ID に入れる）。空だと認証なしで公開してしまうので、空のままではデプロイを通さない。')
param chatClientId string
param simImage string
@description('ingest の /workplace の Easy Auth に使うアプリ登録の client ID。空なら Easy Auth も SIM_WRITER_PRINCIPAL_ID も付けない。')
param ingestAuthClientId string = ''
param simPersonaModelName string
param simPersonaModelVersion string
param simPersonaModelCapacity int

// 命名: 略称 + リソーストークン。
var abbrs = {
  logAnalytics: 'log-'
  applicationInsights: 'appi-'
  managedIdentity: 'id-'
  keyVault: 'kv-'
  keyVaultApps: 'kva-'
  storageAccount: 'st'
  cosmosAccount: 'cosmos-'
  serviceBus: 'sb-'
  containerRegistry: 'cr'
  containerAppsEnvironment: 'cae-'
  containerApp: 'ca-worker-'
  ingestApp: 'ca-ingest-'
  triageApp: 'ca-triage-'
  dispatcherApp: 'ca-dispatcher-'
  chatApp: 'ca-chat-'
  simJob: 'caj-sim-'
  cosmosSimAccount: 'cosmos-sim-'
  foundryAccount: 'aif-'
  foundryProject: 'proj-'
}

var workerIdentityName = '${abbrs.managedIdentity}${resourceToken}'
var ingestIdentityName = '${abbrs.managedIdentity}ingest-${resourceToken}'
var triageIdentityName = '${abbrs.managedIdentity}triage-${resourceToken}'
var dispatcherIdentityName = '${abbrs.managedIdentity}dispatcher-${resourceToken}'
var chatIdentityName = '${abbrs.managedIdentity}chat-${resourceToken}'
var simIdentityName = '${abbrs.managedIdentity}sim-${resourceToken}'
var keyVaultName = '${abbrs.keyVault}${resourceToken}'
var appsKeyVaultName = '${abbrs.keyVaultApps}${resourceToken}'
var storageAccountName = '${abbrs.storageAccount}${resourceToken}'
var cosmosAccountName = '${abbrs.cosmosAccount}${resourceToken}'
var simCosmosAccountName = '${abbrs.cosmosSimAccount}${resourceToken}'
var serviceBusNamespaceName = '${abbrs.serviceBus}${resourceToken}'
var containerRegistryName = '${abbrs.containerRegistry}${resourceToken}'
var foundryAccountName = '${abbrs.foundryAccount}${resourceToken}'
var foundryProjectName = '${abbrs.foundryProject}${resourceToken}'
var workerAppName = '${abbrs.containerApp}${resourceToken}'
var ingestAppName = '${abbrs.ingestApp}${resourceToken}'
var triageAppName = '${abbrs.triageApp}${resourceToken}'
var dispatcherAppName = '${abbrs.dispatcherApp}${resourceToken}'
var chatAppName = '${abbrs.chatApp}${resourceToken}'
var simJobName = '${abbrs.simJob}${resourceToken}'

// 固定の名前。後のマイルストーンのコードがこの名前を前提にする。
var memoryContainerName = 'memory'
var cosmosDatabaseName = 'agent'
var modelName = 'gpt-6-luna'
// gpt-6-luna の Global Standard、Japan East の提供バージョン（docs/design.md 13章）。
var modelVersion = '2026-09-22'

// M8 の模擬の職場（設計書 21.11、21.16、21.18）。
// 模擬のアカウントのデータベースとコンテナー。パーティションキーは /run_id（sim/cosmos.py の WORLD、HIDDEN、LOG）。
var simCosmosDatabaseName = 'sim'
// ペルソナ用のデプロイ名はモデル名と同じにする（エージェントの modelName と同じ流儀）。
var simPersonaDeploymentName = simPersonaModelName
var simQueueName = 'sim'
// job が /workplace と /sim を呼ぶときのトークンの宛先。ingest はチャットの登録を使い回す想定（ingestAuthClientId が空なら
// ingest は /workplace を受けないので、宛先はチャットのものにしておく。job は 403 で止まる）。
var simChatAudience = 'api://${chatClientId}'
var simIngestAudience = empty(ingestAuthClientId) ? simChatAudience : 'api://${ingestAuthClientId}'

// ロールの割り当て先。worker の Managed Identity と、azd を実行した人（ローカル開発用）。
var workerPrincipal = {
  principalId: workerIdentity.outputs.principalId
  principalType: 'ServicePrincipal'
}
// M2。Ingest（署名を検証して events に入れる）と Triage（events を読んで inbox に入れる）は別の ID にする。
// どちらも、自分の仕事に要る権限だけを、リソースのスコープで受ける。
var ingestPrincipal = {
  principalId: ingestIdentity.outputs.principalId
  principalType: 'ServicePrincipal'
}
var triagePrincipal = {
  principalId: triageIdentity.outputs.principalId
  principalType: 'ServicePrincipal'
}
// M4。Dispatcher（outbox を読んで配信する）も別の ID にする。
var dispatcherPrincipal = {
  principalId: dispatcherIdentity.outputs.principalId
  principalType: 'ServicePrincipal'
}
// M4（単位 b）。チャットアプリ（メンバーの書き込みを chat に書き、inbox に送る）も別の ID にする。
var chatPrincipal = {
  principalId: chatIdentity.outputs.principalId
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
// M8（単位 1）。模擬の職場の job の ID。模擬のアカウントを読み書きできるのは、この ID と開発者だけ（21.11）。
// worker、Triage、Dispatcher、チャット、ingest、hosted agent の ID には、模擬のアカウントのロールを与えない。
var simPrincipal = {
  principalId: simIdentity.outputs.principalId
  principalType: 'ServicePrincipal'
}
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
// Cognitive Services OpenAI User。推論の呼び出し（chat/completions）だけを許す。Foundry User だとエージェント側の
// 操作まで含むので、模擬の job には付けない。az role definition list --name で確かめた GUID。
var cognitiveServicesOpenAiUserRoleId = '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd'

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

// Ingest と Triage の ID（M2）。
module ingestIdentity 'br/public:avm/res/managed-identity/user-assigned-identity:0.6.0' = {
  name: 'ingest-identity'
  params: {
    name: ingestIdentityName
    location: location
    tags: tags
  }
}

module triageIdentity 'br/public:avm/res/managed-identity/user-assigned-identity:0.6.0' = {
  name: 'triage-identity'
  params: {
    name: triageIdentityName
    location: location
    tags: tags
  }
}

// Dispatcher の ID（M4）。
module dispatcherIdentity 'br/public:avm/res/managed-identity/user-assigned-identity:0.6.0' = {
  name: 'dispatcher-identity'
  params: {
    name: dispatcherIdentityName
    location: location
    tags: tags
  }
}

// チャットアプリの ID（M4）。
module chatIdentity 'br/public:avm/res/managed-identity/user-assigned-identity:0.6.0' = {
  name: 'chat-identity'
  params: {
    name: chatIdentityName
    location: location
    tags: tags
  }
}

// 模擬の職場の job の ID（M8）。
module simIdentity 'br/public:avm/res/managed-identity/user-assigned-identity:0.6.0' = {
  name: 'sim-identity'
  params: {
    name: simIdentityName
    location: location
    tags: tags
  }
}

// Key Vault は2つに分ける（docs/design.md 13章、20章）。Microsoft Learn は「アプリごと、環境ごとに1つの vault を
// 作り、vault のスコープでロールを付ける」ことを勧め、secret 単位のロール割り当ては勧めていない。
// 1つ目の vault（kv-）は Ingest の webhook の署名の鍵だけを置く。読めるのは Ingest（Secrets User）と、
// 書く人（azd を実行した人。Secrets Officer）。worker とほかのアプリには付けない。
// ソフト削除は AVM の既定のまま。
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
    // Ingest は webhook の署名の鍵を読む。鍵を書く（scripts/set_webhook_secret.py、github_app.py convert）のは
    // azd を実行した人。M7 より前は worker にも vault 全体の Secrets User を付けていたが、worker は
    // この vault を読まないので外した。
    roleAssignments: concat(
      assignRole([ingestPrincipal], 'Key Vault Secrets User'),
      assignRole(developerPrincipals, 'Key Vault Secrets Officer')
    )
  }
}

// 2つ目の vault（kva-、M7）。GitHub App の秘密鍵（github-read-app-key、github-write-app-key）だけを置く。
// 読めるのは worker（Secrets User）と、書く人（Secrets Officer）だけ。Ingest、Triage、Dispatcher、チャットの ID には
// 付けない。公開のチャットアプリや webhook の入口が乗っ取られても、App の鍵には届かない。
module appsKeyVault 'br/public:avm/res/key-vault/vault:0.15.0' = {
  name: 'key-vault-apps'
  params: {
    name: appsKeyVaultName
    location: location
    tags: tags
    sku: 'standard'
    enableRbacAuthorization: true
    enablePurgeProtection: false
    enableVaultForDeployment: false
    enableVaultForTemplateDeployment: false
    enableVaultForDiskEncryption: false
    publicNetworkAccess: 'Enabled'
    roleAssignments: concat(
      assignRole([workerPrincipal], 'Key Vault Secrets User'),
      assignRole(developerPrincipals, 'Key Vault Secrets Officer')
    )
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
          // Triage は memory を読むだけで、書かない（設計書 4.2）。コンテナーのスコープの Reader だけを付ける。
          roleAssignments: assignRole([triagePrincipal], 'Storage Blob Data Reader')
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
        // serverless なので throughput は指定しない。パーティションキーは docs/design.md 15章。
        containers: [
          {
            // Triage の判断ログ。1つのイベントの判断（重複で捨てたものを含む）を同じパーティションに置く。
            name: 'decisions'
            paths: ['/event_key']
          }
          {
            // record の保留イベント。worker の brief が読んで既読にする（M3）。
            name: 'pending'
            paths: ['/project_id']
          }
          {
            // worker の run の記録。
            name: 'runs'
            paths: ['/project_id']
          }
          {
            // Timers（M3）。フォローアップと schedule。起きる回の正本はここで、Service Bus の予約は時計。
            name: 'timers'
            paths: ['/project_id']
          }
          {
            // Outbox（M4）。run の OutboxMessage と RunReceipt を、同じパーティション（プロジェクト）の
            // 1回の transactional batch で書く。配信の状態は dispatcher が書く。
            name: 'outbox'
            paths: ['/project_id']
          }
          {
            // チャットのスレッドとメッセージ（M4）。dispatcher のチャットアダプターと、チャットアプリが書く。
            name: 'chat'
            paths: ['/project_id']
          }
          {
            // プロジェクトのメンバーとロール（M5）。管理者が scripts/members.py で登録し、worker が承認の関所で読む。
            name: 'members'
            paths: ['/project_id']
          }
          {
            // 模擬の GitHub（M5）。承認した書き込みを、id = call_id の「なければ作る」で1回だけ記録する。
            // 本物の GitHub に書くのは M7。
            name: 'github_sim'
            paths: ['/repo']
          }
          {
            // プロジェクトのルールの版、有効な版の印（etag で更新）、変更案（M6）。scripts/rules.py が書き、Triage が読む。
            name: 'rulesets'
            paths: ['/project_id']
          }
          {
            // 担当のあるイベントの本文の控え（M6）。影の評価が過去の判断を再生するために読む。
            // 90 日（7,776,000 秒）で消える。TTL は最後に書いた時刻からの秒数（Learn: time-to-live）。
            name: 'event_archive'
            paths: ['/event_key']
            defaultTtl: 7776000
          }
          {
            // 模擬の職場の業務システムの記録の写し（M8、21.16 の 4）。Triage が、送り元 workplace のイベントを
            // 判断の前に upsert する。worker の読む道具が読む。読み書きはアカウントのスコープのロール（下）で足りる。
            // /workplace は職場の ID（例 k2-door）。workplace.py の WORKPLACE がコンテナー名。
            name: 'workplace'
            paths: ['/workplace']
          }
        ]
      }
    ]
    // Cosmos DB のデータプレーンのロールは ARM の RBAC ではなく、アカウント内の SQL ロール。
    // Triage には decisions と pending への書き込みが、Dispatcher には outbox と chat への書き込みが、
    // チャットアプリには chat の読み書きが要る。コンテナーのスコープに狭めると SDK の
    // メタデータの読み出しが通らないおそれがあるので、アカウントのスコープにした（15章）。
    sqlRoleAssignments: map(concat(dataPlanePrincipals, [triagePrincipal, dispatcherPrincipal, chatPrincipal]), p => {
      roleDefinitionId: 'Cosmos DB Built-in Data Contributor'
      principalId: p.principalId
    })
  }
}

// 模擬のアカウント（M8、21.11）。隠しラベル、ペルソナの隠れた知識、エンジンのログを置く。
// 主のアカウントとは別にして、エージェント側の ID（worker、Triage、Dispatcher、チャット、hosted agent）には
// データのロールを与えない。そうすれば、エージェント側の ID から読むと 403 になる（21.13 の (6)）。
// 主のアカウントと同じ作り（serverless、キー認証なし）。ロールはアカウントのスコープ（主のアカウントと同じ理由）。
module cosmosSim 'br/public:avm/res/document-db/database-account:0.21.2' = {
  name: 'cosmos-sim'
  params: {
    name: simCosmosAccountName
    location: location
    tags: tags
    capacityMode: 'Serverless'
    zoneRedundant: false
    enableAutomaticFailover: false
    backupPolicyType: 'Periodic'
    disableLocalAuthentication: true
    networkRestrictions: {
      publicNetworkAccess: 'Enabled'
      ipRules: []
      virtualNetworkRules: []
    }
    sqlDatabases: [
      {
        name: simCosmosDatabaseName
        containers: [
          {
            // 出来事の予定（WorldEvent）とペルソナの状態
            name: 'world'
            paths: ['/run_id']
          }
          {
            // 隠しラベルと、ペルソナの隠れた知識
            name: 'hidden'
            paths: ['/run_id']
          }
          {
            // エンジンのログ（何をいつ出し、ペルソナが何を返したか。「済んだ」の印も兼ねる）
            name: 'log'
            paths: ['/run_id']
          }
        ]
      }
    ]
    // 模擬の job の ID と、開発者（azd を実行した人。手元の seed と確認用）だけ。
    sqlRoleAssignments: map(concat([simPrincipal], developerPrincipals), p => {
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
        // Dispatcher への配信の依頼（M4）。session = プロジェクト ID で、1プロジェクトの配信は直列になる。
        // 重複検出は付けない。worker は再配信のたびに同じ依頼を送り直す（dispatcher が sent の行を飛ばす）。
        // 書くのは worker だけで、worker はこの namespace の Data Owner を持つので、送信のロールは足さない。
        //
        // Change Feed でなくキューにした理由。outbox の行を Change Feed で拾う案（Functions の Cosmos DB
        // トリガー）もあり、Container Apps 上の Functions は Cosmos DB（KEDA 接続）で 0 から起きると
        // Learn にある。それでもキューにしたのは、(1) worker と triage と同じ KEDA の型で動かせる、
        // (2) 再配信の回数と DLQ を Service Bus が持つ、(3) session で1プロジェクトの配信順を守れる、
        // (4) リースのコンテナーが要らない、ため。Change Feed が劣るという意味ではなく、選択（17章）。
        name: 'outbox'
        requiresSession: true
        lockDuration: 'PT1M'
        maxDeliveryCount: 10
        // Dispatcher は読むだけ。KEDA も同じ ID でキューの長さを読む。
        roleAssignments: assignRole([dispatcherPrincipal], 'Azure Service Bus Data Receiver')
      }
      {
        // session = プロジェクト ID。同じプロジェクトの run が同時に1つしか走らないようにする。
        name: 'inbox'
        requiresSession: true
        // Triage が決めた event_id（event_key とプロジェクトから決まる）を MessageId にして、二重の送信を弾く。
        // 重複検出は作成時にしか有効にできない（M2 で、空の inbox を消して作り直した）。
        // 窓は1時間。Triage の再配信はロックの期限切れで数分後に来うるので、その間を覆う。
        requiresDuplicateDetection: true
        duplicateDetectionHistoryTimeWindow: 'PT1H'
        // inbox に書くのは Triage（M2）とチャットアプリ（M4。member_message）。読むのは worker（Data Owner）。
        // チャットアプリの送信は、この inbox のキューのスコープだけに絞る。
        roleAssignments: concat(
          assignRole([triagePrincipal], 'Azure Service Bus Data Sender'),
          assignRole([chatPrincipal], 'Azure Service Bus Data Sender')
        )
      }
      {
        // source と id から決めたメッセージ ID で重複検出する。窓は 10 分（既定と同じ値を明示）。
        name: 'events'
        requiresDuplicateDetection: true
        duplicateDetectionHistoryTimeWindow: 'PT10M'
        // Ingest が送り、Triage が受ける。キューのスコープに絞る。
        // チャットアプリも送る（M8。chat_wake: mention のプロジェクトで、エージェントあてでない書き込みを、
        // 送り元 chat のイベントにして Triage に通す。21.16 の 3）。
        roleAssignments: concat(
          assignRole([ingestPrincipal], 'Azure Service Bus Data Sender'),
          assignRole([chatPrincipal], 'Azure Service Bus Data Sender'),
          assignRole([triagePrincipal], 'Azure Service Bus Data Receiver')
        )
      }
      {
        // 模擬の job を起こす予約（M8、21.5、21.18）。本文は run id だけで、隠れた内容は入らない。
        // job が scheduled message で次の時刻を予約し、起きたら受け取って、終わってから完了にする。
        // 重複検出（21.18）。MessageId は run id と時刻から決まる（sim/wakes.py）ので、同じ予約の繰り返し
        // （再配信、初めのデータの入れ直し）は 1 件になる。予約済みのメッセージも重複検出の対象
        // （https://learn.microsoft.com/azure/service-bus-messaging/duplicate-detection#how-it-works）。
        // 窓は 1 日（最大 7 日）。入れ直しが数時間あとでも、起こす鎖が 2 本にならない。
        // 注意: 同じ窓の中で、同じ時刻の予約を意図して出し直しても落ちる。配信失敗で dead-letter に入った予約を
        // 戻すときは、MessageId を変えるか、窓が過ぎるのを待つ。
        // 重複検出は作成時にしか有効にできない（inbox と同じ）。セッションは使わない（同時に 1 つだけ動かす。job の側で保証）。
        name: simQueueName
        requiresDuplicateDetection: true
        duplicateDetectionHistoryTimeWindow: 'P1D'
        // job は長く動く（モデルを何度も呼ぶ）。ロックは自動で延ばす（sim/wakes.py）が、落ちたときの再配信は 5 分後（最大）。
        lockDuration: 'PT5M'
        maxDeliveryCount: 10
        // job の ID だけ。送信（次の予約）と受信（起こされて 1 件受け取る）を、キューのスコープで付ける。
        // KEDA も同じ ID でキューの長さを読む。inbox と events には付けない。
        // worker は namespace の Data Owner を持つので、このキューも読み書きできる（本文は run id だけで、害はない）。
        roleAssignments: concat(
          assignRole([simPrincipal], 'Azure Service Bus Data Sender'),
          assignRole([simPrincipal], 'Azure Service Bus Data Receiver')
        )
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
    roleAssignments: assignRole(
      [workerPrincipal, ingestPrincipal, triagePrincipal, dispatcherPrincipal, chatPrincipal, simPrincipal],
      'AcrPull'
    )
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
      {
        // 模擬の job のペルソナの文面と判定（M8、21.9）。エージェントのデプロイとは別にして、
        // 模擬の呼び出しがエージェントの容量（modelCapacity）を食わないようにする。
        name: simPersonaDeploymentName
        model: {
          format: 'OpenAI'
          name: simPersonaModelName
          version: simPersonaModelVersion
        }
        sku: {
          name: modelSkuName
          capacity: simPersonaModelCapacity
        }
      }
    ]
    // Foundry User は開発者（azd を実行した人）だけ。worker は呼ぶだけなので、
    // プロジェクトのスコープの Foundry Agent Consumer を付ける（下の workerAgentConsumer）。
    // Triage は Decisions API を呼ぶので、Foundry User をアカウントのスコープで付ける（15章）。
    // 模擬の job（sim/llm.py）は <アカウント>.openai.azure.com の /openai/v1/chat/completions を呼ぶだけなので、
    // Cognitive Services OpenAI User にする。アカウントのスコープなので gpt-6-luna も呼べる（デプロイ単位には絞れない）。
    roleAssignments: concat(
      assignRole(developerPrincipals, foundryUserRoleId),
      assignRole([triagePrincipal], foundryUserRoleId),
      assignRole([simPrincipal], cognitiveServicesOpenAiUserRoleId)
    )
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
          // run の記録（runs）と Timers（timers）、brief が読む保留イベント（pending）
          { name: 'AZURE_COSMOS_ENDPOINT', value: cosmos.outputs.endpoint }
          { name: 'AZURE_COSMOS_DATABASE_NAME', value: cosmosDatabaseName }
          // GitHub App の秘密鍵の vault（M7）。worker だけが読める
          { name: 'AZURE_APPS_KEY_VAULT_ENDPOINT', value: appsKeyVault.outputs.uri }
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

// Ingest（M2）。GitHub の webhook を外部の HTTPS で受け、署名を検証して events に入れる。
// 3つのアプリは同じイメージで、PROACTIVE_ROLE で動かすものを選ぶ（src/proactive_agent/__main__.py）。
// 初回の provision は仮のイメージ（80 番で待ち受ける）を載せるので、そのときだけ targetPort を 80 にする。
// そうしないと、仮のイメージが 8080 に応答せず、リビジョンが起動できずに provision が失敗する。
var ingestOnPlaceholderImage = !contains(ingestImage, '.azurecr.io')
var ingestSimAuthEnabled = !empty(ingestAuthClientId)

module ingestApp 'br/public:avm/res/app/container-app:0.23.1' = {
  name: 'ingest-app'
  params: {
    name: ingestAppName
    location: location
    tags: union(tags, { 'azd-service-name': 'ingest' })
    environmentResourceId: containerAppsEnvironment.outputs.resourceId
    workloadProfileName: 'Consumption'
    activeRevisionsMode: 'Single'
    // GitHub が直接呼ぶので外部に公開する。守りは HMAC の署名（API Management は M2 では使わない。D8）。
    // /workplace（M8）は、ingestAuthClientId があるときだけ、Easy Auth の裏で模擬の job の ID と比べて受ける（ingestAuth）。
    ingressExternal: true
    ingressTargetPort: ingestOnPlaceholderImage ? 80 : 8080
    ingressTransport: 'http'
    ingressAllowInsecure: false
    managedIdentities: {
      userAssignedResourceIds: [ingestIdentity.outputs.resourceId]
    }
    registries: [
      {
        server: containerRegistry.outputs.loginServer
        identity: ingestIdentity.outputs.resourceId
      }
    ]
    containers: [
      {
        name: 'ingest'
        image: ingestImage
        resources: {
          cpu: json('0.25')
          memory: '0.5Gi'
        }
        env: concat(
          [
            { name: 'PROACTIVE_ROLE', value: 'ingest' }
            { name: 'PORT', value: '8080' }
            { name: 'AZURE_CLIENT_ID', value: ingestIdentity.outputs.clientId }
            { name: 'AZURE_SERVICEBUS_ENDPOINT', value: serviceBus.outputs.serviceBusEndpoint }
            { name: 'AZURE_KEY_VAULT_ENDPOINT', value: keyVault.outputs.uri }
          ],
          // 模擬の job の ID（設計書 21.16 の 1、21.17）。X-MS-CLIENT-PRINCIPAL-ID は Easy Auth の裏でしか信用できない
          // ので、Easy Auth を付ける（ingestAuthClientId が非空。下の ingestAuth）ときだけ渡す。
          // 空なら、ingest は /workplace をどの要求も 403 で断る（sim_auth.py）。
          ingestSimAuthEnabled
            ? [{ name: 'SIM_WRITER_PRINCIPAL_ID', value: simIdentity.outputs.principalId }]
            : []
        )
      }
    ]
    scaleSettings: {
      // 眠っている間は課金されない。最初のリクエストは起動を待つ（コールドスタート。15章で計測した）。
      minReplicas: 0
      maxReplicas: 2
      rules: [
        {
          name: 'http'
          http: {
            metadata: {
              concurrentRequests: '20'
            }
          }
        }
      ]
    }
  }
}

// Triage（M2）。events の長さで 0 から起き、判断して inbox か保留に届ける。インバウンドの通信は受けない。
module triageApp 'br/public:avm/res/app/container-app:0.23.1' = {
  name: 'triage-app'
  params: {
    name: triageAppName
    location: location
    tags: union(tags, { 'azd-service-name': 'triage' })
    environmentResourceId: containerAppsEnvironment.outputs.resourceId
    workloadProfileName: 'Consumption'
    disableIngress: true
    activeRevisionsMode: 'Single'
    managedIdentities: {
      userAssignedResourceIds: [triageIdentity.outputs.resourceId]
    }
    registries: [
      {
        server: containerRegistry.outputs.loginServer
        identity: triageIdentity.outputs.resourceId
      }
    ]
    containers: [
      {
        name: 'triage'
        image: triageImage
        resources: {
          cpu: json('0.25')
          memory: '0.5Gi'
        }
        env: [
          { name: 'PROACTIVE_ROLE', value: 'triage' }
          { name: 'AZURE_CLIENT_ID', value: triageIdentity.outputs.clientId }
          { name: 'AZURE_SERVICEBUS_ENDPOINT', value: serviceBus.outputs.serviceBusEndpoint }
          { name: 'AZURE_STORAGE_BLOB_ENDPOINT', value: storage.outputs.primaryBlobEndpoint }
          { name: 'AZURE_MEMORY_CONTAINER_NAME', value: memoryContainerName }
          { name: 'AZURE_COSMOS_ENDPOINT', value: cosmos.outputs.endpoint }
          { name: 'AZURE_COSMOS_DATABASE_NAME', value: cosmosDatabaseName }
          // Decisions API は <アカウント>.openai.azure.com で受ける（2026-12-11 に Japan East で確かめた）。
          { name: 'AZURE_FOUNDRY_OPENAI_ENDPOINT', value: 'https://${foundryAccountName}.openai.azure.com' }
          { name: 'AZURE_FOUNDRY_MODEL_DEPLOYMENT_NAME', value: modelName }
        ]
      }
    ]
    scaleSettings: {
      minReplicas: 0
      maxReplicas: 3
      pollingInterval: 15
      rules: [
        {
          name: 'events-messages'
          custom: {
            type: 'azure-servicebus'
            metadata: {
              queueName: 'events'
              namespace: serviceBusNamespaceName
              messageCount: '1'
            }
            // KEDA が Triage の Managed Identity で events の長さを読む。
            identity: triageIdentity.outputs.resourceId
          }
        }
      ]
    }
  }
  // モデルのデプロイと Foundry User の付与（アカウントのモジュール）を待つ。名前でしか参照していないので明示する。
  dependsOn: [foundry]
}

// Dispatcher（M4）。outbox キューの長さで 0 から起き、チャットに配信する。インバウンドの通信は受けない。
// DISPATCH_FAULTS は確認のための障害の注入で、ここには書かない（確認のときだけ az containerapp update で足す）。
module dispatcherApp 'br/public:avm/res/app/container-app:0.23.1' = {
  name: 'dispatcher-app'
  params: {
    name: dispatcherAppName
    location: location
    tags: union(tags, { 'azd-service-name': 'dispatcher' })
    environmentResourceId: containerAppsEnvironment.outputs.resourceId
    workloadProfileName: 'Consumption'
    disableIngress: true
    activeRevisionsMode: 'Single'
    managedIdentities: {
      userAssignedResourceIds: [dispatcherIdentity.outputs.resourceId]
    }
    registries: [
      {
        server: containerRegistry.outputs.loginServer
        identity: dispatcherIdentity.outputs.resourceId
      }
    ]
    containers: [
      {
        name: 'dispatcher'
        image: dispatcherImage
        resources: {
          cpu: json('0.25')
          memory: '0.5Gi'
        }
        env: [
          { name: 'PROACTIVE_ROLE', value: 'dispatcher' }
          { name: 'AZURE_CLIENT_ID', value: dispatcherIdentity.outputs.clientId }
          { name: 'AZURE_SERVICEBUS_ENDPOINT', value: serviceBus.outputs.serviceBusEndpoint }
          { name: 'AZURE_COSMOS_ENDPOINT', value: cosmos.outputs.endpoint }
          { name: 'AZURE_COSMOS_DATABASE_NAME', value: cosmosDatabaseName }
        ]
      }
    ]
    scaleSettings: {
      minReplicas: 0
      maxReplicas: 2
      pollingInterval: 15
      rules: [
        {
          name: 'outbox-messages'
          custom: {
            type: 'azure-servicebus'
            metadata: {
              queueName: 'outbox'
              namespace: serviceBusNamespaceName
              messageCount: '1'
            }
            // KEDA が Dispatcher の Managed Identity で outbox の長さを読む（Data Receiver を付けてある）。
            identity: dispatcherIdentity.outputs.resourceId
          }
        }
      ]
    }
  }
}

// チャットアプリ（M4 単位 b）。メンバーが Entra ID でサインインして使う Web 画面。外部に公開する。
// 守りは Container Apps 組み込みの認証（Easy Auth）。サインインしていない要求は、アプリに届く前に
// 止まる（下の chatAuth）。イメージは同じで、PROACTIVE_ROLE=chat。
// 初回の provision は仮のイメージ（80 番）なので、ingest と同じく targetPort を切り替える。
var chatOnPlaceholderImage = !contains(chatImage, '.azurecr.io')

module chatApp 'br/public:avm/res/app/container-app:0.23.1' = {
  name: 'chat-app'
  params: {
    name: chatAppName
    location: location
    tags: union(tags, { 'azd-service-name': 'chat' })
    environmentResourceId: containerAppsEnvironment.outputs.resourceId
    workloadProfileName: 'Consumption'
    activeRevisionsMode: 'Single'
    ingressExternal: true
    ingressTargetPort: chatOnPlaceholderImage ? 80 : 8080
    ingressTransport: 'http'
    // Easy Auth は HTTPS だけで使う（Learn: Container Apps の認証の「考慮事項」）。
    ingressAllowInsecure: false
    managedIdentities: {
      userAssignedResourceIds: [chatIdentity.outputs.resourceId]
    }
    registries: [
      {
        server: containerRegistry.outputs.loginServer
        identity: chatIdentity.outputs.resourceId
      }
    ]
    containers: [
      {
        name: 'chat'
        image: chatImage
        resources: {
          cpu: json('0.25')
          memory: '0.5Gi'
        }
        env: [
          { name: 'PROACTIVE_ROLE', value: 'chat' }
          { name: 'PORT', value: '8080' }
          { name: 'AZURE_CLIENT_ID', value: chatIdentity.outputs.clientId }
          { name: 'AZURE_SERVICEBUS_ENDPOINT', value: serviceBus.outputs.serviceBusEndpoint }
          { name: 'AZURE_COSMOS_ENDPOINT', value: cosmos.outputs.endpoint }
          { name: 'AZURE_COSMOS_DATABASE_NAME', value: cosmosDatabaseName }
          // 模擬の job の ID（21.16 の 1、21.17）。/sim/... は、Easy Auth（下の chatAuth）が付ける主体の ID が
          // これと一致する要求だけ受ける。chat の Easy Auth は常に有効なので、無条件に渡す。
          { name: 'SIM_WRITER_PRINCIPAL_ID', value: simIdentity.outputs.principalId }
        ]
      }
    ]
    scaleSettings: {
      minReplicas: 0
      maxReplicas: 2
      rules: [
        {
          name: 'http'
          http: {
            metadata: {
              concurrentRequests: '20'
            }
          }
        }
      ]
    }
  }
}

resource chatAppResource 'Microsoft.App/containerApps@2025-01-01' existing = {
  name: chatAppName
  dependsOn: [chatApp]
}

// 認証は「要求する」。ブラウザーはサインイン（Entra ID）へ転送される。クライアントシークレットは
// 持たない（シークレットなしでは implicit flow になり、ID トークンだけが返る。アプリが要るのは
// 「だれか」だけで、ユーザーとして別の API を呼ばない）。
// 確認の script が bearer トークンで API を呼べるよう、allowedAudiences に api://<client ID> を足す
// （client ID 自身は常に許される）。発行者は v2.0（アプリ登録の requestedAccessTokenVersion = 2）。
// このディレクトリでサインインできる人なら、だれでも入れる（ロールは M5）。
resource chatAuth 'Microsoft.App/containerApps/authConfigs@2025-01-01' = {
  parent: chatAppResource
  name: 'current'
  properties: {
    platform: {
      enabled: true
    }
    globalValidation: {
      unauthenticatedClientAction: 'RedirectToLoginPage'
      redirectToProvider: 'azureactivedirectory'
    }
    identityProviders: {
      azureActiveDirectory: {
        enabled: true
        registration: {
          clientId: chatClientId
          openIdIssuer: '${environment().authentication.loginEndpoint}${tenant().tenantId}/v2.0'
        }
        validation: {
          allowedAudiences: ['api://${chatClientId}']
        }
      }
    }
    login: {
      preserveUrlFragmentsForLogins: false
    }
    httpSettings: {
      requireHttps: true
    }
  }
}

resource ingestAppResource 'Microsoft.App/containerApps@2025-01-01' existing = {
  name: ingestAppName
  dependsOn: [ingestApp]
}

// ingest の Easy Auth（M8、21.16 の 1）。ingestAuthClientId が非空のときだけ作る。
// 「認証なしでも通す」（AllowAnonymous）にする。GitHub の webhook（/github）はトークンを持たず、今の HMAC の署名で
// 守るので、サインインへ転送してはいけない。bearer トークンが付いた要求は Easy Auth が検証し、通った要求にだけ
// X-MS-CLIENT-PRINCIPAL-ID を付ける。外からの要求はこの見出しを付けられない（Learn: Access user claims）。
// テナントのどのクライアントでもトークンは取れる（Learn: Daemon client application）ので、
// どの主体かの比較は、アプリが SIM_WRITER_PRINCIPAL_ID（模擬の job の ID）とする（sim_auth.py）。
// 登録は chat と同じものを使い回せる（requestedAccessTokenVersion = 2 で、発行者は v2.0。api://<client ID> の
// 識別子 URI がある。リダイレクトはサインインへ転送しないので使わない）。クライアントシークレットは持たない。
resource ingestAuth 'Microsoft.App/containerApps/authConfigs@2025-01-01' = if (ingestSimAuthEnabled) {
  parent: ingestAppResource
  name: 'current'
  properties: {
    platform: {
      enabled: true
    }
    globalValidation: {
      unauthenticatedClientAction: 'AllowAnonymous'
    }
    identityProviders: {
      azureActiveDirectory: {
        enabled: true
        registration: {
          clientId: ingestAuthClientId
          openIdIssuer: '${environment().authentication.loginEndpoint}${tenant().tenantId}/v2.0'
        }
        validation: {
          allowedAudiences: ['api://${ingestAuthClientId}']
        }
      }
    }
    login: {
      preserveUrlFragmentsForLogins: false
    }
    httpSettings: {
      requireHttps: true
    }
  }
}

// 模擬の職場の job（M8、21.16 から 21.18）。sim キューの予約で 1 つずつ起き、`python -m proactive_agent.sim run-due` を
// 1 回実行して終わる。イメージは azd deploy が入れ替える（azure.yaml の services.sim。azd-service-name のタグで対応づける。
// Container Apps の job も同じ host: containerapp で、azd が Microsoft.App/jobs の API でイメージを更新する）。
//
// イベント駆動の job と、managed identity で認証する KEDA の azure-servicebus scaler の書き方（2026-12-15 に Learn で確かめた）。
//   - job（triggerType: Event、eventTriggerConfig の parallelism、replicaCompletionCount、scale）:
//     https://learn.microsoft.com/azure/container-apps/jobs#event-driven-jobs
//     https://learn.microsoft.com/azure/templates/microsoft.app/jobs?pivots=deployment-language-bicep
//   - scale rule の identity（ユーザー割り当ての Managed Identity のリソース ID。auth の代わりに使う）:
//     https://learn.microsoft.com/azure/container-apps/managed-identity#use-managed-identity-for-scale-rules
//   - KEDA の azure-servicebus の metadata（queueName、namespace、messageCount）:
//     https://learn.microsoft.com/azure/container-apps/scale-app#custom
//   - azd での job のデプロイ: https://learn.microsoft.com/azure/developer/azure-developer-cli/container-apps-workflows#deploy-container-app-jobs
//
// 同時に 1 つだけ動かす（21.18。同じ書き込みを 2 回判定しないように）。parallelism、replicaCompletionCount、
// maxExecutions を 1 にする。起動中のメッセージはロックされてキューの長さに入らないので、次の実行は
// 今の実行が終わってから起きる。
//
// 起動コマンドを上書きする。Dockerfile の CMD は `python -m proactive_agent`（PROACTIVE_ROLE で選ぶ）で、sim の役はない。
// アプリは仮のイメージ（provision 直後）でも定義が壊れないよう command を上書きしないが、job は予約が来るまで
// 起動しないので、上書きしても provision は壊れない。仮のイメージのままで予約が来ると実行は失敗する（azd deploy の前に seed しない）。
// replicaRetryLimit は 0。失敗した実行の再試行は、メッセージの再配信（ロックの期限切れ、最大 10 回）に任せる。
// replicaTimeout 1800 秒は、sim/wakes.py のロックの延長（600 秒）より長い。
module simJob 'br/public:avm/res/app/job:0.7.2' = {
  name: 'sim-job'
  params: {
    name: simJobName
    location: location
    tags: union(tags, { 'azd-service-name': 'sim' })
    environmentResourceId: containerAppsEnvironment.outputs.resourceId
    workloadProfileName: 'Consumption'
    triggerType: 'Event'
    replicaTimeout: 1800
    replicaRetryLimit: 0
    eventTriggerConfig: {
      parallelism: 1
      replicaCompletionCount: 1
      scale: {
        minExecutions: 0
        maxExecutions: 1
        pollingInterval: 30
        rules: [
          {
            name: 'sim-wake'
            type: 'azure-servicebus'
            metadata: {
              queueName: simQueueName
              namespace: serviceBusNamespaceName
              messageCount: '1'
            }
            // KEDA が job の Managed Identity で sim の長さを読む（Data Receiver をキューのスコープで付けてある）。
            identity: simIdentity.outputs.resourceId
          }
        ]
      }
    }
    managedIdentities: {
      userAssignedResourceIds: [simIdentity.outputs.resourceId]
    }
    // ACR からのイメージの取得は job の Managed Identity（AcrPull）。
    registries: [
      {
        server: containerRegistry.outputs.loginServer
        identity: simIdentity.outputs.resourceId
      }
    ]
    containers: [
      {
        name: 'sim'
        image: simImage
        command: ['/app/.venv/bin/python']
        args: ['-m', 'proactive_agent.sim', 'run-due']
        resources: {
          cpu: '0.5'
          memory: '1Gi'
        }
        // sim/settings.py が読む環境変数。キーや接続文字列は渡さない。
        env: [
          // DefaultAzureCredential が job のユーザー割り当ての Managed Identity を選ぶのに使う。
          { name: 'AZURE_CLIENT_ID', value: simIdentity.outputs.clientId }
          { name: 'AZURE_SERVICEBUS_ENDPOINT', value: serviceBus.outputs.serviceBusEndpoint }
          { name: 'SIM_COSMOS_ENDPOINT', value: cosmosSim.outputs.endpoint }
          { name: 'SIM_COSMOS_DATABASE', value: simCosmosDatabaseName }
          { name: 'SIM_WAKE_QUEUE', value: simQueueName }
          { name: 'SIM_INGEST_URL', value: 'https://${ingestApp.outputs.fqdn}' }
          { name: 'SIM_INGEST_AUDIENCE', value: simIngestAudience }
          { name: 'SIM_CHAT_URL', value: 'https://${chatApp.outputs.fqdn}' }
          { name: 'SIM_CHAT_AUDIENCE', value: simChatAudience }
          { name: 'SIM_PERSONA_DEPLOYMENT', value: simPersonaDeploymentName }
          // ペルソナ用のデプロイのあるアカウント。エージェントと同じ Foundry のアカウント。
          { name: 'SIM_OPENAI_ENDPOINT', value: 'https://${foundryAccountName}.openai.azure.com' }
        ]
      }
    ]
  }
  // モデルのデプロイとロール（アカウントのモジュール）を待つ。名前でしか参照していないので明示する。
  dependsOn: [foundry]
}

// 出力。エンドポイント、名前、Managed Identity の clientId だけ。
output workerIdentityName string = workerIdentity.outputs.name
output workerIdentityClientId string = workerIdentity.outputs.clientId
output logAnalyticsWorkspaceName string = logAnalytics.outputs.name
output applicationInsightsName string = applicationInsights.outputs.name
output keyVaultName string = keyVault.outputs.name
output keyVaultEndpoint string = keyVault.outputs.uri
output appsKeyVaultName string = appsKeyVault.outputs.name
output appsKeyVaultEndpoint string = appsKeyVault.outputs.uri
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
output ingestIdentityName string = ingestIdentity.outputs.name
output triageIdentityName string = triageIdentity.outputs.name
output ingestAppName string = ingestApp.outputs.name
output ingestUrl string = 'https://${ingestApp.outputs.fqdn}'
output triageAppName string = triageApp.outputs.name
output dispatcherIdentityName string = dispatcherIdentity.outputs.name
output dispatcherAppName string = dispatcherApp.outputs.name
output chatIdentityName string = chatIdentity.outputs.name
output chatAppName string = chatApp.outputs.name
output chatUrl string = 'https://${chatApp.outputs.fqdn}'
output foundryOpenAiEndpoint string = 'https://${foundryAccountName}.openai.azure.com'
output foundryAccountName string = foundry.outputs.name
output foundryEndpoint string = foundry.outputs.endpoint
output foundryProjectName string = foundryProject.name
output foundryProjectEndpoint string = 'https://${foundryAccountName}.services.ai.azure.com/api/projects/${foundryProjectName}'
output foundryModelDeploymentName string = modelName
output simIdentityName string = simIdentity.outputs.name
output simIdentityClientId string = simIdentity.outputs.clientId
output simIdentityPrincipalId string = simIdentity.outputs.principalId
output simJobName string = simJob.outputs.name
output simCosmosAccountName string = cosmosSim.outputs.name
output simCosmosEndpoint string = cosmosSim.outputs.endpoint
output simCosmosDatabaseName string = simCosmosDatabaseName
output simIngestUrl string = 'https://${ingestApp.outputs.fqdn}'
output simIngestAudience string = simIngestAudience
output simChatUrl string = 'https://${chatApp.outputs.fqdn}'
output simChatAudience string = simChatAudience
output simPersonaDeploymentName string = simPersonaDeploymentName
