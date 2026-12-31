# 設計書: Azure 上のプロアクティブエージェント（ドラフト）

状態: v0.6（2026-12-10）。決定事項 D1〜D11 がそろった。試作の結果で見直す点は10章にある。M0 のインフラは13章、M1 の実装と確かめた結果は14章にある。M4 の実装と確かめた結果は17章にある。

v0.2 での変更: 社内外のシステムからイベントを受け付ける汎用の Event Gateway と、エージェントを起こすかどうかを判断する Triage を、inbox の手前に追加した（4.1、4.2）。

v0.3 での変更: D2〜D7 を決めた。エージェント本体を Foundry の hosted agent にし、worker と役割を分けた（4.9）。

v0.4 での変更: エージェントの単位を個人からチームとプロジェクトに変えた（1章）。「購読」を「担当割り当て」に改めた。D8〜D11 を決めた。UI と試し方を11章に書いた。ユースケースを開発プロジェクトの進行管理に決め、12章に書いた（D1）。D9 は gpt-6-luna の Decisions API にした。

v0.5 での変更: M0 で作るインフラを13章に書いた。

v0.6 での変更: M1 の実装と、Azure で確かめた結果を14章に書いた。10章と13章を、確かめた結果に合わせて直した。

v0.7 での変更（2026-12-12）: M4 の通知と承認の経路を、Teams ボットから専用のチャットアプリに変えた（D5）。Outbox の配信は Change Feed ではなく Service Bus のキューにした（4.8）。M4 の実装と確かめた結果を17章に書いた。

v0.8 での変更（2026-12-12）: M4 の単位 b として、メンバーが使うチャットアプリを作った（17章）。Container Apps 組み込みの認証（Entra ID、クライアントシークレットなし）でサインインし、書き込みは inbox の `member_message` になる。本番の画面はこのチャットアプリで、Teams は `ChannelAdapter` の裏に後から足す（11章）。

v0.9 での変更（2026-12-12）: M5 の単位 A として、承認の流れ（deferred tool call）を作った（18章）。承認の関所は worker だけに置き、承認できる人はロール（Cosmos DB の `members`）と `config/approvals.yaml` で決める。4.7、6章、8章、12.4 を、作ったものに合わせて直した。

v0.10 での変更（2026-12-12）: M5 の単位 B として、チャットアプリの承認カードに承認と却下のボタンを足した（18.8）。承認の入口は運用コンソールとチャットアプリの 2 つになり、どちらも inbox に `approval_result` を送るだけで、ロールの確認は worker の関所だけにある（4.7）。

v0.11 での変更（2026-12-12）: M6 の単位 A として、ルールの更新（版、影の評価、提案、有効化と切り戻し）を作った（19章）。プロジェクトのルールは Git から Cosmos DB に移し、組織のルールだけ Git に残した。4.2、6章、8章、9章の D11、13章を、作ったものに合わせて直した。

v0.12 での変更（2026-12-12）: M6 の単位 B として、運用コンソールにルールの画面を足した（19.8）。有効な版、履歴、案、影の評価の結果を見て、影の評価のやり直し、有効化、切り戻しをブラウザーから行える。確認は作り直さず、`rule_admin` の関数を呼ぶ。

v0.13 での変更（2026-12-12）: M7 の単位 A1 として、GitHub とつなぐ準備を作った（20章）。GitHub の実行先を担当割り当てごとに sim か live で決める。GitHub App の鍵を置く Key Vault を分け（13章）、App を作る script と、デモ用の公開リポジトリ、プロジェクト `demo` の骨組みを作った。12.4 の「読み取りの鍵は hosted agent が持つ」から逸脱し、worker が2つの鍵を持つ（20.2）。

## 1. 目的

エンタープライズの業務で使うプロアクティブなエージェントを、Azure 上に構築するリファレンス実装を作り、GitHub で公開する。ユースケースを決めて、実際に動かして確かめる。M7 までは開発プロジェクトの進行管理（12章）、M8 からは自動車の製品設計と生産技術の技術伝承を、模擬の職場で継続的に動かす（21章）。

ここでいうプロアクティブなエージェントとは、人が話しかけなくても、イベントや時刻をきっかけに自分で起きて仕事をし、人の判断が必要なときだけ連絡してくるエージェントを指す。

### 対象: 個人ではなく、チームとプロジェクトのエージェント

Claude Duet のような個人の秘書ではなく、チームやプロジェクトに1体ずつつくエージェントを作る。エンタープライズでは、仕事の多くがチームとプロジェクトの単位で動いているからである。

| 項目 | 個人のエージェント | この設計（チーム・プロジェクトのエージェント） |
|---|---|---|
| 単位 | 1人に1体 | 1つのプロジェクトに1体。プロジェクトは複数のメンバーとロールを持つ |
| 記憶 | その人の好みや予定 | プロジェクトの目的、メンバーとロール、決めたこと、進み具合 |
| 知らせる先 | 本人とのチャット | プロジェクトの Teams チャネル。必要なら担当者をメンションする |
| 話しかける人 | 本人 | チャネルのメンバーなら誰でも。ただしできることはロールで変わる |
| 承認する人 | 本人 | ロールで決める（例：外部への連絡はプロジェクトマネージャー、作業の割り当て直しはリーダー） |

エージェントのプログラムは1つで、プロジェクトごとに記憶、担当割り当て、チャネル、メンバー表を分けて持つ。以降、この設計書の「プロジェクト」はこの単位を指す。

### やること

- 社内システムや外部 SaaS からイベントを受け付ける汎用の口（Event Gateway）
- 受け付けたイベントでエージェントを起こすかどうかを判断する仕組み（Triage）
- イベントと時刻で起きるエージェントの実行基盤（inbox、timers、memory、permissions、outbox）
- 承認が必要な操作で一度止まり、承認されたら再開する仕組み
- Teams のプロジェクトのチャネルへの通知と承認カード
- 運用コンソール（テスト用のイベント送信、Triage の判断と run の流れの可視化、承認）
- Bicep と azd による再現可能なデプロイ
- 通知の量が適切かを測る評価（eval）

### やらないこと（v1）

- マルチテナント SaaS としての提供
- 汎用のエージェント開発 UI
- 業務システムへの書き込みの自動実行（v1 は承認を挟んだうえで実行する）

## 2. 設計の下敷き

Anthropic の [Building always-on agents](https://claude.com/resources/articles/building-always-on-agents)（2026-11-13）の考え方をそのまま使う。要点は次のとおり。

- always-on といっても、常に動いているわけではない。ほとんどの時間は眠っていて、短い **run** ごとに起きる。1回の run はイベントを受け取り、仕事をし、状態を保存して終わる。
- エージェントの中で回る処理は普通のエージェントと同じである。違いはその周りにある5つの要素にある。
- run の終わり方は3通りしかない。メッセージを送る、何も送らない、承認や入力を求める（deferred tool call）。
- 通知は控えめに始め、評価を見ながら少しずつ増やす（start quiet）。

記事にない要素として、inbox の手前に Event Gateway と Triage を足す。エンタープライズでは、監視、チケット、業務システム、SaaS から1日に大量のイベントが届く。そのたびにエージェントの run を起こすと、モデルの費用がかさみ、通知もうるさくなる。そこで、安い判断でふるいにかけ、エージェントが本当に考えるべきイベントだけを inbox に渡す。記事の「ハンドラーはすぐに応答し、深い検査は run の中で行う」という原則は崩さない。Triage はハンドラーの外で非同期に動く。

## 3. 全体構成

```mermaid
flowchart LR
  subgraph Sources[イベント源]
    IN[社内システム<br/>業務アプリ・バッチ]
    EX[外部 SaaS<br/>webhook]
    G[Microsoft Graph<br/>変更通知]
    EG[Event Grid<br/>Azure リソース]
  end

  subgraph Gateway[Event Gateway]
    APIM[API Management<br/>認証・流量制限]
    IF[Ingest Function<br/>署名検証・CloudEvents に正規化]
    EQ[(events キュー<br/>重複検出あり)]
    REG[(ソース登録簿)]
  end

  subgraph Triage[Triage]
    TR[Triage worker<br/>ルール → 判断モデル]
    SUBS[(担当割り当て<br/>どのイベントをどのプロジェクトが担当するか)]
    PEND[(保留イベント<br/>次の run で読む)]
    AUD[(判断ログ)]
  end

  C[チャットアプリ<br/>メンバーの依頼・承認<br/>M4。17章]

  subgraph Core[実行基盤 = 手足<br/>Container Apps]
    SB[(Service Bus キュー<br/>session = プロジェクト<br/>予約メッセージが時計)]
    TS[(Timer ストア<br/>Cosmos DB)]
    W[Worker<br/>run の進行役・権限の関所]
    MEM[(Memory<br/>Blob: プロジェクトごとのファイル)]
    POL[ツール権限ポリシー]
    OB[(Outbox<br/>Cosmos DB<br/>行と受領証)]
    OQ[(outbox キュー<br/>session = プロジェクト)]
    DSP[Dispatcher<br/>ChannelAdapter]
  end

  subgraph AI[Microsoft Foundry = 頭脳<br/>Japan East]
    HA[Hosted agent<br/>Agent Framework / Python<br/>Entra Agent ID]
    CONV[(Conversation<br/>会話の記録)]
    M[GPT 系モデル<br/>Global Standard]
  end

  subgraph Out[配信先]
    CH[(chat<br/>Cosmos DB)]
    TM[Teams ボット<br/>あとで足せる]
  end

  IN & EX --> APIM --> IF
  G & EG --> IF
  IF --> REG
  IF --> EQ --> TR
  TR --> SUBS
  TR -->|起こす| SB
  TR -->|記録だけ| PEND
  TR --> AUD
  C -->|会話は Triage を通さない| SB
  TS -.->|起きた回をストアと照合| W
  PEND -->|brief の run の最初に読む| W
  TR -.->|決まらないものだけ<br/>Decisions API| M
  SB --> W
  W <-->|Responses API<br/>関数呼び出しを返す| HA
  HA <--> M
  HA <--> CONV
  W <--> MEM
  W --> POL
  W -->|フォローアップを設定<br/>次の回を arm| TS
  W -->|次に起きる回を予約| SB
  W -->|1回のバッチ書き込み| OB
  W -->|配信の依頼| OQ --> DSP
  DSP --> CH
  DSP -.->|将来| TM
  CH --> C
  CON[運用コンソール<br/>自作の Web 画面] -->|テスト用のイベント| APIM
  CON -.->|判断・run・承認待ちを見る| AUD
  CON -->|承認結果<br/>Entra サインイン| SB
```

## 4. 構成要素と Azure への割り当て

各行の「確認」は、Microsoft Learn で確かめた度合いを表す。全文を読んだものは「済」、検索結果の抜粋だけで確かめたものは「抜粋」、まだ確かめていないものは「未」とする。

### 4.1 Event Gateway（イベントの受け口）

社内外のどのシステムからでも、決まった形式でイベントを送れる口を1つ用意する。

| 論点 | Azure での実装案 | 確認 |
|---|---|---|
| 形式 | CloudEvents 1.0（JSON）に統一する。`source`、`type`、`id`、`time`、`subject`、`data` を持つ標準の封筒で、Event Grid の namespace topic もこの形式を受け付ける | 抜粋 |
| 社内システムの認証 | API Management の前で Entra ID のトークンを検証する（`validate-azure-ad-token` ポリシー）。各システムはクライアント資格情報で自分のアプリとしてトークンを取る | 抜粋 |
| 外部 SaaS の認証 | SaaS ごとに署名方式が違うので、Ingest Function で HMAC 署名などを検証する。署名の鍵は Key Vault に置く | 設計 |
| 流量制限 | API Management の `rate-limit-by-key` で、送り元ごとに上限を決める。Consumption ティアにはこのポリシーがないので、Basic v2 以上を使う | 抜粋 |
| 正規化 | Ingest Function が CloudEvents に変換し、ソース登録簿にあるスキーマで検証する。登録されていない送り元や、形式の合わないイベントはここで拒否する | 設計 |
| 大きなペイロード | 一定の大きさを超える `data` は Blob に置き、キューには参照だけを入れる（claim check） | 設計 |
| 受け付けたら即応答 | Ingest は検証してキューに入れたら 202 を返す。重い処理はしない | 設計 |
| 重複 | 重複の判定は Triage の判断ログだけが持つ（M2 で変えた。15.5）。events の `MessageId` は受け付けるたびに変え、Service Bus の重複検出は SDK の送信の再試行による二重送信だけを弾く。`MessageId` を `source` と `id` から決定的に作ると、窓の中の重複を Service Bus が黙って捨て、判断ログに残らない | 済（15章） |

**ソース登録簿**には、送り元ごとに次の情報を持つ。送り元 ID、担当部署、認証方式、受け付ける `type` とスキーマ、信頼度（社内か外部か）、既定のルーティング先である。新しい送り元をつなぐときは、登録簿に1行足せば済むようにする。

他の候補も調べた。

- **Event Grid の namespace topic**: CloudEvents を HTTP で受け、pull 配信でロック付きの受信ができる。push 配信の宛先は Event Hubs と webhook で、Service Bus へ直接は送れない。認証方式の記載がページによって異なり、SAS とアクセスキーだけとするページがある（[出典](https://learn.microsoft.com/azure/event-grid/concepts-event-grid-namespaces)、抜粋）。
- **API Management から Service Bus へ直接送る**: `send-service-bus-message` ポリシーで、Function を挟まずにキューへ入れられる。ただし preview で、正規化や署名検証の処理を書く場所がない（[出典](https://learn.microsoft.com/azure/api-management/api-management-howto-send-service-bus)、抜粋）。

v1 は API Management と Ingest Function を組み合わせる（D8）。社内向けの認証と流量制限は API Management に任せ、SaaS ごとに違う署名検証と正規化はコードで書く。

**M2 の実装（15章）。** M2 は API Management を使わず、Ingest を Container Apps（外部 HTTPS）で動かして GitHub の webhook を直接受ける（ユーザーの決定、2026-12-11。D8 の注記）。社内システムの Entra ID 認証と送り元ごとの流量制限は、API Management を入れるまで M2 にはない。受け付ける `type` はソース登録簿（`config/sources.yaml`）に持つ。本文の上限は 200,000 バイトで、CloudEvent にした JSON が 250,000 バイトを超えるものも拒否する（Service Bus Standard のメッセージは、プロパティを含めて 256 KB まで。[出典](https://learn.microsoft.com/azure/service-bus-messaging/service-bus-quotas#messaging-quotas)、済）。claim check（Blob への退避）は M2 では使わず、上限を超えるものは 413 で拒否する。重複の扱いは次のとおり。窓（10分）の内側の重複は Service Bus が捨てる（送信側には成功が返る）ので、Ingest も Triage も見ない。窓の外の重複は Triage の判断ログが `dedupe` の判断として残す。Ingest は Cosmos DB に書かない。

### 4.2 Triage（起こすかどうかの判断）

events キューから1件ずつ取り出し、エージェントを起こすかどうかを決める。判断は安い順に3段で行う。

```mermaid
flowchart TD
  E[CloudEvent] --> D{重複?}
  D -->|はい| X[捨てる]
  D -->|いいえ| R[ルーティング<br/>担当割り当てから宛先を決める]
  R -->|宛先なし| X
  R --> RU{ルールで決まる?}
  RU -->|必ず起こす<br/>例: Sev0 の障害| W[起こす]
  RU -->|必ず捨てる<br/>例: 情報レベルのログ| X
  RU -->|決まらない| L[gpt-6-luna の Decisions API<br/>確率としきい値]
  L -->|wake| W
  L -->|record| P[保留イベントに記録]
  L -->|ignore| X
  W --> SB[(inbox<br/>session = 宛先プロジェクト)]
  P -.次の run で読む.-> SB
```

#### 3段の判断

1. **重複とルーティング**: 判断の対象になるのは、どこかのプロジェクトが担当しているイベントだけである。担当割り当て（後述）を引いて宛先のプロジェクトを決め、宛先がなければ捨てる。1つのイベントが複数のプロジェクトに届くこともある。
2. **ルール**: 決まった条件で判断できるものはモデルに聞かない。「重大度が Sev0 なら必ず起こす」「情報レベルは捨てる」「同じアラートが5分以内に続いたら1件にまとめる（アラートの嵐を抑える）」のような規則を、担当割り当てやソース登録簿に持たせる。
3. **モデルによる判断**: ルールで決まらないものだけ、gpt-6-luna の Decisions API に判断させる（D9）。Decisions API は文章を生成せず、決まった選択肢ごとの確率を返す専用のエンドポイント（`/openai/v1/decisions`）である。入力はイベントの要約と、宛先プロジェクトの `charter.md` の要点（読み取り専用）に限る。出力は `wake`、`record`、`ignore` のそれぞれの確率と、緊急度の段階だけである。いちばん高い確率がしきい値に届かないとき、またはモデルが回答を拒否したときは `record` にする。

**M2 の実装（15章）。** 判断は `decided`（判断を判断ログに保存した）と `delivered`（inbox への送信、または保留への書き込みが済んだ）の2つの状態を通る。判断を先に保存するので、そのあいだで落ちても、再配信されたメッセージは保存した判断で配信からやり直し、モデルは呼び直さない。重複は、判断ログの `id`（`event_key:project_id`）で見つける。同じ id の判断が `delivered` で、events のメッセージの sequence number が同じなら再配信なので何も足さない。sequence number が違えば、窓の外で届き直した同じイベントなので、`decided_by: dedupe` の判断を別の id（末尾に `:dup:<sequence number>`）で足して配信しない。重複は窓の内側でも外側でも Triage に届き、同じ形で判断ログに残る（events の `MessageId` は受け付けるたびに変える）。ルールは `config/rules.yaml`（Git の YAML）に置き、版はその正規化した内容の SHA-256 の先頭12桁である。

#### 3つの行き先

| 判断 | 行き先 | 使いどころ |
|---|---|---|
| `wake` | inbox に InboxEvent を入れる（session = 宛先プロジェクト） | すぐにエージェントが考えるべきもの |
| `record` | 保留イベントのストアに書く。次の run（毎朝の brief や、別のイベントで起きた run）が読む | 急がないが、まとめて見れば意味があるもの |
| `ignore` | 判断ログにだけ残す | 担当の外のもの、ノイズ |

迷ったときは `record` に倒す。こうすると、見逃さずに、しかもうるさくならない。これは記事の start quiet と同じ考え方である。

#### Triage とエージェントの役割の違い

Triage は「起こすかどうか」だけを決める。大量のイベントを速く安くさばくのが仕事で、ツールは持たない。起きたエージェントは「何をするか、知らせるか」を決める。memory とツールを使って調べ、何も送らずに終わることもある。判断を2段に分けることで、高いモデルは考える価値のあるイベントにだけ使われる。

#### 担当割り当て（どのイベントをどのプロジェクトが担当するか）

届いたイベントを、どのプロジェクトのエージェントが受け持つかを決める表である。たとえば「決済システムの障害アラートは決済基盤プロジェクトが担当する」「顧客 A のチケットは導入プロジェクト A が担当する」と書く。担当割り当ては次の2通りで作られる。

- **管理者の設定**: プロジェクトを作るときに、そのプロジェクトが受け持つ送り元とイベントの種類を登録する。
- **エージェント自身**: メンバーがチャネルで「顧客 B のチケットも見ておいて」と頼むと、エージェントが `assign` ツールで担当割り当ての追加案を作る。プロジェクトのオーナーが承認したら有効になる。「この種類はもう見なくていい」と言われたら、外す案を作る。追加と削除は、そのプロジェクトの範囲に限る。

#### 安全性

- イベントの `data` は外から来た信頼できない内容である。Triage のモデルはツールを持たず、出力は決まった選択肢だけなので、プロンプトインジェクションを受けても起こりうるのは判断の誤りだけである。データを盗まれたり、勝手な操作をされたりすることはない。
- Triage は memory を読むだけで、書かない。外部の内容が memory に残らないようにするためである。

#### 判断の評価

すべての判断を、理由と、そのとき使ったルールの版とともに判断ログに残す。あとで「起こした結果、エージェントは何か送ったか」「メンバーはその通知に反応したか」と突き合わせる。これを評価データにして、ルールと、判断モデルへの問いの立て方としきい値を調整する。

#### ルールの更新

ルールは一度決めて終わりではなく、更新し続ける前提で設計する。つなぐシステムは増え、運用は変わり、プロジェクトの関心も移るからである。

**ルールの3つの層**

上の層ほど強く、下の層は上の層を上書きできない。

| 層 | 誰が決めるか | 例 | 保存先 |
|---|---|---|---|
| 組織の必須ルール | 管理者 | 「Sev0 とセキュリティのイベントは必ず起こす」 | Git の YAML。PR でレビューし、CI でデプロイする |
| プロジェクトのルール | プロジェクトのオーナー | 「夜間の情報レベルの通知は朝にまとめて」 | Cosmos DB |
| 学習から提案されたルール | エージェントが提案し、人が承認する | 「この種類のイベントは過去50件すべて ignore だったので、ルールで捨てる」 | Cosmos DB（期限つき） |

組織の必須ルールを Git に置くのは、誰がいつ何を変えたかを残し、レビューと切り戻しを普段の開発と同じ手順で行うためである。

**M6 の実装（19章）。** プロジェクトと学習の2つの層は、Cosmos DB の `rulesets` に、変えられない「版」として置く。有効な版は印（`active`）が指し、有効化と切り戻しは印の置き換えだけで、Triage は 30 秒の保持で読み直す（再デプロイはしない）。判断ログには `org_version` と `project_version` を残す。案は、人が YAML で書くものと、判断ログを決まった手順で集計するものの2つで、案の文章をモデルに書かせない（下の「更新のきっかけ」の3つ目は、文章を書く部分を M6 では作っていない）。有効化は `config/approvals.yaml` の `rules_activate` のロールを持つ人だけが行う。

**更新のきっかけ**

1. **管理者の変更**: 新しいシステムをつないだとき、運用の手順が変わったときに、管理者が組織の必須ルールを変える。
2. **メンバーの反応**: Teams の通知に「役に立った」「不要」のボタンをつける。「この種類の通知はもう要らない」と言われたら、エージェントがプロジェクトのルールの変更案を作り、オーナーが承認したら反映する。
3. **判断ログからの昇格**: 定期ジョブ（たとえば週1回）が判断ログを集計する。判断モデルが同じ種類のイベントにいつも同じ判断をしていれば、ルールにする案を出す。モデルに聞く回数が減り、費用が下がる。案の文章は gpt-6-luna が書く（M6 では作らず、集計の結果をそのまま案にする。19.5）。
4. **棚卸し**: 長い間一度も当たっていないルールや、起こしてもエージェントがほとんど何も送らずに終わるルールは、廃止または修正の案を出す。

**変更を安全に入れる仕組み**

- **影の評価**: 新しいルールを有効にする前に、過去の判断ログのイベントを新しいルールで再生し、判断が変わるイベントの一覧を出す。
- **静かにする変更ほど慎重に扱う**: `wake` を `ignore` に変えるような通知を減らす変更は、見逃しにつながる。そのため、影の評価で緊急度の高いイベントの判断が1件でも変わるなら、人の承認を必須にする。通知を増やす変更は、うるさくなるだけで取り返しがつくので、手続きを軽くする。
- **版と切り戻し**: ルールの集合に版をつけ、判断ログにはそのとき使った版を残す。問題が出たら前の版に戻す。
- **期限**: 学習から提案されたルールには期限をつけ、期限が来たら棚卸しで延長するかどうかを決める。

これは pstack の原則 Encode Lessons in Structure と同じ考え方である。同じ判断を繰り返しているなら、その判断を毎回モデルに考えさせず、ルールという構造に移す。

### 4.3 Event inbox

| 論点 | 記事の推奨 | Azure での実装案 | 確認 |
|---|---|---|---|
| 受け口 | イベント源は永続的な inbox に書き込み、エージェントを直接呼ばない | inbox に書き込むのは4者だけにする。Triage（外部イベント）、タイマー（Service Bus の予約メッセージ。worker と `timers sync` が入れる）、Teams ボット（メンバーの依頼と承認結果）、運用コンソール（承認結果だけ）である。会話、タイマー、承認は信頼できる内部の経路なので Triage を通さない。Teams ボットと運用コンソールは、操作した人の Entra ID を確かめてから書き込む | 設計 |
| 素早い応答 | ハンドラーはすぐに応答し、深い検査は run の中で行う | Ingest は署名検証と形式の検査だけを行い、プロンプトインジェクションの検査は run の中で行う | 設計 |
| 1つの inbox に worker は1つ | 同時に複数の run が走らないようにする | Service Bus の **session** を使い、SessionId にプロジェクト ID を入れる。同じプロジェクトの run は同時に1つしか走らない。1つの session のロックを持てるのは一度に1つの受信者だけ | 済 |
| まとめ処理 | 溜まったイベントは1回の run にまとめる | session を受け取ったら、その時点のメッセージをまとめて受信し、1回の run に渡す | 設計 |
| 落ちたときの再試行 | inbox が正本なので、別の worker がやり直せる | peek-lock で受信し、run の状態を保存してから complete する。失敗が続いたものは dead-letter に回す。peek-lock では同じメッセージが再配信されうるので、処理は冪等にする | 抜粋 |
| inbox の単位 | 最初はユーザーごとに inbox を1つ持つ | 記事のユーザーにあたる単位をプロジェクトにする。session がプロジェクトごとの inbox の役を果たす | 済 |

注意点が4つある。

- 同じプロジェクトの run は順番に処理されるので、長い run（朝の brief など）の途中で来たメンバーの依頼や重大なアラートは、その run が終わるまで待つ。v1 はこの遅れを受け入れ、run の長さに上限を設ける。急ぎのものを先に処理する仕組みは試作で検討する。
- session を有効にしたキューは session ID のないメッセージを受け付けない。Basic ティアは session に対応しないので、Standard 以上を使う。
- ロックの期間は既定で1分、最長5分である。数分かかる run ではクライアントの自動更新でロックを延ばす。SDK の自動更新は既定で5分までなので、run の上限に合わせて設定する。
- ロックはサービスの更新や接続の切断でも失われる。失われたら別の worker が同じメッセージを受け取るので、ここでも冪等性が前提になる。

出典: [Message sessions](https://learn.microsoft.com/azure/service-bus-messaging/message-sessions)、[Locks and settlement](https://learn.microsoft.com/azure/service-bus-messaging/message-transfers-locks-settlement#renew-locks)、[Prevent message loss and duplicates](https://learn.microsoft.com/azure/service-bus-messaging/service-bus-message-loss-and-duplicates)

### 4.4 Timers

| 種類 | 記事の定義 | Azure での実装案 | 確認 |
|---|---|---|---|
| Follow-up | エージェントが自分で決める期限（例：返信が来たか後で確認する） | Timer ストア（Cosmos DB の `timers`）に書き、期限に inbox へ届く Service Bus の scheduled message を入れる（arm）。エージェントはツール `followup_set`、`followup_cancel`、`followup_list` で扱う | 済（16章） |
| Schedule | 決まった周期の仕事（例：毎朝の brief） | 同じ Timer ストアに cron とタイムゾーンで保存する（`config/schedules.yaml` を `timers sync` で反映）。起きた回の run の前に、次の回を arm する | 済（16章） |
| Scheduler | 一定間隔で期限の来たタイマーを探し、inbox にイベントを入れる | 作らない。Service Bus の scheduled message を「起こす時計」にし、起きたメッセージを worker がストアと照合する（D4、16章）。待機中の料金がなく、期限からの遅れは秒単位 | 済（16章） |

記事のとおり、タイマー自身は run を起動せず、必ず inbox を通す。こうすると、イベントからの起動とタイマーからの起動が同じ経路を通り、同時実行の制御を inbox だけに任せられる。

他の候補も調べた。

- **Service Bus の scheduled messages**: 指定時刻に enqueue できる。キャンセルには SequenceNumber を使う。ただし繰り返しには対応しない。キャンセルと有効化がほぼ同時だと、キャンセルしても届くことがある。session を有効にしたキューで使えるかは公式ドキュメントに記述がなかったので試作で確かめ、使えた（16.4）。**M3 で採用した**（[出典](https://learn.microsoft.com/azure/service-bus-messaging/message-sequencing#scheduled-messages)、済）。
- **Foundry Routines**: cron（最短5分間隔、タイムゾーン指定が必須）、一度きりのタイマー、GitHub のイベント、Teams チャネルへの投稿を起点に、Foundry のエージェントを呼べる。分岐、人の承認、複雑な状態の管理には向かないと公式ドキュメント自身が書いている。Japan West では使えない（[出典](https://learn.microsoft.com/azure/foundry/agents/concepts/routines)、済）。
- **Foundry の reminder ツール（preview）**: hosted agent が自分で1分から30日後のフォローアップを設定できる（[出典](https://learn.microsoft.com/azure/foundry/agents/how-to/tools/reminder-tool)、抜粋）。

Timer ストアを自前にした理由は2つある（D4）。どの候補も inbox を経由させられること、そして特定の preview 機能に依存しないことである。M3 では、ストアが「どのタイマーがあり、次にいつ起きるか」の正本を持ち、Service Bus の scheduled message は「起こす」だけにした。1分ごとにストアを見る Scheduler は作らなかった（D4 の注記、16.5）。

### 4.5 Memory

記事の4種類を、プロジェクトごとのファイルとして Blob Storage に置く。

```text
memory/{tenantId}/{projectId}/
  charter.md             # プロジェクトの目的、メンバーとロール、承認者、守ること。記事の「指示」にあたる。毎回読み込む
  index.md               # notes/ の目次。毎回読み込む
  notes/*.md             # 決めたこと、慣習、誰が何に詳しいか、訂正から学んだこと
  members/{userId}.md    # メンバーごとの好み（連絡してよい時間帯など）。必要なときだけ読む
  reported.md            # チャネルにすでに伝えたこと。同じ話を二度しないため
  progress/{taskId}.md   # タスクごとの進み具合。次の run が続きから再開する
```

`charter.md` のメンバー表と承認者は、エージェントが書き換えてよい場所ではない。プロジェクトのオーナーが変更し、エージェントは読むだけにする。

- 保存するのは、後から調べ直せない情報だけにする。チケットやメールは ID とリンクだけを持つ。
- モデルには、そのプロジェクトの範囲だけを読み書きできるメモリツールとして見せる。パスの範囲外へのアクセスはツールの層で拒否する。
- 外部から来た内容（メール本文など）をそのまま memory に書かない。プロンプトインジェクションが次の run まで残るのを防ぐ。
- 過去の session を見直して memory を整理する処理（記事の dreaming）は v2 以降で扱う。
- Triage が `record` にした保留イベントは memory ではなく、別のストア（Cosmos DB）に置く。run の最初に、そのプロジェクトの未読の保留イベントを要約して渡し、読み終えたら既読にする。**M3 では、朝の brief（`include_pending` のタイマー）の run だけが読んで既読にする。** ほかの run には渡さない（毎回の run に渡すと、どの run が既読にするかを決める必要があるので、brief に絞った。広げるのは後の課題）。

### 4.6 Session（会話の記録）

1回の run の中のメッセージとツール呼び出しの記録である。以前の作業の続きにあたるイベント（承認の結果、メンバーの返信）は既存の session を再開し、それ以外は新しい session を始める。

D2 で hosted agent を選んだので、会話の記録は Foundry の **conversation** に置く（4.9）。worker はプロジェクトとタスクごとに conversation ID を Cosmos DB に保存し、続きの run ではその ID を渡す。長くなった会話は要約で置き換えると細部が失われるので、大事なことは run の中で memory に書く。

用語に注意する。この設計書の「session」は2つの意味で出てくる。Service Bus の session（プロジェクトごとの inbox）と、Foundry の session（hosted agent のサンドボックス）である。会話の記録は、どちらでもなく Foundry の conversation が持つ。

### 4.7 Permissions

記事で最もリスクが高いとされる部分である。人が見ていない間に、プロジェクトに与えられた権限で動くからである。

| 論点 | Azure での実装案 | 確認 |
|---|---|---|
| 資格情報をエージェントに渡さない | 副作用のあるツールは hosted agent の中では実行しない。関数呼び出しとして worker に返させ、worker が自分の Managed Identity で実行する（4.9）。外部 SaaS の秘密情報は Key Vault に置く。書き込みに使う秘密情報は worker だけが読み、読み取り専用のものだけを hosted agent に読ませる（GitHub の例は12.4）。どちらもモデルの文脈には一切入れない | 設計 |
| エージェントの ID | Foundry ではエージェントごとに Entra Agent ID（blueprint から作る特別なサービスプリンシパル）が作られる。ユーザーのトークンがあれば代理（OBO）で、バックグラウンドでは自分の ID で呼ぶ。モデル推論と session ストレージ以外へのアクセスは、RBAC で手動で付与する | 済 |
| ツールごとの可否 | ツールに `allow` / `require_approval` のポリシーを持たせる（M5 は `deny` を作っていない。持たないツールは、そもそも定義しない）。読み取りと下書きは `allow`、送信、支払い、削除、外部への書き込みは `require_approval` にする。M5 で `github_comment` と `github_set_assignees` が `require_approval`。**引数は承認待ちを作る前に検証し、通らなければ承認カードを出さず、エラーをモデルに返す** | 済（18.4） |
| 承認の流れ | deferred tool call として扱う。hosted agent が承認の要るツールを呼ぶと、その関数呼び出しが worker に返る。worker はそれを実行せずに、`Suspension`（中断した応答の ID、同じターンで実行済みの出力、承認待ちの呼び出し）として保存し、承認カードを outbox に書いて run を終える。保存と投稿と受領証は、同じパーティションの 1 回のトランザクショナルバッチで書く（承認待ちは `outbox` コンテナーの `type="suspension"`）。承認の結果は inbox の `approval_result` として戻る。worker は関所で確かめたうえでツールを実行し、承認待ちの呼び出しがすべて決まったら、**中断した応答から `previous_response_id` で分岐して**再開する（`conversation` は付けない。両方を渡すと 400、進んだ conversation に同じ出力を重ねると `failed` になる。18.4）。待っている間 worker は他のイベントを処理できる | 済（18.4） |
| 承認者 | 承認できる人はロールで決める。**変更（M5）: `charter.md` ではなく、`members`（Cosmos DB。プロジェクトごとの Entra オブジェクト ID とロール。管理者が `scripts/members.py` で登録）と、`config/approvals.yaml`（どのツールをどのロールが承認するか。プロジェクトごとの上書きもできる。公開してよい設定）で決める。** `charter.md` の「承認」の節は説明で、判断には使わない。**承認の関所は worker だけに置く（実行する側が確認する）。** 送る側（運用コンソール、将来のチャットアプリや Teams）はロールを確認せず、サインインした人の ID を `actor_id` にして `approval_result` を inbox に入れるだけ。worker は、`actor_id` が `members` にいなければ `not_member`、承認者のロールを持たなければ `missing_role` として拒否し、エージェントは呼ばない（呼び出しは `pending` のまま、拒否は記録され、スレッドに知らせる）。すでに決まった呼び出しへの承認は何も実行せず無視する。**既知の限界（信頼の境界）: worker は `actor_id` が本物の押した人であることを確かめない。送る側がそれを保証する前提で、inbox に書ける人（Service Bus の送信権限を持つ人やアプリ）は `actor_id` を偽れる。M5 の送る側は、運用コンソール（サインインしている人の az トークンの oid）と、チャットアプリ（Container Apps の組み込みの認証が検証した principal の oid だけ。本文の値は読まない。18.8）。Teams ボットを承認の入口にするときは、Entra のトークンを検証した ID だけを送る必要がある** | 済（18.4、18.8.4。限界は 18.6） |
| 承認の期限切れ | 承認待ちには期限（既定 72 時間。`config/approvals.yaml` の `expiry_hours`）がある。期限を過ぎたあとの承認は拒否し、Suspension を `expired` にしてスレッドに知らせる。**期限が来たら催促するか取り下げるかをエージェントに判断させるフォローアップのタイマーは、M5 では作っていない（18.6）** | 一部（期限の判定だけ。18.4 は単体テスト） |
| プロンプトインジェクション | 外部から来た内容は run の中で検査する。Azure AI Content Safety の Prompt Shields を候補とする | 未 |

承認待ちのために長く待ち続けるプロセスを作らないことが、この設計の要点である。run を終わらせて状態を保存すれば、Durable Functions のような待機の仕組みが要らなくなる。待機を Durable Functions で実装する場合は、外部イベントに必ずタイマーを並べること、イベントが少なくとも1回は届く前提で重複を除くことが必要になる（[出典](https://learn.microsoft.com/azure/durable-task/common/durable-task-human-interaction)、済）。

### 4.8 Outbox

| 論点 | Azure での実装案 | 確認 |
|---|---|---|
| 送る単位 | 途中経過は流さず、結果だけを送る | 設計 |
| 保存と配信 | run は Cosmos DB の outbox に書くだけにする。Dispatcher が配信し、失敗したら再試行する。**変更（M4、17章）: Change Feed ではなく Service Bus の `outbox` キューにした。** worker が outbox の行と受領証を1回のバッチで書いたあと、行ごとに配信の依頼（session = project_id）をキューに送る。dispatcher は同じイメージの別ロールで、KEDA で 0 から起きる。選んだ理由は 17.5 の（a）。Change Feed でも 0 から起こせる（Functions on Container Apps）ので、これは選択であって制約ではない | 済（17.4） |
| 重複を防ぐ | outbox の各メッセージに冪等キー（run ID と連番）をつける。run ID は、その run が受け取ったイベント ID の集合から決定的に作る（7章）。バッチが大きくなると run ID が変わるので、run の前に、イベントごとの受領証（`RunReceipt`）を引いて、処理済みのイベントは run し直さない。**チャットの配信は、メッセージ ID を指定した「なければ作る」なので、配信の直後に dispatcher が落ちて再配信されても、メッセージは 1 件のまま（exactly-once は、チャットのアダプターが冪等だから成り立つ）。将来の Teams のアダプターは、配信と送信済みの記録をひとつの操作にできないので、落ちる窓の中では at-least-once になる** | 済（17.4） |
| ペース配分 | 勤務時間外は送らずに溜め、まとめて送る。`reported.md` と照らし合わせて重複を除く | 設計 |
| Teams への送信（M4 では作らない。D5 の変更で、ChannelAdapter の裏に足せる形にした） | プロジェクトのチャネルに投稿する。アプリがそのチームにインストールされていることが前提で、管理者が Graph やアプリのポリシーで事前に入れられる。チャネルに新しいスレッドは作れるが、新しいチャネルやグループチャットは作れない。話題ごとにスレッドを立て、その conversationId を保存して続報はスレッドに返す。個人あての連絡は、その人にアプリが入っているか、アプリが入ったチームのメンバーであるときに送れる | 済 |
| レート制限 | アプリ単位でテナントあたり毎秒 50 件。会話あたりは毎秒 7 件、1 時間 1,800 件まで。429 などはジッター付きの指数バックオフで再試行する | 済 |
| SDK | Bot Framework SDK はアーカイブ済みで、サポートは 2025-12-31 に終わった。Teams SDK の `app.send` か、M365 Agents SDK の proactive API を使う | 抜粋 |

出典: [Send proactive messages](https://learn.microsoft.com/microsoftteams/platform/bots/how-to/conversations/send-proactive-messages)、[Rate limits](https://learn.microsoft.com/microsoftteams/platform/bots/how-to/rate-limit)、[Agents SDK proactive](https://learn.microsoft.com/microsoft-365/agents-sdk/proactive-overview)

未確認の点がある。Foundry から Teams に公開したエージェントが、自分から会話を始められるかを書いた公式ドキュメントが見つからなかった。公開機能のドキュメントにあるのは、受け取ったメッセージへの返信だけである。そこで送信側は、Foundry とは別の Teams ボット（M365 Agents SDK）として作る案を基本にする。

### 4.9 エージェント本体（Foundry hosted agent）

D2 の決定により、エージェント本体は Foundry の hosted agent にする。記事の Managed Agents が「頭脳と手足を切り離す」と書いている構成を、Azure で組む形になる。

- **頭脳（hosted agent）**: モデルとの対話のループと、読み取り専用のツールを持つ。Agent Framework（Python）で書いたコンテナを Foundry にデプロイする。
- **手足（worker）**: inbox、timers、memory、権限の関所、outbox を持つ。Container Apps で動く。

#### 確かめた事実

| 事実 | 確認 |
|---|---|
| hosted agent は GA（`azure-ai-projects` 2.3.0 以降の GA の v1 API）。Japan East で使える | 抜粋 |
| エージェントごとに専用のエンドポイント（`{project}/agents/{name}/endpoint/protocols/openai/responses`）がある。呼び出し元には **Foundry Agent Consumer** ロールを付け、`https://ai.azure.com/.default` のトークンで呼ぶ | 抜粋 |
| Responses の protocol では、会話の履歴を conversation ID で Foundry が保存する。conversation を使うと、同じサンドボックスが自動で使い回される | 抜粋 |
| 関数呼び出しは `function_call` として呼び出し元に返る。呼び出し元が実行し、`function_call_output` を同じ conversation に渡すと続きが動く | 済（2026-12-10 に Japan East で実測。M1 の試作） |
| worker 側のツールは、agent のコードに実装なしの関数ツール（Agent Framework の `FunctionTool`、`func` なし）として宣言する。呼び出しのたびにリクエストの `tools` で渡したツールは、モデルには見えるが、ホストがコンテナの中で実行しようとして「関数がない」というエラーになり、呼び出し元には返らない | 済（実測） |
| コンテナの中で実行するツールと混ぜると、1つの応答の中に、組になった `function_call` と `function_call_output`（中で実行したもの）と、組のない `function_call`（worker に返すもの）が並ぶ。応答の `status` は `completed` のままなので、worker は組のない `function_call` の有無で保留を判定する | 済（実測） |
| session を `:stop` で止めて約13分おいても、同じ conversation に `function_call_output` を渡すと同じ `agent_session_id` で再開した。session の `expires_at` は最後のアクセスから30日で、アクセスのたびに延びる。日単位の再開はまだ確かめていない | 済（分単位を実測） |
| エージェントには専用の Entra Agent ID がつく。モデル推論と session ストレージ以外のリソースへのアクセスは、RBAC で付与する | 済 |
| アイドル時間（既定15分、2〜240分で設定できる）を過ぎるとサンドボックスは停止し、状態は保存される。30日間使われない session は削除される | 済 |
| 課金は session ごとに、割り当てた CPU とメモリに対して、停止するまでの時間でかかる。アイドル中も停止までは課金される。session を明示的に止めると課金も止まる | 抜粋 |

出典: [Hosted agents](https://learn.microsoft.com/azure/foundry/agents/concepts/hosted-agents)、[Manage hosted sessions](https://learn.microsoft.com/azure/foundry/agents/how-to/manage-hosted-sessions)、[Function calling](https://learn.microsoft.com/azure/foundry/agents/how-to/tools/function-calling)、[Migrate hosted agents](https://learn.microsoft.com/azure/foundry/agents/how-to/migrate-hosted-agent-preview)、[Agent Framework を hosted agent にする](https://learn.microsoft.com/azure/foundry/how-to/develop/framework-hosted-agents)、[コードから hosted agent をデプロイ](https://learn.microsoft.com/azure/foundry/agents/how-to/deploy-hosted-agent-code)、[hosted agent の権限](https://learn.microsoft.com/azure/foundry/agents/concepts/hosted-agent-permissions)

#### ツールの置き場所

| ツール | 実行する場所 | 実行する ID | 理由 |
|---|---|---|---|
| 読み取り（監視データの照会、チケットの参照など） | hosted agent の中 | Entra Agent ID（読み取りロールだけを付与） | 副作用がないので、往復を減らしてエージェントの中で完結させる |
| memory の読み書き | worker（関数呼び出しとして返す） | worker の Managed Identity | プロジェクトの範囲に閉じる制御を worker の1か所に集める。hosted agent の ID に全プロジェクトの memory への権限を持たせない |
| 副作用のある操作（送信、書き込み、削除） | worker（関数呼び出しとして返す） | worker の Managed Identity | 権限の関所を worker の1か所に集める。承認が要るものはここで止める |
| timers、担当割り当て、outbox への書き込み | worker（関数呼び出しとして返す） | worker の Managed Identity | 実行基盤の状態を書き換えるので、worker が持つ |

こうすると D6 も決まる。読み取りは Entra Agent ID、それ以外はすべて worker の Managed Identity で行う。

#### 1回の run の進め方

1. worker が inbox からイベントの束を受け取り、memory と保留イベントを読む。
2. worker が hosted agent を呼ぶ。続きの run なら conversation ID を渡す。入力には、イベントの束と memory の要約を入れる。worker 側のツールの定義は agent の version に固定してあるので、入力には入れない。ツールの集合を変えるときは、新しい version をデプロイする。
3. hosted agent が worker 側のツールを呼ぶと、組のない `function_call` が返る。worker は権限ポリシーを見て、`allow` なら実行して結果を返し、`require_approval` なら Suspension として保存して run を終える（4.7、18章）。
4. hosted agent が最終の応答を返したら、worker は session を止めてアイドル中の課金を切る。

#### 注意点

- **プロジェクトの分離**: worker は1つの Managed Identity で全プロジェクト分を呼ぶ。そのため、Foundry 側から見ると全部が同じ呼び出し元になる。どの conversation がどのプロジェクトのものかは worker が管理し、別のプロジェクトの conversation ID を渡さないことを保証する。Foundry には呼び出し元ごとに session を分離する仕組みもあるので、使えるかを試作で確かめる（[出典](https://learn.microsoft.com/azure/foundry/agents/how-to/isolate-sessions-per-user)）。
- **承認の期限と30日**: 30日間使われない session は削除される。承認待ちが30日を超えないよう、承認の期限は最長でも数日にする。
- **ツールのループ**: 1回の run で関数呼び出しの往復が何度も起きうるので、run あたりの往復の上限を決めておく。

## 5. run の流れ

承認を挟む典型的な流れを示す。

```mermaid
sequenceDiagram
  autonumber
  participant Src as イベント源
  participant IF as Event Gateway
  participant TR as Triage
  participant SB as Inbox (Service Bus)
  participant W as Worker
  participant HA as Hosted agent (Foundry)
  participant MEM as Memory
  participant OB as Outbox
  participant U as メンバー (Teams チャネル)
  participant TS as Timer ストア

  Src->>IF: CloudEvent（HTTP）
  IF-->>Src: 202 Accepted
  IF->>TR: events キュー経由
  TR->>TR: 重複・ルーティング・ルール・判断モデル
  TR->>SB: wake と判断したら InboxEvent (session=projectId)
  SB->>W: session のロックを取得し、溜まった分をまとめて受信
  W->>MEM: charter / index / reported / progress を読む
  W->>HA: イベント + memory の要約（新しい conversation）
  HA->>HA: 読み取りツールを自分の中で実行（Entra Agent ID）
  HA-->>W: function_call（送信 = require_approval）
  W->>W: PendingToolCall として保存（実行しない）
  W->>OB: ApprovalRequest（承認カード）
  W->>TS: 承認期限のフォローアップを設定
  W->>MEM: progress を更新
  W->>HA: session を止める（課金を切る）
  W->>SB: complete（run 終了）
  OB->>U: 承認カード
  U->>SB: 承認（Teams ボット経由。Triage は通さない）
  SB->>W: 次の run
  W->>W: 保留していたツールを実行（worker の Managed Identity）
  W->>HA: function_call_output（同じ conversation）
  HA-->>W: 最終の応答
  W->>TS: フォローアップを取り消す
  W->>OB: 結果の報告
  W->>MEM: reported と progress を更新
```

## 6. 中心になるデータの形

コードを書く前に決めておく型である。実装では Pydantic で表す。

```python
class GatewayEvent:          # Event Gateway が受け付けた CloudEvent
    source: str              # 送り元。ソース登録簿の ID と一致する
    id: str                  # 送り元が振った ID。source と組で一意
    type: str                # "com.contoso.ticket.updated" など
    subject: str | None      # 対象（チケット番号、リソース ID など）
    time: datetime
    data: dict | None        # 外部から来た内容。信頼しない
    data_ref: str | None     # 大きいときは Blob への参照

class Assignment:            # どのイベントをどのプロジェクトが担当するか
    assignment_id: str
    project_id: str
    created_by: Literal["admin", "agent"]  # agent のものはオーナーの承認が要る
    status: Literal["proposed", "active", "retired"]
    source: str
    type_pattern: str        # "com.contoso.ticket.*" など
    filter: dict             # subject や data の条件
    rule: Literal["always_wake", "always_ignore", "triage"]
    correlation_key: str | None  # 嵐を抑えるときにまとめる単位
    expires_at: datetime | None

class TriageDecision:        # Triage の判断。判断ログに全件残す
    event_key: str           # source + id
    project_id: str
    decision: Literal["wake", "record", "ignore"]
    decided_by: Literal["dedupe", "rule", "model"]
    rule_id: str | None      # ルールで決まったときのルール
    ruleset_version: str     # そのとき使ったルール集合の版
    probabilities: dict | None  # モデルで決めたときの wake / record / ignore の確率
    urgency: Literal["high", "normal", "low"]
    reason: str              # ルールなら rule_id、モデルなら確率の要約

class TriageRule:
    rule_id: str
    layer: Literal["org", "project", "learned"]  # 上の層を下の層は上書きできない
    owner: str               # 管理者、プロジェクトのオーナー、または提案したジョブ
    match: dict              # source、type、subject、data の条件
    action: Literal["wake", "record", "ignore", "collapse"]
    status: Literal["proposed", "active", "retired"]
    approved_by: str | None
    expires_at: datetime | None  # learned は必須

class InboxEvent:
    event_id: str            # 冪等キー。同じ ID は二度処理しない
    tenant_id: str
    project_id: str          # Service Bus の SessionId になる
    kind: Literal["source", "timer", "member_message", "approval_result"]
    actor_id: str | None     # member_message と approval_result のときの発言者・承認者
    source: str              # "triage", "timer.followup", "teams" など
    session_id: str | None   # 既存の session を再開するときに指定する
    event_key: str | None    # kind = source のとき、元の GatewayEvent
    urgency: Literal["high", "normal", "low"]
    received_at: datetime

class Timer:                 # M3 で作った形は 16.2。ここは当初のスケッチ
    timer_id: str
    project_id: str
    kind: Literal["followup", "schedule"]
    due_at: datetime
    recurrence: str | None   # schedule のときの cron とタイムゾーン
    session_id: str | None   # followup のときに再開する session
    note: str                # 起きたときにエージェントへ渡す説明
    status: Literal["pending", "fired", "cancelled"]

class Suspension:            # 承認待ち。outbox コンテナーの type = "suspension"（M5。18.2）
    id: str                  # "susp-<run_id>"
    project_id: str
    run_id: str
    response_id: str         # 中断した応答。承認が出そろったら、ここから分岐して再開する
    ready_outputs: list      # 同じターンで実行済みの呼び出しの出力
    calls: list[GatedCall]
    status: Literal["waiting", "resumed", "expired"]
    expires_at: datetime

class GatedCall:             # Suspension の中の、承認待ちの1件
    call_id: str             # モデルが振った ID。模擬の GitHub の冪等キーにもなる
    tool: str
    arguments: str           # JSON。承認カードもコンソールの一覧も、これだけから作る
    approver_role: str       # config/approvals.yaml で引く（charter.md ではない）
    thread_key: str          # 結果を知らせるスレッド
    status: Literal["pending", "approved", "rejected"]
    decided_by: str | None
    denials: list            # 拒否の記録（not_member、missing_role）。拒否しても pending のまま

class OutboxMessage:
    message_id: str          # 冪等キー（run_id + 連番）
    project_id: str
    channel: Literal["teams_channel", "teams_personal", "email"]
    thread_id: str | None    # 続報を返すチャネルのスレッド
    mentions: list[str]      # メンションするメンバー
    kind: Literal["notify", "approval_request", "digest"]
    body: dict               # Adaptive Card など
    not_before: datetime     # 勤務時間外の送信を後ろにずらす
    status: Literal["pending", "sent", "failed"]
```

M2 で作った型は、上のスケッチから次の点が違う（15.2）。`GatewayEvent` は CloudEvents 1.0 の必須項目 `specversion` を持つ。`TriageDecision` は `id`、`tenant_id`、`status`（`decided`、`delivered`）、`sequence_number`、`confidence`、`event_type`、`subject`、`received_at`、`decided_at` を持ち、`probabilities` はモデルが返した値そのままの辞書（`wake`、`record`、`ignore` の確率）である。`Assignment` は GitHub の repo 単位の `repos` を持つ（M2 は管理者が登録した有効なものだけ）。`TriageRule` の `match` は、`type` のパターンと、`data` のドット区切りパスへの条件（`equals`、`one_of`、`contains`、`endswith`、`same_as`、`exists`）で、`action` に `triage`（モデルに回す）がある。

M6 で作った `TriageDecision` は、`ruleset_version` を `<組織の版>+<プロジェクトの版>` の形にし、`org_version`、`project_version`、`model_choice`（モデルが選んだ判断そのもの）を足した。`TriageRule` の `layer` は `org`、`project`、`learned` で、`learned` は `expires_at` が必須（19.2）。`RuleSet` は組織のルールだけを持ち、プロジェクトのルールは `ProjectRules`（Cosmos DB の `rulesets` から読む）に分けた。

M4 で作った `OutboxMessage` は、上のスケッチと違う（17.2）。`message_id` は `id` で、`<run_id>-<連番 2 桁>`。`channel` は `chat` だけ。`thread_id`、`mentions`、`kind`、`body`、`not_before` は持たず、代わりに `thread_key`（エージェントが付ける話題の名前）と `text`、`run_id`、`seq`、`created_at`、`attempts`、`sent_at`、`last_error` を持つ。同じコンテナーに、run が受け取ったイベントごとの処理済みの印として `RunReceipt` を置く。勤務時間外の送信の遅延（`not_before`）は M4 に入れていない。

M5 で作った承認待ちは、上のスケッチの `PendingToolCall` が `Suspension` と `GatedCall` に分かれた（18.2、18.5）。`PendingToolCall.session_id` と `reason` は持たない（応答の鎖で持つ、理由は承認カードに出る引数で足りる）。`InboxEvent` は `approval_result` のとき `actor_id`、`suspension_id`、`call_id`、`decision` が必須。

M3 で作った `Timer` は、上のスケッチの `due_at` と `status: pending / fired` を持たない。起きる回ごとに乱数の `arm_token` を振り、`armed_*`（いま予約している回）、`fired_*`（最後に受けた回）、`completed_token`（run が終わった回）で回を管理する（16.2）。`InboxEvent` は `timer_id`、`arm_token`、`due_at` を持つ（`kind` が `timer` のときだけ）。followup が再開する `session_id` は持たない（followup は新しい run を始める）。

## 7. 品質の考え方

pstack の原則のうち、この設計に特に効くものを書いておく。

- **Make Operations Idempotent**: worker が run の途中で落ちても、イベントは inbox に残っていて再処理される。外部への書き込みは、承認済みの PendingToolCall の call_id を冪等キーにして、二重に実行しない。outbox に書いた後、complete する前に落ちる場合もある。この場合は同じイベントの束で run がやり直されるので、run ID をイベント ID の集合から決定的に作っておけば、outbox の冪等キーが一致して二重送信にならない。run ID を乱数で作るとこの保証が崩れる。
- **Separate Before Serializing Shared State**: 同じプロジェクトの memory を2つの run が同時に書かないよう、session のロックで共有そのものをなくす。
- **Boundary Discipline**: 外から来た payload は Ingest と run の入口で検証し、内側では型を信じる。
- **Prove It Works**: マイルストーンごとに、エミュレーターか Azure 上で end-to-end に動かして確かめる。

通知の量は評価で調整する。記録した過去のイベントを再生し、「本当に知らせるべきだったか」の正解ラベルと照らして、適合率（うるさすぎないか）と再現率（見逃していないか）を測る。まずは適合率を優先する。

## 8. マイルストーン（案）

| # | 内容 | 完了の確かめ方 |
|---|---|---|
| M0 | リポジトリの骨組み、Bicep / azd、CI | `azd provision` が通る |
| M1（済。14章） | Inbox、Worker、hosted agent（memory の読み書き、関数呼び出しの往復） | 最初に、関数呼び出しで止めて後から再開できることを確かめる。2件のイベントが1回の run にまとまる。worker を落としてもイベントが再処理される |
| M2（済。15章） | Event Gateway、Triage、運用コンソール（イベント送信とタイムライン） | 運用コンソールから GitHub の webhook と同じ形の CloudEvent を送ると、ルールで決まるものは決まり、決まらないものはモデルが判断する。GitHub の署名検証が通る。同じイベントを2回送っても1回しか処理されない。判断ログに全件が残る |
| M3（済。16章） | Timers（Follow-up、Schedule） | 毎朝の brief が届き、保留イベントがまとめて報告される。フォローアップが期限どおりに起きる |
| M4（済。17章。ユーザーの決定 2026-12-12 で、Teams ボットから専用のチャットアプリに変えた。9章 D5） | Outbox、Dispatcher、チャットの保存先（`chat`）、メンバーが使うチャットアプリ。単位 a と単位 b | (1) プロジェクトのチャットのチャネルに、エージェントの通知が届く。(2) 同じ話題の続報は、同じスレッドに返る（エージェントが同じ `thread_key` を選ぶかはモデルしだい。17.4）。(3) メンバーがスレッドに書くと、エージェントが同じスレッドに返事する。(4) 配信が一時的に失敗しても（429 相当を N 回注入）、配信の途中で dispatcher が落ちても（配信の直後、`sent` を書く前）、再試行で 1 回だけ届く。429 は外から来ないので、障害を注入して確かめる。受領証により、再配信されたバッチでも同じ通知を 2 回出さないことも、この条件の一部として単体テストで確かめた |
| M5（済。18章。単位 A、B。ロールの出どころは `members` と `config/approvals.yaml`、実行は模擬の GitHub） | 承認の流れ（deferred tool call） | 承認者のロールを持つ人が承認すると、保留していた操作が1回だけ実行される。ロールのない人が押しても実行されない。運用コンソールからの承認も同じ。**M5 では、実行先は模擬の GitHub（Cosmos DB の `github_sim`）で、承認の入口は運用コンソールとチャットアプリのカードのボタン（18.8）。本物の GitHub への書き込みは M7** |
| M6（単位 A と B は済。19章） | ルールの更新（提案、影の評価、版と切り戻し） | 判断ログを再生して、新しいルールで判断が変わるイベントの一覧が出る。前の版に戻すと判断も戻る |
| M7（単位 A1、A2、B1、B2、C は済。20章。評価は 20.32。12.1 の朝の brief のマイルストーンとレビュアーのメンションも 12-15 の brief で確かめた（20.25）。M7 は済。単位 D のブログは、2026-12-15 に利用者が不要と決めたので書かない） | ユースケース（開発プロジェクトの進行管理）の実装 | デモ用リポジトリで12.1のシナリオがすべて動く。12.7の評価で、Triage とエージェントそれぞれの適合率と再現率を出す |
| M8（作業中。21章。21.14 は 2026-12-15 に決まった。単位 1 から作る） | 模擬の職場（自動車の製品設計と生産技術、技術伝承）と、そこでの実運用の土台 | 模擬の職場が 5 営業日続けて人手なしで動き、その週の 21.9 の指標が出る。封印週で前と後の版を比べ、事前に書いた基準で採否を判定できる（21.1） |

## 9. 決定事項と未決事項

### 決定事項（2026-12-09）

| ID | 論点 | 決定 | 補足 |
|---|---|---|---|
| D1 | ブログの事例にするユースケース | チーム・プロジェクトのエージェント。題材は開発プロジェクトの進行管理（GitHub） | エンジニアの読者にわかりやすい。詳細は12章。**注記（2026-12-15、ユーザーの決定）: ブログは書かない。M8 からの題材は D12** |
| D2 | エージェントの実行方式 | Foundry の hosted agent を worker から呼ぶ | 頭脳は hosted agent、手足は worker に分ける（4.9） |
| D3 | モデルとリージョン | Japan East、Global Standard | Japan East の Global Standard では gpt-6.2-sol と gpt-6.2-astra が使える（[出典](https://learn.microsoft.com/azure/foundry/foundry-models/concepts/models-sold-directly-by-azure-region-availability)、抜粋）。Global Standard では推論が Japan East 以外のリージョンで処理されることがある。データの所在に要件がある顧客向けには Data Zone Standard に切り替えられるよう、デプロイの種類は Bicep のパラメーターにする |
| D4 | Timers の実装 | 自前の Timer ストアと、Service Bus の scheduled message（起こす時計） | 理由は 4.4。**注記（2026-12-11、ユーザーの決定）: 当初の決定は「自前の Timer ストアと、1分ごとにストアを見る Scheduler」だったが、Service Bus の scheduled message に変えた。理由は、待機中の料金がかからないこと（Scheduler は毎分コンテナーを起こす）、期限からの遅れが秒単位になること、動かすプロセスが1つ減ること。ストアは正本のまま残し、scheduled message は起こすだけにする。代わりに、arm が失われたとき（キューの作り直しなど）にその回が起きない弱点があり、`timers sync`（冪等）で arm し直す（16.5）** |
| D5 | 通知と承認の経路 | 専用のチャットアプリ（Cosmos DB の `chat` を読み書きする Web 画面。Entra ID でサインイン）。Teams ボットは `ChannelAdapter` の裏に足せる形で残す。**注記（2026-12-12、ユーザーの決定）: 当初の決定は「Teams ボット（M365 Agents SDK）」で、補足は「アプリを事前にインストールする管理者の作業が要る」だった。Azure のテナント（既定のディレクトリ）に Microsoft 365 のライセンスがなく Teams を使えないため、配信先を専用のチャットアプリにした。Dispatcher は `ChannelAdapter` を通して配信するので、Teams のアダプターは、チャット以外のチャネルとして後から足せる** | Teams のアダプターは、配信の直後に落ちる窓の中では at-least-once になる（4.8）。承認の経路（M5）は、チャットアプリでどう出すかをそのとき決める。**M5 では、承認の入口を運用コンソールだけにした（チャットアプリはカードの文面を表示するだけで、ボタンはない。18.5 の（l））** |
| D6 | 下流 API を呼ぶ ID | 読み取りは hosted agent の Entra Agent ID、それ以外は worker の Managed Identity | D2 の決定に合わせて決めた（4.9） |
| D7 | 実行基盤のホスティング | Container Apps | KEDA の azure-servicebus スケーラーでスケールし、認証に Managed Identity を使う |
| D8 | Event Gateway の前段 | API Management + Ingest Function | 社内向けの Entra 認証と送り元ごとの流量制限は API Management、SaaS ごとの署名検証と正規化は Function で行う。**注記（2026-12-11、ユーザーの決定）: M2 では API Management を後回しにし、Ingest は Azure Functions ではなく Container Apps（worker と同じイメージと環境）で動かして GitHub の webhook を直接受ける。API Management を前に置くのは、社内システムをつなぐとき** |
| D9 | Triage の判断モデル | gpt-6-luna の Decisions API。ルール案の文章づくりも同じデプロイで行う | 文章を書かずに選択肢ごとの確率を返す。エージェントと同じ Global Standard で Japan East に置け、OpenAI SDK のまま呼べる。Microsoft-Decision-1.1 は Japan East では Data Zone Standard だけで、推奨リージョン（Australia East）へ回されるので見送った。Decisions API は展開中なので、Japan East で使えるかは試作で確かめる。使えなければ Decision-1.1 に切り替える（[Decisions API](https://learn.microsoft.com/azure/foundry/openai/how-to/decisions)、[リージョン](https://learn.microsoft.com/azure/foundry/foundry-models/concepts/models-sold-directly-by-azure-region-availability)、[Decision-1.1](https://learn.microsoft.com/azure/foundry/foundry-models/how-to/use-foundry-models-microsoft-decision)） |
| D10 | 担当割り当てを誰が変えられるか | 管理者が登録する。エージェントも追加・削除の案を作れる | エージェントの案は、プロジェクトのオーナーが承認したら有効になる。範囲はそのプロジェクトに限る |
| D11 | ルールの更新をどこまで自動にするか | すべて人が承認する。M6 では、有効化できるのは `config/approvals.yaml` の `rules_activate`（既定は `leader`）のロールを持つ人。ただし、これは誤操作を防ぐためのもので、安全の境界ではない（19.6） | 判断ログが溜まり、影の評価の精度が確かめられてから見直す |
| D12 | M8 からの題材と動かし方（2026-12-15、ユーザーの決定） | 自動車の製品設計と生産技術での、暗黙知の形式知化による技術伝承。LLM が演じる役（ベテラン、新人、品質保証など）が毎日イベントを出す「模擬の職場」で実運用し、継続的に改善する。入口は新しいイベント源に合わせて作り直す | 評価の軸はプロアクティブなアシスタントとしての自然さ（通知、記憶、成果物）。設計の案と決め所は21章 |

### 未決事項

なし。試作の結果しだいで見直すものは10章に書いた。

## 10. 試作で確かめること

- 済（2026-12-10）: Service Bus の session を有効にしたキューで、セッション単位にまとめて受信できた（2件を1回の run に。14.4）。ロック（1分）より長い150秒の run でも、`AutoLockRenewer` で session のロックを保って complete できた。分単位の長い run（数分から十数分）は、まだ確かめていない
- ローカル開発に Service Bus エミュレーターを使えるか（M1 は試していない。M1 のローカル確認は Azure の Service Bus に自分の Entra ID で入って行った）。エミュレーターは Docker で動き、Windows では WSL が要る。Entra ID 連携はなく、メッセージの TTL は既定で1時間である。session への対応はドキュメントに明記がないので、実際に試す（[出典](https://learn.microsoft.com/azure/service-bus-messaging/overview-emulator)、抜粋）
- outbox に書いた後、complete する前に worker を止め、再処理で二重送信にならないことを確かめる
- 同じアラートを短時間に大量に送り、Triage が correlation key で1件にまとめて起こすことを確かめる（嵐の抑制）
- イベントの `data` にエージェントへの指示を埋め込んだ場合に、Triage の判断が `wake` 以外の副作用を起こさないことを確かめる
- Teams ボットから、プロジェクトのチャネルに proactive に承認カードを投稿し、承認者のロールを持つメンバーが押した結果だけを受け付けられるか
- 済（2026-12-10）: hosted agent で、worker 側のツールの呼び出しが `function_call` として呼び出し元に返り、session を止めて約13分後に `function_call_output` を渡して再開できた。D2 は維持する。ただし、ツールの定義は呼び出しのたびに渡せず、agent の version に固定する（4.9）
- 数日後に `function_call_output` を渡して再開できるか（分単位までしか確かめていない）
- 済（2026-12-10）: worker の Managed Identity に Foundry Agent Consumer だけを付けて、conversation の作成と応答、memory の往復が通った。session の `:stop` も通ったと見られる（警告が出ず、session の最終アクセス時刻が run の終わりと一致。直接の応答は未確認）。デプロイに Foundry Project Manager が要るかは未確認（デプロイは Owner で行った）。エージェント単位のスコープは Bicep で書けないので、プロジェクトのスコープで付けた（14章）
- worker の Managed Identity 1つで全プロジェクト分を呼ぶ構成で、Foundry の呼び出し元ごとの session 分離を使えるか
- gpt-6-luna の Decisions API が Japan East のデプロイで使えるか。Triage のイベントで、しきい値をいくつにすれば見逃しとうるささの釣り合いが取れるか

## 11. UI と試し方

このエージェントは、人が話しかけて始まるのではなく、自分から知らせに来る。そのため、チャット画面を自作するより、人が普段いる場所に出ていくことと、裏で何が起きたかを見えるようにすることが大事になる。UI は次の3つを組み合わせる。

| UI | 役割 | 使う場面 |
|---|---|---|
| 専用のチャットアプリ（本番の画面。M4 の単位 b で作った。17章） | エージェントがプロジェクトのスレッドに知らせる。メンバーはスレッドに書いて頼みごとをする。承認は、スレッドに出るカードのボタンで出す（M5。18.8）。Teams は ChannelAdapter の裏に足せる | 本番、ブログのデモ |
| 運用コンソール（自作の Web 画面） | テスト用のイベントを送る。Triage の判断と確率、run の流れ、outbox、承認待ち、ルールの版を時系列で見る | 開発、デバッグ、ブログの図 |
| Microsoft 365 Agents Playground（ローカル） | Teams のテナントなしで、ボットの応答と Adaptive Card をブラウザーで試す | 開発中の Teams ボットの確認 |

### Teams を本番の画面にする理由（2026-12-12 に変更）

**注記（2026-12-12、ユーザーの決定）: 本番の画面は、Teams ではなく専用のチャットアプリにした（9章 D5）。** 以下は、Teams を本番の画面にすると考えていたときの理由で、Teams のアダプターを後から足すときの前提として残す。単位 b で、チャットアプリを作った（17章）。サインインは Container Apps 組み込みの認証（Easy Auth）で、このディレクトリでサインインできる人なら全プロジェクトを読み書きできる。ロールは M5。

- チームの仕事はチャネルで動いているので、エージェントもそこに出ていくのが自然である。
- 承認カード（Adaptive Card）をチャネルに出せる。ボットはカードを押した人の ID を受け取れるので、承認者のロールを持つ人が押したときだけ受け付ける。
- アプリをチームにインストールしておけば、チャネルに自分から投稿できる。チャネルに新しいスレッドは作れるが、新しいチャネルやグループチャットは作れない（[出典](https://learn.microsoft.com/microsoftteams/platform/bots/how-to/conversations/send-proactive-messages)、済）。

### Microsoft 365 Copilot を使わない理由

Microsoft 365 Copilot の会話には、エージェントから自分で知らせることができない。Microsoft Q&A の回答にそう書かれているが、公式のドキュメントでは確かめられていない。いずれにしてもプロアクティブに知らせる経路には使えないので、v1 では扱わない。Copilot からの「このプロジェクトの状況は？」のような問い合わせに答えるのは、v2 以降の候補にする。

### 運用コンソールを作る理由

- Teams の画面には、エージェントが知らせた結果しか出ない。Triage がなぜ起こさなかったのか、run の中で何が起きたのかは見えない。開発と調整には、それが見える画面が要る。
- GitHub でこのリポジトリを試す読者の多くは、Teams のテナントにアプリを入れる管理者の権限を持っていない。運用コンソールがあれば、Teams なしでもイベントを送って結果を確かめられる。そのため、運用コンソールにも承認ボタンをつけて、Teams の代わりに承認できるようにする。承認するには Entra ID でサインインし、Teams と同じロールの確認を通す（4.7）。
- ブログの図や画面は、運用コンソールで撮るのがわかりやすい。

運用コンソールはチャット画面ではない。主な画面は次の4つにする。

1. **イベント送信**: CloudEvent の雛形を選んで送る。アラートの嵐を再現するために、同じイベントをまとめて送る機能もつける。
2. **タイムライン**: 1つのイベントが、Gateway、Triage、inbox、run、outbox のどこまで進んだかを追う。Triage の判断と確率もここに出す。
3. **承認待ち**: 承認待ちの操作の一覧と、承認・却下のボタン。
4. **ルール**: ルールの版、提案中のルール、影の評価の結果。有効化と切り戻しのボタンもある（M6 の単位 B で作った。19.8）。

### 試す順番

1. **ローカル**: Service Bus エミュレーター、Azurite、Cosmos DB エミュレーターで基盤を動かし、運用コンソールからイベントを送る。Teams ボットは Agents Playground で試す。Agents Playground はテナントもアプリの登録も要らず、チャネルのスコープも模擬できる（[出典](https://learn.microsoft.com/microsoftteams/platform/bots/how-to/debug/locally-with-an-ide)、抜粋）。
2. **Azure**: `azd up` で Azure にデプロイし、運用コンソールから試す。
3. **Teams**: 開発用のテナントにアプリを入れ、プロジェクトのチャネルで通知と承認を試す。

### ユースケースの候補（D1）

3つの候補を比べ、(b) に決めた（12章）。

| 候補 | エージェントがすること | イベントの源 | 承認が要る操作の例 | 再現しやすさ |
|---|---|---|---|---|
| (a) 運用チームの一次対応 | アラートを受けて調査し、原因の見立てと対応案をチャネルに出す。同じアラートの嵐は1件にまとめる | Azure Monitor のアラート、デプロイの記録、チケット | 再起動やスケールの実行、障害の顧客向け告知 | 高い。Azure の中で完結し、テスト用のアラートを自分で起こせる |
| (b) 開発プロジェクトの進行管理 | 止まっている PR、期限が危ないタスク、担当者のいない課題を見つけ、朝にまとめて知らせる | GitHub か Azure DevOps、CI、カレンダー | 担当の割り当て直し、関係者への遅延の連絡 | 高い。公開リポジトリで再現できる |
| (c) 顧客導入プロジェクトの見張り | 顧客からの問い合わせ、チケット、契約上の期限を見て、対応漏れやエスカレーションの兆しを知らせる | CRM、チケット、メール | 顧客への返信、エスカレーション | 低い。業務システムの模擬が要る |

(b) を選んだのは、エンジニアの読者にとって PR、レビュー、CI、Issue が毎日触れるもので、エージェントの働きがすぐ伝わるからである。公開リポジトリと GitHub の webhook で再現できる。(a) の運用チームの一次対応は、2つめの事例の候補として残す。

## 12. ユースケース: 開発プロジェクトの進行管理

D1 の決定により、M7 までのユースケースは開発プロジェクトの進行管理にする。エンジニアの読者にとって、PR、レビュー、CI、Issue は毎日触れるものなので、エージェントが何をしているかがすぐわかる。

### 12.1 シナリオ

開発チームの Teams チャネルに、プロジェクトのエージェントが1体いる。エージェントは GitHub の動きを見張り、チームが気づきにくいことだけを知らせる。

| 場面 | きっかけ | エージェントがすること |
|---|---|---|
| 朝の brief | 平日の朝9時（Schedule） | 前日からの動きをまとめてチャネルに出す。マージされた PR、レビュー待ちが長い PR、main の CI の状態、マイルストーンに間に合いそうにない Issue、担当者のいない優先度の高い Issue |
| main の CI が落ちた | `workflow_run` の失敗（すぐ起こす） | 落ちたジョブのログを読み、原因の見立てと、落とした可能性の高い変更をチャネルに出す。直前の PR の作者をメンションする |
| 優先度の高い Issue に担当者がいない | `P0` ラベルの Issue が作られた | 内容と、詳しそうなメンバー（過去に近いファイルを触った人）をチャネルに出す。担当の割り当ては承認を得てから行う |
| レビューが止まっている | 朝の brief、またはエージェントが設定したフォローアップ | レビュー待ちが取り決めの時間（例：24時間）を超えた PR を挙げ、レビュアーをメンションする。レビュアーの付け替えは承認を得てから行う |
| 重大な脆弱性の警告 | Dependabot の重大度 critical の警告 | 組織の必須ルールで必ず起こす。影響する依存と、修正版の有無をチャネルに出す |
| メンバーからの依頼 | チャネルでのメンション | 「今週のリリースに入りそうな PR は？」のような問いに答える。「この PR の様子を明日も見ておいて」と言われたら、フォローアップを設定する |

チャネルへの投稿は、このエージェントの普段の出力なので承認は要らない。GitHub への書き込みや、チームの外への連絡は承認を求める。

### 12.2 イベントの源と担当割り当て

- **GitHub の webhook**: GitHub App を組織かリポジトリに入れ、webhook を Event Gateway に送る。webhook のイベント名と署名のヘッダーは、M2 で GitHub のドキュメントに照らして確かめた（15.7）。GitHub App の権限の名前とイベントの対応は、M7 の単位 A1 で GitHub のドキュメントに照らして確かめた（20.7。manifest がその名前を受けるかは未確認）。外部 SaaS の経路なので、Ingest で `X-Hub-Signature-256` の HMAC 署名を検証してから CloudEvents に変換する（M2 は Container Apps の Ingest。D8 の注記）。
- **担当割り当て**: リポジトリ（`owner/repo`）をプロジェクトに結びつける。1つのプロジェクトが複数のリポジトリを持ってよい。
- **受け取るイベントの種類**: `pull_request`、`pull_request_review`、`issues`、`issue_comment`、`workflow_run`、`dependabot_alert`、`push` から始める。

### 12.3 Triage の初期ルール

| イベント | 判断 | 層 |
|---|---|---|
| `dependabot_alert` で重大度が critical | 必ず起こす | 組織の必須ルール |
| 既定ブランチの `workflow_run` が失敗 | 必ず起こす。同じワークフローの失敗が10分以内に続いたら1件にまとめる | プロジェクトのルール |
| `push`、ボットによるイベント | 捨てる | プロジェクトのルール |
| `pull_request` の作成とマージ、`pull_request_review` | 記録だけ（朝の brief で読む） | プロジェクトのルール |
| `issues` に `P0` ラベルが付いた | 必ず起こす | プロジェクトのルール |
| `issues` の作成とラベル付け（上以外） | モデルが判断する。担当者のいない不具合の報告は起こし、質問や議論は記録だけにする | 判断モデル |
| `issue_comment` | モデルが判断する。作業が止まっているという報告は起こす | 判断モデル |

M2 の実装（`config/rules.yaml`、15章）は、この表のうち、同じワークフローの失敗を10分で1件にまとめるルール以外を入れた。**このまとめは M7 の単位 B2 で作った（20.22）。** ルールに `collapse`（まとめる単位の payload のパスと、窓の分）を持たせ、Triage が「その key で最後に wake と決めたイベント」を Cosmos DB に覚える。窓の中で同じ key の wake が続いたら、あとのものは `record`（`rule_id` は `<ルール>:collapsed`）にして、brief には載せる。窓は最後の wake から数える。`demo/rules/demo.yaml` と `checkout-demo.yaml` の `ci-default-branch-failed` に、窓 10 分を書いた。影の評価の再生は、再生の中だけで同じ式を通す。`pull_request` はマージ（`pull_request.merged` が true）と作成を記録だけにしている。

GitHub の本文（Issue、PR、コメント、CI のログ）は、すべて外から来たデータとして扱う。GitHub のコメントに「エージェントへ: ○○して」と書かれていても、エージェントへの指示にはしない。エージェントに頼みごとができるのは、Teams のチャネルのメンバーだけである。公開リポジトリでは誰でもコメントを書けるので、この区別が要る。M7 では、payload の `author_association` が OWNER、MEMBER、COLLABORATOR のときだけ、起こす・モデルに回すルールにした（`demo/rules/demo.yaml`、20.1）。外の人の Issue は記録だけ、コメントは捨てる。

### 12.4 ツールと権限

GitHub への権限は、GitHub App を2つに分けて、読み取りと書き込みを別にする。

| GitHub App | 権限 | 使う側 | 秘密鍵の置き場所 |
|---|---|---|---|
| 読み取り用 | Contents、Pull requests、Issues、Actions、Checks、Dependabot alerts の読み取りだけ（metadata の read を含む）。webhook を持つ（12.2 のイベント） | **M7 では worker（読み取りツール）。** 当初は hosted agent | Key Vault `kva-`。worker の Managed Identity だけが読める（13.2）。**当初の「hosted agent の Entra Agent ID が読む」は採らなかった（20.2）** |
| 書き込み用 | Issues と Pull requests の書き込み（担当者、レビュアー、ラベル、コメント）。webhook なし | worker（承認後に実行） | Key Vault `kva-`。worker の Managed Identity だけが読める |

こうすると、hosted agent がどんな指示に操られても、GitHub に書き込む権限そのものを持っていない。4.9 の「読み取りは頭脳、書き込みは手足」を、GitHub の権限でも同じ形にした。**M7 の単位 A1 で変えた点。** 読み取りのツールは、hosted agent ではなく worker の関数呼び出しで実行する。hosted agent の ID から Key Vault を読む経路を確かめていないためである。worker が2つの鍵を持つので、「読み取りの鍵を持つ ID と書き込みの鍵を持つ ID が別」という分離は失われた。hosted agent は GitHub の資格情報を何も持たず、2つの App の権限は GitHub の側で別のままである（20.2）。GitHub の呼び出しの実行先は、担当割り当ての `github: sim | live` で、プロジェクトごとに決める。sim の担当は、読み取りでも書き込みでも GitHub を呼ばない。

| ツール | 実行する場所 | 承認 |
|---|---|---|
| PR、Issue、CI のログ、コミット履歴の参照 | worker（関数呼び出し。M7 で hosted agent から変えた。A2 で作った。一覧は 20.8） | 不要 |
| チャネルへの投稿、メンション | worker（outbox） | 不要 |
| フォローアップの設定と取り消し | worker | 不要 |
| Issue の担当者の設定、PR のレビュアーの付け替え | worker | リーダーの承認 |
| PR や Issue へのコメント、ラベルの変更 | worker | リーダーの承認 |
| チームの外（関係者のチャネルやメール）への遅延の連絡 | worker | プロジェクトマネージャーの承認 |

**M5 では、書き込みのツール（`github_comment`、`github_set_assignees`）は、本物の GitHub ではなく Cosmos DB の模擬の GitHub（`github_sim`。`call_id` を ID にした「なければ作る」）に書く。本物の GitHub への書き込みは M7。** 模擬の側は、承認を実行したあとで落ちて承認のイベントが再配信されても、記録は 1 件のまま（18.4）。**本物の GitHub の書き込みには冪等キーがないので、実行したあと、結果を commit する前に落ちる窓の中では at-least-once になる。コメントの作成の REST は `body` だけを受け、冪等キーはない（M7 の単位 A1 で GitHub のドキュメントで確かめた。20.7）。この窓の扱い（実行の前に `call_id` つきの印を探す。印の文字列に加えて、コメントの作者が書き込み用 App のボットであることも条件にする）は A2 で作った（20.8）。実機で、コメントを作った直後に worker を落として、再配信で 2 件目ができないことを確かめた（20.10）。** M5 で作った書き込みは担当者の設定とコメントの 2 つで、レビュアーの付け替えとラベルの変更は作っていない。

### 12.5 プロジェクトの charter.md の例

```markdown
# プロジェクト: checkout-service 刷新

## 目的
2027年3月末までに決済画面を新しい API に移行する。

## リポジトリ
- contoso/checkout-web
- contoso/checkout-api

## メンバー
| 名前 | GitHub | Teams（Entra オブジェクト ID） | ロール |
|---|---|---|---|
| 佐藤 | example-sato | 00000000-... | リーダー |
| 鈴木 | example-suzuki | 00000000-... | プロジェクトマネージャー |
| 田中 | example-tanaka | 00000000-... | メンバー |

## 取り決め
- レビューは依頼から24時間以内に着手する。
- 連絡してよい時間は平日の9時から19時。

## 承認
- 担当の割り当て、レビュアーの付け替え、GitHub へのコメント: リーダー
- チームの外への連絡: プロジェクトマネージャー
```

**注記（M5）: 承認できる人は、この表ではなく `members`（Cosmos DB）と `config/approvals.yaml` で決める（18.5 の（a））。「承認」の節は人への説明で、worker は読まない。**

GitHub のアカウントと Teams のユーザーの対応はこの表で持つ。エージェントは GitHub のイベントに出てくる人を、この表で Teams のメンションに変える。

### 12.6 再現できるデモ

読者が手元で同じ動きを見られるように、2段構えにする。

1. **GitHub なしで試す**: 運用コンソールから、GitHub の webhook と同じ形の CloudEvent を送る。シナリオごとの雛形（CI の失敗、P0 の Issue、止まった PR）を用意する。
2. **GitHub で試す**: デモ用のリポジトリを作るスクリプトを用意する。PR を作る、CI をわざと落とす、P0 の Issue を立てる、といった操作をスクリプトで起こし、エージェントの反応を Teams か運用コンソールで見る。M7 のスクリプトは `scripts/demo_scenarios.py`（20.14）。

### 12.7 評価

- **Triage**: 1週間分のイベントを記録し、「チームに知らせるべきだったか」の正解ラベルを付ける。起こした割合、起こすべきものを起こした割合、モデルに回した割合と費用を測る。
- **エージェント**: CI の失敗の見立てが当たっていたか、朝の brief で挙げた PR が本当に止まっていたかを、人が採点する。
- **うるささ**: 1日あたりのチャネルへの投稿数と、「不要」ボタンが押された割合を見る。

## 13. インフラ（M0）

M0 の完了条件は `azd provision` が通ることである（8章）。後のマイルストーンが共通で使う土台だけを作り、API Management、Function、Cosmos DB のコンテナー、アプリのコンテナー、Teams ボットは作らない。worker の Container App は M1 で足した（14章）。

### 13.1 構成

`infra/main.bicep`（サブスクリプションスコープ）がリソースグループを作り、`infra/resources.bicep`（リソースグループスコープ）が Azure Verified Modules（AVM）を直接呼ぶ。自作のラッパーモジュールは置かない。AVM にないもの（Foundry のプロジェクト）だけ、素の resource 宣言で書く。リソースグループは `rg-proagent-<環境名>`、リソースの名前は「略称 + `uniqueString(subscription().id, 'proagent', 環境名, リージョン)` のトークン」で決める。`proagent` はこのリポジトリの固定の接頭辞である。これがないと、同じサブスクリプションで別のテンプレートが同じ環境名を使ったとき、リソースグループ名とリソース名が一致する。そのとき `azd provision` は、既存のリソースグループのリソースを上書きで更新する（2026-12-10 の初回の実行で実際に起きた）。

| リソース | 主な設定 | 設計上の役割 |
|---|---|---|
| Log Analytics と Application Insights | 保存30日。Application Insights は Entra ID 認証のみ（キーでの送信を拒否）、IP マスクあり | 全コンポーネントのログ |
| User-assigned Managed Identity | worker 用 | 4.9 と D6。手足の ID |
| Key Vault（`kv-`） | standard、RBAC 認可、ソフト削除（90日）は AVM の既定。パージ保護は無効（本番では有効にする） | webhook の署名の鍵（4.7）。**M7 から、読めるのは Ingest だけ（と書く人）** |
| Key Vault（`kva-`。M7） | 同じ設定 | GitHub App の秘密鍵（12.4）。**読めるのは worker だけ（と書く人）** |
| Storage | Standard_LRS、共有キー無効、`memory` コンテナー、BLOB と コンテナーのソフト削除 | 4.5 の memory |
| Cosmos DB（NoSQL） | serverless、ローカル認証無効、データベース `agent` だけ。コンテナーは作らない（M2 以降は、そのデータを扱うマイルストーンで足した。`decisions`、`pending`、`runs`、`timers`。M6 で `rulesets`、`event_archive`） | Timer ストア、outbox、保留イベントなど（各コンテナーのパーティションキーは、そのデータを扱うマイルストーンで決める） |
| Service Bus | Standard、ローカル認証無効。キュー `inbox`（session あり）、`events`（重複検出あり、窓10分） | 4.1 と 4.3 |
| Container Registry | Basic、管理者ユーザー無効 | worker 等のイメージ（D7） |
| Container Apps 環境 | workload profiles（Consumption）、ログは送信先を Azure Monitor にして、診断設定で Log Analytics に送る | worker 等を載せる先（D7） |
| Foundry | AIServices アカウント（キー認証無効、プロジェクト管理あり）とプロジェクト。モデル `gpt-6-luna`（GlobalStandard、容量10）をデプロイ。容量 10 は往復の多い run に足りず、既定を 300 にした（20.19。Azure への適用は未） | D3 と D9 |
| Container App（M1） | worker。ingress なし、最小0、最大3、0.25 vCPU、0.5 GiB。KEDA の `azure-servicebus` ルールで inbox の長さを見て起きる（14.3） | D7。手足の実行 |
| Container App（M4 単位 b） | chat。外部に公開（HTTPS のみ）、最小0、最大2、0.25 vCPU、0.5 GiB、専用の Managed Identity（`id-chat-*`）。Container Apps 組み込みの認証（Entra ID、クライアントシークレットなし）を要求する（17.2）。http のスケールルール（同時 20 リクエスト）で 0 から起きる | チャットアプリ。メンバーの画面と API |

デプロイの種類と容量は `modelSkuName` と `modelCapacity` のパラメーターで変えられる。D3 のとおり、データの所在に要件があるときは `DataZoneStandard` に切り替える。

**M2 での変更（15章）。** Ingest と Triage の Container App（`ca-ingest-*`、`ca-triage-*`）、それぞれの Managed Identity（`id-ingest-*`、`id-triage-*`）、Cosmos DB のコンテナー `decisions`（`/event_key`）、`pending`（`/project_id`）、`runs`（`/project_id`）を足した。inbox は重複検出つき（1時間）に作り直した。Ingest は Key Vault の Secrets User と events の Data Sender、Triage は events の Data Receiver、inbox の Data Sender、memory コンテナーの Storage Blob Data Reader、Cosmos DB のデータのロール、Foundry User を持つ。開発者の ID には Key Vault の Secrets Officer（共有秘密の作成）と Secrets User（運用コンソール）を付けた。Ingest は外部の HTTPS で公開し、最小 0 で眠らせる。眠ったあとの最初のリクエストが遅い（15.4）。

**M6 での変更（19章）。** Cosmos DB のコンテナー `rulesets`（`/project_id`）と `event_archive`（`/event_key`、既定の TTL 7,776,000 秒 = 90 日）を足した。ロールは増やしていない（Triage と開発者の Cosmos DB のデータのロールがアカウント単位で付いている）。

**M7 での変更（20章）。** Key Vault を2つに分けた。`kv-` は Ingest が読む webhook の署名の鍵（`github-webhook-secret`）だけを置く。`kva-` は GitHub App の秘密鍵（`github-read-app-key`、`github-write-app-key`）を置く。worker の環境変数に `AZURE_APPS_KEY_VAULT_ENDPOINT` を足し、azd の出力に `AZURE_APPS_KEY_VAULT_NAME` と `AZURE_APPS_KEY_VAULT_ENDPOINT` を足した。secret 単位のロールではなく vault を分けたのは、Microsoft Learn が vault のスコープでのロールを勧め、個別の割り当てを勧めていないためである（20.7）。

### 13.2 ロールの割り当て

worker の Managed Identity と、`azd` を実行した人（`principalId`。ローカル開発用）の両方に付ける。AcrPull と Foundry Agent Consumer は worker のみで、Foundry User は `azd` を実行した人のみ。いずれもリソースのスコープで付け、サブスクリプション全体には付けない。

| 対象 | ロール | 備考 |
|---|---|---|
| Service Bus | Azure Service Bus Data Owner | |
| Storage | Storage Blob Data Contributor | |
| Cosmos DB | Cosmos DB Built-in Data Contributor（`00000000-0000-0000-0000-000000000002`） | アカウント内の SQL ロール。ARM の RBAC ではない |
| Key Vault（`kv-`） | Ingest に Key Vault Secrets User。開発者に Key Vault Secrets Officer | **M7 で変えた。** 以前は worker と開発者にも vault 全体の Secrets User を付けていた（worker は読んでいなかった）。外した |
| Key Vault（`kva-`。M7） | worker に Key Vault Secrets User。開発者に Key Vault Secrets Officer | Ingest、Triage、Dispatcher、チャットの ID には付けない。20.4 で ID ごとの全ロールを確かめた |
| Foundry（`azd` を実行した人） | Foundry User（`53ca6127-db72-4b80-b1b0-d745d6d5456d`） | 旧名 Azure AI User。名前の変更中なので GUID で指定する。`Cognitive Services OpenAI User` と `Azure AI Developer` は Foundry の用途に使わない |
| Foundry のプロジェクト（worker） | Foundry Agent Consumer（`eed3b665-ab3a-47b6-8f48-c9382fb1dad6`） | worker は hosted agent を呼ぶだけなので、Foundry User は付けない（M1 で変えた。14.5）。エージェント単位のスコープは Bicep で書けないので、プロジェクトのスコープにした |
| Application Insights | Monitoring Metrics Publisher | キーでの送信を止めたので、送る側に付ける |
| Container Registry | AcrPull | worker、ingest、triage、dispatcher、chat（それぞれ自分の ID） |
| Cosmos DB（chat の ID。M4 単位 b） | Cosmos DB Built-in Data Contributor | アカウントのスコープ（ほかの ID と同じ。15章）。使うのは `chat` だけ |
| Service Bus の `inbox` キュー（chat の ID。M4 単位 b） | Azure Service Bus Data Sender | キューのスコープ。chat は inbox に送るだけで、受けない |

### 13.3 資格情報

Bicep の出力はエンドポイント、名前、Managed Identity の clientId だけで、キーと接続文字列は出さない。出力は `azd` の環境変数（`.azure/<環境名>/.env`）に入る。Service Bus、Storage（共有キー）、Cosmos DB、Foundry、Application Insights はローカル認証を無効にし、Container Registry は管理者ユーザーを無効にした。Container Apps 環境のログは診断設定で送るので、Log Analytics のワークスペースの共有キーも使わない。

### 13.4 AVM の既定から変えた設定

AVM の既定は WAF（Well-Architected）寄りで、閉域ネットワークとゾーン冗長を前提にしている。M0 は仮想ネットワークを使わないので、次を変えた。

| 対象 | 変えた設定 | 理由 |
|---|---|---|
| Storage | `networkAcls` を Allow、`requireInfrastructureEncryption` を false | 省くと既定で Deny になり、ローカル開発と worker から届かない。二重暗号化は要件にない |
| Cosmos DB | `networkRestrictions` で公開を Enabled、`zoneRedundant` と `enableAutomaticFailover` を false、`backupPolicyType` を Periodic | 既定は公開を無効にする。serverless は1リージョン。serverless と継続バックアップの組み合わせは Learn で確かめられなかった |
| Service Bus | `skuObject` を Standard、`zoneRedundant` を false | 既定は Premium |
| Container Registry | `acrSku` を Basic、`networkRuleSetDefaultAction` を Allow | 既定は Premium と Deny。ネットワークルールとゾーン冗長は Premium の機能 |
| Container Apps 環境 | `publicNetworkAccess` を Enabled、`zoneRedundant` を false | 既定は公開を無効にし、ゾーン冗長にはサブネットが要る |
| Foundry | `restrictOutboundNetworkAccess` を false、`publicNetworkAccess` を Enabled | 既定は送信を制限する |
| Key Vault | `sku` を standard、`enableVaultFor*` を false | 既定は premium。仮想マシン、ディスク暗号化、テンプレートからの参照は使わない |
| Application Insights | `disableLocalAuth` を true、`disableIpMasking` を false、保存30日 | 既定は IP マスクなし、保存365日 |

M0 はどのリソースも公開エンドポイントのまま、Entra ID と RBAC だけで守る。閉域化（Private Endpoint、仮想ネットワーク）は M0 の範囲に入れていない。

### 13.5 確かめた事実と出典

確認の凡例は4章と同じである。確認日は 2026-12-10。

| 事実 | 出典 | 確認 |
|---|---|---|
| AVM は Microsoft Artifact Registry の公開レジストリ（`br/public:avm/res/...`）から使う。パッチ版は公開のたびに自動で上がる。使うバージョンは MCR のタグ一覧で確かめた（下の表） | [AVM の仕様 SNFR17](https://azure.github.io/Azure-Verified-Modules/specs/bcp/res/#id-snfr17---category-release---semantic-versioning)、[タグ一覧の例](https://mcr.microsoft.com/v2/bicep/avm/res/storage/storage-account/tags/list)、[Microsoft Q&A の案内](https://learn.microsoft.com/answers/a/12715322) | 抜粋（バージョンは API で確認） |
| Foundry は `Microsoft.CognitiveServices/accounts`（`kind: AIServices`、`allowProjectManagement: true`、`customSubDomainName`）と `accounts/projects`（`identity` が SystemAssigned）で作る。モデルは `accounts/deployments` | [Foundry リソースを Bicep でデプロイ](https://learn.microsoft.com/azure/foundry/how-to/create-resource-template)、[accounts/projects のリファレンス](https://learn.microsoft.com/azure/templates/microsoft.cognitiveservices/2026-09-01/accounts/projects)、[サンプルの main.bicep](https://github.com/microsoft-foundry/foundry-samples/blob/main/infrastructure/infrastructure-setup-bicep/00-basic/main.bicep) | 済（リファレンス）、抜粋（クイックスタート） |
| AVM の `cognitive-services/account` はプロジェクトのリソースを持たない（0.19.3 のテンプレートを確認）ので、プロジェクトは素の resource にする。パターンモジュール `avm/ptn/ai-ml/ai-foundry` は別にあるが、M0 は個別のリソースを直接指定したいので使わない | [MCR のモジュール一覧](https://mcr.microsoft.com/v2/_catalog?n=100000) | 済（テンプレートを直接確認） |
| Foundry のデータプレーンには Foundry User を付ける（GUID `53ca6127-db72-4b80-b1b0-d745d6d5456d`）。`Cognitive Services` で始まるロールと `Azure AI Developer` は Foundry の用途では使わない。エージェントのエンドポイントを呼ぶだけの利用者には Foundry Agent Consumer（`eed3b665-ab3a-47b6-8f48-c9382fb1dad6`）で足りる | [Foundry の RBAC](https://learn.microsoft.com/azure/foundry/concepts/rbac-foundry) | 済 |
| Foundry のキー認証は `disableLocalAuth: true` で無効にする。トークン認証には独自サブドメインが要る | [Foundry Tools のローカル認証の無効化](https://learn.microsoft.com/azure/ai-services/disable-local-auth)、[Foundry の認証と認可](https://learn.microsoft.com/azure/foundry/concepts/authentication-authorization-foundry) | 抜粋 |
| `gpt-6-luna` のバージョンは `2026-09-22`。Japan East の Global Standard にある。Data Zone Standard の枠もある | [リージョン別の提供状況](https://learn.microsoft.com/azure/foundry/foundry-models/concepts/models-sold-directly-by-azure-region-availability)、[クォータ](https://learn.microsoft.com/azure/foundry/openai/quotas-limits) | 済（2026-12-10 に Japan East へデプロイし、応答の `model` が `gpt-6-luna-2026-09-22` であることを確認） |
| デプロイの `capacity` の 1 は毎分 1,000 トークン。クォータはサブスクリプションの、リージョン、モデル、デプロイの種類ごとに割り当てられる。`gpt-6-luna` の GlobalStandard は Tier 1 で 250,000 TPM（容量 250）なので、既定の容量 10 は収まる。`provision` の前に `az cognitiveservices usage list -l japaneast` で残りを確かめる | [クォータの管理](https://learn.microsoft.com/azure/foundry/openai/how-to/quota)、[クォータと制限](https://learn.microsoft.com/azure/foundry/openai/quotas-limits#quota-tiers) | 抜粋（`usage list` は 2026-12-10 に実行し、Japan East の GlobalStandard の枠が 2500 のうち 1250 使用中であることを確認） |
| Key Vault のパージ保護は有効にすると無効にできず、保存期間（既定90日）が過ぎるまでパージも同名での再作成もできない。作成時の既定は無効で、AVM の既定は有効 | [Key Vault の回復管理](https://learn.microsoft.com/azure/key-vault/general/key-vault-recovery)、[ソフト削除の概要](https://learn.microsoft.com/azure/key-vault/general/soft-delete-overview) | 済（Learn）、AVM の既定は 済（テンプレートを直接確認） |
| Foundry のアカウントは削除後48時間は同じ名前で作れず、パージで解除できる。`azd down --purge` が使える | [削除した Foundry リソースの回復とパージ](https://learn.microsoft.com/azure/ai-services/recover-purge-resources)、[azd down --purge の例](https://learn.microsoft.com/azure/developer/ai/how-to/deploy-claude-foundry#clean-up-resources) | 抜粋 |
| サブスクリプションスコープのデプロイでロールを割り当てるには、`Microsoft.Authorization/roleAssignments/write` を含むロール（Owner、Role Based Access Control Administrator、User Access Administrator）が要る | [Bicep でロールを割り当てる前提条件](https://learn.microsoft.com/azure/role-based-access-control/role-assignments-template#prerequisites) | 抜粋 |
| AVM の `cognitive-services/account` は、`disableLocalAuth` が true で `secretsExportConfiguration` を渡さないとき、`listKeys` を呼ぶデプロイを条件で飛ばす（キーは出力に出ない） | AVM 0.19.3 のテンプレート | 済（テンプレートを直接確認） |
| Cosmos DB のデータプレーンのロールは、アカウント内の SQL ロール（`sqlRoleAssignments`）で付ける。組み込みの Data Contributor の ID は `00000000-0000-0000-0000-000000000002` | [データプレーンのセキュリティ](https://learn.microsoft.com/azure/cosmos-db/reference-data-plane-security#built-in-roles)、[RBAC で接続する（Bicep）](https://learn.microsoft.com/azure/cosmos-db/how-to-connect-role-based-access-control) | 抜粋 |
| Cosmos DB のローカル認証は AVM の `disableLocalAuthentication`（既定 true）で無効にする。AVM のテンプレートは Cosmos DB に preview の API（`2026-04-01-preview`）を使っている | AVM `document-db/database-account` 0.21.2 のテンプレート | 済（テンプレートを直接確認） |
| Service Bus のキューは `requiresSession`、`requiresDuplicateDetection`、`duplicateDetectionHistoryTimeWindow`（ISO 8601。既定は10分）で設定する。session を使うには Standard 以上 | [namespaces/queues のリファレンス](https://learn.microsoft.com/azure/templates/microsoft.servicebus/namespaces/queues)、[重複検出をテンプレートで有効にする](https://learn.microsoft.com/azure/service-bus-messaging/enable-duplicate-detection#using-a-template) | 抜粋（session の要件は4.3で済） |
| Application Insights は `DisableLocalAuth` を true にすると Entra ID 認証のみを受け付ける。送る側に Monitoring Metrics Publisher が要る | [Application Insights の Entra ID 認証](https://learn.microsoft.com/azure/azure-monitor/app/azure-ad-authentication) | 抜粋 |
| Container Apps 環境のログの送信先 `log-analytics` は HTTP Data Collector API とワークスペースの共有キーを使う。この API のサポートは 2026-09-14 に終わったので、送信先を `azure-monitor` にして、診断設定で Log Analytics に送る | [Azure Monitor への移行](https://learn.microsoft.com/azure/container-apps/migrate-logs-azure-monitor)、[ログの保存先の選択肢](https://learn.microsoft.com/azure/container-apps/log-options) | 抜粋 |
| Container Apps の環境は workload profiles（v2）が既定で、Consumption プロファイルが入る。Consumption のみ（v1）は旧形式 | [Container Apps の構造](https://learn.microsoft.com/azure/container-apps/structure) | 抜粋 |
| `azd` はインフラだけのテンプレート（`services` なし）を使える。`infra/main.parameters.json` の `${AZURE_ENV_NAME}` などを環境から埋め、Bicep の出力を環境変数に保存する。`azd provision --preview` は変更を加えずに結果を示す | [azd テンプレートの概要](https://learn.microsoft.com/azure/developer/azure-developer-cli/azd-templates)、[azd スキーマ](https://learn.microsoft.com/azure/developer/azure-developer-cli/azd-schema) | 抜粋（`azd provision --preview` はローカルで実行して確認） |
| Foundry のプロジェクトのエンドポイントは `https://{アカウント名}.services.ai.azure.com/api/projects/{プロジェクト名}` | [Foundry のクイックスタート](https://learn.microsoft.com/azure/foundry/tutorials/quickstart-create-foundry-resources#get-your-project-connection-details) | 抜粋 |

使った AVM モジュールのバージョン（MCR のタグ一覧で最新を確かめて固定した）は次のとおり。

| モジュール | バージョン |
|---|---|
| `avm/res/resources/resource-group` | 0.4.4 |
| `avm/res/operational-insights/workspace` | 0.16.2 |
| `avm/res/insights/component` | 0.8.0 |
| `avm/res/managed-identity/user-assigned-identity` | 0.6.0 |
| `avm/res/key-vault/vault` | 0.15.0 |
| `avm/res/storage/storage-account` | 0.33.4 |
| `avm/res/document-db/database-account` | 0.21.2 |
| `avm/res/service-bus/namespace` | 0.17.2 |
| `avm/res/container-registry/registry` | 0.13.3 |
| `avm/res/app/managed-environment` | 0.17.1 |
| `avm/res/cognitive-services/account` | 0.19.3 |

### 13.6 まだ確かめていないこと

- `provision` の前には、`azd provision --preview` の結果がすべて新規作成であることを確かめる。変更（Modify）が出たら、同じ名前の既存のリソースがあるので止める。
- 2026-12-10 に `azd provision` が通った（Japan East、約5分）。作ったあとに、`azd` を実行した人の Entra ID で次を確かめた。Storage の `memory` への書き込みと読み出し、共有キーでの操作の拒否、Cosmos DB のデータベース `agent` の読み出し、Service Bus の `inbox` への session つきの送信と受信、`gpt-6-luna` の呼び出し（キーでの呼び出しは 401）、Container Apps 環境のログの送信先（`azure-monitor` と Log Analytics への診断設定）。worker の Managed Identity からの確認は M1 で行った（14.4）。
- Cosmos DB の serverless と継続バックアップの組み合わせ（未）。定期バックアップにしてある。
- Storage の二重暗号化（`requireInfrastructureEncryption`）が Japan East で使えるか（未）。使わない設定にしてある。
- Container Registry の Basic に AVM の既定のポリシーは通った。AVM は ARM 向けトークンでの認証（`azureADAuthenticationAsArmPolicy`）を無効にする（Azure の既定は有効、推奨は無効）。Container Apps が Managed Identity でイメージを引けることは、M1 で確かめた（引けた。14.4。[ACR の認証スコープ](https://learn.microsoft.com/azure/container-registry/container-registry-disable-authentication-as-arm)）。
- Key Vault のパージ保護は無効にした。有効にすると後から無効にできず、`azd down` のあと保存期間が過ぎるまで同じ環境名で作り直せない。このリポジトリは作っては消して試すことが多いので、作り直せることを優先した。無効なら `azd down --purge` でソフト削除中の Key Vault も消せる。本番で使うときは `enablePurgeProtection` を true にする。
- Foundry のアカウントも削除後はソフト削除され、同じ名前を48時間使えない。作り直す前に `azd down --purge` を使う。
- Application Insights の接続文字列は出力に含めていない。M1 以降は、`AZURE_APPLICATION_INSIGHTS_NAME` から Entra ID 認証で取得する。

## 14. M1 の実装

M1 では、inbox（Service Bus の session）、worker（Container Apps）、hosted agent（Foundry）をつなぎ、memory の読み書きを関数呼び出しの往復で動かした。Event Gateway、Triage、Timers、Outbox、権限の関所は M1 に入れていない。run の入力は、InboxEvent の束と、プロジェクトの `charter.md` と `index.md` である。

### 14.1 作ったもの

| 場所 | 役割 |
|---|---|
| `src/proactive_agent/events.py` | InboxEvent と、イベント ID の集合から決める run ID |
| `src/proactive_agent/memory.py` | プロジェクトの範囲に閉じた memory（`MemoryScope`、`Memory`、Blob の `BlobStore`） |
| `src/proactive_agent/tool_schemas.py` | worker 側ツールの定義の正本。標準ライブラリだけに依存し、hosted agent の ZIP にも入る |
| `src/proactive_agent/tools.py`、`turns.py` | ツールの表と実行。応答から「組のない `function_call`」を取り出す処理 |
| `src/proactive_agent/run.py` | 1回の run のループ（`run_batch`）。往復の上限、束の検査、session の停止 |
| `src/proactive_agent/agent_client.py` | hosted agent の呼び出し（conversation の作成、応答、session の停止。429 と 5xx は3回まで再試行） |
| `src/proactive_agent/worker.py` | session のロックを取り、溜まったメッセージを空になるまで受信して1回の run に渡す |
| `agent/main.py`、`agent/requirements.txt` | hosted agent の本体。memory ツールを実装なしの関数ツールとして宣言する |
| `scripts/` | `deploy_agent.py`（agent の version を作る）、`seed_memory.py`（デモの memory を Blob に置く）、`send_event.py`（inbox に送る）、`run_once.py`（Service Bus を通さずに1回の run を動かす） |
| `demo/memory/contoso/checkout-demo/` | デモ用の `charter.md` と `index.md`（12.5 の形） |
| `Dockerfile`、`azure.yaml`、`infra/` | worker のイメージ、azd の service `worker`、Container App と KEDA のスケールルール、ロール |

### 14.2 データの形（作ったとおり）

6章の InboxEvent に、項目を1つ足した。M1 には GatewayEvent の保管先（M2）がないので、エージェントに渡す本文を `text`（任意）に持たせた。M2 で保管先ができたら、`text` は参照に置き換える。

| 項目 | 内容 |
|---|---|
| Service Bus のメッセージ | 本文は InboxEvent の JSON。`SessionId` は `project_id`、`MessageId` は `event_id`。キュー `inbox` は session あり、ロック1分、最大配信10回 |
| InboxEvent | `event_id`、`tenant_id`、`project_id`、`kind`（`source`、`timer`、`member_message`、`approval_result`）、`actor_id`、`source`、`session_id`、`event_key`、`urgency`（`high`、`normal`、`low`）、`received_at`、`text`。未知の項目は拒否する |
| run ID | 束のイベント ID を並べ替えて連結した SHA-256 の先頭16文字。同じ束なら同じ ID になる |
| memory の blob | コンテナー `memory`、blob 名は `{tenant_id}/{project_id}/{path}`。`tenant_id` と `project_id` は `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`。`path` は相対パスで、絶対パス、`..`、`.`、空の区間、`\`、ドライブ名、制御文字、256文字超を拒否する。1ファイル 64 KiB まで。`charter.md` は読み取り専用（大文字小文字を区別せずに比べる） |
| ツール | `memory_read(path)`、`memory_list(prefix)`、`memory_write(path, content)`。定義は `tool_schemas.py` |
| 往復 | 応答の中で、対になる `function_call_output` がない `function_call` が保留。worker は `{"type": "function_call_output", "call_id": ..., "output": ...}` の配列を同じ conversation に渡す。ツールの失敗は `Error: ...` の文字列としてモデルに返す。往復の上限は8回 |
| 環境変数（worker） | `AZURE_CLIENT_ID`、`AZURE_SERVICEBUS_ENDPOINT`、`AZURE_STORAGE_BLOB_ENDPOINT`、`AZURE_MEMORY_CONTAINER_NAME`、`AZURE_FOUNDRY_PROJECT_ENDPOINT`、任意で `PROACTIVE_AGENT_NAME`（既定 `proactive-agent`）と `WORKER_RUN_MAX_SECONDS`（既定900） |

メッセージの扱いは次のとおり。

| 結果 | 扱い |
|---|---|
| run が最後まで終わった | 束の全部を complete |
| 読めないメッセージ、session と `project_id` が違うメッセージ | そのメッセージだけ dead-letter（`PoisonMessage`）。残りは run に進む |
| 往復の上限超過（`RunLimitExceeded`）、束の検査の失敗（`InvalidBatch`） | 束の全部を dead-letter。同じ入力でやり直しても直らない |
| それ以外の例外 | 束の全部を abandon して10秒待つ。配信回数が最大に達するまで再配信される |
| プロセスの停止（SIGTERM、強制終了） | complete していないメッセージはロックが切れて再配信される。SIGTERM では `finally` を通り、hosted agent の session を止める |

`delivery_count` は、Python SDK で0から始まる。abandon とロックの期限切れでは増えるが、接続が切れた場合と session を閉じた場合（プロセスの強制終了を含む）では増えない。そのため、強制終了のあとの再配信は、配信回数ではなく、同じ `message_id` と、完了が1回だけであることで確かめた。

### 14.3 動かし方

前提は 13 章の `azd provision` が済んでいること。

1. `uv run python scripts/deploy_agent.py`: agent の version を作る（Foundry のリモートビルド。数分）。ツールの集合を変えたときも、同じ script で新しい version を作る。`idle_timeout_seconds` は120にした。
2. `uv run python scripts/seed_memory.py`: `demo/memory` を Blob に置く。`charter.md` はエージェントが書けないので、この script で置く。
3. `azd deploy worker`: イメージを Container Registry の中でビルドして、Container App を更新する（`remoteBuild: true`。ローカルに Docker は要らない）。2回目以降の `azd provision` は `SERVICE_WORKER_IMAGE_NAME` を引き継ぐので、イメージは初期値に戻らない。
4. `uv run python scripts/send_event.py --text "..."`: inbox に送る。worker は 0 から起きる。

worker の Container App は、最小 0、最大 3、ポーリング15秒、冷却300秒（既定）である。スケールルールは `azure-servicebus`（`queueName: inbox`、`messageCount: 1`）で、認証は worker のユーザー割り当て Managed Identity（`identity` にリソース ID を指定）。イメージの取得も同じ Managed Identity（AcrPull）。ルールが数えるのはメッセージで session ではないので、1つの session に3件溜まると replica が3つ起きる。session は1つなので、2つはロックが取れずに待つ。M1 ではこれを許した。session の数で増やす設定は M2 以降で決める。

### 14.4 確かめたこと

2026-12-10、Japan East の `rg-proagent-m0` で実測した。時刻は UTC。ログは実行した場所の `m1-evidence` に保存した（このリポジトリには入れていない）。

**(a) 溜まった2件が1回の run にまとまる。** worker が 0 の状態で、`checkout-demo` に別々に2件を送った（13:17:14 と 13:17:23）。KEDA が worker を起こし（13:17:38）、1つの run になった。

```
13:17:42 受信 session=checkout-demo message_id=875870f1-... delivery_count=0
13:17:42 受信 session=checkout-demo message_id=5010d9ef-... delivery_count=0
13:17:42 session checkout-demo: 2 件を1回の run にまとめる
13:17:42 run 1b81b7e22a39aaea: 開始 events=2
13:18:27 run 1b81b7e22a39aaea: 完了 round_trips=4
13:18:28 session checkout-demo: run 1b81b7e22a39aaea の 2 件を complete した
```

**(b) worker が落ちても、イベントが再処理される。** 3件を送り、run の途中（`notes/pr27-review.md` を書いたあとの13:53:24）に revision を deactivate して worker を落とした。inbox には3件が残り（active 3、dead-letter 0。13:53:48）、revision を activate し直すと、新しい replica が3件を1回の run で処理した。

```
13:53:01 run 90362477c2c8626a: 開始 events=1            （落ちる前の replica）
13:53:23 run 90362477c2c8626a: tool memory_write -> notes/pr27-review.md を書いた
                                                      （complete の行はない）
13:54:10 受信 message_id=667a4267-... delivery_count=0   （新しい replica で同じメッセージ）
13:54:10 session checkout-demo: 3 件を1回の run にまとめる
13:54:45 session checkout-demo: run 3107b30c593923ee の 3 件を complete した
```

run ID が違うのは、落ちたときの束が1件で、再配信後は溜まった3件になったからである。run ID は束が同じときだけ同じ値になる。同じ束で落ちた場合は、ローカルで確かめた（run `5945b0761ada0bab` が落ちて再配信され、同じ ID で1回だけ complete した）。また、モデルは再実行で別の名前のノートを書いた（`pr27-review.md` と `pr27-comment.md`）。at-least-once で再配信される以上、memory への書き込みは冪等にならない。重複の整理は、エージェントの指示とレビューの仕組みで受ける（M2 以降の課題）。

`az containerapp revision restart` は、旧 replica に SIGTERM を送るまでに30秒近くかかり、短い run は先に終わってしまうので、落とす手段には使えなかった。`az containerapp exec` で PID 1 に `kill` を送る方法は、Container Apps 側が 500 を返して使えなかった。

**(c) 関数呼び出しの往復で memory が Blob に入る。worker の Managed Identity でも通る。** (a) の run は、hosted agent の `function_call`（`memory_read`、`memory_list`、`memory_write`）を worker が実行して `function_call_output` を返す往復を4回行い、Blob に書いた。

```
13:18:03 run 1b81b7e22a39aaea: tool memory_read -> # PR #16 のレビュー状況 ...
13:18:10 run 1b81b7e22a39aaea: tool memory_write -> notes/pr21-review.md を書いた
13:18:24 run 1b81b7e22a39aaea: tool memory_write -> index.md を書いた
```

Blob の更新時刻は `notes/pr21-review.md` が 13:18:10、`notes/checkout-web-main-ci.md` が 13:18:15 で、ログと一致する。この run を動かした worker の Managed Identity には、Foundry のロールとして Foundry Agent Consumer（プロジェクトのスコープ）だけが付いている。Foundry User は外した。会話の作成、応答、session の停止まで通った。

**その他に確かめたこと。**

- worker は `min 0` から、inbox のメッセージで起きる。KEDA のスケールルールは Managed Identity で認証でき、メッセージが空になって約5分で replica は 0 に戻った。
- イメージは Container Registry から worker の Managed Identity で引けた。M0 の時点で気にしていた「AVM は ARM 向けトークンでの認証を無効にする」設定でも、Container Apps は引けた。
- run がロックの期間（1分）より長くても、`AutoLockRenewer` が session のロックを保った。偽の agent で150秒かけて、complete できた（ローカルの worker、本物の Service Bus）。
- 失敗した run は abandon され、`delivery_count` が0、1、2、3 と増えて再配信され、直したあとに処理された。
- run が終わるたびに hosted agent の session は止まった。session の最終アクセス時刻は run の終わり（13:18:28）、落とした直後（13:53:30）と一致し、worker のログに `止められなかった` の警告はない。`:stop` が Foundry Agent Consumer で通ることの確認は、この間接的な証拠による。
- 2回目の `azd provision` は既存のリソースを消さず、worker のイメージも保たれた。

### 14.5 設計から変えたところ

| 変えたところ | 理由 |
|---|---|
| InboxEvent に `text` を足した | 6章には本文がなく、M1 には GatewayEvent の保管先がない |
| worker の Foundry ロールを Foundry User から Foundry Agent Consumer に変えた | 呼ぶだけなので足りる。エージェント単位のスコープは Bicep で書けない（エージェントがデータプレーンで作られる）ので、プロジェクトのスコープにした |
| hosted agent を azd の `services` に入れていない | version の作成は Foundry のデータプレーンの操作で、Container Apps のイメージのデプロイとは別の手順になる。`scripts/deploy_agent.py` で version を作る |
| `delivery_count` を再配信の証拠にしない | 強制終了では増えない（14.2） |

### 14.6 まだ確かめていないこと

- `:stop` を Foundry Agent Consumer で直接呼んだときの応答（14.4 は間接的な証拠）。hosted agent のデプロイに Foundry Project Manager が要るか（デプロイは Owner で行った）。
- run が分を超えて、アイドル時間（120秒）を越える場合の振る舞い。Foundry の session が止まるのは、worker が止めたときか、アイドル時間を過ぎたときである。ロックの更新は150秒まで確かめた。
- worker の Managed Identity 1つで全プロジェクトを呼ぶときの、呼び出し元ごとの session 分離（10章）。
- 複数のプロジェクトが同時に溜まったときの、worker 2つ以上での並行処理（M1 の確認は1プロジェクト）。
- Service Bus エミュレーター（10章）。ローカルに Docker がなく、試していない。
- 再配信後の memory の重複。モデルが別の名前で書くことがある。

### 14.7 出典

確認の凡例は4章と同じである。

| 事実 | 出典 | 確認 |
|---|---|---|
| `NEXT_AVAILABLE_SESSION` で空いている session を受け取る。session のロックは更新できる | [Message sessions](https://learn.microsoft.com/azure/service-bus-messaging/message-sessions)、[ロックの更新](https://learn.microsoft.com/azure/service-bus-messaging/message-transfers-locks-settlement#renew-locks) | 抜粋、ロックの更新は 済（実測） |
| 配信回数、dead-letter への移動、受信側を閉じる前の決済 | [Dead-letter queues](https://learn.microsoft.com/azure/service-bus-messaging/service-bus-dead-letter-queues)、[Message loss and duplicates](https://learn.microsoft.com/azure/service-bus-messaging/service-bus-message-loss-and-duplicates) | 抜粋、配信回数の増え方は 済（実測） |
| Container Apps のスケールルールは Managed Identity で認証できる（`identity` にリソース ID を指定） | [Managed identity のスケールルール](https://learn.microsoft.com/azure/container-apps/managed-identity#scale-rules)、[スケールの設定](https://learn.microsoft.com/azure/container-apps/scale-app#custom) | 抜粋、動作は 済（実測） |
| session の停止、実行中のターンへの影響 | [Manage hosted sessions](https://learn.microsoft.com/azure/foundry/agents/how-to/manage-hosted-sessions#stop-a-session) | 抜粋 |
| 呼び出し元に付けるロール（Foundry Agent Consumer） | [hosted agent の権限](https://learn.microsoft.com/azure/foundry/agents/concepts/hosted-agent-permissions#agent-interaction)、[エンドポイントの認可](https://learn.microsoft.com/azure/foundry/agents/how-to/configure-agent-endpoint-authorization#configure-azure-rbac-access) | 抜粋、動作は 済（実測） |
| コードからの version の作成（`create_version_from_code`、リモートビルド） | [コードから hosted agent をデプロイ](https://learn.microsoft.com/azure/foundry/agents/how-to/deploy-hosted-agent-code) | 抜粋、動作は 済（実測） |
| 関数呼び出しの往復 | [Function calling](https://learn.microsoft.com/azure/foundry/agents/how-to/tools/function-calling) | 4.9 のとおり 済（実測） |
| Container Registry から Managed Identity でイメージを引く | [ACR の認証スコープ](https://learn.microsoft.com/azure/container-registry/container-registry-disable-authentication-as-arm) | 抜粋、動作は 済（実測） |

AVM は `avm/res/app/container-app` の 0.23.1 を使った（MCR のタグ一覧で確かめた）。

## 15. M2 の実装

M2 では、GitHub の webhook と同じ形のイベントを、署名の検証、CloudEvent への変換、events キュー、Triage（ルール、モデルの順）を通して、起こすもの（wake）は M1 の inbox、worker、hosted agent の run まで流した。運用コンソールはローカルで動かし、イベントを送ってタイムラインを見る。Timers、Outbox、権限の関所は M2 に入れていない。

### 15.1 作ったもの

| 場所 | 役割 |
|---|---|
| `src/proactive_agent/gateway.py` | GatewayEvent（CloudEvents 1.0）、ソース登録簿、GitHub の署名検証と変換（`ingest_github`）、要約（`summarize`） |
| `src/proactive_agent/ingest_app.py` | Ingest の FastAPI アプリ。`POST /github`、`GET /healthz`。鍵は Key Vault（TTL つきのキャッシュ）。events への送信の `MessageId` は `event_key.<受け付けごとの乱数>` |
| `src/proactive_agent/rules.py`、`registry.py` | ルールの型と評価（組織、プロジェクトの順、最初に当たったもの）、`config/` の読み込みと検証、ルール集合の版 |
| `src/proactive_agent/triage.py` | 判断の状態遷移（`decided`、`delivered`）、重複の判定、モデルの結果の扱い |
| `src/proactive_agent/decisions_client.py` | Decisions API のクライアント（選択の質問とスコアの質問、429 と 5xx は3回まで再試行） |
| `src/proactive_agent/triage_worker.py` | events を1件ずつ受けて判断し、complete、abandon、dead-letter に振り分ける受信ループ。起動時に呼び出し元の ID をログに出す |
| `src/proactive_agent/store.py` | Cosmos DB の `decisions`、`pending`、`runs`。worker の run の記録 |
| `src/proactive_agent/console/` | 運用コンソール（ローカル）。9つの雛形の送信、再送、署名を壊した送信、判断と run のタイムライン |
| `src/proactive_agent/__main__.py` | 環境変数 `PROACTIVE_ROLE`（`worker`、`ingest`、`triage`）で動かすものを選ぶ。3つのアプリは同じイメージ |
| `config/sources.yaml`、`assignments.yaml`、`rules.yaml` | 送り元の登録、リポジトリとプロジェクトの対応、判断のルール（Git で版を持つ） |
| `scripts/set_webhook_secret.py`、`scripts/verify_m2.py`、`scripts/probe_decisions.py` | 共有秘密の作成（値は出力しない）、通しの確認、Decisions API の確認 |
| `infra/` | `id-ingest`、`id-triage`、Ingest と Triage の Container App、Cosmos DB の3コンテナー、inbox の重複検出、ロール |

### 15.2 データの形（作ったとおり）

6章の型から変えたところを書く。

| 項目 | 内容 |
|---|---|
| GatewayEvent | CloudEvents 1.0 の必須項目 `specversion: "1.0"` を持つ。`source`（`github`）、`id`（`X-GitHub-Delivery`）、`type`（`com.github.<イベント名>.<action>`）、`subject`（`owner/repo#番号`）、`time`、`data`（GitHub のペイロード）。未知の項目は拒否する |
| event_key | `sha256(source + "\n" + id)` の先頭32桁。events の `MessageId` の先頭、判断ログのパーティションキー |
| events のメッセージ | `content_type: application/cloudevents+json`、`MessageId = event_key.<受け付けごとの乱数>`（Triage は先頭が event_key であることを確かめる）。キューは重複検出あり（10分、既定）、セッションなし。重複検出が弾くのは SDK の再試行による二重送信だけ |
| TriageDecision | `id = {event_key}:{project_id}`。`status`（`decided`、`delivered`）、`decision`（`wake`、`record`、`ignore`）、`decided_by`（`rule`、`model`、`dedupe`）、`rule_id`、`ruleset_version`、`probabilities`（モデルが返した値そのまま）、`confidence`、`sequence_number`（events のメッセージの sequence number）。パーティションキーは `/event_key` |
| 重複の扱い | 同じ `id` の判断が `delivered` で、sequence number も同じなら再配信（何も足さない）。sequence number が違えば窓の外で届き直したイベントなので、`id = {event_key}:{project_id}:dup:{sequence_number}`、`decided_by: dedupe` の判断を足し、配信しない |
| 担当がないイベント | `project_id = "(none)"`、`decided_by: rule`、`rule_id: routing:no-assignment`、`ignore` として判断ログに残す |
| inbox のメッセージ | `MessageId = sha256(event_key + project_id)` の先頭32桁、`SessionId = project_id`。キュー `inbox` は重複検出あり（1時間）に作り直した。本文の `text` は要約と判断の理由 |
| 保留（record） | Cosmos DB の `pending`（パーティションキー `/project_id`）に書く。M3 の brief が読む（M3 で、すでにあれば何もしない書き込みに変えた。16.5） |
| run の記録 | Cosmos DB の `runs`（`/project_id`）。worker が `started`、`completed`、`failed` を書く。記録の失敗は警告だけで、run は止めない |
| ルール | `match`（`type` のパターンと、`data` のドット区切りパスへの条件）と `action`（`wake`、`record`、`ignore`、`triage`）。`triage` はモデルに回す。組織のルールを先に、プロジェクトのルールをあとに評価し、最初に当たったものを使う。版は正規化した YAML の SHA-256 の先頭12桁 |
| モデルの判断 | 選択の質問（`wake`、`record`、`ignore`）の確率の最大値が 0.6 未満、または拒否のときは `record` にする |
| 環境変数 | Ingest は `AZURE_CLIENT_ID`、`AZURE_SERVICEBUS_ENDPOINT`、`AZURE_KEY_VAULT_ENDPOINT`、`PORT`、`PROACTIVE_ROLE`。Triage は `AZURE_CLIENT_ID`、`AZURE_SERVICEBUS_ENDPOINT`、`AZURE_COSMOS_ENDPOINT`、`AZURE_COSMOS_DATABASE_NAME`、`AZURE_STORAGE_BLOB_ENDPOINT`、`AZURE_MEMORY_CONTAINER_NAME`、`AZURE_FOUNDRY_OPENAI_ENDPOINT`、`AZURE_FOUNDRY_MODEL_DEPLOYMENT_NAME`、`PROACTIVE_ROLE`。worker は M1 の変数に `AZURE_COSMOS_ENDPOINT`、`AZURE_COSMOS_DATABASE_NAME` を足した |

Ingest の検査は次の順で行う。空の秘密は設定の誤り（例外）。本文が 200,000 バイトを超えれば 413、署名が合わなければ 401、ヘッダーの形が違えば 400、JSON でなければ 400、`ping` は 200 で何もしない、`X-GitHub-Event` と `action` の組が登録簿にないものは 422、`repository.full_name` がなければ 400、CloudEvent にした JSON が 250,000 バイトを超えれば 413。鍵が読めないとき、events への送信に失敗したときは 503 で、GitHub の再配信に任せる（秘密が読めないときに署名を検証せず通すことはしない）。

### 15.3 動かし方

前提は 13 章の `azd provision` と、14 章の hosted agent、memory の用意が済んでいること。

1. `azd provision`: Ingest と Triage の Container App、Cosmos DB のコンテナー、`id-ingest`、`id-triage`、ロールができる。inbox は重複検出の設定を変えられないので、空であることを確かめて削除してから作り直す（15.5）。最初の provision では、Ingest と Triage は仮のイメージ（80 番で待ち受ける）で作られる。
2. `uv run python scripts/set_webhook_secret.py`: 共有秘密を Key Vault の `github-webhook-secret` に作る。値は出力しない。`--rotate` で作り直す。
3. `azd deploy`: worker、ingest、triage の3つ。同じ Dockerfile から、サービスごとにイメージが作られる。
4. **もう一度 `azd provision`。** `azd deploy` はイメージだけを差し替えて、Ingest の ingress のポートは 80 のままである。2回目の provision が、イメージが Container Registry のものになったことを見て、ポートを 8080 にする。これを飛ばすと、Ingest は 80 番を向いたまま、`/github` に仮のイメージの HTML を返す（M2 の確認で起きた。`e2e-0-aborted-batch-placeholder-port.txt`）。
5. `uv run python -m proactive_agent.console`: 運用コンソール（`http://127.0.0.1:8765`）。`az login` の ID が Key Vault の Secrets User と Cosmos DB のデータのロールを持つ必要がある（`azd provision` が付ける）。`AZURE_INGEST_URL` は `azd env get-values` から読む。
6. `uv run python scripts/verify_m2.py batch --state <パス>` ほか: 通しの確認。窓の外の重複は、`batch` から12分以上あけて `late` で送る。

Ingest の Container App は、最小 0、最大 2、HTTP の同時リクエスト20で増やす。Triage は最小 0、最大 3、ポーリング15秒で、`azure-servicebus` のスケールルール（`queueName: events`、`messageCount: 1`）は `id-triage` で認証する。

### 15.4 確かめたこと

2026-12-11、Japan East の `rg-proagent-m0` で実測した。時刻は UTC。ログと応答は実行した場所の `m2-evidence` に保存した（このリポジトリには入れていない）。

**ルールで決まるものと、モデルが決めるもの（完了条件1）。** 運用コンソールの雛形9つを Ingest の公開 URL に送った（`e2e-1-batch.txt`）。判断ログは次のとおりだった（`e2e-3-report.txt`）。ルール集合の版は `c09abaf077b4`。

| 雛形 | 判断 | 決めたもの |
|---|---|---|
| ci-failed（既定ブランチの CI の失敗） | wake | ルール `ci-default-branch-failed` |
| p0-issue | wake | ルール `issue-p0-opened` |
| dependabot-critical | wake | 組織のルール `org-dependabot-critical` |
| pr-opened | record | ルール `record-pr-opened` |
| push | ignore | ルール `ignore-push` |
| bot-issue | ignore | ルール `ignore-bot-sender-type` |
| untriaged-bug | wake | モデル（`model-issues`）。確率 wake 0.84、record 0.13、ignore 0.03、confidence 0.76 |
| issue-comment | wake | モデル（`model-issue-comment`）。確率 0.85、0.12、0.03、confidence 0.77 |
| other-repo（担当のないリポジトリ） | ignore | ルーティング `routing:no-assignment` |

ルールで決まった6つは `probabilities` が空で、モデルを呼んでいない。モデルを呼んだのは2つだけである。モデルの確率は呼び出しごとに変わる（`scripts/probe_decisions.py` の複数回の呼び出しで確かめた）ので、同じイベントを別のときに送ると、数値は変わりうる。

**署名（完了条件2）。** 正しい署名のイベントは 202 で通った。署名を壊して送ったものは 401（`{"error":"署名が合わない"}`）で、Ingest のログに `WARNING ... status=401` が出て、events には入らなかった。GitHub の公式のテストベクトル（秘密 `It's a Secret to Everybody`、本文 `Hello, World!`）は `tests/test_gateway.py` で通る。

**同じイベントを2回送る（完了条件3）。** 窓の内側（10分以内）では、`ci-failed` と `untriaged-bug` を `/api/resend` で再送した。どちらも Ingest は 202 を返し（Ingest のログに同じ `delivery` の 202 が2回。`ingest-console-la.txt`）、判断ログのドキュメントは1つ、inbox のメッセージは1つ（worker が受信した `message_id` は5件で、重複なし。`worker-console-la.txt`）、run は1回だった。このときは events の `MessageId = event_key` だったので、Service Bus が2回目を捨て、Triage には届かなかった（判断ログに行がない）。これを受けて `MessageId` を受け付けごとに変えた（15.5）。変えたあとの確認は下の「リードの再確認」に書いた。

窓の外では、`batch` の 12 分 31 秒後（750 秒後）に、`ci-failed`、`untriaged-bug`、`pr-opened` を同じ `delivery` のまま再送した（`e2e-4-late.txt`）。3つとも Ingest は 202 を返し、events は窓の外なので別のメッセージとして受け付けた。Triage は既存の判断（`delivered`、`sequence_number` が違う）を見つけて、`decided_by: dedupe` の判断を別の id で足した（`c78df265...:checkout-demo:dup:12`、`2d3e22b7...:checkout-demo:dup:13`、`91e2e66...:checkout-demo:dup:14`。いずれも `ignore`、`delivered`）。元の判断は変わらず、run は1件のまま、inbox は空のままだった（`e2e-5-report-after-late.txt`）。worker が受信したメッセージも5件のままである（`worker-console-la3.txt`）。Triage のログにも `decision=ignore by=dedupe` の行が出ている（`triage-console-la3.txt`）。モデルは呼び直していない（`untriaged-bug` の `dup:13` に `probabilities` がない）。events の `sequence_number` は、判断の 1 から 9 のあとが 12、13、14 で、10 と 11 が判断ログにない。窓の内側で捨てられた2つの再送が使った番号とみられるが、確かめていない。

**判断ログ（完了条件4）。** 満たしたのは、Triage に届いたすべてのイベントについてである。9つの判断がすべて `delivered`（`sequence_number` 1 から 9）で残り、窓の外の重複は `dedupe` の判断として残った（上の 12 分後の再送）。最初の実装では、窓の内側の重複を Service Bus が Triage に渡す前に捨て、判断ログに行が残らなかった。events の `MessageId` を受け付けごとに変えて解消した（次の段落）。

**リードの再確認（2026-12-11、`MessageId` を変えたあと）。** Ingest と Triage をデプロイし直し、`verify_m2.py batch` で9つの雛形、署名を壊した1件（401）、窓の内側の再送2件を送った（`lead-batch.txt`、`lead-report.txt`）。ルールが7つを決め、モデルが2つを決めた（`untriaged-bug` は wake 0.82 / record 0.15 / ignore 0.03、confidence 0.73。`issue-comment` は wake 0.75、confidence 0.63）。窓の内側の再送は、今度は Triage に届き、`…:dup:24`（`ci-failed`）と `…:dup:25`（`untriaged-bug`）が `decided_by: dedupe` で残った。元の判断は1つずつ、wake の5件は1回の run（`667642e0319efac9`、completed）にまとまった。これで、窓の内側と外側の両方の重複が判断ログに残る。

**起こしたものが run になった。** wake の5つ（ci-failed、p0-issue、dependabot-critical、モデルが決めた untriaged-bug と issue-comment）は同じプロジェクトの session に入り、worker の1回の run にまとまった（worker のログに `5 件を1回の run にまとめる`、異なる5つの `message_id`、`run 48c9a790d303b329: 完了 round_trips=4`、`5 件を complete した`。`runs` に1件、`completed`、memory ツール13回）。再送した2つ（ci-failed、untriaged-bug）の `message_id` は1回ずつしか受信されていない（`worker-console-la.txt`）。タイムラインは `event_key` で判断と run をつなげる。

**Triage の Managed Identity（追加の確認）。** `id-triage` のプリンシパル ID は `2a8c4c4b-d5ea-4a00-bd58-d19d0e9d921b`。Triage のログに、起動時のトークンの claim として `oid=2a8c4c4b-d5ea-4a00-bd58-d19d0e9d921b appid=da60a118-507b-4630-aabf-9a248f27e07a idtyp=app aud=https://cognitiveservices.azure.com` が出た（`triage-console-1.txt`）。`oid` が `id-triage` と一致し、`az login` の ID ではない。そのうえで、モデルの判断（上の2件）がこの Triage から出ている。`id-triage` の役割は、events の Data Receiver（キュー）、inbox の Data Sender（キュー）、memory コンテナーの Storage Blob Data Reader、Container Registry の AcrPull、Foundry User（アカウント）、Cosmos DB の Built-in Data Contributor（アカウント単位。`unit3-cosmos-roles.json`）。

**スケール。** Triage は events のメッセージで 0 から起き、3 replica まで増えた（`az containerapp replica list`）。キュー単位の Data Receiver で KEDA の `azure-servicebus` スケールルールが動いた。

**コールドスタート。** 眠っている Ingest への最初のリクエスト（`GET /healthz`）は 23.1 秒かかった。GitHub が webhook の応答に与える時間は 10 秒（15.7）なので、最小 0 のままでは、眠っているあとの最初の webhook がタイムアウトになりうる。窓の外の再送では、10分以上アイドルだった Ingest への最初の POST が 24.4 秒かかり（コンソールで測った。残りの POST は 1.05 秒。署名の計算と Key Vault からの秘密の取得を含む）、こちらのほうが `healthz` の測定より、イメージの変更の直後でなく、純粋に眠りからの起動だけを含む。GitHub は失敗した配信を自動では再配信しない（15.7）ので、眠ったあとの最初の webhook は、10 秒でタイムアウトとして記録され、手動で再配信するまで失われる（接続を切られたときに、Ingest が events への送信を終えるかは確かめていない）。対策は、Ingest の `minReplicas` を 1 にすること（常時1つの replica の料金がかかる）である。ユーザーが、待機中の料金を優先して最小 0 のままにすると決めた（2026-12-11）。本物の GitHub をつなぐときは、眠ったあとの最初の配信が失われうることを前提に、GitHub の配信履歴から手動で再配信する。

### 15.5 設計から変えたところ

- **inbox を作り直した。** 重複検出はキューの作成時にだけ設定できる（Service Bus の仕様。15.7）。inbox は空（active 0、dead-letter 0）で、worker は 0 replica だったので、削除して重複検出つき（1時間）で作り直した。`azd provision --preview` で、削除は inbox だけであることを確かめてから実行した。
- **Ingest の targetPort は、イメージで切り替える。** 初回の provision は仮のイメージ（80 番）を載せるので、そのときだけ 80、Container Registry のイメージのときは 8080 にした。条件は `contains(ingestImage, '.azurecr.io')`。この切り替えがあるため、deploy のあとにもう一度 provision が要る（15.3）。
- **API Management は後回し、Ingest は Container Apps。** ユーザーの決定（2026-12-11）。D8 に注記した。
- **Ingest の最小 replica は 0。** コールドスタートで GitHub の 10 秒を超えうるが、待機中の料金を優先した。ユーザーの決定（2026-12-11。15.4）。
- **重複の判定は Triage の判断ログだけが持つ。** 当初は events の `MessageId` を `event_key` にして Service Bus の重複検出でも弾いていたが、それでは窓の中の重複が判断ログに残らず、完了条件4を満たさなかった。`MessageId` を `event_key.<受け付けごとの乱数>` に変え、重複はすべて Triage に届けて `dedupe` として残す。重複のたびに Triage が1回動くが、モデルは呼ばず、Cosmos DB を読んで1行書くだけである。リードが決めた（2026-12-11）。
- **GatewayEvent に `specversion` を足した。** CloudEvents 1.0 の必須項目。
- **TriageDecision に `sequence_number` を足した。** 再配信と窓の外の重複を見分けるため（15.2）。
- **担当のないイベントも判断ログに残す。** `(none)` と `routing:no-assignment` で。判断ログに穴をあけない。
- **3つのアプリは1つのイメージ。** `PROACTIVE_ROLE` で選ぶ。ビルドは3回走るが、コードの食い違いが出ない。
- **Triage の Cosmos DB のロールはアカウント単位。** Cosmos DB のデータのロールは、コンテナー単位にもできる。M2 では `decisions`、`pending` だけを書くが、アカウント単位にした。コンテナー単位への絞り込みは M3 以降。
- **Triage の Foundry のロールは Foundry User（アカウント単位）。** Decisions API を呼ぶのに必要な最小のロールは確かめていない（15.6）。
- **Ingest のイベントの大きさの上限。** 本文 200,000 バイト、CloudEvent にした JSON 250,000 バイト。Service Bus Standard のメッセージは 256 KB までで、プロパティを含む（15.7）。claim check は M2 では使わない。

### 15.6 まだ確かめていないこと

- **inbox の重複検出がセッションつきのキューで効くこと。** 設定は入っている（`requiresDuplicateDetection: true`、1時間）。inbox への二重送信を意図的に起こしての確認はしていない（Triage が落ちて再配信される場面は、単体テストの偽物で確かめた。Azure では落としていない）。
- **Triage の判断のあとの再配信（`decided` で止まる場面）の実機での確認。**
- **Foundry の最小のロール。** Foundry User で Decisions API を呼べることは確かめたが、より狭いロールで足りるかは確かめていない。
- **GitHub の本物の webhook。** コンソールが送るのは、GitHub と同じ形に署名したものである。GitHub の本物の配信（`ping` を含む）は、リポジトリに webhook を登録していないので試していない。
- **GitHub のペイロードのパス。** 15.7 の表の最後の行を見る（確認が済んでいない）。
- **同じ配信の再配信で `X-GitHub-Delivery` が変わらないこと。** GitHub のドキュメントに明記されていなかった（15.7）。変わるなら、Ingest の `id` による重複の除去は GitHub の再配信を捕まえられない。
- **Ingest のスケールアウト。** 負荷をかけての確認はしていない。

### 15.7 出典

| 確かめたこと | 出典 | 済 / 抜粋 |
|---|---|---|
| 署名のヘッダー `X-Hub-Signature-256`、値は `sha256=` で始まる、HMAC の16進、定数時間の比較、公式のテストベクトル | [Validating webhook deliveries](https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries) | 済（テストベクトルは `tests/test_gateway.py` で通る） |
| webhook の受け手は10秒以内に 2XX で応答する。例は 202 | [Handling webhook deliveries](https://docs.github.com/en/webhooks/using-webhooks/handling-webhook-deliveries) | 抜粋 |
| 失敗した配信を GitHub は自動では再配信しない（手動、または script） | [Handling failed webhook deliveries](https://docs.github.com/en/webhooks/using-webhooks/handling-failed-webhook-deliveries) | 抜粋 |
| `X-GitHub-Delivery`（イベントを識別する GUID）、`X-GitHub-Event`、`X-Hub-Signature-256`（secret があるときだけ付く）、ペイロードの上限は 25 MB | [Webhook events and payloads](https://docs.github.com/en/webhooks/webhook-events-and-payloads) | 抜粋（ページの前半だけ読んだ）。**再配信で GUID が変わらないことは、上の2つのページに書かれていない（未確認）** |
| ルールが読むペイロードのパス（`workflow_run.conclusion`、`workflow_run.head_branch`、`repository.default_branch`、`label.name`、`issue.labels.name`、`sender.type`、`sender.login`、`pull_request.merged`、`alert.security_advisory.severity`）。参照先は [Webhook events and payloads](https://docs.github.com/en/webhooks/webhook-events-and-payloads) | 該当のイベントの節を読んでいない | **未確認**（雛形のペイロードは、記憶に基づいて書いた。本物の配信で `rule_id` が当たるかを、GitHub に webhook を登録して確かめる） |
| 重複検出は `MessageId` で行い、窓の内側の重複は成功として受け付けてから捨てる。窓は既定10分、20秒から7日。パーティションを使わないときは `MessageId` だけで一意を決める | [Duplicate detection](https://learn.microsoft.com/azure/service-bus-messaging/duplicate-detection) | 済 |
| 重複検出の有効化はキューの作成時にだけできる（あとから有効にも無効にもできない）。窓の大きさはあとから変えられる | [Enable duplicate detection](https://learn.microsoft.com/azure/service-bus-messaging/enable-duplicate-detection) | 済 |
| Standard のメッセージの大きさは 256 KB まで（プロパティを含む） | [Service Bus のクォータ](https://learn.microsoft.com/azure/service-bus-messaging/service-bus-quotas) | 済 |
| Decisions API の呼び方（選択とスコアの質問、確率と拒否） | [Decisions API](https://learn.microsoft.com/azure/foundry/openai/how-to/decisions) | 済（実測。エンドポイントは `<アカウント>.openai.azure.com`、`gpt-6-luna`） |
| Container Apps のスケールルールを Managed Identity で認証する | [Managed identity のスケールルール](https://learn.microsoft.com/azure/container-apps/managed-identity#scale-rules) | 14.7 のとおり。events のキュー単位の Data Receiver で動くことは 済（実測） |

## 16. M3 の実装

M3 では、決まった時刻に起きる Schedule（朝の brief）と、エージェントが自分で決める期限に起きる Follow-up を作った。起こす時計は Service Bus の scheduled message（D4 の変更。9章）で、Cosmos DB の `timers` が「どのタイマーが、次にいつ起きるか」の正本である。Outbox、権限の関所、Teams ボットは M3 に入れていない。brief の結果は run の記録（`final_text`）に残り、運用コンソールで読む（Teams に出すのは M4）。

### 16.1 作ったもの

| 場所 | 役割 |
|---|---|
| `src/proactive_agent/timers.py` | `Timer` の型。次の回の計算（cron、タイムゾーン、サマータイムでも安全）。起きたメッセージをストアと照らす純関数 `reconcile`（`Fire`、`Redelivery`、`Discard`） |
| `src/proactive_agent/timer_service.py` | `TimerService`。フォローアップの設定、取り消し、一覧。worker の `admit`（照合して回を記録し、schedule は次の回を arm する）と `complete`。`sync`（config とストアと予約を合わせる） |
| `src/proactive_agent/inbox_scheduler.py` | inbox への scheduled message の送信（`schedule_messages`）と取り消し（`cancel_scheduled_messages`） |
| `src/proactive_agent/schedules.py`、`config/schedules.yaml` | 周期の仕事の定義（プロジェクトごとのタイムゾーン、cron、`include_pending`、note） |
| `src/proactive_agent/store.py` | `CosmosTimerStore`（etag 付きの書き込み）、`CosmosPendingStore` の `unread_for_brief` と `mark_read`、`RunRecord` の `final_text` と `pending_event_ids` |
| `src/proactive_agent/worker.py` | 起きた回の照合、brief への保留イベントの受け渡しと既読、run の後の `complete`、失敗の振り分け |
| `src/proactive_agent/tools.py`、`tool_schemas.py` | `followup_set`、`followup_cancel`、`followup_list`。ツールの共通の入れ物 `ToolContext(memory, timers)` |
| `src/proactive_agent/run.py` | プロンプトに現在時刻（UTC とプロジェクトのタイムゾーン）と保留イベントの節を足す |
| `agent/main.py` | hosted agent の指示（`member_message` は依頼、`timer` は信頼できる note、フォローアップのツール、brief の形） |
| `src/proactive_agent/console/` | タイマーの一覧（`/api/timers`）と、最近の run の最終応答、読んだ保留イベントの数（`/api/runs`） |
| `scripts/timers_sync.py`、`scripts/verify_m3.py` | config の反映（`sync`、`list`）、Azure での通しの確認（`brief`、`followup`、`scale`、`arm`） |
| `infra/resources.bicep` | Cosmos DB の `timers`（パーティションキー `/project_id`） |

### 16.2 データの形（作ったとおり）

6章の型から変えたところを書く。

| 項目 | 内容 |
|---|---|
| Timer | `id`（schedule は `sched-<schedule_id>`、followup は `fu-<12桁>`）、`tenant_id`、`project_id`、`kind`（`followup`、`schedule`）、`status`（`active`、`cancelled`、`done`）、`note`、`cron` と `timezone`（schedule のとき必須）、`include_pending`、`created_by`（`config`、`agent`）。パーティションキーは `/project_id` |
| 回の管理 | いま予約している回は `armed_token`、`armed_due_at`、`armed_sequence_number`。最後に worker が受けた回は `fired_token`、`fired_due_at`、`fired_at`。run が終わった回は `completed_token`。`arm_token` は回ごとの乱数 |
| 予約メッセージ | `MessageId = event_id = <timer_id>:<arm_token>`、`SessionId = project_id`、`kind = timer`。`InboxEvent` は `timer_id`、`arm_token`、`due_at` を持ち、`kind` が `timer` のときに限り必須。取り消しは返ってきた SequenceNumber で行う |
| 照合（`reconcile`） | 次の順で決める。timer がない、`status` が `active` でない、`arm_token` が `completed_token` と同じ、のどれかなら `Discard`。`fired_token` と同じなら `Redelivery`（記録せずに run へ）。`armed_token` と同じなら `Fire`。どれでもなければ古い回として `Discard` |
| Schedule の次の回 | 起きた回を `Fire` として記録するときに、`max(いま, 起きた回の予定)` より後の最初の回を arm する。worker が止まっていて何回分か遅れても、遅れた分は流さず、次の未来の回へ進む |
| フォローアップの制約 | 期限は今から 1 分より先、30 日以内。note は 1 から 1000 文字。1プロジェクトの active は 20 件まで。起きた回の run の中では、そのフォローアップを取り消せない（run の終わりに `done` になる） |
| 保留イベント | `read_by`（既読にした brief のイベント ID）と `read_at`。brief は「未読」か「同じ brief のイベント ID で印がついたもの」を読む（brief が再配信されても同じ束を読む）。最大50件、超えたら省略したと prompt に書く。Triage の書き込みは、すでにあれば何もしない書き込み（`add`）にした |
| RunRecord | `final_text`（20,000 文字まで）と `pending_event_ids`（読んだ保留イベント）を足した |
| config | `config/schedules.yaml`。`projects.<id>.timezone`、`schedules[]`（`schedule_id`、`cron`、`include_pending`、`note`）。`timezone` は cron の解釈と、プロンプトの現在時刻に使う |

### 16.3 動かし方

前提は 13 章の `azd provision` と、14、15 章の hosted agent、memory、worker、triage が済んでいること。

1. `azd provision --preview`: 差分が `timers` の作成だけであることを確かめる（azd の環境が別プロジェクトのものでないことも見る。`rg-proactive-dev` には触らない）。
2. `azd provision`: `timers` コンテナーができる。
3. `azd deploy worker`、`azd deploy triage`: worker（M3 の処理）と Triage（保留の書き込みを `add` にした）。
4. `uv run python scripts/deploy_agent.py`: ツールが増えた hosted agent の新しい version。
5. `uv run python scripts/timers_sync.py sync`: `config/schedules.yaml` をストアに反映し、次の回を arm する。何度実行しても同じ状態になる。`list` で、ストアと、inbox に予約されているメッセージを見る。cron やタイムゾーンを変えたときも `sync` を実行する。

`sync` を回すのは人である（定期実行は後回し。16.6）。arm が失われた schedule（キューの作り直しなど）は、`sync` が次の回を arm し直す。予定から 10 分より前の過去のものは「失われた」とみなす。

### 16.4 確かめたこと

2026-12-11、Japan East の `rg-proagent-m0` で実測した。時刻は UTC。ログと応答は実行した場所の `m3-evidence` に保存した（このリポジトリには入れていない）。通しの確認は `scripts/verify_m3.py` で何度でもやり直せる。

**朝の brief が起きて、保留イベントをまとめて報告する（完了条件の前半）。** 本物の schedule（平日 9:00 Asia/Tokyo）は 9時を待てないので、同じ仕組みの仮の schedule（cron `*/3 * * * *`、`include_pending`）を `sync` で足して確かめた（`11-verify-brief.txt`）。

- すでに未読の保留イベント（M2 の残り）が 2 件あった。そこへ Ingest の公開 URL から `record` になるイベントを 3 件送り（202、11:05:19 から 21）、3 件とも `pending` に入った（11:05:52）。
- 11:05:55 に `sync` が仮の schedule を作って arm した（予定 11:06:00、seq=14）。予定中の worker は 0 replica だった（11:04:49 と 11:06:02 に観測）。
- 1回目は、inbox に 11:06:00.09 に enqueue され、worker が 11:06:21.27 に受けた（0 からの起動を含む。run の開始は予定の 22.5 秒後）。worker は run の前に次の回（11:09:00、seq=16）を arm した。run `7767de9896c20c05` は 11:06:22 から 11:06:43 で `completed` し、送った 3 件と、M2 の残り 2 件の計 5 件の `pending_event_ids` を持った。最終応答は、未読 5 件の要約と、最初に確認することの提案だった。5 件はすべて `read_by` が1回目の brief のイベント ID になった。
- 2回目は 11:09:00 に起き（`fired_at` 11:09:02.8、run の開始は予定の 4.0 秒後。worker は起きたまま）、run `a95bf5e77f9b902e` の `pending_event_ids` は空で、最終応答は「前回以降の新規イベントは 0 件」だった。次の回（11:12:00）がすでに arm されていた。
- 確認の結果はすべて OK だった。送った保留イベントが1回目にすべて渡った、1回目が既読にした、2回目には渡っていない、1回目の最終応答が残った、2回の run の `event_id` が違う（回ごとに arm し直した）。
- 仮の schedule は、config から外して `sync` し、`cancelled` にして予約を取り消した（11:09:26）。予約に残ったメッセージは 0 件だった。

**本物の brief の arm。** `scripts/verify_m3.py arm` が、cron `0 9 * * 1-5` と `Asia/Tokyo` から計算した次の回と、ストアの `armed_due_at` と、inbox の予約メッセージを peek した `scheduled_enqueue_time` を比べた（`10-arm-real-brief.txt`）。3つとも 2026-12-14（月）00:00 UTC（9:00 JST）で一致した。2026-12-11 は金曜なので、土日をまたいで月曜になる。`sync` を続けて2回実行しても「変更なし」だった（`06`、`08`）。

**フォローアップが期限に起きる、取り消したものは起きない（完了条件の後半）。** `12-verify-followup.txt`。エージェントに次の3つを頼んだ。

| | やったこと | 結果 |
|---|---|---|
| A | メンバーの依頼で `followup_set`（期限は約5分後） | 期限 11:26:19、worker が 11:26:21.38 に受けた（2.4 秒後）。run `b6597e89b2828875` が 11:26:21 に始まり、メモリを読み書きして 11:27:16 に `completed`。timer は `done` |
| B | `followup_set` のあと、別の依頼で `followup_cancel` | ストアは `cancelled`、予約メッセージは取り消された（inbox の予約の一覧に残っていない）。期限（11:29:19）を過ぎても run は 0 件 |
| C | ストアだけを `cancelled` にして、予約メッセージは残した（取り消しの2段目が失敗した状況） | 期限（11:26:39.69）に予約メッセージは届いた（enqueue 11:26:39.72）。worker は `判定=timer は cancelled` と記録して run にせず、メッセージを complete した。run は 0 件で、timer は `cancelled` のまま |

A の run の中で、エージェントが起きたフォローアップ自身を `followup_cancel` で取り消そうとした。1回目の確認では、これが通って timer が `done` ではなく `cancelled` になった（`12a-followup-aborted-self-cancel.txt`）。起きた回（`fired_token` がある）のフォローアップの取り消しは断ることにした（`0d333d1`、16.5）。やり直した2回目では断られ、最終応答は「タイマーはすでに発火済み」と書いた。

**予定の間は worker が 0 replica のまま、期限に起きる。** worker が 0 replica になるのを待ってから、フォローアップ D（約6分後）を予約した（`16-verify-scale.txt`）。予約の間、20 秒おきに `az containerapp replica list` を見た。期限までの15回の観測はすべて 0 replica だった（11:33:15 から 11:38:53）。期限は 11:39:05.96 で、worker が 1 replica になったのは 11:39:41 の観測だった。run `2c147d4f4d445711` は 11:39:32 に始まり（期限の 26.2 秒後、0 からの起動を含む）、11:39:50 に `completed` した。timer は `done`。予定のメッセージは、期限まで KEDA の数に入らず、期限に active になって worker を起こした。

**リードの再確認（2026-12-11）。** `verify_m3.py` の `followup` と `brief` をリードがやり直した（`lead-followup.txt`、`lead-brief-2.txt`）。フォローアップ A は期限 11:48:29 に対して worker が 11:48:31.40 に受け（2.4 秒後）、run `838e239adb5ef180` が `completed`、timer は `done`。B（ツールで取り消し）と C（ストアだけ取り消し）は run にならず、C の予約は届いて捨てられた。brief は、仮の schedule の1回目（予定 11:57:00）の run `faadb3ab3d272a17` が予定の 24.8 秒後に始まり、未読の 6 件（今回送った 3 件と、前の実行の 3 件）を報告して既読にした。2回目（12:00:00）の run `dde6d20bab0af29f` は 3.4 秒後に始まり、保留は 0 件だった。1回目の再実行は、仮の schedule の id が毎回同じため、前の実行の run を数えて予定時刻を待たずに NG を出した。script を「sync の後に始まった run だけを見る」に直した。確認のあと、inbox の予約は本物の brief（2026-12-14 00:00 UTC）の 1 件だけで、dead-letter は 0 件だった。

**テスト。** `uv run pytest` は 271 件が通る（偽の Service Bus と偽の Cosmos DB で、`reconcile` の全分岐、arm の順序と失敗、etag の衝突、取り消しの競合、sync の冪等、brief の既読、ツール、worker の失敗の振り分けを確かめる）。

### 16.5 設計から変えたところ

承認済みの形（D4 の変更。Service Bus の scheduled message を起こす時計にし、Cosmos DB の `timers` を正本にする）のうえで、実装で次の点を変えた、または決めた。

- **D4 を変えた。** 当初の「1分ごとに Timer ストアを見る Scheduler」をやめて、Service Bus の scheduled message にした（ユーザーの決定、2026-12-11。9章）。待機中の料金がなく、期限からの遅れが秒単位で、動かすものが1つ少ない。代わりに、予約が失われたときにその回が起きない弱点があるので、`timers sync` で arm し直す。**Service Bus の重複検出には頼らない。** 冪等さは `reconcile`（token の照合）が持つ。
- **照合は純関数 `reconcile`。** worker はタイマーの回を run の前に必ずストアと照らし、`Discard`（run にしない）、`Redelivery`（記録せず run へ）、`Fire`（回を記録して run へ）に分ける。取り消しや、config から外した schedule の予約が先に届いても、run にならない。
- **arm の順序。** 予約してから、`armed_token` を etag つきでストアに書く。ぶつかったら予約を取り消す。予約だけが残る失敗（ストアへの書き込みの失敗）は、worker が照合で `Discard` する。
- **次の回は `max(いま, 起きた回の予定)` から数える。** worker が止まっていた間の回を全部流さず、次の未来の回へ進む。
- **`ToolContext` に clock を持たせなかった。** 時刻の判断（期限が過去、最短1分、最長30日）は `TimerService` が持ち、ツールは時刻を使わない。
- **Triage の保留イベントの書き込みを、`upsert` から「なければ作る」に変えた。** Triage の再配信が、brief の既読の印を消さないため。Triage を再デプロイした。
- **`RunRecord` に `final_text` と `pending_event_ids` を足した。** brief の結果と、どの保留イベントを読んだかを、コンソールと確認 script が見るため。
- **brief が読む保留は 50 件まで。** 超えた分は「省略した」と書き、次の brief が読む。
- **`sync` は 10 分の猶予を持つ。** 予定から 10 分以内は「arm 済みで、まだ起きていない」とみなす。config にある `cancelled` の schedule は `active` に戻す。
- **起きたフォローアップの取り消しは断る。** run の中で自分を取り消すと `done` のはずが `cancelled` になる（Azure で見つけた。16.4）。
- **起きたフォローアップが dead-letter になったら `done` にして閉じる。** 失敗した run の timer を `active` のまま残さない。
- **arm に失敗したバッチは、全体を abandon して後退する。** 一部だけを run にしない。
- **プロジェクトのタイムゾーンは `config/schedules.yaml` から取る。** プロンプトの現在時刻の表示だけに使う。cron の解釈は schedule ごとの `timezone`。
- **12.3 の「同じワークフローの失敗を10分で1件にまとめる」は M3 に入れなかった。** まとめるのに要るのはタイマーではなく Triage の状態なので、M6 か M7 に回した。M7 の B2 で作った（20.22）。
- **4.5 の「毎回の run の最初に保留イベントを読む」は、brief だけにした。** どの run が既読にするかを決める必要があるため。広げるのは後の課題。
- **予約メッセージには TTL を設定しない。** TTL は送信時刻でなく enqueue 時刻（＝期限）から数えるので、遠い期限でも先に減らない。M3 は設定せず、キューの既定に任せる（16.7）。

### 16.6 まだ確かめていないこと

- **本物の 9:00 JST の brief が起きること。** 次の回は 2026-12-14 00:00 UTC に arm されている（peek で確認）が、起きる瞬間は待っていない。同じ仕組み（予約メッセージ、照合、arm し直し）は、仮の schedule で 2 回続けて確かめた。
- **worker が run の途中で落ちたときの再配信。** `Redelivery` と `complete` の冪等さは単体テストで確かめたが、Azure で worker を落としては確かめていない。
- **Cosmos DB の etag の衝突（412）を Azure で起こすこと。** 衝突後の再読と再試行は、偽のストアが衝突を返す単体テストで確かめた。
- **arm が失われたときの `sync` による復旧。** inbox の作り直しなどで予約が消えた状況は、Azure では作っていない（単体テストで確かめた）。
- **サマータイムをまたぐ cron。** cronsim が扱う（単体テストで、`America/New_York` の 2026-03-08 の切り替えをまたぐ回を確かめた）が、実機の Azure では日本時間の schedule だけを動かした。
- **`sync` の定期実行。** 手で回す。arm を失った schedule は、`sync` を回すまで起きない。
- **brief の結果を人に届けること。** run の記録の `final_text` に残るだけで、Teams には出ない（M4）。
- **brief 以外の run が保留イベントを読むこと。** M3 では brief だけが読む。
- **0 からの起動の遅れ。** 16.4 の数字は1回ずつの実測で、ばらつきは測っていない。

### 16.7 出典

| 確かめたこと | 出典 | 済 / 抜粋 |
|---|---|---|
| scheduled message を送ると SequenceNumber が返り、それで取り消せる。取り消しと有効化がほぼ同時のとき、取り消しても届くことがある | [Service Bus のメッセージの sequencing と scheduled messages](https://learn.microsoft.com/azure/service-bus-messaging/message-sequencing#scheduled-messages) | 済。session つきのキューで使えること、有効になる前に peek できることは実測（`11`、`10`） |
| scheduled message の TTL は、送信時でなく enqueue 時から数える | [Message expiration（TTL）](https://learn.microsoft.com/azure/service-bus-messaging/message-expiration#scheduled-messages) | 済 |
| etag（`If-Match`）が合わなければ 412 で拒否される。読み直して再試行する | [Transactions and optimistic concurrency control](https://learn.microsoft.com/azure/cosmos-db/database-transactions-optimistic-concurrency#optimistic-concurrency-control) | 済 |
| 412 は SDK が自動では再試行しない（アプリが読み直して再試行する）。409 は同じ id があること | [Design resilient applications with Azure Cosmos DB SDKs](https://learn.microsoft.com/azure/cosmos-db/conceptual-resilient-sdk-applications#should-my-application-retry-on-errors) | 済 |
| 部分更新（patch）。`set` は項目がなければ作る。1回に 10 操作まで | [Partial document update](https://learn.microsoft.com/azure/cosmos-db/partial-document-update) | 済。brief の既読は `set` の2操作（`read_by`、`read_at`） |
| Python SDK の `replace_item` と `patch_item` の `etag`、`match_condition` | [ContainerProxy](https://learn.microsoft.com/python/api/azure-cosmos/azure.cosmos.containerproxy?view=azure-python) | 済。`IfNotModified` で使う |
| 予定中のメッセージ（scheduled）は KEDA の `messageCount` に数えられず、worker は 0 のまま。active になると起きる | `m3-spike/keda_replicas.txt`（実測）と 16.4 | 実測 |
| cron の解釈（`cronsim`）とサマータイム | [cronsim](https://github.com/cuu508/cronsim)（ライブラリの説明）、`tzdata` | 抜粋（Azure のサービス仕様ではない） |

## 17. M4 の実装

M4 では、エージェントの投稿を outbox に溜めて配信する Dispatcher と、配信先のチャットの保存先（Cosmos DB の `chat`）を作った。投稿はプロジェクトのスレッド（`thread_key`）に付き、メンバーの書き込みは `member_message` として inbox に入り、エージェントが同じスレッドに返事をする。メンバーが使う専用のチャットアプリ（Entra ID でサインインする Web 画面）は単位（b）で、17.8 に書く。17.1 から 17.7 は単位（a）で、そのアプリが読む `chat` コンテナーまでを作り、運用コンソールの簡易な表示と `scripts/verify_m4.py` で確かめた。Teams ボットは作らない（ユーザーの決定、2026-12-12。9章 D5）。Teams は、あとで `ChannelAdapter` の裏に足せる形にした。承認の流れ（M5）は含めない。

### 17.1 作ったもの

| 場所 | 役割 |
|---|---|
| `src/proactive_agent/chat.py` | チャットの型（`ChatThread`、`ChatMessage`、`Author`）と、`thread_key` の規則、決まった `thread_id`、`CosmosChatStore`（なければ作る書き込み、最近のスレッドとメッセージの読み取り）。worker の都合（run、outbox）は持ち込まない。チャットアプリが同じモジュールを使う |
| `src/proactive_agent/outbox.py` | `OutboxMessage`、`RunReceipt`、`CosmosOutboxStore`（1回のバッチ書き込み、受領証の検索、試した回数と状態の更新）、`ServiceBusDispatchQueue`（配信の依頼を `outbox` キューへ送る） |
| `src/proactive_agent/dispatcher.py` | Dispatcher。`ChannelAdapter`（プロトコル）と `ChatAdapter`、配信の再試行、障害の注入（`DISPATCH_FAULTS`）。`__main__.py` の `dispatcher` ロール |
| `src/proactive_agent/events.py` | `InboxEvent.thread_key`。`member_message` では `actor_id`、`text` と並んで必須 |
| `src/proactive_agent/tools.py`、`tool_schemas.py` | `post_message(thread_key, text)`（run の中で溜めるだけ。1 run に 10 件まで）、`list_threads(limit?)`、`read_thread(thread_key)`（スレッドの最近の書き込み 20 件を ID 付きで読む。12-19 に足した。21.19） |
| `src/proactive_agent/run.py` | `member_message` のプロンプトに、そのスレッドの最近のメッセージ（20 件まで）を入れる |
| `src/proactive_agent/worker.py` | run の前に受領証を引き、処理済みのイベントは run し直さない。成功したら outbox と受領証を1回のバッチで書き、配信の依頼を送り、そのあと完了する |
| `src/proactive_agent/console/` | outbox の行（状態、試した回数、最後の失敗）とチャットのスレッドの表示（`/api/outbox`、`/api/chat`） |
| `agent/main.py` | hosted agent の指示（投稿の使い方、`thread_key` の付け方、`member_message` には同じスレッドに返事する、最初は黙る） |
| `infra/resources.bicep`、`azure.yaml` | Cosmos DB の `outbox`、`chat`（どちらも `/project_id`）、Service Bus の `outbox` キュー（session あり）、dispatcher の Container App と Managed Identity、ロール |
| `scripts/verify_m4.py` | Azure での通しの確認（`wake`、`related`、`reply`、`dispatch`、`status`、`cleanup`） |

### 17.2 データの形（作ったとおり）

| 項目 | 内容 |
|---|---|
| `thread_key` | 英小文字と数字とハイフンで、先頭は英数字、64 文字まで（`^[a-z0-9][a-z0-9-]{0,63}$`）。エージェントが指定する値にも同じ規則を適用する。例は `ci-checkout-web-main`、`brief-2026-12-14` |
| `thread_id` | `th-` と `sha256(project_id + "\n" + key)` の先頭 16 桁。同じ話題なら、誰がいつ書いても同じ ID になる（対応表は持たない）。最初のメッセージがスレッドを作る |
| `ChatThread`（`chat`、`/project_id`） | `id`、`type="thread"`、`project_id`、`key`、`title`（最初のメッセージの1行目を 80 文字まで）、`created_by`、`created_at`、`last_message_at` |
| `ChatMessage`（同じ `chat`） | `id`（エージェントは outbox の `message_id`、メンバーは `cm-<uuid>`）、`type="message"`、`project_id`、`thread_id`、`author`（`kind` は `agent` か `member`、`id`、`name`）、`text`、`created_at`、`run_id` |
| `OutboxMessage`（`outbox`、`/project_id`） | `id`（= `message_id` = `<run_id>-<連番 2 桁>`）、`type="message"`、`tenant_id`、`project_id`、`run_id`、`seq`、`channel`（M4 は `chat` だけ）、`thread_key`、`text`、`status`（`pending`、`sent`、`failed`）、`created_at`、`attempts`、`sent_at`、`last_error` |
| `RunReceipt`（同じ `outbox`） | `id`（`rcpt-<run_id>`）、`type="receipt"`、`project_id`、`run_id`、`event_ids`、`outbox_ids`、`created_at`。run が受け取ったイベントごとに、処理が済んだ印になる |
| `run_id` | 受け取ったイベント ID の集合（並べ替えたもの）の sha256 の先頭 16 桁（7章のまま）。バッチが大きくなると変わる |
| 配信の依頼 | `outbox` キューのメッセージ。本文は `{project_id, message_id}`、`MessageId` は outbox の `id`、`SessionId` は `project_id`。重複検出は付けない（再送が通らなくなるため） |
| `RunRecord.outbox_ids` | その run が書いた outbox の行の ID |
| 保存の順序と制約 | outbox の行と受領証は、同じパーティション（`project_id`）への 1 回のトランザクショナルバッチで書く。バッチは同じ論理パーティション内で、1 回に 100 操作まで、2 MB まで、実行 5 秒まで、全部成功か全部失敗（出典 17.7）。M4 は 1 run あたり投稿 10 件と受領証 1 件の最大 11 操作なので収まる |

### 17.3 動かし方

前提は 13 章から 16 章までが済んでいること。

1. `azd provision --preview`（what-if）: 差分が `rg-proagent-m0` の中の `outbox`、`chat`、キュー、dispatcher、ロールの追加だけで、削除や置き換えがないことを確かめる（`rg-proactive-dev` には触らない）。
2. `azd provision`: コンテナー、キュー、dispatcher の Container App ができる。
3. `azd deploy worker`、`azd deploy dispatcher`（worker を先に。dispatcher は同じイメージで `PROACTIVE_ROLE=dispatcher`）。
4. `uv run python scripts/deploy_agent.py`: 投稿のツールと新しい指示を持つ hosted agent の新しい version。
5. 確認: `uv run python scripts/seed_memory.py`（確認用プロジェクト `verify-m4` の charter を置く）のあと、`uv run python scripts/verify_m4.py wake`、`related`、`reply`、`dispatch --label ... --expect-attempts N`、`status`、`cleanup`。`dispatch` は合成した outbox の行を worker と同じ書き込みで作り、dispatcher に配信させる。障害の注入は dispatcher の環境変数 `DISPATCH_FAULTS`（`transient=N`、`crash_after_deliver=1`）で、`az containerapp update --set-env-vars` で付け、`--remove-env-vars` で外す。付けた dispatcher は起動時に警告を大きく出す。

### 17.4 確かめたこと

2026-12-11（UTC。日本時間では 12-12 の未明）の 18:07 から 18:30 に、Japan East の `rg-proagent-m0` で実測した。時刻は UTC。ログと応答は実行した場所の `m4-evidence`（01 から 24 の番号つき）に保存した。このリポジトリには入れていない。

| 確かめたこと | 結果 | 証拠 |
|---|---|---|
| 起こすイベントで、エージェントの通知がチャットのスレッドに届く | `verify-m4` プロジェクトに「main の CI が失敗」を送った。run `53244c34b25d87fb` は 17 秒（18:11:49 から 18:12:06）、往復 2 回で `list_threads`、`post_message` を呼び、outbox に 1 行を書いた。dispatcher は 0 レプリカから KEDA で起き、18:12:24 に `sent`、`attempts=1`、チャットのスレッド `ci-checkout-web-main` に `author.kind=agent` のメッセージが 1 件入った。run の終わりから届くまでは約 19 秒で、dispatcher が 0 から起きる時間を含む | `11-wake.txt`、`24-dispatcher-console-all.txt` |
| 同じ話題の続報 | 続報を送ると、エージェントは `list_threads` を呼んで、既存の `ci-checkout-web-main` に投稿した（同じ key を選んだ）。run は 21 秒。dispatcher が起きている間は、受信から `sent` まで約 0.2 秒だった。これは 1 回の観察で、モデルが毎回同じ key を選ぶとは言えない | `12-related.txt` |
| メンバーの書き込みにエージェントが同じスレッドで返事する | スクリプトが（チャットアプリと同じ手順で）`chat` にメンバーのメッセージを書き、その ID を `event_id` にして inbox へ `member_message` を送った。run は 22 秒、往復 1 回で `post_message` を呼び、同じ `thread_key` に返事を書いて、受信から約 0.2 秒で `sent`。スレッドにはメンバー 1 件とエージェント 1 件が入った | `13-reply.txt` |
| 一時的な失敗（`DISPATCH_FAULTS=transient=2`）の再試行 | 合成した行は `status=sent`、`attempts=3`、チャットのメッセージは 1 件。dispatcher のログに、1 回目と 2 回目が「一時的な失敗（429 相当）」、1 秒後の再試行、3 回目の成功が出た（18:18:02 から 18:18:05）。ロックを持ったままの再試行で、abandon はなし | `15-fault-transient.txt`、`24-dispatcher-console-all.txt` |
| 配信の直後にプロセスが落ちる（`crash_after_deliver=1`） | 合成した行は `status=sent`、`attempts=2`、チャットのメッセージは 1 件。1 回目の配信でメッセージを書いた直後にプロセスを落とし、コンテナーが再起動して同じメッセージを受け取り（落ちた 18:28:48 の約 13 秒後の 18:29:02）、「チャットにすでにある（conflict）。二重には書かない」とログに出して、`sent` にして完了した。ただし再配信は**セッションロックの期限切れを待たずに**、プロセスが落ちた直後に起きた（17.5 の（b）） | `18-fault-crash.txt`、`24-dispatcher-console-all.txt`（`verify-709ab716e2`） |
| 落ち続ける場合でも二重にならない | 最初の実施では、落とす条件を `delivery_count == 0` にしていたため、再起動のたびに落ちた（`delivery_count` が増えないため。17.5 の（b））。同じ行が 5 回配信され、そのたびに「すでにある」の経路を通り、6 回目（障害を外したあと）に `sent` になった。チャットのメッセージは 1 件のまま。条件を `attempts` に変えて再実施したのが上の行 | `18a-fault-crash-loop-with-delivery_count-condition.txt`、`24-dispatcher-console-all.txt` |
| 処理済みのイベントの再配信（受領証） | 処理済みの `ad32808f-…`（上の `wake` のイベント）を、別の `MessageId` で inbox に送り直した（同じ `MessageId` は inbox の重複検出に弾かれるため）。worker のログに「1 件は受領証がある（処理済み）。エージェントを呼ばずに配信の依頼を送り直す」と出て、run は増えず（`53244c34b25d87fb` のまま）、dispatcher は「`53244c34b25d87fb-01` は sent なので何もしない（二重の依頼）」とログに出して飛ばした。outbox の行は `sent`、`attempts=1` のまま、チャットのメッセージは 1 件。inbox と outbox キューは空になった | `26-resend.txt`、`27-worker-console-resend.txt`、`27-dispatcher-console-resend.txt` |
| 後始末 | 障害の注入（`DISPATCH_FAULTS`）を外した。このスクリプトの実行でエージェントが設定したフォローアップ 2 件（`checkout-demo`）を取り消し、active のフォローアップは 0 件。worker は 0 レプリカ、dispatcher は最後の配信（18:29:02）の約 6 分半後（18:35）に 0 になった。triage も 0 | `22-cleanup-verify-m4.txt`、`22-cleanup-checkout-demo.txt`、`23-status-final.txt` |

Ingest と Triage を通る経路（`checkout-demo` に「main の CI が失敗」と「P0 の Issue」を署名つきで送った。18:07 と 18:09）では、どちらも run は `completed` で outbox は 0 件、受領証（`rcpt-f25d594fbe098192`、`rcpt-235a91e40ea7d877`。どちらも `outbox_ids` が空。`25-state-after.txt`）だけが書かれた。`checkout-demo` の charter が「連絡してよい時間は平日の 9 時から 19 時」で、実行が日本時間の土曜の未明だったためで、エージェントは投稿せず、次の営業日 9 時にフォローアップを設定した（「最初は黙る」の指示どおり）。通知が出る確認は、時間帯の制約がない `verify-m4` プロジェクトで行った。この 2 回の証拠は `08-wake.txt`、`09-wake-p0.txt`。この 2 回の run は memory も書いた（17.6）。

**単体テストで確かめたこと。** 342 件が通る。そのうち、受領証が run のやり直しを止めること（`tests/test_outbox_flow.py`）として、受領証が書かれたあとの再配信は agent を呼ばず二重に投稿しない、バッチが大きくなって再配信されても新しいイベントだけを run する、受領証の検索に失敗したらバッチ全体を abandon する、がある。「outbox を書いたあと、inbox の完了の前」に worker が落ちる状況は、約 100 ミリ秒の窓なので Azure では狙って再現できない。代わりに、処理済みのイベントを送り直して、受領証が見つかる側の経路を Azure で通した（上の「処理済みのイベントの再配信」）。バッチが大きくなる場合（新しいイベントが加わる）は単体テストだけ。dispatcher（`tests/test_dispatcher.py`）は、再試行（`Retry-After` と指数バックオフ）、`sent` の行を飛ばすこと、落ちたあとの再配信、恒久的な失敗が `failed` と dead-letter になることを確かめた。`thread_key` の検証は `tests/test_chat.py`。

### 17.5 設計から変えたところ

承認済みの形（outbox と dispatcher、`chat` を読むチャットアプリ。D5 の変更）のうえで、次の点を変えた、または決めた。

- **（a）Change Feed ではなく Service Bus のキューにした。**これは選んだのであって、Learn で確かめた事実ではない。Azure Functions on Container Apps では Cosmos DB のトリガー（KEDA）が 0 からのスケールに対応する（[出典](https://learn.microsoft.com/azure/azure-functions/functions-container-apps-hosting#event-driven-scaling)）ので、Change Feed でも 0 から起こせる。Python の SDK にチェンジフィードプロセッサー相当があるかは確かめられなかった。キューにした理由は、worker と triage と同じ KEDA の形で動かせること、再配信と dead-letter が Service Bus の機能で足りること、`project_id` の session で順序が保てること、lease コンテナーが要らないこと。`infra/resources.bicep` のキューの定義にも同じ説明を書いた。
- **（b）落とす障害の条件は、`delivery_count` ではなく行の `attempts` にした。**スケッチは「`delivery_count` が 1 のとき」と書いていたが、Python SDK では最初の配信が 0 なので、0 のときだけ落とすことにした。ところが、プロセスが落ちて接続が切れると、メッセージは直ちに戻り、`delivery_count` は 0 のまま増えなかった（5 回続けて 0）。再起動のたびに落ち続けた。Learn の 2 つのページはこの点で食い違っている（接続が切れたときは増えない、と書くページと、ロックの期限が切れてから増える、と書くページ。17.7）ので、この主張は Azure での実測だけを根拠にする。行に残した `attempts`（配信の前に増やす）なら再起動をまたいで正しく働くので、「`transient` の失敗を使い切った次の試行で 1 回だけ落とす」に変えた。
- **（b'）落ちたあとの再配信は、ロックの期限切れではなく解放で起きる。**依頼文は「セッションロックの期限切れのあとに再配信される」を想定していたが、Azure では、プロセスが落ちた約 13 秒後（コンテナーの再起動の時間）に、ロックの期限を待たずに戻った。アダプターが冪等なので結果は同じ。ロックの期限切れ（`lockDuration` は 1 分）を経由する再配信は Azure では確かめていない。
- **（c）`mark_read`（brief の既読）は、受領証を書く前に行う。**受領証を見つけて戻ってきたバッチは、brief が読んだ保留イベントの束を作り直せないため。
- **（d）worker に `outbox` キューの Sender のロールは足していない。**worker はすでに名前空間の Data Owner を持つ。
- **（e）`ChatMessage.created_at` は、dispatcher が最初に作ったときの時刻にした。**「なければ作る」なので、再配信でも最初の値が残る。
- **（f）`outbox` キューには重複検出を付けない。**再送（受領証に基づく再依頼）が通るようにするため。ロックは `lockDuration` を 1 分、`maxDeliveryCount` を 10 にした。
- **（g）dispatcher は同じセッションを持ったまま、1 回の配信を最大 5 回まで試す。**待ち時間は `Retry-After` か、揺らぎ付きの指数バックオフ。使い切ったら abandon する。`Retry-After` が 30 秒より長いときは待たずに abandon する。恒久的な失敗は `failed` にして dead-letter にする。
- **（h）`post_message` は run の中では何も送らない。**溜めて、run が成功したときだけ outbox に書く。失敗した run の投稿は捨てる。
- **（i）既存の `scripts/run_once.py` は M3 から動かない（`run_batch` が `timers` を要求する）。**M4 では触っていない。
- **（j）運用コンソールは、チャットと outbox の読み取りだけにした。**チャットアプリ（b）の代わりではない。

### 17.6 まだ確かめていないこと

- **受領証が、大きくなったバッチで効くこと。**受領証が見つかって全部が処理済みの側は Azure で通した（17.4）。処理済みと未処理が混ざったバッチ（処理済みを飛ばして、新しいイベントだけを run する）は単体テストだけ。
- **Ingest、Triage、worker、outbox、dispatcher、チャットを1本で通した、投稿のある run。**Ingest と Triage を通した 2 回の run（`checkout-demo`）は連絡の時間帯の外で投稿しなかった。投稿のある run は、`verify-m4` に inbox へ直接送ったイベントだった。
- **`checkout-demo` の memory に、この確認の run が書いたものが残っている。**18:07 と 18:09 の run が `notes/checkout-api-main-ci.md`（18:07 の失敗イベントを足した）、`notes/issue31-duplicate-charge.md`（18:09 の通知を足した）、`index.md` を更新した。どちらも M2 と M3 の確認で送ったデモのイベントと同じ話題で、M3 の確認の run が書いたものも同じ index にある。戻していない（`index.md` を seed し直すと、これまでの全部のメモが目次から消えるため）。2026-12-14 00:00 UTC の本物の brief は、この memory を読むので、これらの話題を `brief-2026-12-14` に書く可能性がある。
- **テスト用の行が残っている。**`outbox` と `chat` に `verify-m4` の行（outbox の行 7 件と受領証 7 件、チャットのメッセージ 8 件とスレッド 4 件）と、memory の `contoso/verify-m4/`（charter と index）。消していない。
- **ロックの期限切れを経由する再配信。**17.5 の（b'）。ロックを長く持つ処理（遅い配信先）を作っていない。
- **Teams アダプター。**作っていない。将来の Teams のアダプターは、配信の直後に落ちると同じメッセージが 2 回出る（at-least-once）。チャットは「なければ作る」で冪等だから、1 回だけになる。Teams に足すときは、この窓をどう扱うかを決める必要がある。
- **レート制限（429）の実機。**注入した一時的な失敗で再試行の動きは確かめたが、本物のチャネルが返す 429 と `Retry-After` は試していない。
- **dispatcher の同時実行。**最大 2 レプリカにしているが、2 つが同じ `project_id` のセッションを取り合う状況（session は 1 つの受け手が持つ）は、1 つのレプリカでしか動かしていない。
- **勤務時間外の送信の遅延、`reported.md` との重複排除（4.8 のペース配分）。**M4 に入れていない。
- **`member_message` を送る側の認証。**単位（b）で作った（17.8）。単位（a）の確認では、検証スクリプトが inbox に直接送った。
- **0 からの起動の遅れのばらつき。**run の終わりから届くまで 19 秒の 1 回の実測だけ。
- **`az containerapp update` のあとに古いリビジョンのレプリカが数分生き続けること。**障害の注入の最初の試行（`15a-fault-transient-invalid-old-replica.txt`）では、環境変数を付けた直後に配信が古いレプリカ（障害なし）に取られ、`attempts=1` で終わった。確認では古いリビジョンを `az containerapp revision deactivate` で止めてから行った。本番には関係しない。

### 17.7 出典

| 確かめたこと | 出典 | 済 / 抜粋 |
|---|---|---|
| トランザクショナルバッチは同じパーティションキーの項目に限り、100 操作まで、2 MB まで、実行 5 秒まで。失敗した操作以外は 424、すでにある項目の作成は 409 | [Transactional batch operations in Azure Cosmos DB](https://learn.microsoft.com/azure/cosmos-db/transactional-batch#limitations)、[Service quotas and default limits](https://learn.microsoft.com/azure/cosmos-db/concepts-limits#per-request-limits) | 済 |
| Functions on Container Apps では、Cosmos DB（KEDA）、Service Bus などのトリガーが 0 からスケールする。Cosmos DB のトリガーは lease コンテナーを使う | [Azure Container Apps hosting of Azure Functions](https://learn.microsoft.com/azure/azure-functions/functions-container-apps-hosting#event-driven-scaling)、[Cosmos DB と Functions](https://learn.microsoft.com/azure/cosmos-db/change-feed-functions) | 済（17.5 の（a）の根拠） |
| 配信回数（delivery count）は、ロックの期限切れか abandon で増え、設定した回数を超えると dead-letter になる。接続が切れてロックを失ったときの数え方は、ページによって食い違う（settlement のページは「増えない」、dead-letter のページは「ロックの期限が切れてから増える」） | [Message transfers, locks, and settlement](https://learn.microsoft.com/azure/service-bus-messaging/message-transfers-locks-settlement#settling-receive-operations)、[Dead-letter queues（最大配信回数）](https://learn.microsoft.com/azure/service-bus-messaging/service-bus-dead-letter-queues#maximum-delivery-count) | 食い違いあり。落ちた直後に、`delivery_count` が増えないまま戻ることは Azure で実測（17.4） |
| メッセージの冪等な処理は `message-id` で重複を見分ける | [Message transfers, locks, and settlement](https://learn.microsoft.com/azure/service-bus-messaging/message-transfers-locks-settlement#settling-receive-operations) | 済 |
| session つきのキューで、abandon したメッセージは最大配信回数まで同じ受け手に戻る | [Message sessions](https://learn.microsoft.com/azure/service-bus-messaging/message-sessions#maximum-delivery-count-in-sessions) | 済 |
| Teams のレート制限、プロアクティブなメッセージ（将来の Teams アダプターの前提） | 4.8 の出典 | 4.8 のまま |

### 17.8 チャットアプリ（単位 b）

メンバーが使う Web 画面を作った。Entra ID でサインインし、プロジェクトのチャネル（スレッドとメッセージ。エージェントの投稿を含む）を読み、新しいスレッドを始め、返信する。書き込みは `member_message` として inbox に入り、エージェントが同じスレッドに返事する。サインインは Container Apps 組み込みの認証（Easy Auth）に任せ、アプリはサインインした人の ID を、プラットフォームが付ける見出しからだけ読む。M4 の認可は「このディレクトリでサインインできる人なら、全プロジェクトを読み書きできる」だけで、ロール（承認できる人）は M5 で決める。

#### 17.8.1 作ったもの

| 場所 | 役割 |
|---|---|
| `src/proactive_agent/chat_app/app.py` | FastAPI のアプリ。サインインした人（`Member`）を `X-MS-CLIENT-PRINCIPAL` の `oid` と `name` から作る。`ChatService`（書き込みの手順）、画面（プロジェクト一覧、チャネル、新しいスレッド、返信）、JSON の口、同じオリジンの確認、CSP |
| `src/proactive_agent/chat_app/server.py` | 起動（`PROACTIVE_ROLE=chat`）。プロジェクトの一覧は、worker と同じ `config/` の担当割り当てと周期の仕事から作る |
| `src/proactive_agent/chat_app/templates/`、`static/` | Jinja のテンプレート（自動エスケープ）と、CSS と JS（外部の JS フレームワークなし。数秒ごとに JSON を取り直して、足りないメッセージだけ足す。本文は `textContent` で入れる） |
| `src/proactive_agent/inbox_scheduler.py`、`chat.py` | `ServiceBusInboxSender`（`MessageId` = `event_id`、`SessionId` = `project_id`）。`CosmosChatStore.get_message` |
| `config/schedules.yaml` | 確認用の `verify-m4` を、周期のないプロジェクトとして足した |
| `scripts/setup_chat_auth.py` | Entra のアプリ登録を作る、または整える（冪等。シークレットは作らない）。client ID を azd env の `AZURE_CHAT_CLIENT_ID` に入れる |
| `infra/resources.bicep`、`azure.yaml` | chat の Container App（外部公開、最小 0）、専用の Managed Identity、`authConfigs`、inbox の Data Sender、Cosmos DB のロール |
| `scripts/verify_chat.py` | Azure での確認（`edge`、`post`、`retry`、`origin`、`status`）。`az account get-access-token --scope` の bearer で API を呼ぶ |
| `tests/test_chat_app.py` | 振る舞いの単体テスト（29 件） |

#### 17.8.2 構成とデータの流れ

- **サインイン。**未認証の要求は、アプリに届く前に Easy Auth が止める（`unauthenticatedClientAction: RedirectToLoginPage`）。ブラウザーは `login.microsoftonline.com` へ転送される。クライアントシークレットは持たない。シークレットがないと implicit flow になり、ID トークンだけが返る（Learn。17.8.7）。アプリが要るのは「だれか」だけで、ユーザーとして別の API を呼ばないので足りる。リダイレクト URI は `<チャットアプリの URL>/.auth/login/aad/callback`。
- **アプリ登録。**単一テナント（`AzureADMyOrg`）。ID トークンの発行を有効にし、アクセストークンの発行は無効にする。スコープ `chat.access` を公開して Azure CLI（`04b07795-8ddb-461a-bbee-02f9e1bf7b46`）を事前承認する。アクセストークンは v2 にする（`requestedAccessTokenVersion = 2`。Easy Auth の issuer が `/v2.0` なので、v1 の issuer のトークンは通らない）。スクリプトで確認する人は `az account get-access-token --scope api://<client ID>/chat.access` の bearer で API を呼ぶ。Easy Auth の `allowedAudiences` に `api://<client ID>` を足してある（client ID 自身は常に許される）。
- **書き込む人。**`author.id` と `InboxEvent.actor_id` は `X-MS-CLIENT-PRINCIPAL`（Base64 の JSON）の `oid` だけから決め、表示名は `name` クレームから決める。`X-MS-CLIENT-PRINCIPAL-NAME` は UPN（メールの形）になりうるので使わない。`name` がなければ `member-<oid の先頭 8 桁>`。`oid` が GUID の形でなければ 401。リクエストの本文とフォームの `author`、`actor_id` は読まない。
- **書き込みの手順（`ChatService.post`）。**メッセージ ID は呼び出し側が決める（`cm-<uuid>`。画面はフォームの hidden に入れる）。(1) プロジェクトと ID の形と本文（1 から 4,000 文字）を確かめる。(2) 返信なら、そのスレッドが `chat` にあることを確かめて、その `key` を使う。新しいスレッドなら、`key` は `m-` と ID の uuid の先頭 16 桁（ID から決まるので、再送しても同じスレッドで、孤児のスレッドができない）。(3) `CosmosChatStore.add_message`（なければ作る）。(4) 保存された内容を読み戻し、作者とスレッドが呼び出した人の指定と違えば 409。(5) 保存された内容で `InboxEvent(kind=member_message, event_id = メッセージ ID, actor_id = oid, source="chat")` を inbox へ送る。再送（(3) が作らなかった）でも (5) までやり直す。前回は (3) のあと、(5) の前に落ちたかもしれないため。inbox に送れなければ 503 を返す（同じ ID でもう一度送れる）。
- **二重を止めるもの。**同じ ID の再送は、chat では「なければ作る」で 1 件のまま。inbox には同じ `MessageId` で何度か届きうるが、inbox の重複検出（窓 1 時間）が 2 通目以降を落とすと考えられる。窓を過ぎた再送は、worker の受領証が run のやり直しを止める（単位 a。17.4）。
- **画面。**プロジェクト一覧、チャネル（スレッドは最後の書き込みが新しい順に 15 件まで、1 スレッドに最近の 30 件）、新しいスレッドと返信のフォーム。エージェントのメッセージ、自分のメッセージ、他のメンバーのメッセージを、CSS のクラスで色分けする。JS が 5 秒ごとに `/api/projects/<id>/channel` を取り（タブが非表示のときは取らない）、画面にないスレッドとメッセージを足す。JSON には他のメンバーのオブジェクト ID を出さない（自分のメッセージかどうかを示す `mine` だけ）。
- **別のサイトからの POST。**Origin があり、`Host` と違えば 403（運用コンソールと同じ）。CSP は `default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'`（インラインのスクリプトと style を許さない）。エージェントとメンバーの文字列は信用せず、Jinja の自動エスケープと `textContent` で入れる。
- **API。**`GET /api/me`、`GET /api/projects`、`GET /api/projects/<id>/channel`、`POST /api/projects/<id>/messages`（`{message_id, text, thread_id?}`）。`thread_id` を省くと新しいスレッド。

#### 17.8.3 動かし方

17.3 までが済んでいること。

1. `uv run python scripts/setup_chat_auth.py`: アプリ登録とサービスプリンシパルを作り、`AZURE_CHAT_CLIENT_ID` を azd env に入れる。リダイレクト URI は、Container Apps の環境の既定ドメインとアプリ名（`ca-chat-<トークン>`）から決める（provision の前にできる）。
2. `azd provision --preview`（変更が `rg-proagent-m0` の中だけで、削除や置き換えがないことを見る）、`azd provision`。client ID が空だと Bicep が通らない（認証なしで公開しないため）。初回は仮のイメージ（80 番）で作る。
3. `azd deploy chat`、そのあと `azd provision` をもう一度。イメージが載ったので、待ち受けのポートを 8080 に直す（ingest と同じ。しないと新しいリビジョンがポートの不一致で動かない）。
4. 確認: `uv run python scripts/verify_chat.py edge`、`post`、`retry`、`origin`、`status`。
5. ブラウザーで `AZURE_CHAT_URL`（`azd env get-values`）を開く。サインインに転送される。

#### 17.8.4 確かめたこと

2026-12-11（UTC。日本時間では 12-12 の朝）の夜、Japan East の `rg-proagent-m0` で実施した。時刻は UTC。ログと応答は実行した場所の `m4-evidence`（40 番から 54 番）に保存した。このリポジトリには入れていない。時間はどれも **1 回の観測** で、ばらつきは見ていない。

| 確かめたこと | 結果 | 証拠 |
|---|---|---|
| アプリ登録を、このディレクトリのゲスト（個人の Microsoft アカウント）が script で作れる。冪等である | 作れた（Graph REST）。2 回目の実行は「ある」と出して何も増やさない。アプリ登録は 1 件、シークレットなし | `40-setup-chat-auth-1.txt`、`40-setup-chat-auth-2-rerun.txt` |
| provision の予測と実行 | 作るのは chat の Container App、`authConfigs`、`id-chat-*` など。削除なし、`rg-proagent-m0` の外なし。`azd deploy chat`（ACR での build を含む）は 1 分 7 秒 | `41-provision-preview.txt`、`41-whatif.json`、`42-provision.txt`、`46-deploy-chat.txt` |
| 未認証の GET `/` | 非ブラウザーの User-Agent では **401**（`WWW-Authenticate: Bearer`）。ブラウザーの User-Agent では、`Accept` が html でも json でも、fetch 風でも **302**（`login.microsoftonline.com/<テナント>/oauth2/v2.0/authorize?response_type=id_token…`）。転送か 401 かは、パスや `Accept` ではなく User-Agent で決まるように見える（Learn の「ネイティブのアプリには 401」の記述と合う。推測） | `44-probe.txt`、`48-edge.txt` |
| 未認証の API 呼び出しと POST | 401。chat には何も書かれない。無効な bearer は 401。`X-Requested-With: XMLHttpRequest` を付けた未認証の GET は 403（理由は確かめていない） | `44-probe.txt`、`48-edge.txt` |
| 偽の `X-MS-CLIENT-PRINCIPAL`、`-ID`、`-NAME` を付けた要求 | bearer なしでは 401。正しい bearer ありでは、`/api/me` の ID は偽の値にならない（プラットフォームが上書きまたは削除する。Learn の記述と合う） | `44-probe.txt`（一時的に入れた診断の口で見た。その口は消してある）、`48-edge.txt` |
| bearer（`az account get-access-token --scope api://<id>/chat.access`）を Easy Auth が検証する | 通った。トークンは `ver` 2.0、`iss` は `login.microsoftonline.com/<テナント>/v2.0`、`aud` は client ID（GUID）。`azure-identity` の `AzureCliCredential` は scope を `--resource` に渡し、このスコープでは `AADSTS500011` になった。`az` を直接呼ぶと通る | `44-probe.txt` |
| アプリが受け取る見出し | `X-MS-CLIENT-PRINCIPAL`（`auth_typ=aad`）、`-ID`、`-IDP`、`-NAME`。オブジェクト ID のクレームの型は `http://schemas.microsoft.com/identity/claims/objectidentifier`（長い URI）、表示名は `name`。`Host` は公開の FQDN、`X-Forwarded-Proto` は `https`、bearer の呼び出しに `Origin` はない | `44-probe.txt` |
| プロジェクト一覧と本人 | `verify-m4` と `checkout-demo`。`/api/me` の ID は、サインインしている本人と一致 | `49-post.txt` |
| 新しいスレッドを始める（本文に偽の `author`、`actor_id` を入れ、偽の `X-MS-CLIENT-PRINCIPAL-ID` も付ける） | 200、`created=true`。chat のメッセージは `author.kind=member`、`author.id` は本人の `oid` と一致、`author.name` は偽の名前ではない。偽の author と actor は無視された。inbox のイベントは、worker が run として受けた（run の `event_ids` にそのメッセージ ID） | `49-post.txt` |
| エージェントが同じスレッドに返事する（新しいスレッド。worker と dispatcher が 0 から） | 書き込みは 1.6 秒で 200（chat は未認証の GET で起きていた）。run は書き込みの約 31 秒後に始まり（worker の起動）、15 秒で完了（`post_message` 1 回）。dispatcher も 0 から起きて、`sent_at` は書き込みの約 69 秒後。JSON の口で見えたのは約 73 秒後（確認 script の待ちの粒度を含む）。`attempts=1`。返事は同じ `thread_key`（`m-…`） | `49-post.txt` |
| エージェントが始めたスレッド（`ci-checkout-web-main`）への返信 | 200。chat の作者は本人。run は約 16 秒で完了、`sent_at` は書き込みの約 18 秒後、JSON の口で見えたのは 22 秒後（worker と dispatcher は起きていた）。返事は同じスレッド `ci-checkout-web-main` | `50-reply-agent-thread.txt` |
| 同じ `message_id` の再送 | 3 回送って 200、`created` は `true`、`false`、`false`（約 2 秒の間）。chat のメンバーのメッセージは 1 件、この `event_id` の run は 1 回、エージェントの返事は 1 件（179 秒観察）。2 通目以降の inbox への送信を止めたのは、inbox の重複検出（同じ `MessageId`、窓 1 時間）と考えられる（推測。run が 1 回で、返事も 1 件）。受領証が止める経路は、単位 a で、別の `MessageId` で送り直して Azure で確かめてある（17.4） | `52-retry.txt` |
| 同じオリジンと別のオリジンの POST（フォーム。bearer 付き） | 同じオリジン（`Origin` = 公開の URL）は 303。別のオリジンは 403。`Host` が公開の FQDN と一致することも、この POST で確かめた | `51-origin.txt` |
| 画面の配信 | `/`、`/p/verify-m4`、`/static/chat.js`、`/static/chat.css` が 200、CSP 付き。`/p/<知らないプロジェクト>` は 404。`/p/verify-m4` に、スレッド 7 件、エージェントのメッセージ 12 件、メンバーのメッセージ 6 件が出た | `54-pages.txt` |
| コールドスタート | 0 replica のチャットに、未認証の GET を 1 回送ったところ、401 が返るまで **45 秒**（replica の起動を待つ。Easy Auth は replica の中で動くので、認証されない要求でも起こす）。worker と dispatcher の起動は上の行のとおり | `48-edge-cold-note.txt`、`49-post.txt` |
| ブラウザーでのサインインと書き込み（リードが 2026-12-11 23:45 UTC に実施） | Chrome で URL を開くと Entra のサインインに転送され、アカウントを選ぶと、アプリ登録 `proactive-agent-chat` への同意の画面（基本的なプロフィールの表示、アクセス権の維持）が出た。同意は、ユーザーの許可を得てから押した。シークレットなし（implicit flow）でサインインが完了し、プロジェクト一覧、ヘッダーの表示名、`verify-m4` のチャネル（メンバーとエージェントの色分け）が出た。新しいスレッドを画面のフォームで始めると（23:45:47）、エージェントの返事が同じスレッドに 23:46:52 に付き（約 65 秒。worker と dispatcher は 0 から）、再読み込みなしで画面に出た（自動更新） | スクリーンショットで確認（保存していない） |
| 後始末 | 確認が終わって、chat、worker、dispatcher が 0 replica に戻る（worker と dispatcher は 23:36 には 0、chat は 23:42 に 0。chat への最後の要求は 23:3x の画面の確認で、再送の観察は 23:33 まで JSON の口を取り続けた） | `53-status-final.txt` |

単体テスト（`tests/test_chat_app.py`。全体で 371 件が通る）で確かめたこと。(1) `author.id` と `actor_id` は、リクエストの本文やフォームではなく、プラットフォームの見出しの `oid` から決まる。偽の `-ID`、`-NAME` 見出しは使われない。(2) 見出しがない、Base64 でない、`oid` が GUID でないときは 401 で、何も書かれない。(3) 同じ `message_id` の再送は chat に 1 件で、inbox へは同じ `event_id` で届く。inbox への送信が失敗した（503）あとの再送は、保存された本文を送る。別の人が使った `message_id` は 409。(4) 新しいスレッドの `key` は ID から決まる。(5) 返信は既存のスレッドの `key` を使い、スレッドや ID が不正なら何も書かない。(6) エージェントとメンバーの文字列（`<script>` など）は、ページに出るときエスケープされる。(7) 別のオリジンの POST は 403、CSP にインラインを許す記述がない。(8) プロジェクト一覧が `checkout-demo` と `verify-m4` を含む。

#### 17.8.5 設計から変えたところ

- **（k）アプリ登録は Bicep ではなく script にした。**Graph の Bicep 拡張は、個人の Microsoft アカウントの権限ではサービスプリンシパルをデプロイできない（Learn。17.8.7）。このディレクトリの開発者は個人アカウントのゲストなので、冪等な script（Graph REST）で作り、client ID を azd env の値として Bicep に渡す。Bicep は client ID が空のままでは通らない（`@minLength(36)`）ので、認証なしでは公開できない。
- **（l）確認用の bearer は `az account get-access-token --scope` で取る。**`azure-identity` の `AzureCliCredential` では、このスコープのトークンを取れなかった（17.8.4）。
- **（m）未認証の API 呼び出しは、設定を足さずに 401 になる。**`authConfigs` は `RedirectToLoginPage` のままで、ブラウザーの User-Agent だけが転送される（`excludedPaths` は使わない。除外した経路に認証が掛からなくなるため）。ブラウザーの `fetch`（画面の自動更新）は、サインインが切れると 302 になるので、JS は `redirect: "error"` で失敗を検知して、再読み込みを促す。
- **（n）`jinja2` と `python-multipart` をイメージに入る依存に移した。**運用コンソール用の `console` グループに置いていたが、このグループはイメージに入らない（Dockerfile）ので、チャットアプリが動かない。`console` グループを消した。
- **（o）プロジェクトの一覧は `config/` から作る。**確認用の `verify-m4` は担当割り当てにないので、周期のないプロジェクトとして `config/schedules.yaml` に置いた。
- **（p）新しいスレッドの `key` は、サーバーが乱数で決めず、メッセージ ID から決める。**乱数だと、再送のたびに別のスレッドができ、孤児のスレッドと誤った `thread_key` の inbox イベントが残る。
- **（q）JSON の口は毎回、チャネル全体（最大 15 スレッド、各 30 件）を返す。**差分の取得は作らなかった。5 秒ごとにサーバーレスの Cosmos DB を読むので、画面を開いている間、chat アプリは眠らない。

#### 17.8.6 まだ確かめていないこと

- **ブラウザーでの操作の一部。**サインイン、チャネルの表示、新しいスレッドの書き込み、自動更新での返事の表示は、リードが Chrome で確かめた（17.8.4）。スレッドへの返信のフォーム、サインインの期限切れ（自動更新が 302 を受けたときの再読み込みの促し）、ゲストではないディレクトリのメンバーのサインインは、まだ見ていない。
- **ゲスト以外のメンバー（組織のメンバー）のサインイン、複数の人の同時の書き込み。**確認した人はゲスト 1 人。
- **セッションの有効期限が切れたときの画面の動き。**JS が失敗を検知する作りだが、実際に切れた状態は見ていない。
- **未認証の要求が chat を起こす。**認証が replica の中で動くので、インターネットからの未認証の要求でも 0 から起きる（45 秒、課金）。上限は `maxReplicas = 2` と http のスケールルール（同時 20 リクエスト）。API Management や WAF などの手前の防御は M4 に入れていない。
- **`X-Requested-With: XMLHttpRequest` を付けた未認証の GET が 403 になる理由。**
- **inbox の重複検出が 2 通目以降を落としたことの直接の証拠。**run が 1 回だったことからの推測。Service Bus 側の計測値は見ていない。
- **Teams のアダプターの経路。**作っていない。ロールと承認のボタンは M5（18章、18.8）で作った。

#### 17.8.7 出典

| 確かめたこと | 出典 | 結果 |
|---|---|---|
| クライアントシークレットを設定しないときは implicit flow で、ID トークンだけが返る。既存の登録を使う手順（リダイレクト URI、ID トークンの発行） | [Enable authentication and authorization in Azure Container Apps with Microsoft Entra ID（Option 2）](https://learn.microsoft.com/azure/container-apps/authentication-entra) | 手順どおりに設定した（サインインの完了は未確認） |
| 外部の要求は、`X-MS-CLIENT-PRINCIPAL-*` の見出しを付けられない。認証が必要な要求の扱い（転送、401）、HTTPS のみ | [Authentication and authorization in Azure Container Apps](https://learn.microsoft.com/azure/container-apps/authentication) | 合った（偽の見出しは届かなかった） |
| `X-MS-CLIENT-PRINCIPAL` は Base64 の JSON で、クレームの型は既定の対応づけで変わりうる | [Work with user identities in Azure App Service authentication](https://learn.microsoft.com/azure/app-service/configure-authentication-user-identities)（Container Apps は同じ認証の仕組み） | 合った（`oid` は長い URI の型、`name` はそのまま） |
| 組み込みの認証で `Authorization: Bearer <トークン>` を検証する | [Troubleshoot MCP servers on Azure Container Apps（Authentication）](https://learn.microsoft.com/azure/container-apps/mcp-troubleshooting#authentication) | 合った（v2 のトークンが通る） |
| `authConfigs` の設定（`globalValidation`、`identityProviders.azureActiveDirectory`、`allowedAudiences`） | [Microsoft.App containerApps/authConfigs](https://learn.microsoft.com/azure/templates/microsoft.app/containerapps/authconfigs) | Bicep で通った |
| Graph の Bicep 拡張は、個人の Microsoft アカウントでは、サービスプリンシパルのデプロイが「Not supported」。アプリケーションのパスワード（シークレット）も Bicep では作れない | [Microsoft.Graph servicePrincipals](https://learn.microsoft.com/graph/templates/bicep/reference/serviceprincipals?view=graph-bicep-1.0#permissions)、[Microsoft.Graph applications](https://learn.microsoft.com/graph/templates/bicep/reference/applications?view=graph-bicep-1.0#permissions)、[制限](https://learn.microsoft.com/graph/templates/bicep/limitations) | 個人アカウントのゲストなので script にした |

## 18. M5 の実装

M5 では、承認が要るツールの呼び出しを承認待ちにして、承認が出たら 1 回だけ実行し、エージェントを同じ応答の続きから再開する流れを作った。承認が要るのは GitHub への書き込みの 2 つ（`github_comment`、`github_set_assignees`）で、M5 では本物の GitHub ではなく、Cosmos DB の模擬の GitHub（`github_sim`）に書く。本物の GitHub への書き込みは M7。承認する人は Cosmos DB の `members` に登録したロール（`leader`、`pm`、`member`）で決め、どのツールをどのロールが承認するかは公開してよい設定ファイル `config/approvals.yaml` に置いた。承認を受け付けて確かめる関所は worker だけにある。承認は inbox の `approval_result` として届き、押した場所（運用コンソール、チャットアプリ。将来の Teams）は問わない。チャットアプリのカードのボタンは単位 B で、18.8 に書く。18.1 から 18.7 は単位 A。

### 18.1 作ったもの

| 場所 | 役割 |
|---|---|
| `src/proactive_agent/approvals.py` | 承認の型（`Suspension`、`GatedCall`、`Denial`、`Member`）、`config/approvals.yaml` の読み込みと検証（`ApprovalPolicy`）、承認カードの組み立て（`card_for`、`card_text`）、`mask_actor`（ログには ID の先頭 4 文字だけ出す）。`GitHubWriter` と `MemberReader` はプロトコル |
| `src/proactive_agent/gate.py` | 承認の関所（`process_approval`）。到着した `approval_result` を 1 件ずつ、順に処理する。呼ばれる条件、拒否の理由、実行の順序は 18.2 |
| `src/proactive_agent/commit.py` | run の結果を 1 回のバッチで書く（`commit_outcome`）。投稿、承認カード、受領証、Suspension を同じバッチに入れる |
| `src/proactive_agent/members.py`、`scripts/members.py` | `members` コンテナーの読み書きと、管理者が登録する script（`add`、`remove`、`list`。`--me` は az login の本人を実行時に引く。ID は先頭の数文字だけ表示する） |
| `src/proactive_agent/github_sim.py` | 模擬の GitHub。`call_id` を ID にして「なければ作る」。すでにあれば、保存してある結果を返す（実行は 1 回だけ） |
| `src/proactive_agent/identity.py` | サインインしている人の oid を、az login のトークンから実行時に引く。署名は検証しない（自分のトークンを読むだけで、他人を信じる処理ではない） |
| `src/proactive_agent/tools.py`、`tool_schemas.py` | `ToolSpec` が `policy`（`allow` か `require_approval`）と引数の検証を持つ。`github_comment`（repo、番号、本文、`thread_key`）と `github_set_assignees`（repo、番号、担当者、`thread_key`）。**引数は Suspension を作る前に検証する。** 検証に通らなければ、承認カードは出さず、エラーの文字列をモデルに返す。repo は担当割り当てにあるものだけ、本文は 1 から 4000 文字、担当者は 10 人まで、1 ターンに承認待ちにできるのは 5 件まで |
| `src/proactive_agent/run.py` | ツールのループを共通にした（`_drive`）。承認が要る呼び出しに出会うと、そのターンのほかの呼び出しは実行して結果を持ち、`SuspendedTurn`（`response_id`、準備済みの出力、承認待ちの呼び出し）を返して run を終える。`resume_run` は、承認が出そろったあと、中断した応答から続ける |
| `src/proactive_agent/agent_client.py`、`turns.py` | `AgentTurn` が `response_id` を持つ。`respond_after(previous_response_id, input)` は、`conversation` を付けずに `previous_response_id` だけで続きを呼ぶ |
| `src/proactive_agent/outbox.py`、`chat.py`、`dispatcher.py` | outbox に `type="suspension"` の行（Suspension）を置く。承認カードは `approval` を持つ outbox のメッセージ（チャットのメッセージも同じ）。`commit_run` は、新しい行を作り、既存の行を `if_match_etag` つきで置き換える |
| `src/proactive_agent/worker.py` | `approval_result` を `run_batch` の外で、到着順に 1 件ずつ処理する（`_handle_approvals`）。ほかのイベントは今までどおり 1 回の run にまとめる |
| `src/proactive_agent/console/` | 承認待ちの一覧（保存した引数のまま）と、承認・却下のボタン（`POST /approve`、`/api/approve`、`GET /api/approvals`）。コンソールはロールを確認せず、サインインした人の oid を `actor_id` にして inbox に送るだけ |
| `agent/main.py`、`scripts/deploy_agent.py` | 承認が要るツールの使い方、承認が出るまで run が終わること、結果は後でスレッドに知らせること、却下されたら頼み直さないこと。hosted agent の version 4 |
| `config/approvals.yaml`、`config/assignments.yaml`、`config/schedules.yaml` | 承認の設定。確認用プロジェクト `verify-m5` の担当 repo（`contoso/verify-m5-app`）と、周期の仕事のない登録 |
| `infra/resources.bicep` | Cosmos DB の `members`（`/project_id`）、`github_sim`（`/repo`）。ロールの追加はない（worker は `Cosmos DB Built-in Data Contributor` をアカウント全体で持つ） |
| `scripts/verify_m5.py` | Azure での通しの確認（`request`、`approve`、`console`、`logs`、`status`、`cleanup`） |
| `tests/test_approvals.py`、`tests/test_console_approvals.py` | 振る舞いのテスト 39 件 |

### 18.2 データの形（作ったとおり）

| 項目 | 内容 |
|---|---|
| 承認待ちの置き場 | **`outbox` コンテナーの `type="suspension"`**。別のコンテナー（`approvals`）は作らない。同じ `/project_id` のパーティションに、メッセージ、受領証、Suspension の 3 種類が入る。run の投稿、承認カード、受領証、Suspension を、同じトランザクショナルバッチで書く（全部成功か全部失敗） |
| `Suspension` | `id`（`susp-<run_id>`）、`type`、`project_id`、`tenant_id`、`run_id`、`response_id`（中断した応答）、`ready_outputs`（同じターンで実行済みの呼び出しの出力）、`calls`、`status`（`waiting`、`resumed`、`expired`）、`created_at`、`expires_at`（既定は 72 時間後）。Cosmos DB の `_etag` を持ち、更新は `if_match_etag` つき |
| `GatedCall` | `call_id`（モデルが振った ID）、`tool`、`arguments`（JSON の文字列。**承認カードもコンソールの一覧も、この保存した引数からだけ作る**）、`approver_role`、`thread_key`（結果を知らせるスレッド）、`status`（`pending`、`approved`、`rejected`）、`decided_by`、`decided_at`、`output`、`denials` |
| `Denial` | 拒否の記録。`event_id`、`actor_id`、`decision`、`reason`（`not_member`、`missing_role`）、`at`。拒否は何回でも積める。`GatedCall` は `pending` のまま |
| 承認カード | 承認カードは outbox の `OutboxMessage`（`approval` つき）。`ApprovalCard` は `suspension_id`、`call_id`、`tool`、`approver_role`、`repo`、`number`、`body`、`assignees`。チャットのメッセージも `approval` を持つ。本文の `text` は、日本語の説明（対象、承認できるロール、期限、本文）を持つので、`approval` を描けない画面でも読める |
| `InboxEvent`（`kind="approval_result"`） | `actor_id`、`suspension_id`、`call_id`、`decision`（`approve` か `reject`）がすべて必須。ほかの `kind` では持てない。`event_id` は冪等キー |
| `RunRecord.status` | `suspended` が加わった。関所だけで終わるイベント（拒否、無視）は `RunRecord` を書かない（エージェントを呼んでいないため）。エージェントを呼んだとき（再開）だけ書く |
| 再開した run の `run_id` | `run_id_for([承認のイベント])`。決定的なので、同じ承認のイベントからは同じ ID（受領証が効く） |
| `Member`（`members`、`/project_id`） | `id`（ユーザーの Entra オブジェクト ID。`member_id` は別に持たない）、`project_id`、`name`、`roles`、`updated_at` |
| `config/approvals.yaml` | `roles`（使えるロールの一覧）、`defaults`（ツールごとの既定の承認者）、`projects`（プロジェクトごとの上書き）、`expiry_hours`（既定 72、1 から 168）。承認が要るツールに既定の承認者がなければ、worker は起動しない（`load_approvals`） |
| 模擬の GitHub（`github_sim`、`/repo`） | `id` = `call_id`、`repo`、`tool`、`arguments`、`output`、`created_at`。「なければ作る」で、すでにあれば保存した `output` を返す |

関所（`process_approval`）の判断は、次の順に行う。

1. その Suspension か呼び出しがなければ、無視する（ログに出す）。
2. 呼び出しがもう `pending` でなければ、無視する。何も実行せず、ログに「`pending` でない（status=…）。何も実行しない」と出す。
3. 期限が切れていれば、拒否する。実行せず、Suspension を `expired` にし、スレッドに知らせる。
4. 承認した人（`actor_id`）が `members` にいなければ `not_member`、呼び出しの `approver_role` を持っていなければ `missing_role` として、拒否を `Denial` に記録し、スレッドに「承認できません」を出す。**エージェントは呼ばない。呼び出しは `pending` のまま。**
5. 承認なら、`GitHubWriter` で実行する（冪等。`call_id` で 1 回だけ）。却下なら実行せず、「却下された。実行していない」という出力を作る。呼び出しを `approved` か `rejected` にする。
6. その Suspension の承認待ちの呼び出しがすべて決まったら、保存した `response_id` から再開する（`previous_response_id`）。再開した応答が新しい承認待ちを出せば、新しい Suspension を作る。

実行は、結果を書く（commit する）より前に行う。そのため、実行したあとで落ちると、同じ承認のイベントが再配信されたときに、もう一度実行しようとする。模擬の GitHub は `call_id` で「なければ作る」なので、結果は 1 回分のまま。本物の GitHub には冪等キーがないので、この窓の中では at-least-once になる（12.4）。

### 18.3 動かし方

前提は 13 章から 17 章までが済んでいること。

1. `azd provision --preview`（what-if）: 差分が `rg-proagent-m0` の中の `members` と `github_sim` の追加だけで、削除や置き換えがないことを確かめる（`rg-proactive-dev` には触らない）。
2. `azd provision`: Cosmos DB のコンテナー 2 つ。
3. `azd deploy worker`、`azd deploy dispatcher`。古い worker は、新しい `approval_result` の項目を `extra="forbid"` で拒んで dead-letter にするので、確認の前に worker を入れ替える。
4. `uv run python scripts/deploy_agent.py`（承認が要るツールの定義と新しい指示）。
5. `uv run python scripts/seed_memory.py`（確認用プロジェクト `verify-m5` の charter を置く）。
6. 確認: `scripts/members.py add --project verify-m5 --me [--role leader]` で、自分をメンバーに入れる（ロールの付け外しで、承認できる人とできない人を切り替える）。`scripts/verify_m5.py request`、`approve --expect denied-missing-role | denied-not-member | executed | rejected | ignored`、`console`、`logs`、`status`、`cleanup`。
7. 終わったら `members.py remove` で自分の行を消し、`cleanup` でフォローアップを取り消す。

### 18.4 確かめたこと

2026-12-12（UTC）の 00:35 から 00:45 に、Japan East の `rg-proagent-m0` で実測した。時刻は UTC。承認する人は、サインインしている開発者本人の Entra アカウント（ID は `<developer-oid>`、画面とログには先頭 4 文字だけ出る）。ロールの有無は、本人の `members` の行を付けたり消したりして切り替えた（新しいディレクトリユーザーは作っていない）。ログと応答は実行した場所の `m5-evidence`（番号つき）に保存した。このリポジトリには入れていない。

実装の前に、再開の仕組みを試作で確かめた（`resume_probe.py`、`resume_probe2.py`）。結果は次のとおり。

| 確かめたこと | 結果 |
|---|---|
| `previous_response_id` だけで続きを呼ぶ（`conversation` なし） | 動く。結果を渡した次のターンも、`previous_response_id` で鎖にできる（3 段の鎖） |
| `conversation` と `previous_response_id` を一緒に渡す | HTTP 400（`invalid_payload`: Cannot provide both 'previous_response_id' and 'conversation' in the same request） |
| 進んだ conversation に、すでに渡した出力をもう一度渡す | 応答が `status=failed`。承認の再開は、同じ応答から分岐するので、この問題を踏まない |
| session を `:stop` で止めたあとに、止める前の応答から分岐する | 動く。同じ応答から 2 回分岐しても動く |
| 1 つの入力に、複数の `function_call_output` を渡す | 動く（同じターンに複数の呼び出しがあっても、まとめて返せる） |

承認の流れの確認（`verify-m5`）は次のとおり。

| # | 確かめたこと | 結果 | 証拠 |
|---|---|---|---|
| 1 | ロールのない人の依頼で、承認待ちと承認カードができ、実行されない | 本人を `members` にロールなしで登録し、メンバーとして「PR 42 にコメントしてください」と送った（00:35:18）。run `23476b9a6060d341` は 12 秒（00:35:24 から 00:35:36）、往復 1 回で `github_comment` を呼び、ツールは `<gated>` のまま実行されず、`suspended` で終わった。Suspension `susp-23476b9a6060d341` は `waiting`、呼び出しは `pending`、`approver_role=leader`。承認カードは outbox から `sent`（`attempts=1`）で、チャットのスレッドに `author.kind=agent`、`approval` つきで入った。カードの repo、番号、本文は、保存した引数と一致した。`github_sim` は 0 件 | `02_request.txt` |
| 2 | ロールのない人が承認しても実行されない | 本人（ロールなし）が承認を送った（00:35:51）。worker は 00:35:55.8 に受け取り、00:35:56.0 に「承認を拒否: missing_role。エージェントは呼ばない・実行しない」とログに出した。拒否は `Denial`（`missing_role`）に記録され、呼び出しは `pending`、Suspension は `waiting` のまま。スレッドに「承認できません: …あなたにはそのロールがありません」が届いた。この event の run は作られず、`github_sim` は 0 件。拒否の記録を確かめてから次に進んだ | `03_approve_norole.txt`、`22_worker_log_gate_lines.txt` |
| 3 | メンバーでない人が承認しても実行されない | 本人の `members` の行を消してから、同じ呼び出しを承認した（00:36:22）。00:36:26.9 に「承認を拒否: not_member」。`Denial` は 2 件（`missing_role`、`not_member`）、呼び出しは `pending` のまま、スレッドに「このプロジェクトのメンバーとして登録されていません」が届いた。run なし、`github_sim` は 0 件 | `05_approve_nonmember.txt`、`22_worker_log_gate_lines.txt` |
| 4 | 承認者のロールを持つ人が承認すると、1 回だけ実行され、エージェントが同じスレッドに結果を書く | 本人に `leader` を付けて承認した（00:36:49）。00:36:53.5 に「承認を受理して実行した」、続けて「承認が出そろった。中断した応答 `caresp_0a9b03ae4…` から再開する」。再開した run `cdaed1afade2efa8` は 14 秒（00:36:53 から 00:37:07）、往復 1 回で `post_message` を呼び、`completed`。`github_sim` に `call_XB55Rrm5aL8mgqcoWXDT2LhA` の 1 件が入った。呼び出しは `approved`（決めたのは本人）、Suspension は `resumed`。同じスレッドに「PR 42 へのコメント完了」のメッセージが `sent` になった。承認を送ってからスレッドに結果が出るまで約 18 秒。承認待ちを作ってから再開までは約 77 秒 | `07_approve_leader.txt`、`22_worker_log_gate_lines.txt` |
| 5a | 同じカードをもう一度承認する（新しい event_id） | 00:37:29 に送り、00:37:33.7 に「承認を無視: call は pending でない（status=approved）。何も実行しない」。`github_sim` は 1 件のまま、Suspension の呼び出しは変わらず、run も outbox の行も増えなかった（投稿 0 件、エージェントは呼ばない） | `08_approve_again.txt`、`22_worker_log_gate_lines.txt` |
| 5b | 同じ event を送り直す（`event_id` は同じ、`MessageId` は別） | 00:37:47 に送り、00:37:51.2 に「1 件は受領証がある（処理済み）。エージェントを呼ばずに配信の依頼を送り直す」（受領証 `rcpt-cdaed1afade2efa8`）。**これは `pending` でない経路ではなく、受領証の経路。** `github_sim` は 1 件のまま、run も outbox の行も増えず、90 秒待っても状態は同じ。同じ `MessageId` で送ると、inbox の重複検出（1 時間）が先に弾くので、別の `MessageId` で送った | `09_resend_same_event.txt`、`23_worker_log_receipt_lines.txt` |
| 6 | 本物のコンソールのコードで承認すると、同じ振る舞いになる | `build_console`（本物のコンソール）を FastAPI の `TestClient` で動かした。承認待ちの 2 件目（PR 43）を作り、`GET /`（HTTP 200）の一覧にその Suspension と呼び出しの ID が出ることを確かめ、`POST /approve` が HTTP 303 を返した（00:41:23）。コンソールが送った `approval_result` の `actor_id` は、サインインしている本人の oid。00:41:25 に実行、run `2c41f530bea180b9` が 12 秒で `completed`、`github_sim` は 2 件、同じスレッドに結果が `sent`。同じコンソールの経路で、ロールを外した本人が 3 件目のカードを承認すると、`missing_role` で拒否され（00:42:06）、実行されなかった。コンソールはロールを確認せず、関所が確認している | `10_request_console.txt`、`11_console_approve.txt`、`14_console_norole.txt` |
| 7 | 却下すると実行されず、エージェントが却下を受けて返事する | `leader` を付けた本人が、3 件目（PR 44）を却下した（00:43:53）。再開した run `c298f34e2b49b783` は 13 秒、`post_message` を呼び、同じスレッドに「承認者に却下されたため、コメントは投稿されていません」が届いた。呼び出しは `rejected`、`github_sim` は 2 件のまま。エージェントはコメントを頼み直さなかった | `16_reject.txt` |
| 8 | 後片付け | 本人の `members` の行を消し、0 人に戻した。エージェントが作ったフォローアップは 0 件（`cleanup` で取り消したのも 0 件）。周期の仕事は登録していない。dispatcher は 00:49 までに 0 に戻り、worker は最後の run の終わり（00:44:10）の約 6 分後（00:50:01 の確認）に 0 だった。ingest、triage、chat も 0 | `40_cleanup.txt`、`41_replicas_final.txt` |

**追記（M7、20.19）。** 往復は、最初のターンだけ conversation で、その先は `previous_response_id` の鎖にした（20.9 の 1）。conversation で進めた応答から分岐すると、モデルが 400（`No tool call found for function call output`）を返す。往復の途中の `server_error` には、もう 1 つ、モデルのデプロイの TPM の 429 がある。どちらもホストが `server_error` に伏せるので、区別は hosted agent の session のログでする。worker は `server_error` の failed のターンを、待って送り直す（20.19）。

関所のテストは、単体では次のとおり（`tests/test_approvals.py` 35 件、`tests/test_console_approvals.py` 4 件。全体で 410 件が通る）。ロールがある人の承認は 1 回だけ実行する、同じ承認の再送は実行しない、ロールがない人とメンバーでない人は実行せずエージェントも呼ばない、期限切れは拒否する、却下は実行しない、検証に通らない引数は承認カードを作らない、複数の承認待ちを決めるまで再開しない、再開した応答が新しい承認待ちを出せば新しい Suspension になる、コンソールがロールを見ずに `approval_result` を送る。関所の判断を壊した版（拒否の理由を落とす）では、拒否のテストが落ちることを確かめた。

### 18.5 設計から変えたところ

- **（a）ロールの出どころを `charter.md` から `config/approvals.yaml` と `members` に変えた。** 4.7 は、どの操作をどのロールが承認するかを `charter.md` に書くとしていた。M5 では、承認の判断を `charter.md`（エージェントが読む説明）に任せず、公開してよい設定ファイルと、管理者が登録する `members` に置いた（ユーザーの決定）。`charter.md` の「承認」の節は、エージェントと人への説明のままで、判断には使わない。
- **（b）ロールの確認は inbox に書く手前ではなく、worker の関所だけに置いた。** 4.7 は「ロールの確認は inbox に書く手前の共通の処理に置く」としていた。実行する側が確認する形にした。送る側（コンソールや将来のチャットアプリ、Teams）はロールを知らなくてよく、確認を迂回する経路ができない。その代わり、worker が `actor_id` を信じる前提になる（4.7 に既知の限界として書いた）。
- **（c）承認待ちを別のコンテナーにせず、`outbox` の `type="suspension"` にした。** 投稿、承認カード、受領証と同じバッチで書くため（全部成功か全部失敗）。承認カードの有無と、承認待ちの有無が食い違わない。
- **（d）再開は `conversation` ではなく `previous_response_id` で、中断した応答から分岐する。** 4.7 の当初の案（「同じ conversation に `function_call_output` を渡す」）は、承認のような長い待ちで、進んだ conversation に出力を重ねて渡す問題（`status=failed`。18.4 の試作）を持つ。決定済みの案で、試作で確かめた。
- **（e）`Member` に別の `member_id` を持たせない。** `id` が Entra のオブジェクト ID。
- **（f）`thread_key` は `Suspension` ではなく `GatedCall` に持たせた。** 1 つの Suspension の中の呼び出しごとに、結果を知らせるスレッドが違いうるため。
- **（g）Suspension の ID は `susp-<run_id>`。** 6 章の `PendingToolCall` は、`Suspension` と `GatedCall` に分かれた（`PendingToolCall` の `reason` と `session_id` は持たない。理由はカードの本文に出る引数で足りる、session は応答の鎖で持つため）。
- **（h）関所だけで終わるイベントは `RunRecord` を書かない。** エージェントを呼んでいないため。拒否の記録は `Suspension.calls[].denials` にある。再開で呼んだときだけ `RunRecord` を書く。
- **（i）同じ event の再送を止めるのは、受領証の経路。** 「`pending` でない」経路ではない（18.4 の 5b）。`pending` でない経路を通るのは、新しい `event_id` の承認（5a）。
- **（j）引数の検証は Suspension を作る前。** 承認する人に、実行できない操作を見せない。
- **（k）承認の期限は 72 時間（`expiry_hours`）。** 4.7 は「承認要求と同時にフォローアップのタイマーを設定する」としていたが、M5 では作っていない（18.6）。期限は、承認のイベントを受けたときの判定だけ。
- **（l）承認の入口は、単位 A では運用コンソールだけだった。** 9章 D5 の「承認の経路は、チャットアプリでどう出すかをそのとき決める」は、単位 A ではチャットアプリにボタンを足さず、カードの本文（`text`）を表示するだけにした。単位 B でボタンを足した（18.8）。
- **（m）`scripts/run_once.py` は M3 から壊れたまま。** M5 では触っていない。

### 18.6 まだ確かめていないこと、扱っていないこと

**確かめていないこと**

- **承認待ちが数時間から数日続いたあとの再開。** 実測は、承認待ちを作ってから再開まで 56 秒から 173 秒だけ。Learn で確かめられたのは、Responses API のデータは既定で 30 日保持されること（出典 18.7）で、hosted agent の応答が `previous_response_id` として使える期間は書いたものが見つからなかった（**未確認**）。承認の期限（72 時間）は 30 日より短くしてある。
- **期限切れの拒否は単体テストだけ。** 72 時間待つ確認は Azure ではしていない。
- **`etag` の競合（別の書き込みが Suspension を先に書き換えたとき）の経路。** Azure でも単体テストでも確かめていない（模擬のストアは `etag` を比べるが、競合を起こすテストは書いていない）。Azure では、`if_match_etag` つきの置き換えが通ることだけを、承認の実行のたびに通った（18.4 の 4 から 7）。バッチの操作ごとの `if_match_etag` は Learn にある（出典 18.7）。session が 1 つの受け手に固定されるので、競合は通常は起きない。
- **複数の承認待ちを同じターンで出した場合の Azure での実測。** 1 つの Suspension に 2 つ以上の呼び出しがある場合は、単体テストだけ。Azure では 1 回に 1 つだった。
- **本物のブラウザーでの、運用コンソールの承認ボタン。** コンソールは、FastAPI の `TestClient` で、本物のコンソールのコードと本物の Azure に対して動かした（画面の HTML の出力と、フォームと同じ `POST /approve`）。ブラウザーでクリックしてはいない。チャットアプリのボタンは 18.8.6。
- **配信（outbox、dispatcher）の 2 つ以上の承認カード。** 1 つの run が複数の承認カードを出すときの配信。

**扱っていないこと（意図して残した）**

- **一部の呼び出しだけが決まり、残りが期限切れになるケース。** 実行した結果がエージェントに伝わらない（再開しないため）。実行した結果は `github_sim` に残る。
- **期限切れのあとの自動のフォローアップ（催促か取り下げ）。** 作っていない。期限を過ぎた Suspension は、次の承認のイベントを受けて初めて `expired` になる。
- **中断した応答が永久に使えなくなった場合。** 承認して実行したあとで再開できず、結果が commit されない。実行した結果は残るが、エージェントは知らない。再承認は「`pending` のまま」なので、実行は冪等で、再開をやり直せる設計だが、Azure では確かめていない。
- **再開した run が上限（`RunLimitExceeded`）に達した場合。** その承認のメッセージは dead-letter になり、呼び出しは `pending` のまま残る。
- **actor_id の信頼。** worker は、`actor_id` が本物の押した人であることを確かめられない。送る側が保証する前提で、4.7 に既知の限界として書いた。
- **本物の GitHub への書き込み、冪等キーのない側の at-least-once（12.4）。** M7。
- **承認の取り消し、同じ呼び出しを別の人が上書きすること。** 最初に決まった結果が最後まで残る。

### 18.7 出典

| 確かめたこと | 出典 | 済 / 抜粋 |
|---|---|---|
| Responses API のデータは既定で 30 日保持される。`previous_response_id` で会話をつなげる。応答は ID で取得・削除できる | [Use the Azure OpenAI Responses API](https://learn.microsoft.com/azure/foundry/openai/how-to/responses) | 抜粋（hosted agent の応答が同じ期間 `previous_response_id` として使えるかは未確認） |
| トランザクショナルバッチの操作ごとに `if_match_etag` を渡せる。1 回に 100 操作まで、2 MB まで、失敗した操作以外は 424、すでにある項目の作成は 409 | [Transactional batch operations in Azure Cosmos DB](https://learn.microsoft.com/azure/cosmos-db/transactional-batch#how-to-create-a-transactional-batch-operation)、[Azure Cosmos DB SQL API client library for Python](https://learn.microsoft.com/python/api/overview/azure/cosmos-readme?view=azure-python#examples) | 済 |
| `execute_item_batch` の `CosmosBatchOperationError`（どの操作が失敗したかを持つ） | [ContainerProxy](https://learn.microsoft.com/python/api/azure-cosmos/azure.cosmos.container.containerproxy?view=azure-python)、[CosmosBatchOperationError](https://learn.microsoft.com/python/api/azure-cosmos/azure.cosmos.exceptions.cosmosbatchoperationerror?view=azure-python) | 済 |
| 30 日間使われない hosted agent の session は削除される | 4.9 の出典 | 4.9 のまま |
| `previous_response_id` と `conversation` の同時指定は 400、進んだ conversation への同じ出力の再送は `failed`、`:stop` のあとの分岐が動くこと | Learn に記述なし。試作（18.4）の実測だけ | 実測 |

### 18.8 チャットアプリの承認ボタン（単位 B）

チャットアプリの承認カードに、承認と却下のボタンを足した。メンバーはスレッドに出たカードで、承認される操作の中身（repo、番号、本文の全文または担当者）、承認できるロール、いまの状態を読み、押す。押すと inbox に `approval_result` が入り、あとは単位 A の関所が決める。チャットアプリはロールを見ない。

#### 18.8.1 作ったもの

| 場所 | 役割 |
|---|---|
| `src/proactive_agent/chat_app/cards.py` | 画面に出すカード（`ApprovalView`）。**Suspension に保存した引数から作る**（実行されるのと同じもの）。chat のメッセージに付いた `ApprovalCard` は、Suspension を読めないときの控えにだけ使い、その場合は状態を「読めない」にしてボタンを出さない。状態は呼び出しのたびに Suspension から読む |
| `src/proactive_agent/approvals.py` | `Suspension.state_of`（`pending`、`approved`、`rejected`、`expired`）。`pending` のまま期限を過ぎた call は、関所と同じ条件（`now >= expires_at`、または Suspension が `expired`）で `expired` と見せる。決まった call は、期限を過ぎていても決まった結果のまま |
| `src/proactive_agent/chat_app/app.py` | `ChatService.decide` と `POST /api/projects/<id>/approvals`（`{event_id, suspension_id, call_id, decision}`）。`approval_views`（チャネルの承認カードをまとめて作る。同じ Suspension は 1 回だけ読む）。`ChatService` は Suspension を読む口（`outbox`）を受け取る |
| `templates/channel.html`、`static/chat.js`、`chat.css` | カードの画面。最初の表示は Jinja（自動エスケープ）、更新で現れたカードと状態の更新は JS（`textContent`）。ボタンは JS が `fetch` で送る（インラインのスクリプトなし） |
| `src/proactive_agent/chat_app/server.py` | `Containers.outbox` を `ChatService` に渡す（読むだけ） |
| `scripts/verify_m5.py` | `chat-card`（カードの状態、保存した引数との一致、ボタンの有無、404）、`chat-approve`（チャットアプリの口で本人として押す。本文には偽の `actor_id` を入れる） |
| `tests/test_chat_approvals.py` | 振る舞いの単体テスト 24 件（全体で 434 件が通る） |

#### 18.8.2 動き

- **カード。**`GET /api/projects/<id>/channel` の各メッセージに `approval`（`title`、`repo`、`number`、`body`、`assignees`、`approver_role`、`state`、`expires_at`、`denied`、`my_denial`）を足した。画面も同じ中身を描く。他の人の ID（`decided_by`、`denials` の `actor_id`）は出さない。出すのは、ロールのない人の押下が何回あったか（`denied`）と、自分の押下が拒否された理由（`my_denial`）だけ。
- **状態の更新。**5 秒ごとの更新で、カードの署名（`state`、`denied`、`my_denial`）が変わったときだけ、状態、注記、ボタンの部分を作り直す。変わらなければ、押した直後のボタン（押せない状態）と、再送のための `event_id` を残す。`pending` でなくなればボタンが消える。拒否が記録されると、注記が出てボタンがまた押せるようになる。
- **押す。**JS は `ap-<uuid>` を作ってカードに持ち、`POST` する。送れなかったとき（503 など）は、同じ判断をもう一度押すと同じ `event_id` で再送する。判断を変える、または結果が出て状態が変わると、新しい ID にする。送れたのに 30 秒たっても状態が変わらないときは、押し直せるようにする（新しい ID）。
- **サーバー。**`actor_id` は `X-MS-CLIENT-PRINCIPAL` の `oid` だけから決める。本文の `actor_id`、`source`、`tenant_id` などは読まない（読まない項目は pydantic が捨てる）。`event_id` が `ap-<uuid>` の形でなければ 422。`suspension_id` と `call_id` が、そのプロジェクトの Suspension にあることだけ確かめ、なければ 404 で何も送らない。**決まったあとの call でも送る**（二度押しと再送を止めるのは worker。ここで止めると、送ったかどうかが見えなくなる）。`MessageId` = `event_id`、`SessionId` = `project_id` は、`member_message` と同じ送り口（`ServiceBusInboxSender`）を使う。inbox に送れなければ 503（同じ `event_id` でもう一度送れる）。
- **同じパーティションの別の行。**`outbox` には、メッセージ、受領証、Suspension が同じ `project_id` に入る。メッセージの ID を `suspension_id` として送ると、`Suspension` として読めず例外になるので、404 にする（Azure で確かめた。18.8.4）。
- **権限（最小権限）。**チャットアプリの Managed Identity は、すでに Cosmos DB の `Cosmos DB Built-in Data Contributor` をアカウントのスコープで持っている（17.8.1）。`outbox` を読むための追加のロールは作っていない。必要なのは `outbox` の読み取りだけだが、このロールは読み書きの両方を許し、アカウントのスコープなので、`outbox` を書けてしまう。Bicep のコメントは、コンテナーのスコープに狭めると SDK のメタデータの読み出しが通らないおそれがあるとして、アカウントのスコープにした（15章）。このアプリで狭めて試してはいないので、広いままにしてある。コードは `outbox` を読む口（`get_suspension`）だけを `ChatService` に渡す。

#### 18.8.3 動かし方

18.3 までが済んでいること。`azd deploy chat`（`provision` は要らない。インフラの変更はない）。確認は、18.4 と同じ手順でメンバー表に本人を登録し、`verify_m5.py request` のあとに `chat-card` と `chat-approve` を使う。ブラウザーでは `AZURE_CHAT_URL` を開き、`verify-m5` のチャネルのカードを押す。

#### 18.8.4 確かめたこと

2026-12-12（UTC）の 01:03 から 01:13 に、Japan East の `rg-proagent-m0` で実施した。時刻は UTC。ログと応答は実行した場所の `m5-evidence`（40 番台）に保存した。このリポジトリには入れていない。押したのは、サインインしている開発者本人（ID は `<developer-oid>`、画面とログには先頭 4 文字だけ）。ロールの有無は、本人の `members` の行を付けたり外したりして切り替えた。時間はどれも **1 回の観測** で、ばらつきは見ていない。`azd deploy chat` は 1 分 7 秒（`40-deploy-chat.txt`）。

| # | 確かめたこと | 結果 | 証拠 |
|---|---|---|---|
| 1 | カードが、保存した引数とロールと状態つきで、チャットアプリの JSON と画面に出る | 本人を `members` にロールなしで登録し、「PR 42 にコメントして」と書いた（01:03:25）。run は 12 秒で `suspended`、カードは 01:04:35 に配信された。bearer で呼んだチャネルの JSON に、カードが `state=pending`、`repo`、`number=42`、本文の全文、`approver_role=leader` で出て、Cosmos DB の Suspension の引数と一致した。`/p/verify-m5`（HTML）では、repo と承認者のロールが出ること、このカードの部分にだけ `data-decision`（ボタン）があることを見た（本文の全文が HTML に出ることは、単体テストとローカルのブラウザーで確かめた）。応答に本人の oid は出ない。`github_sim` は 2 件のまま | `40-02-request.txt`、`40-03-chat-card-pending.txt` |
| 2 | 存在しないものを押すと 404 で、何も送らない | 知らない `suspension_id`、知らない `call_id`、**カードのメッセージの ID を `suspension_id` にしたもの**、知らないプロジェクトが、どれも 404（0.0 から 0.1 秒）。3 つ目は `outbox` の別の種類の行で、`Suspension` として読めない経路。何も送られないことは、単体テストで確かめた（Azure では、押下が worker に届かなかったことまでは見ていない） | `40-03-chat-card-pending.txt` |
| 3 | ロールのない本人が、チャットアプリで承認しても実行されない | 01:05:11 に `POST` が 200（1.2 秒）。本文には偽の `actor_id`（別の ID）と `source=console` を入れた。worker は 01:05:12.9 に「承認を拒否: missing_role。エージェントは呼ばない・実行しない」、01:05:14.0 に「投稿 1 件、エージェントは呼ばない」。`Denial` の `actor_id` は偽の値ではなく本人。スレッドに「承認できません: …あなたにはそのロールがありません」が届いた。`github_sim` は 2 件のまま。拒否が記録されるのを待ってから、次に進んだ | `40-04-chat-approve-norole.txt`、`40-04-worker-log-norole.txt` |
| 4 | 拒否のあとのカード | `state=pending`（ボタンは出たまま）、`denied=1`、`my_denial=missing_role`、画面に「あなたの押下は拒否された」 | `40-05-chat-card-after-denial.txt` |
| 5 | `leader` を付けた本人が承認すると、1 回だけ実行され、カードが承認済みになり、エージェントが同じスレッドに結果を書く | 01:06:00 に `POST` が 200（1.1 秒）。worker は 01:06:01.7 に受信し、01:06:02.1 に「承認を受理して実行した」、中断した応答から再開した。run は 13 秒（01:06:01 から 01:06:14）で `completed`、`post_message` 1 回。`github_sim` は 2 件から 3 件（`call_id` の 1 件）。`decided_by` は本文の偽の値ではなく本人。同じスレッドに「PR 42 にコメントしました」が届いた（01:06:13）。カードは `state=approved`、`denied=1`、ボタンなし | `40-06-members-leader.txt`、`40-06-chat-approve-leader.txt`、`40-06-worker-log-leader.txt`、`40-07-chat-card-approved.txt` |
| 6a | 同じクリックの再送（同じ `event_id`）で、2 回目は実行されない | 01:07:09 に同じ `event_id` で `POST`、200。90 秒待っても、`github_sim` は 3 件、Suspension の call は変わらず、新しい run も outbox の行もない。**worker のログに 2 回目の受信がない**（`受信` は 01:06:01.7 の 1 回だけ）。Service Bus の重複検出が落としたと考えられる（推測。重複検出の側の計測値は見ていない） | `40-08-chat-retry-same-event-id.txt`、`40-08-worker-log-same-event-id.txt` |
| 6b | 同じカードをもう一度承認（新しい `event_id`）しても、実行されない | 01:09:09 に `POST`、200。worker は 01:09:11.5 に受信し、01:09:11.7 に「承認を無視: call は pending でない（status=approved）。何も実行しない」、「投稿 0 件、エージェントは呼ばない」。`github_sim` は 3 件のまま、新しい run はない。**これが「pending でない」経路** | `40-09-chat-approve-again-new-event-id.txt`、`40-09-worker-log-new-event-id.txt` |
| 6c | 同じ `event_id` を別の `MessageId` で送り直しても、実行されない（再配信の代わり） | 01:09:50 に送り直し。worker は 01:09:52.9 に受信し、01:09:52.97 に「1 件は受領証がある（処理済み）。エージェントを呼ばずに配信の依頼を送り直す」。`github_sim` は 3 件のまま。**これが受領証の経路**（ライブのログでは取れず、Log Analytics で取った） | `40-10-resend-same-event-other-messageid.txt`、`40-10-worker-log-receipt-path.txt` |
| 8 | Azure に載ったチャットアプリの画面で、サインインしてボタンを押す（主担当が確かめた） | 本人に `leader` を付けて `verify_m5.py request` でカードを作り（01:19:54 に `suspended`、`github_sim` は 3 件）、Chrome でサインインして `/p/verify-m5` を開いた。カードに本文、対象、承認できるロール、期限、承認と却下のボタンが出た。「承認する」を押すと、ボタンが押せなくなり「承認を送った。結果を待っている」と出た。約 75 秒後の画面では、カードが「承認済み（実行した）」になってボタンが消え、同じスレッドにエージェントの「PR 42 へのコメント完了」が出た（10:21 JST）。`github_sim` は 4 件になり、増えた 1 件はこのカードの `call_id`。そのあと本人の `members` の行を消した | ブラウザーの画面（証拠のファイルは残していない）、`verify_m5.py status` |
| 7 | 後片付け | 本人の `members` の行を消し、0 人に戻した。フォローアップは 0 件。worker は 01:12 にはすでに 0（最後の run の終了 01:06:14 の約 6 分後）、dispatcher は 01:16 までに 0、chat は 01:17 に 0（最後の chat への要求は 01:09 の押下）。ingest と triage は終始 0 | `40-11-cleanup.txt`、`40-12-replicas-final.txt` |

画面の JS は、Azure ではなくローカルのブラウザー（Playwright、偽の保存先、principal の見出しを足した実際のアプリ）で動かした。(1) 最初の表示で、本文の `<b>` が要素にならず文字のまま出る。(2) inbox の送信を 1 回失敗させて押すと「送れなかった（503）」が出て、同じボタンを押し直すと**同じ `event_id`** で 200 になり、inbox に 1 件だけ届く。(3) 5 秒ごとの更新を 6 秒待つあいだ、押した直後のボタン（押せない状態）と `event_id` が残る。(4) Suspension に拒否を足すと、署名が変わって注記が出て、ボタンがまた押せるようになる。(5) `approved` にすると、「承認済み」になってボタンが消える。(6) 画面のカードを消して更新を待つと、JS が同じカードを作り直し、押すと `reject` が届く。記録は `40-local-browser-check.txt`。

単体テスト（`tests/test_chat_approvals.py` 24 件）で確かめたこと。(1) 押した人は、プリンシパルの `oid` だけから決まる（本文の `actor_id`、`source`、`tenant_id`、`received_at` は無視）。メンバー表にいない人の押下も inbox へ送る（ロールは見ない）。(2) 見出しがない、壊れている、別のオリジンからの押下は断り、何も送らない。(3) 知らない suspension、知らない call、別のプロジェクトの suspension は 404。形の悪い `event_id` と `decision` は 422。どれも何も送らない。(4) 同じ `event_id` の再送は、同じ `event_id` で 2 回 inbox に届く。決まったあとの call への押下も送る。inbox が失敗すると 503 で、同じ `event_id` でもう一度送れる。(5) カードは、chat のメッセージの控えではなく、保存した引数から描く。本文の `<script>` は画面ではエスケープされ、JSON では文字列のまま。(6) `approved`、`rejected`、期限切れ（`pending` のまま期限を過ぎた）ではボタンが出ない。決まった call は、期限を過ぎても決まった結果のまま。Suspension を読めないカードは「状態を読めない」でボタンなし。(7) 拒否の回数は全員に見え、自分の拒否の理由は本人だけ。他の人の ID は応答に出ない。

#### 18.8.5 設計から変えたところ

- **（n）18.5（l）を直した。**承認の入口は、運用コンソールだけではなく、チャットアプリのカードのボタンにもなった。
- **（o）カードの中身は、chat のメッセージの控えではなく Suspension から読む。**状態を出すために Suspension を読むので、同じ読み出しで引数も出す。控えと保存した引数が違っても、実行される側を見せる。
- **（p）決まったあとの call への押下も、チャットアプリは inbox に送る。**止めるのは worker だけにする（関所を 1 か所にする。4.7）。ボタンはカードの状態が `pending` のときだけ出るので、普通の操作では送られない。
- **（q）期限切れは、画面では時計で見せる。**関所が `expired` を Suspension に書くのは、承認のイベントを受けたときだけなので、そのままでは期限を過ぎても「承認待ち」のままに見える。
- **（r）`InboxEvent` は変えない。**`thread_key` は `member_message` のときだけなので、承認の結果の `source` は `chat`、`thread_key` はなし。

#### 18.8.6 まだ確かめていないこと

- **ロールのない人が、Azure の画面でボタンを押すこと。**ブラウザーで押したのは `leader` の本人だけ（18.8.4 の 8）。ロールのない押下は API（bearer）で確かめた（18.8.4 の 3）。
- **ロールのない人の押下が別の人から見えること。**`denied` の回数は全員に出るが、自分以外の人で確かめてはいない（単体テストのみ）。
- **同じクリックの再送を止めたのが Service Bus の重複検出であること。**worker のログに 2 回目の受信がないことからの推測（17.8.6 と同じ）。
- **Cosmos DB の読み出しの失敗。**`outbox` が読めないとき、カードは「状態を読めない」になりボタンが消える作りだが、実際に読み出しを失敗させては見ていない。
- **広いロール。**チャットアプリの Managed Identity は `outbox` を書ける（18.8.2）。
- **送ったあとの押し直し。**ボタンは、送れてから 30 秒たつと、状態が変わっていなくても押せるようになる。M4 の確認では、0 台の worker が起きるまで約 31 秒かかった。起きる前に押し直すと、拒否の知らせが 2 回出ることがある（実行は 1 回のまま。関所が止める）。

## 19. M6 の実装（単位 A と B）

M6 の単位 A では、ルールの更新の中身（版、影の評価、提案、有効化と切り戻し）を作った。プロジェクトのルール（層は project と learned）は Git の YAML から Cosmos DB に移した。組織のルール（`config/rules.yaml` の org）は Git に残す（4.2 のルールの3つの層のとおり）。運用コンソールのルールの画面は単位 B で、19.8 に書く。19.1 から 19.7 は単位 A。

### 19.1 作ったもの

| 場所 | 役割 |
|---|---|
| `src/proactive_agent/rules.py` | `TriageRule` に `layer`（org、project、learned）と `expires_at`。`ProjectRules`（版つきのルールの並び）、`rules_version`（版の計算）、`validate_project_rules`、`apply_rules`（層ごとの評価） |
| `src/proactive_agent/rulestore.py` | Cosmos DB の `rulesets` コンテナーの読み書き。版（`RuleVersion`）、有効な版を指す印（`ActiveRules`。etag で置き換える）、提案（`Proposal`） |
| `src/proactive_agent/archive.py` | `event_archive` コンテナーの読み書き。担当のあるイベントの `GatewayEvent` を、判断の前に1件ずつ置く（すでにあれば置かない） |
| `src/proactive_agent/shadow.py` | 影の評価。判断ログとイベントの控えから、2つのルールの版で判断を再生する純粋な関数（`replay`） |
| `src/proactive_agent/proposals.py` | 判断ログの集計から、学習したルール（learned）の案を作る。モデルは使わない |
| `src/proactive_agent/rule_admin.py` | seed、影の評価の実行、有効化、切り戻し。ロールの確認と、静かにする変更の確認（`QuietingNotAcknowledged`）もここ |
| `src/proactive_agent/active_rules.py` | Triage が有効な版を読む窓口（`CachedProjectRules`）。30 秒の保持、アイドルのときの読み直し、読めないときは最後に読めた版を使い続ける |
| `src/proactive_agent/triage.py`、`triage_worker.py` | 判断に `org_version`、`project_version`、`model_choice` を残す。起動のログは `org_ruleset=` |
| `config/approvals.yaml` | `rules_activate: leader`（有効化に要るロール） |
| `scripts/rules.py` | seed、seed-check、propose-from-yaml、propose-from-log、shadow、activate、rollback、show |
| `scripts/verify_m6.py` | Azure での確認（送信、判断の待ち、影の評価の照合、Triage の読み直しの待ち、後片付けの確認） |
| `demo/rules/` | seed 元。`checkout-demo.yaml`（M5 までの `config/rules.yaml` の projects 11 件）、`verify-m6.yaml`（版 1）、`verify-m6-v2.yaml`（版 2） |
| `infra/resources.bicep` | `rulesets`（`/project_id`）と `event_archive`（`/event_key`、既定の TTL 90 日）。13.1 |

### 19.2 データの形（作ったとおり）

**版。** ルールの並び（順番に意味がある）を正規化した JSON の SHA-256 の先頭12桁。プロジェクトごとの `rulesets` に、`type=version`（id `v-<版>`）、`type=active`（id `active`）、`type=proposal`（id `prop-<ハッシュ>`）の3種類のドキュメントを置く。版は作り直さない（同じ内容は同じ版）。

| ドキュメント | 主な項目 |
|---|---|
| version | `version`、`rules`、`parent`、`origin`（seed、proposal）、`proposal_id`、`created_by`、`created_at` |
| active | `version`、`history`（`Activation` の並び。`kind` は seed、activate、rollback。`at`、`by`、`from_version`、`to_version`、`reason`、`proposal_id`）。置き換えは `_etag` と `If-Match` で行い、競合は `RuleConflict` |
| proposal | `base_version`、`candidate_version`、`rules`（候補の全体）、`origin`（human、aggregation）、`evidence`、`shadow`（影の評価の結果）、`status`（draft、evaluated、activated） |

**ルールの collapse（M7 の B2）。** `TriageRule` の任意の項目で、`action` が `wake` のルールだけが持つ。`key`（payload のパスの並び）と `window_minutes`。collapse のないルールは `model_dump` に項目を出さないので、M6 で作った版のハッシュは変わらない（20.22）。

**判断ログ。** `TriageDecision` に `org_version`、`project_version`、`model_choice` を足した。`ruleset_version` は `"<org_version>+<project_version または ->"`（担当がなければ `-`）。`model_choice` はモデルが選んだ判断そのもので、しきい値に届かず `record` に倒した判断や、拒否と区別するために持つ。M6 より前の判断には、この3つがない。

**イベントの控え。** `event_archive` は `event_key` で引き、`GatewayEvent` をそのまま持つ。担当のあるイベントだけを置く（担当なしで捨てるものは置かない）。TTL はコンテナーの既定の 7,776,000 秒（90 日）で、すでにあれば置かないので、再配信で期限は延びない。

**影の評価。** 基準（base）は、案を作ったときの有効な版を再生した結果で、候補（candidate）は案のルールを再生した結果である。判断ログに残っていた判断（recorded）は参考の列として並べるだけで、比べる相手ではない。モデルに回ったイベントは、base も candidate も、記録されたモデルの判断をそのまま使う。「未定」になるのは、base で当たっていたルールが候補で当たらなくなり、ほかのルールも当たらないときだけである。レポートは、再生した件数、再生できなかった件数（控えがない）、判断が変わる行（recorded、base、candidate の3列）、モデルからルールに移る件数、ルールから未定になる件数、静かになる件数（うち緊急度の高いもの）を持つ。

**層。** org、project、learned の順に最初に当たったものが勝つ。`triage`（モデルに回す）のルールに当たったときは、org の層ならそこで止めてモデルに回す。project の層なら、下の learned の層まで見て、learned に決めるルールがあればそれが勝ち、なければモデルに回す（学習したルールが、モデルに回っていたイベントを引き取れるようにするため）。learned のルールは `expires_at` が必須で、期限が過ぎたものは再生の時刻（`now`）で外す。`validate_project_rules` は、org の層のルールをプロジェクトに置くことと、id の重複（組織のルールとの重複を含む）と、learned が project より前にあることを拒否する。

**集計の案。** 期間（既定 14 日）、件数の下限（既定 5 件）、確率の平均の下限（既定 0.8）、期限（既定 30 日）は引数で変えられる。数えるのは `model_choice` が判断と同じモデルの判断だけで、しきい値に倒したものと拒否は数えない（`excluded` に数だけ出す）。「確率の平均」は、選んだ判断の確率の平均である。

### 19.3 動かし方

組織のルールは今までどおり Git の `config/rules.yaml` で、プロジェクトのルールは Cosmos DB から `scripts/rules.py` で扱う。作業はすべて `az login` した人の ID で行い、出力には Entra のオブジェクト ID の先頭 4 文字だけを出す。

1. **移行の順番。** `azd provision`（コンテナーを作る）、`rules.py seed`（`demo/rules/` から置く）、`rules.py seed-check`（Cosmos DB の版が元の YAML と一致することを確かめる。`--file <YAML>` か `--from-ref <git の ref>:<パス>`）、`azd deploy triage` の順に行う。seed の前に新しい Triage を出すと、プロジェクトのルールが読めない。seed は、すでに有効な版があり内容が違うときは上書きせず、断る。
2. **案を作る。** `rules.py propose-from-yaml --project <id> --file <YAML>`（人が書く）か、`rules.py propose-from-log --project <id> [--days N --min-count N --min-confidence P --expires-days N]`（集計）。同じ案は同じ id になり、二度作らない。
3. **影の評価。** `rules.py shadow --project <id> --proposal <案の id>`。判断ログの問い合わせの件数、ページ数、RU と、控えの読み取りの件数も出す。
4. **有効化と切り戻し。** `rules.py activate --project <id> --proposal <案の id> --reason <理由>`（`config/approvals.yaml` の `rules_activate` のロールを持つメンバーだけ。案の基準の版が現在の有効な版と同じで、その組の影の評価があることが条件。静かにする変更で緊急度の高いものがあるときは、`--accept-quieting` が要る）、`rules.py rollback --project <id> --reason <理由>`（ひとつ前の版へ。影の評価は要らない）。Triage は再起動しなくても、有効な版を読み直す。保持の 30 秒と、受信のアイドルの待ち（最長 30 秒）の分だけ遅れる。
5. **確認。** `uv run python scripts/verify_m6.py`（`send`、`wait`、`check-shadow`、`wait-read`、`status`、`cleanup`）。

### 19.4 確かめたこと

2026-12-12 の 04:35（seed）から 04:56（後片付けの確認）まで（UTC）に、Japan East の `rg-proagent-m0` で実測した。確認用のプロジェクトは `verify-m6`（リポジトリ `contoso/verify-m6-app`）で、版 1 は `pull_request.opened` を記録、`push` を無視する 2 件、版 2 は `pull_request.opened` を無視する 2 件。どちらもエージェントを起こさない。実行する人は、サインインしている開発者本人（ID は `<developer-oid>`）で、確認のあいだだけ `members` に登録し、終わったら消した。ログは実行した場所の `m6-evidence` に保存した（このリポジトリには入れていない）。

**移行の順番（確認の7）。** `azd provision` の事前確認（`--preview`）に出た変更は、Container App、環境、AI Services などへの `Modify` だけで、`Create` と `Delete` の行はなかった（Cosmos DB のコンテナーは事前確認に出なかった。入れ子のリソースは一覧に出ないとみられるが、確かめていない。`Modify` の多くは、テンプレートが書かない既定値との差で、実際の変更ではないとみられる）。`provision` のあと、コンテナーは `rulesets`（`/project_id`、TTL なし）と `event_archive`（`/event_key`、TTL 7,776,000 秒）だった。`seed` で checkout-demo に版 `89f72a8e432a`（11 件）を置き、`seed-check` で、Cosmos DB の有効な版が、コミット `c92cde6` の `config/rules.yaml` の projects（11 件、順番まで同じ、版 `89f72a8e432a`）とも、`demo/rules/checkout-demo.yaml` とも一致することを確かめた。そのあとで Triage をデプロイした。

**版 1 で判断され、控えが残る（確認の1）。** `pull_request.opened` を 2 件と `push` を 1 件送った。判断は、`pull_request.opened` が `record`（ルール `record-pr-opened`）、`push` が `ignore`（ルール `ignore-push`）。3 件とも `project_version` が `a0c1e79785a4`、`ruleset_version` が `cee0c55ab3fc+a0c1e79785a4` で、本文の控えが `event_archive` に残った。
（この前に、担当の割り当てを入れる前の Triage に同じ 3 件を送り、`routing:no-assignment` で `ignore` になり、`project_version` はなく、控えは残らなかった。担当のないイベントを置かない、という設計のとおり。割り当てを足して Triage をデプロイし直したあとに送り直した結果が上のものである。最初の 3 件のログは、送り直しの記録で上書きされて残っていない。）

**影の評価（確認の2、8）。** 版 2 の案（`prop-70a445d10402`、base `a0c1e79785a4`、candidate `bb90bf14e7b8`）の影の評価は、再生 3 件、再生できない 0 件、判断が変わるのは 2 件だった。変わった 2 件は `pull_request.opened` で、recorded は `record`（`record-pr-opened`）、base は `record`（`record-pr-opened`）、candidate は `ignore`（`ignore-pr-opened`）。変わらなかった `push` は再生されていて、一覧にない。`verify_m6.py check-shadow` は、変わるイベントの集合が送った `pull_request.opened` の 2 件と一致することと、`push` が再生されたうえで一覧にないことを確かめて OK だった。
パーティションをまたぐ判断ログの問い合わせは、verify-m6 の 3 件、1 ページ、3.30 RU で、控えの読み取りは 3 件（点読み）だった。同じ問い合わせの測り直しは、verify-m6 の 10 件で 3.56 RU（1 ページ）、checkout-demo の 14 日間の 27 件で 4.15 RU（1 ページ）。請求の RU の合計は、ページごとの `x-ms-request-charge` を足して出した。

**有効化の拒否（確認の6）。** メンバーとして登録していない人の有効化は `ActivationDenied: メンバーとして登録されていない`、ロールのないメンバーの有効化は `ActivationDenied: 有効化に必要なロール 'leader' がない` で断られ、有効な版は `a0c1e79785a4` のままだった。

**版 2 の有効化と新しいイベント（確認の3）。** `leader` を付けて有効化した（04:46:07.25 UTC に有効化の記録）。Triage のログに `プロジェクトのルールを読んだ project=verify-m6 version=bb90bf14e7b8 前=a0c1e79785a4` が 04:46:25.46 に出た。有効化の記録から 18.2 秒（Cosmos DB が付けた `_ts` から 19.5 秒）。そのあとに送った `pull_request.opened` は、`ignore`（`ignore-pr-opened`）、`project_version` が `bb90bf14e7b8`、`ruleset_version` が `cee0c55ab3fc+bb90bf14e7b8` だった。

**切り戻し（確認の4）。** 04:47:19.89 に切り戻し、Triage のログに `版 a0c1e79785a4 前=bb90bf14e7b8` が 04:47:29.10 に出た。切り戻しの記録から 9.2 秒（`_ts` から 10.1 秒）。そのあとに送った `pull_request.opened` は `record`（`record-pr-opened`）、`project_version` が `a0c1e79785a4` で、判断が戻った。履歴は seed、activate、rollback の 3 件で残り、案は `activated` になった。切り替えから読み直しまでの 2 回の値（18.2 秒、9.2 秒）は、30 秒の保持と、Triage の受信の待ち時間（アイドルのときだけ読み直す）の組み合わせで決まる値で、上限は、保持の 30 秒に受信の待ち 30 秒を足したものとみている（上限そのものは測っていない）。この 2 回はどちらも Triage が起きている最中だった。眠っている Triage の最初の読み込みは、メッセージが来て起きたときに行われるので、切り替えはそのときから効く。

**集計の案（確認の5）。** `pull_request.edited` を 5 件送ると、すべてモデルが `record` を選んだ（版 1 は `edited` に当たるルールがない）。既定の下限（確率の平均 0.8）で `--min-count 6` にすると、案になる種類はなかった。`--min-count 5 --min-confidence 0.5` を引数に渡すと、案 `prop-1c1f8780c112`（base `a0c1e79785a4`、candidate `a7dbe3df92e8`、ルール 3 件）ができた。根拠は `pull_request.edited` の `record` が 5 件、確率の平均 0.618、数えなかった判断 0 件。影の評価は、再生 10 件、再生できない 0 件、判断が変わる 0 件、モデルからルールに移る件数 5 件、ルールから未定になる件数 0 件、静かになる件数 0 件で、モデルに回っていた 5 件が、候補ではルールで決まる（結果の判断は同じ）ことが出た。この案は有効にしていない（`draft` のまま、`rulesets` に残してある）。

**後片付け。** verify-m6 の有効な版は `a0c1e79785a4`（版 1）に戻してある。`members` の行は消した。verify-m6 のタイマーはなく、checkout-demo の朝の brief（`2026-12-14T00:00Z`）が active なまま、active なタイマーはそれ 1 件だけだった。Container Apps の replica の数は、最後のイベントの 8 分後（04:56 UTC）の確認で、5 つのアプリすべてが 0 だった（最後のイベントの 5 分後の確認では、Ingest と Triage がまだ 0 でなかった）。

### 19.5 設計から変えたところ

- **learned のルールが、project 層の `triage` を引き取る。** project 層の `triage`（モデルに回す）ルールに当たったイベントでも、learned の層に決めるルールがあれば、それで決まる。集計の案は、モデルが同じ判断を繰り返す種類のイベントをルールに移すためのもので、`model-issues` のような project 層の `triage` ルールが先に当たる種類を引き取れないと、案が効かないからである。org の層の `triage` は引き取らせない（組織のルールが決めたモデル行きを、下の層が覆さない）。`tests/test_rules.py` で確かめた。
- **`model_choice`。** 判断に、モデルが選んだ判断そのものを足した（スケッチにない）。集計がしきい値に倒した判断や拒否を数えないために要る。
- **「確率の平均」。** 集計の `--min-confidence` は、選んだ判断の確率の平均である（`TriageDecision.confidence` ではない）。
- **`rules_activate` は別のキー。** `config/approvals.yaml` の `rules_activate` は、ツールの承認の表とは別のトップレベルのキーにした。ツール名を持たない承認だからである。
- **再生の時刻は 1 回。** learned のルールの期限は、再生の 1 回の `now` で判定する（イベントごとの時刻ではない）。
- **seed のやり直し。** verify-m6 の版 1 は、seed のあとにルールを足したので、seed が断った。verify-m6 の `version` と `active` の 2 ドキュメントを消して、置き直した（古い版 `3d00a974118c`）。checkout-demo の seed は一度で通っている。
- **確認用の送信。** `Console.send` に `action` の上書きを足した（`pull_request.edited` を作るため）。確認用のルールに `ignore-push` を足した（変わらないイベントも再生されることを見るため）。
- **事前確認のノイズ。** `azd provision --preview` は、`Modify` の行に、Bicep が書かない既定値との差を多く出す。`Delete` の行がなく、一覧のリソースがすべて `rg-proagent-m0` のものであることを見て進めた（コンテナーは provision のあとで確かめた）。
- **古い Triage イメージ。** M5 までのイメージは、`config/rules.yaml` の projects を読む。新しいイメージは projects を持たない `config/rules.yaml` を読み、プロジェクトのルールは Cosmos DB から読む。seed の前にデプロイすると、プロジェクトのルールがない状態になる。

### 19.6 まだ確かめていないこと、扱っていないこと

- **有効化の権限は、誤操作を防ぐためのもので、安全の境界ではない。** `rules_activate` は、`rules.py` が `az login` の ID を `members` で引いて確かめる。Cosmos DB のデータのロールを持つ人は、`rulesets` に直接書けば、このチェックを通らずに有効な版を変えられる。信頼の境界は 4.7 の承認と同じで、書ける人を限ることで守る。
- **静かにする変更の確認は、単体テストだけ。** 緊急度の高いイベントが `wake` から `ignore` や `record` に変わる案で、`--accept-quieting` がないと断ること、通知を増やす変更は止めないことは、`tests/test_rule_admin.py` で確かめた。Azure の判断ログでは、この組み合わせのイベントを作らなかった。
- **最後に読めた版を使い続ける動き。** 有効な版が読めない、または検証を通らないときに、Triage が最後に読めた版を使い続けること（`CachedProjectRules`）は、単体テストだけで確かめた。Azure で Cosmos DB を止める確認はしていない。
- **有効化の競合（412）。** 有効な版の印が、置き換えの間に別の人に変えられたときに `RuleConflict` で断ることは、単体テスト（`tests/test_rule_admin.py`）だけ。
- **眠っている Triage の読み直しの時間。** 測ったのは起きている Triage だけ（18.2 秒と 9.2 秒）。
- **大きな判断ログの再生。** 問い合わせは 27 件までしか測っていない。件数が増えたときの RU とページ数、再生の時間は測っていない。
- **控えの TTL。** 90 日の削除は、期間が長く観察していない。TTL は最後に書いた時刻から数え、serverless では削除に RU がかかる（出典の表）。M6 より前の判断には控えがなく、影の評価は「再生できない」として数える。
- **`scripts/run_once.py`。** M5 から壊れていることが分かっている（M5 の注）。M6 では直していない。
- **判断の評価の指標。** 影の評価は判断が変わる件数を出すだけで、変わった判断が正しいかどうかは、人が見る。適合率と再現率は M7（12.7）。
- **版のドキュメントの大きさ。** 1 つの版が 2 MB（19.7）を超えるほどルールが多いときの検査と上限は作っていない。
- **新しい Triage で判断された checkout-demo のイベント。** Azure では、checkout-demo の seed が元の YAML と一致することまでしか確かめていない。checkout-demo のイベントを送ると、エージェントを起こすものがあるので、送らなかった。判断が `project_version` つきで残ることは verify-m6 で確かめた。
- **運用コンソールのルールの画面。** 単位 B（19.8）。

### 19.7 出典

| 確かめたこと | 出典 | 済 / 抜粋 |
|---|---|---|
| 項目の最大サイズは 2 MB（JSON の UTF-8 の長さ） | [Azure Cosmos DB service quotas and default limits](https://learn.microsoft.com/azure/cosmos-db/concepts-limits#per-item-limits) | 済。版のドキュメントが 2 MB を超えるほどルールが多い場合の扱いは、作っていない（19.6） |
| TTL は最後に更新した時刻（`_ts`）から数える。serverless では、期限切れの削除に、削除と同じ割合で RU がかかる。TTL の最大値は 2,147,483,647 秒 | [Time to live in Azure Cosmos DB](https://learn.microsoft.com/azure/cosmos-db/time-to-live) | 済 |
| 項目の `_etag` と `If-Match` で更新を条件づけられ、合わなければ 412 | [Transactions and optimistic concurrency control](https://learn.microsoft.com/azure/cosmos-db/database-transactions-optimistic-concurrency#optimistic-concurrency-control) | 済 |
| Python SDK で、直前の操作の請求 RU は `container.client_connection.last_response_headers['x-ms-request-charge']` に入る。クエリは、結果を反復し始めてから出る（ページごとの値を足す） | [Find the request unit charge for operations in Azure Cosmos DB for NoSQL](https://learn.microsoft.com/azure/cosmos-db/find-request-unit-charge#use-the-python-sdk)、[Get SQL query execution metrics ... Python SDK](https://learn.microsoft.com/azure/cosmos-db/query-metrics-performance-python) | 済 |
| 412 は SDK が再試行しない。読み直してから更新し直す | [Design resilient applications with Azure Cosmos DB SDKs](https://learn.microsoft.com/azure/cosmos-db/conceptual-resilient-sdk-applications#should-my-application-retry-on-errors) | 済 |
| 切り替えから Triage の読み直しまでの秒数、パーティションをまたぐ問い合わせの RU | Learn に記述なし。19.4 の実測だけ | 実測 |

### 19.8 運用コンソールのルールの画面（単位 B）

運用コンソールに、ルールの画面（`/rules`）を足した。プロジェクトの一覧から入り、プロジェクトごとの画面で、有効な版とルール、履歴、案と影の評価の結果を見る。ボタンは、影の評価のやり直し、有効化、切り戻しの3つで、どれも `rule_admin` の `evaluate`、`activate`、`rollback` をそのまま呼ぶ。ロール、base の食い違い、影の評価の有無、静かにする変更の確認、競合の判定は、その関数だけにある（画面は作り直さない）。断られたら、理由を同じ画面に出し、何も変えない。

#### 19.8.1 作ったもの

| 場所 | 役割 |
|---|---|
| `src/proactive_agent/console/rules.py` | `RuleDesk`（画面の下で unit A の関数を呼ぶ。有効な版の印、版、案を読み、影の評価の再実行は判断ログと控えを引いて `evaluate` を呼ぶ）。ルート（`GET /rules`、`GET /rules/<project>`、`POST /rules/<project>/evaluate`、`/activate`、`/rollback`） |
| `src/proactive_agent/console/templates/rules.html` | 画面。Jinja の自動エスケープに任せる（イベントの件名、理由は信頼しない入力として出る） |
| `src/proactive_agent/console/app.py`、`__main__.py` | `Console` が `RuleDesk` を持つ。`build_console` が、Cosmos DB のストア、`config/approvals.yaml` の `rules_activate`、担当割り当てのプロジェクト、az login の本人の oid（押すたびに引く）で組む |
| `scripts/verify_m6.py` | `console`（本物のコンソールを TestClient で動かし、押す前と後の保存の状態を出す） |
| `tests/test_console_rules.py` | 振る舞いの単体テスト 18 件（全体で 515 件が通る） |

#### 19.8.2 画面と動き

- **見せるもの。**有効な版と、そのルール（層、rule_id、match、action、urgency、期限）。履歴（時刻、種類、版の移り変わり、実行者、理由、案）。案ごとに、origin、status、base と候補、足すルールと外すルール（案の base の版と比べる）、集計の案の根拠、影の評価（再生、再生できない、判断が変わる、モデル→ルール、ルール→未定、静かになる、うち要注意の件数と、変わるイベントの表）。表は、記録、base、候補の3列で、要注意の行は色を変える。実行者の oid は先頭の4文字だけ出す（`mask_actor`）。案の base がいまの有効な版でないとき、影の評価が別の base に対するものであるときは、その旨を出す。
- **ボタン。**押した人は、az login の本人の oid（押すたびに引く）。影の評価のやり直し（期間の日数つき。既定 14 日。有効にした案には出さない）。有効化（理由が要る。影の評価に要注意の行があるときだけ、確認のチェックが出て、それが `accept_quieting` になる）。切り戻し（履歴に出る、いまと違う版から選び、理由が要る）。
- **断られたとき。**`rule_admin` の `RuleError`（`StaleProposal`、`NotEvaluated`、`QuietingNotAcknowledged`、`ActivationDenied`）、`RuleConflict`、`ValueError` は、同じ画面に理由を出して「何も変わっていない」と添える。HTTP の状態は、権限なしが 403、それ以外の断りが 409、知らないプロジェクトが 404。成功は 303 で画面を開き直し、画面の `?done=` には完了の種類の名前だけを載せる（文は載せない）。理由の空欄は、画面が断る（`rule_admin` は見ない）。
- **既存の仕組みの上。**承認と同じく、別のオリジンからの POST は断る。127.0.0.1 だけで待ち受け、az login の権限で動く。

#### 19.8.3 確かめたこと

2026-12-12 の 05:46（UTC）から 16:59 まで、`rg-proagent-m0` の Cosmos DB に対して、本物の `build_console` と FastAPI のルートを `TestClient` で動かして確かめた。画面から押す操作は、`scripts/verify_m6.py console` が出す。押す人は、サインインしている開発者本人（ID は `<developer-oid>`）で、確認のあいだだけ `members` に登録し（`leader`、のちにロールなし）、終わったら消した。ログと保存した HTML は実行した場所の `m6-evidence`（40 番台）にある。

| # | 確かめたこと | 結果 | 証拠 |
|---|---|---|---|
| 1 | 画面に、有効な版、履歴、2 つの案と影の評価が出て、19.4 の数と合う | 有効な版 `a0c1e79785a4`（ルール 2 件）。履歴は seed、activate、rollback の 3 件（実行者は先頭 4 文字）。案 `prop-70a445d10402`（activated）は、再生 3 件、判断が変わる 2 件（`pull_request.opened` の記録 `record`、base `record`、候補 `ignore`）。案 `prop-1c1f8780c112` は、根拠が `pull_request.edited` の `record` 5 件、確率の平均 0.618、数えなかった 0 件。再生 10 件、再生できない 0 件、判断が変わる 0 件、モデル→ルール 5 件 | 41 |
| 2 | 集計の案の影の評価を、画面からやり直す | 303 で `?done=evaluated`。影の評価の時刻が 04:49 から 05:47 に更新された。数は同じ（10、0、0、5、0、0） | 42 |
| 3 | 画面から有効にする | 05:47:44 に 303。有効な版が `a0c1e79785a4` から `a7dbe3df92e8`（ルール 3 件）に、履歴が 3 件から 4 件になり、案は `activated`、理由と案の id が履歴に出た。そのあとに送った `pull_request.edited` は、05:49:01 に `record`、`decided_by=rule`、ルール `learned-com-github-pull-request-edited`、`ruleset_version` が `cee0c55ab3fc+a7dbe3df92e8`（モデルに回らず、新しい版のルールで決まった）。判断ログの `ruleset_version` が新しい版になっていることから、起きた Triage が新しい版を読んだと分かる | 43、46 |
| 4 | 画面から `a0c1e79785a4` に切り戻す | 16:58:45 に 303。有効な版が `a0c1e79785a4` に戻り（ルール 2 件）、履歴は 5 件（rollback が増えた）。切り戻したあとにイベントは送っていない | 47 |
| 5 | ロールを外すと、画面は断る | メンバーはロールなしで、有効化（`prop-70a445d10402`）が 403、切り戻しが 403。どちらも「断られた。何も変わっていない。権限がない: 有効化に必要なロール 'leader' がない」。有効な版は `a0c1e79785a4`、履歴は 5 件のまま | 48、49 |
| 6 | 後片付け | verify-m6 の有効な版 `a0c1e79785a4`、`members` の行なし、verify-m6 のタイマーなし、checkout-demo の朝の brief（`2026-12-14T00:00Z`）が active な唯一のタイマー、5 つのアプリの replica が 0（`verify_m6.py cleanup` がすべて OK） | 50 |

Azure の `rulesets` へのこの単位の書き込みは、案 `prop-1c1f8780c112` の影の評価の更新と `activated` への変更、版 `a7dbe3df92e8` の追加、履歴 2 件（activate と rollback）である。インフラの変更はない。

単体テスト（`tests/test_console_rules.py` 18 件）で確かめたこと。(1) 有効な版、履歴、案、影の評価の件数と、記録、base、候補の表が出る。集計の案の根拠とモデル→ルールの件数が出る。(2) 件名と理由の HTML が、そのまま出ず、エスケープされる。(3) 評価のボタンで、影の評価が付き、有効な版に対するものになる。(4) 有効化で、版が切り替わり、実行者と理由が履歴に残り、実行者の oid の全体は画面に出ない。(5) 古い base の案は 409 で `StaleProposal` が出て、保存が変わらない。影の評価のない案は `NotEvaluated`。(6) 要注意の案には確認のチェックが出て、チェックなしは `QuietingNotAcknowledged` で断られ、チェックありは通る。要注意がなければチェックは出ない。(7) 切り戻しで版が戻り、履歴が残る。理由が空、知らない版は断られる。(8) ロールなしと、メンバーでない人は 403 で、何も変わらない。(9) 有効な版の印の競合（`RuleConflict`）は、500 ではなく画面に出る。(10) 知らないプロジェクトは 404、ルールの口がないコンソールには `/rules` がない。別のオリジンの POST は 403。

#### 19.8.4 設計から変えたところ

- **画面の URL。**案の一覧とボタンは、プロジェクトごとの `/rules/<project>` にした。プロジェクトの一覧は、担当割り当て（`config/assignments.yaml`）にあるものだけ。担当がなくなったプロジェクトのルールは、`scripts/rules.py show` で見る。
- **断りの HTTP の状態。**権限なしは 403、ほかの断りは 409 で、ブラウザーは本文をそのまま画面に出す。完了のメッセージだけ、リダイレクトの `?done=<種類>` で決まった文を出す。
- **戻す版は、履歴に出る版から選ぶ。**`rollback` の既定（ひとつ前）を使うなら、選ばずに送ってもよい（画面は選ぶ形）。

#### 19.8.5 まだ確かめていないこと

- **実際のブラウザーでのクリック。**確かめたのは、本物のコンソールのコードを `TestClient` で動かした POST と GET である。ブラウザーでの見た目、チェックボックス、`required` の動きは、単体テストの HTML の文字列までで、描画は見ていない。
- **要注意の案を、Azure の画面から有効にすること。**チェックの有無で通る、通らないは、単体テストだけ（19.6 のとおり、Azure の判断ログに該当するイベントを作っていない）。
- **ほかの人が有効な版の印を書き換えた競合。**画面に出ることは単体テストだけ。
- **大きなルールの一覧や、多数の案。**画面は案をすべて読んで出す。件数が増えたときの表示と RU は測っていない。
- **画面を開いたあとに有効な版が変わったとき。**ボタンを押した時点で `rule_admin` が確かめるので、古い画面から押しても断られるだけで、黙って上書きはしない（単体テストの古い base のとおり）。画面を自動では更新しない。
- **Teams、チャットアプリからの有効化。**この画面だけ。

## 20. M7 の実装（単位 A1、A2: GitHub とつなぐ。B1: 場面を起こす道具）

M7 は、デモ用の公開リポジトリで 12.1 のシナリオを動かし、12.7 の評価を出すマイルストーンである。4 つの単位に分けた。単位 A は「GitHub とつなぐ」で、GitHub App を作る前後で A1 と A2 に割った。単位 B はシナリオを動かし、単位 C は評価、単位 D はブログの下書きである。

A1 は、GitHub App を作る前にできる準備である。GitHub のプロジェクトごとの実行先、Key Vault の絞り込み、App を作って鍵を Key Vault に入れる script、デモ用リポジトリ、プロジェクト `demo` の骨組みを作った。App の作成とインストールはブラウザーの操作を含むので、A1 の外で、主担当が 20.3 の手順で行う。A2 は、webhook の受信、読み取りのツール、本物の書き込み、`demo` を有効にすることで、実際の Azure と公開リポジトリで確かめた（20.8 から 20.11）。20.1 から 20.7 は A1 の記録で、A2 で変わった所はその場に注記を入れた。単位 B は、場面を起こす道具を作って材料を置く B1（20.13 から 20.18）と、場面を動かす B2 に割った。

### 20.1 作ったもの

| 場所 | 役割 |
|---|---|
| `src/proactive_agent/rules.py` | `Assignment` に `github: sim \| live`（既定は sim）と `allowed_logins`。live は `allowed_logins` が必須 |
| `src/proactive_agent/github_target.py` | `GitHubScope`（担当の repo、実行先、許可したログイン、live の設定の有無）。`scopes_by_project`（担当割り当ての矛盾を読み込みで断る）。`RoutingGitHubWriter`（承認後の書き込みを repo の実行先で sim か live に流す。実行先の決まらない repo は、どちらにも書かず例外にする）。`mentions_in`（本文の @メンション） |
| `src/proactive_agent/tools.py`、`run.py`、`worker.py` | `ToolContext.repos` を `ToolContext.github`（`GitHubScope`）に置き換えた。書き込みのツールは、カードを作る前に、live の設定の有無、担当の repo、許可したログイン（担当者と本文の @メンション）を検査する。読み取りのツールが通る入口（`_live_github_repo`。sim と live の設定がないときは断る）を置いた。読み取りのツール自体は A2 |
| `src/proactive_agent/registry.py` | 読み込みのときに `scopes_by_project` を通す（`github` が揃わない、実行先の違う2つのプロジェクトが同じ repo を担当する、を起動で落とす） |
| `src/proactive_agent/github_app.py`、`scripts/github_app.py` | manifest のフォームを作る、ローカルで待って `code` を受ける、変換して秘密を Key Vault に書く、インストール先とリポジトリを確かめる |
| `config/github_apps.yaml` | App の識別子（app_id、slug、client_id）。秘密ではない。`convert` が書く。A1 のあと、主担当が 2 つの App の識別子を書いた |
| `infra/resources.bicep`、`infra/main.bicep` | 2つ目の Key Vault（`kva-`）。ロールの割り当ての変更（13.2）。worker の環境変数 `AZURE_APPS_KEY_VAULT_ENDPOINT` |
| `demo/github-repo/`、`scripts/create_demo_repo.py` | デモ用の公開リポジトリの中身と、それを作って push する script |
| `demo/memory/contoso/demo/`、`demo/rules/demo.yaml` | プロジェクト `demo` の charter、seed のルール。**A2 で Azure に置いた（20.8）。担当割り当ては A2 で `config/assignments.yaml` に移し、`demo/assignments.yaml` は消した** |

### 20.2 設計から変えたところ

- **12.4 からの逸脱。読み取りの鍵は worker が持つ。hosted agent は GitHub の鍵を持たない。** 12.4 は、読み取り用の App の鍵を hosted agent の Entra Agent ID が読むと書いていた。hosted agent の ID から Key Vault を読む経路は確かめていない。M1 から使っている worker の関数呼び出しの経路に、読み取りのツールを載せる。そのため、worker が2つの鍵（読み取り用、書き込み用）を持つ。書き込みの権限を hosted agent が持たない、という 12.4 の目的は保たれる（hosted agent は GitHub の資格情報を何も持たない）。失うのは、読み取りの鍵を持つ ID と書き込みの鍵を持つ ID が別、という分離である。2つの App は GitHub の側では別の権限のままで、読み取り用の鍵では書き込めない（`check --probe-write` で見る。実際の 403 は A2）。関数呼び出しの往復が増えるので、往復の上限（`DEFAULT_MAX_ROUND_TRIPS`）で足りるかは A2 で測る。
- **GitHub の実行先は worker 全体の設定ではなく、プロジェクトごと。** スケッチの `GITHUB_WRITER=sim|github` は採らなかった。`contoso/*` は架空の名前で、同じ名前の他人の公開リポジトリがあると、全体の設定では他人のものを読み書きしうる。担当割り当ての `github` が、書き込みも読み取りも決める。`checkout-demo` と `verify-*` は `sim` のまま。
- **`demo` の担当割り当ては `config/` に入れていない。** `config/` はすべてのイメージに入る。入れると、App をインストールした時点で、charter も seed もない `demo` に webhook が届く。`demo/assignments.yaml` に置き、入れるのは A2 の手順（20.5）にした。入れるまでは、このリポジトリの webhook は「担当なし」の判断（`routing:no-assignment`）で捨てられる。**A2 で、`config/assignments.yaml` の `a-demo-github` に入れた（`demo/assignments.yaml` は消した。入れ先を 2 つに分けると、片方だけ古くなるため）。** イメージに入るので、Triage は最後にデプロイした。
- **Key Vault を2つに分けた。** 20.1 と 13.2。secret 単位のロールではなく、vault を分けた。理由は 20.7。
- **repo の二重の担当は、実行先が食い違うときだけ断る。** Triage のルーティングは、1つの repo が複数のプロジェクトに届くことを許している。そのため、同じ実行先なら許す。

### 20.3 App の作り方（主担当が行う手順）

App の作成、インストール、鍵の登録は、GitHub の画面を操作する。パスワードや 2 段階の確認を求められたら、ユーザーに渡す。秘密（秘密鍵、webhook の秘密、client secret）は、画面にも、標準出力にも、ログにも、ファイルにも出さない。`convert` は変換の応答を Key Vault に直接書き、名前と長さだけを表示する。作業は、`azd` の環境（`.azure/m0/.env`）がある場所で行う。

```bash
# 読み取り用 App（webhook つき）
uv run python scripts/github_app.py manifest --app read --serve
# 書き込み用 App（webhook なし）
uv run python scripts/github_app.py manifest --app write --serve
```

1. `manifest` は、フォームの HTML を `.github-app/<app>-manifest.html`（絶対パスを表示する）に書き、`http://localhost:8787/` で待つ。そのページをブラウザーで開くと、GitHub の `settings/apps/new` に manifest が自動で送られる（JavaScript が動かないときは画面のボタンを押す）。
2. GitHub の画面で、権限とイベントの一覧が 12.4 と同じか見て、「Create GitHub App」を押す。
3. GitHub が `http://localhost:8787/callback?code=...&state=...` に戻す。待っている script が `state` を確かめて `code` を受け、変換し、秘密を Key Vault に書き、識別子を `config/github_apps.yaml` に書く。表示されるのは、名前、文字数、app_id、slug、client_id だけ。`code` の有効時間は 1 時間（20.7）。
4. `--serve` が止まったとき（待っていたブラウザーが別のマシンなど）は、`--serve` なしで `manifest` を実行し、出力された HTML を開く。戻り先の URL の `code=` の値を読んで、1 時間以内に `uv run python scripts/github_app.py convert --app read --code <code>` に渡す。
5. 出力された `https://github.com/apps/<slug>/installations/new` で、インストール先を「Only select repositories」にして `proactive-agent-demo` だけを選ぶ。2つの App ともに行う（`public: false` なので、持ち主のアカウントだけがインストールできる）。
6. 確認する。

```bash
uv run python scripts/github_app.py check --probe-write
```

`check` は、App の JWT（鍵は Key Vault からメモリに読む）で、権限、イベント、インストール先、リポジトリを出す。想定の権限が揃っているか、想定にない write がないかを見る。`--probe-write` は、読み取り用の App で、書き込みの権限つきの installation token を求めて断られることを見る。

読み取り用の App の変換では、GitHub が作った webhook の secret が `github-webhook-secret`（Ingest が読む名前）に入る。`set_webhook_secret.py` が作った乱数は置き換わる。Ingest はこの値を最長 5 分覚えるので（`SECRET_CACHE_SECONDS`）、変換の直後の数分は古い値で検証して 401 になりうる。作成の直後に GitHub が送る `ping` は、署名が合えば 2xx で捨てる。

### 20.4 確かめたこと

| 確かめたこと | 結果 |
|---|---|
| `azd provision --preview` | 作るのは `kva-` の Key Vault 1 件、削除なし、すべて `rg-proagent-m0`。ほかの `Modify` は、既定値の差の表示（19.5 と同じ） |
| `azd provision` | 3 分 9 秒で成功。イメージのタグは変わらず（5 つのアプリ） |
| Key Vault のロール（`az role assignment list`） | `kv-` は Ingest（Secrets User）と開発者（Secrets Officer）だけ。`kva-` は worker（Secrets User）と開発者（Secrets Officer）だけ。chat、triage、dispatcher の ID は、どのスコープにも Key Vault のロールがない（5 つの ID の全ロールの一覧） |
| 古いロールの片付け | incremental なデプロイはテンプレートから消えたロールを消さない。`kv-` に残っていた worker と開発者の Secrets User（vault 全体）を `az role assignment delete` で 2 件消した。開発者は Secrets Officer が読める。**消したのは利用者に確かめる前だったので、あとで確かめ、消したままにすると決めた（2026-12-13）** |
| テスト | `pytest` 全件通過（M6 の 515 件から増えた分は、`test_github_target.py`、`test_github_app.py`、`test_demo_project.py`）。ruff の check と format も通る |
| checkout-demo の朝の brief | 実際の `config/` と `schedules.yaml` を読み、タイマーの予約から worker の `_handle` まで通すテスト（`test_checkout_demo_brief_runs_tools_with_the_repo_config_and_never_reaches_live`）。`memory_read`、`list_threads`、`post_message` が動き、`github_comment` が承認待ちになり、承認の前は sim にも live にも書かない |
| sim が live に届かない | `RoutingGitHubWriter` に、呼ばれたら記録する live を渡し、sim の repo の書き込みでは 0 回、live の repo では live だけ、設定のない live では例外、担当にない repo では例外（どちらにも書かない） |
| 許可していないログイン | live の担当者の設定と、本文の @メンションは、許可していないログインがあるとカードを作らずモデルにエラーを返す。直前が単語の文字のときだけ（メールアドレス）メンションに数えない |
| 公開リポジトリの外の人 | seed のルールを実際のイベントに通した。`author_association` が NONE、CONTRIBUTOR、FIRST_TIMER、FIRST_TIME_CONTRIBUTOR、MANNEQUIN、知らない値、小文字、空、項目なしの 9 通りで、Issue は record、コメントは ignore になる。wake と triage のルールは、作者の許可を条件に持つことを、ルールの構造から検査する（例外は、作者を持たない 2 つ） |
| GitHub App の script | manifest の権限が設計どおり（読み取り用はすべて read、書き込み用は issues と pull_requests の write だけで webhook なし）。秘密の値が、Key Vault への書き込み以外のどこにも出ない（標準出力、識別子のファイル）。`code` の受け口は state が違えば受けない。変換の失敗は応答の本文を出さない。`manifest` は `.github-app/` に HTML を書くところまで実行した（GitHub には送っていない） |
| デモ用リポジトリ | `nomhiro/proactive-agent-demo`（公開）を `scripts/create_demo_repo.py` で作った。コミットの作者と committer は GitHub の noreply アドレス。`main` への push の CI（Actions）は成功した |
| デプロイ | worker と triage を `azd deploy` した（ingest、dispatcher、chat は変えていない）。新しい worker で `verify_m5.py` の request と approve を通した（承認待ち 1 件、承認で `RoutingGitHubWriter` から模擬の GitHub に call_id の 1 件、call は approved、エージェントが同じスレッドに結果を書いた）。新しい triage は、Ingest 経由で送った verify-m6 の `pull_request.opened` を `record-pr-opened` で record と判断した（Ingest の応答は 26.0 秒のコールドスタート）。checkout-demo のイベントは送っていない。`checkout-demo/sched-morning-brief` は、デプロイの前後で active、`armed_due=2026-12-14 00:00:00+00:00`、seq=13 のまま。最後に 5 つのアプリの replica が 0 に戻った（約 7 分） |

### 20.5 `demo` を有効にする手順（A2。実施済み）

App を作ってインストールしたあとに、次を順に行う。A2 で行った結果は 20.8 と 20.10。

1. `config/assignments.yaml` に項目を足す（`github: live` と `allowed_logins`）。`load_config` が読み込みで検査する。
2. `uv run python scripts/seed_memory.py`（charter と index を Blob に置く。既にあるファイルは上書きしない）。
3. `uv run python scripts/rules.py seed --project demo`、続けて有効にする（19.3）。seed の元は `demo/rules/demo.yaml`。
4. `uv run python scripts/members.py add --project demo --me --role leader` で、リーダーのメンバーを登録する（Entra のオブジェクト ID は、script が `az login` の本人から引く。リポジトリには入れない）。
5. `config/schedules.yaml` に、`demo` の朝の brief を足す（タイムゾーンは Asia/Tokyo）。`uv run python scripts/timers_sync.py sync`。
6. worker、triage、chat、console を再デプロイする。worker の `RoutingGitHubWriter` に live の書き込みを渡し、`GitHubScope.live_ready` を立てる。
7. 20.6 の確かめ方を行う。

### 20.6 まだ確かめていないこと、扱っていないこと

- **GitHub の manifest のキーの名前（未確認）。** `default_permissions` に、REST の installation token の `permissions` の名前（`vulnerability_alerts` など）を使った。manifest の説明のページには、権限の名前の一覧がない。GitHub の作成の画面に出る権限の一覧で、主担当が目で確かめる。違っていれば `PERMISSIONS`（`github_app.py`）を直す。
- **`redirect_url` に `http://localhost:<port>/...` を使ってよいか（未確認）。** ページには書いていない。動かなければ 20.3 の 4 の手順（URL の `code` を読む）に落とす。
- **`hook_attributes` を省いた manifest（未確認）。** 書き込み用の App は webhook を持たないので省いた。ページは必須とも省略可とも明記していない。
- **PR の作者は自分をレビュアーにできない（ドキュメントに記述なし）。** ドキュメントにない。GitHub の issue では「Review cannot be requested from pull request author」の 422 が報告されている。デモのアカウントが 1 つなので、「止まったレビュー」と「レビュアーの付け替え」は 1 アカウントでは起こせない。単位 B で場面を言い換える（App で PR を作り、ユーザーをレビュアーにする）。**B1 で、422 になること（`Review cannot be requested from pull request author.`）と、App で作った PR で持ち主を頼めることを確かめた（20.16 の a と b）。** 場面の言い換えは 20.15。
- **個人のリポジトリで担当者にできる人（記述なし）。** ドキュメントには「`GET /repos/{owner}/{repo}/assignees` が割り当てられる人の一覧」と「push の権限がない人は無視される」とあるが、個人のリポジトリ向けの記述はない。担当者は `allowed_logins`（持ち主だけ）に絞るので、A1 の範囲では影響しない。A2 で確かめた。持ち主（`nomhiro`）を担当者にできた（20.10）。
- **担当者の追加をやり直しても結果が同じか。** 「すでに割り当てられている人は置き換えられない」とあるが、エラーにならないとは書いていない。A2 で確かめた。すでにいる持ち主を、承認の再実行で 5 回付け直しても、エラーにならず、担当者は 1 人のままだった（20.10）。
- **`author_association` の payload 上の位置。** REST の説明のページには、フィールドと値（OWNER、MEMBER、COLLABORATOR、CONTRIBUTOR、FIRST_TIMER、FIRST_TIME_CONTRIBUTOR、MANNEQUIN、NONE）がある。webhook の説明のページに、ネストした位置の記述はない。`issue.author_association`、`comment.author_association`、`pull_request.author_association`、`review.author_association` は、octokit/webhooks のサンプルの payload から読んだ（docs.github.com ではない）。A2 で確かめたのは `issue.author_association` だけ（持ち主が作った Issue でルールが当たった）。コメント、PR、レビューの位置は確かめていない（20.11）。
- **webhook の secret が全インストールで同じか、`metadata` の read が自動で付くか。** ドキュメントに明記がない。App は 1 つのリポジトリにだけインストールするので影響しない。
- **Dependabot の警告の REST が、個人のリポジトリの GitHub App で使えるか。** 読み取りのツールは A2 でも作っていない（20.11）。単位 B で「Dependabot の critical」の場面を、実際の警告で起こせるかを決める。
- **hosted agent の ID から Key Vault を読む経路。** 確かめていない（20.2）。
- **at-least-once の窓の扱い（12.4）。** GitHub の書き込みに冪等キーがないことは、コメントの作成のページで確かめた（`body` だけ）。`call_id` の印とボットの作者の確認は A2 で作り、確かめた（20.10）。
- **読み取りのツール、本物の書き込み、webhook の受信。** A2 で作り、確かめた（20.8 から 20.10）。
- **`checkout-demo` の実機の brief。** 2026-12-14 00:00Z に初めて新しい worker で動く。A2 のあとも、予約は変わっていない（20.10）。テストは通ったが、Azure ではその時刻まで見られない。デプロイのあとに worker を起動して確かめた範囲は、20.4 の「デプロイ」。

### 20.7 出典

| 確かめたこと | 出典 | 済 / 抜粋 |
|---|---|---|
| Key Vault は、アプリごと、環境ごとに vault を分けて、vault のスコープでロールを付けることを勧める。secret 単位の割り当ては、ユーザーごとの鍵や、アプリ間で共有する secret のような限られた場合だけ | [Azure RBAC for Key Vault。個別の割り当てのベストプラクティス](https://learn.microsoft.com/azure/key-vault/general/rbac-guide#best-practices-for-individual-keys-secrets-and-certificates-role-assignments) | 済。これが vault を分けた理由。secret 単位は、scope が secret の ID なので、secret が先に要る（Bicep のデプロイが secret を作らないので、順番が合わない。推測） |
| 別の仕組みとして ABAC の条件（secret 名の接頭辞）がある。いまはプレビュー | [Key Vault の ABAC の条件（プレビュー）](https://learn.microsoft.com/azure/key-vault/general/rbac-abac) | 済。プレビューなので使わなかった |
| 追加の Key Vault に費用はかからない。secret を隔離する方法の 1 つが、複数の vault | [アプリケーションの secret の保護](https://learn.microsoft.com/power-platform/well-architected/security/application-secrets#key-design-strategies) | 済 |
| 追加の vault のスコープでロールを付ける考え方（マルチテナントの隔離） | [Key Vault in a multitenant solution](https://learn.microsoft.com/azure/architecture/guide/multitenant/service/key-vault#isolation-models) | 済 |
| manifest のフォームの送り先（個人は `https://github.com/settings/apps/new`）、フォームの項目 `manifest`、`state`、manifest のキー（`name`、`url`、`hook_attributes`、`redirect_url`、`public`、`default_events`、`default_permissions` ほか）、`hook_attributes` に secret のキーがないこと、`code` を `redirect_url` の query で返すこと、3 つの手順を 1 時間以内に行うこと | [Registering a GitHub App from a manifest](https://docs.github.com/en/apps/sharing-github-apps/registering-a-github-app-from-a-manifest) | 済（20.6 の未確認を除く） |
| `POST /app-manifests/{code}/conversions` は認証なし。応答に `id`、`slug`、`client_id`、`client_secret`、`webhook_secret`、`pem`。webhook の secret は GitHub が作る | [Create a GitHub App from a manifest](https://docs.github.com/en/rest/apps/apps#create-a-github-app-from-a-manifest) | 済。認証が要らないことは、例に Authorization がないことから読んだ |
| 権限のキー名（`metadata`、`contents`、`pull_requests`、`issues`、`actions`、`checks`、`vulnerability_alerts` ほか）と値（read、write） | [REST: Apps（installation token の `permissions`）](https://docs.github.com/en/rest/apps/apps) | 済。manifest が同じ名前を受けるかは未確認（20.6） |
| webhook のイベントと必要な権限。`push` は Contents、`issues` と `issue_comment` は Issues、`pull_request` と `pull_request_review` は Pull requests、`workflow_run` は Actions、`dependabot_alert` は Dependabot alerts の read | [Webhook events and payloads](https://docs.github.com/en/webhooks/webhook-events-and-payloads) | 済 |
| App の JWT。RS256、`exp` は 10 分以内、`iss` は client ID か App ID | [JWT for a GitHub App](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-a-json-web-token-jwt-for-a-github-app) | 済 |
| installation token（`POST /app/installations/{id}/access_tokens`。JWT で呼ぶ。有効 1 時間。`permissions` と `repositories` で絞れ、App の権限を超えられない） | [Authenticating as a GitHub App installation](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/authenticating-as-a-github-app-installation)、[REST: Apps](https://docs.github.com/en/rest/apps/apps) | 済 |
| `GET /app/installations`、`GET /installation/repositories` | [REST: Apps](https://docs.github.com/en/rest/apps/apps)、[REST: Installations](https://docs.github.com/en/rest/apps/installations) | 済 |
| API のバージョン。`2022-11-28` は 2028-03-10 まで使える。ヘッダーを省くと `2022-11-28` | [API versions](https://docs.github.com/en/rest/about-the-rest-api/api-versions) | 済 |
| Issue、コメント、PR、レビューの `author_association` の値 | [REST: Issues](https://docs.github.com/en/rest/issues/issues)、[Comments](https://docs.github.com/en/rest/issues/comments)、[Pull requests](https://docs.github.com/en/rest/pulls/pulls)、[Reviews](https://docs.github.com/en/rest/pulls/reviews) | 済。payload 上の位置は docs.github.com にない（20.6） |
| コメントの作成に冪等キーはない（`body` だけ）。担当者の追加は、すでにいる人を置き換えず、権限のない人は黙って無視される。1 回に 10 人まで | [REST: Issue comments](https://docs.github.com/en/rest/issues/comments)、[REST: Assignees](https://docs.github.com/en/rest/issues/assignees) | 済。冪等キーがないことは、ページに記述がないことから読んだ |
| レビュアーの依頼は、リポジトリの書き込み権限が要る。コラボレーターでない人は 422 | [REST: Review requests](https://docs.github.com/en/rest/pulls/review-requests)、[Requesting a pull request review](https://docs.github.com/en/pull-requests/collaborating-with-pull-requests/proposing-changes-to-your-work-with-pull-requests/requesting-a-pull-request-review) | 済。PR の作者が自分を頼めないことは、ドキュメントにない（20.6） |
| App の権限ごとの REST。コメントと担当者の追加は、Issues か Pull requests の write。レビュアーの依頼は Pull requests の write。Dependabot の警告の一覧は Dependabot alerts の read | [Permissions required for GitHub Apps](https://docs.github.com/en/rest/authentication/permissions-required-for-github-apps)、[REST: Dependabot alerts](https://docs.github.com/en/rest/dependabot/alerts) | 済 |
| webhook の署名は `X-Hub-Signature-256`（`sha256=` + HMAC-SHA256 の hex）。payload の上限は 25 MB | [Validating webhook deliveries](https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries) | 済（15.7 と同じ） |
| 非公開（`public: false`）の App は、App を持つアカウントだけがインストールできる | [Making a GitHub App public or private](https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/making-a-github-app-public-or-private) | 済 |
| 追加した vault のロールの一覧、各 ID の全ロール | Learn に記述なし。20.4 の実測だけ | 実測 |

### 20.8 A2 で作ったもの

| 場所 | 役割 |
|---|---|
| `src/proactive_agent/github_client.py` | GitHub App の認証。App の JWT（RS256）で `GET /repos/{repo}/installation` を引き、1 つのリポジトリに絞った installation token を作って、期限の 5 分前まで覚える。401 のときは token を作り直して 1 回だけやり直す。全ページ取得（上限 30 ページ。超えたら失敗）。ジョブのログは 302 の転送先（1 分だけ有効）を、Authorization なしで取りに行く。URL はログに出さない |
| `src/proactive_agent/github_read.py` | 読み取り（`GitHubReader`）。PR とレビューの依頼、Issue とコメント、workflow run とジョブと失敗したジョブのログの末尾、最近のコミット（`path` を付けるとファイルの履歴）、1 つのコミット。出力は `{"untrusted_external_data": true, "notice": ..., "data": ...}` の封筒に入れ、14000 文字で切る。本文は 1500 文字、コメントは 800 文字で切り、直近 15 件だけ。隠しの印は取り除く |
| `src/proactive_agent/github_live.py` | 本物の書き込み（`LiveGitHubWriter`）。コメントは、実行の前に既存のコメントを全件探し、`<!-- proactive-agent:call_id=<id> -->` の印があり、かつ作者が書き込み用 App のボット（`<slug>[bot]`）のものがあれば、作らずにその結果を返す。なければ本文の後ろに印を付けて作る。担当者は追加（set-add）で、GitHub が無視したログインがあれば結果に書く。404、410、422 は「失敗した」という結果の文にして、承認の再配信にはしない。ほかの失敗は例外にして再配信に任せる |
| `src/proactive_agent/tools.py`、`tool_schemas.py` | 読み取りのツール 8 つ（下の表）。入口は A1 の `_live_github_repo`（sim と、担当にない repo は断る）。引数は GitHub に渡す前に検査する |
| `src/proactive_agent/worker.py` | `build_live_github`。`AZURE_APPS_KEY_VAULT_ENDPOINT` と App の ID が揃うときだけ、2 つの鍵を `kva-` から必要になったときに読む。揃わないと live は使えない（`live_ready` が立たない）。試験用の `WORKER_FAULTS=crash_after_github_comment`（コメントを作った直後、commit の前に `os._exit(137)`。既定は無効） |
| `src/proactive_agent/run.py` | 往復を応答の鎖にした（20.9 の 1）。`server_error` の failed のターンは、待って送り直す（20.19） |
| `src/proactive_agent/gateway.py` | workflow_run の要約に `run_id` と `head_sha` を足した（20.9 の 2） |
| `config/assignments.yaml`、`config/schedules.yaml` | `a-demo-github`（`github: live`、`nomhiro/proactive-agent-demo`、`allowed_logins: [nomhiro]`）。`demo` の朝の brief（平日 9:00、Asia/Tokyo） |
| `scripts/github_app.py` | `deliveries`（GitHub が送った webhook の配信の一覧。ID、event、HTTP の結果）と `redeliver`（再送） |
| `scripts/verify_demo.py` | A2 の確認の補助（Triage の判断、run、承認待ち、スレッド、依頼と承認の送信、ログ）。承認する人の ID は表示しない |

読み取りのツール。どれも読むだけで、結果は外から来たデータとして扱う（ツールの説明に書いた）。

| ツール | 内容 |
|---|---|
| `github_list_pulls` / `github_get_pull` | PR の一覧。1 件は、レビュー、レビューの依頼（いつ依頼したか）、変更したファイル |
| `github_list_issues` / `github_get_issue` | Issue の一覧（PR は除く）。1 件は、本文、ラベル、担当者、直近のコメント |
| `github_list_workflow_runs` / `github_get_workflow_run` | run の一覧。1 件は、ジョブ、失敗したステップ、失敗したジョブ（最初の 3 つ）のログの末尾（既定 60 行、最大 200 行）、head のコミット、そのブランチで最後に成功したコミット |
| `github_recent_commits` / `github_get_commit` | 最近のコミット（`path` でファイルの履歴）、1 つのコミットの差分（4000 文字まで） |

Dependabot の警告の読み取りは作っていない（20.11）。

### 20.9 A2 の実機で見つけて直した不具合

実機で動かすまで、テストでは見つからなかったものが 3 つある。どれも直して、直したあとの実機で確かめた。

1. **承認のあとの再開が、2 ターン目以降の応答からだと毎回失敗した。** 読み取りのツールを挟んで承認待ちになった run（往復 5 回）は、承認後に `previous_response_id` で分岐して再開するが、Foundry が `server_error` の `failed` を返した。承認の再実行は配信の上限（8 回）まで続いた。最初の応答が承認待ちの run は動くので、M5（18.4）では見つからなかった。原因は、往復を conversation で進めていたこと。試作で、conversation で進めた深さ 4 のターンから分岐すると失敗し（`server_error`）、往復も `previous_response_id` の鎖にすると成功することを確かめた。同じ応答を後から取得すると 403（`session_not_accessible`）になるので、再開できない応答は取り戻せない。失敗の中身は、モデルの 400（`No tool call found for function call output with call_id ...`）で、ホストが `server_error` に伏せていた（20.19 で、hosted agent のログと Azure Monitor の `ModelRequests` の 400 で確かめた）。往復を鎖にした（`run.py` の `_chain_to`）。**直す前に作った承認待ち（`susp-f86ad992fa47ea70`）は再開できないまま残り、期限は 12-15。** 18.4 の「conversation に渡すのは最初のターンだけ」が新しい決まりである。
2. **CI 失敗の wake のイベントの要約に、run の ID がなかった。** エージェントは run の ID を知らずに読み取りを呼んだ。要約に `run_id` と `head_sha` を足した。
3. **run の ID（11 桁）が、Issue 番号の上限（10 億）で弾かれた。** 2 の直後も同じ失敗が続いて分かった。`run_id` だけ、別の上限（2 の 53 乗）にした。

3 つとも回帰テストを足した。最初の応答が承認待ちのテストだけでは 1 を見逃すので、鎖のテストは往復を挟む形にした。

### 20.10 A2 で確かめたこと

2026-12-12（UTC）の 20:06 から 20:55 に、Japan East の `rg-proagent-m0` と `nomhiro/proactive-agent-demo` で実測した。時刻は UTC。承認する人は、サインインしている開発者本人（`demo` のリーダー。ID はここに書かない）。証拠は、実行した場所の `m7-evidence`（`a2-` から始まる名前）に保存した。このリポジトリには入れていない。

| # | 確かめたこと | 結果 |
|---|---|---|
| 1 | webhook の署名 | GitHub の配信の一覧（`scripts/github_app.py deliveries`）で、28 件。202 が 25、422 が 1（`installation.created`。未登録の種類で、署名の確認のあと）、500 が 2。500 の 1 件目は作成直後の `ping`、2 件目は私が `unassigned` を起こした 20:29 の配信で、どちらも Ingest のコールドスタートで GitHub の 10 秒を超えたと見ている（`ping` は応答の本文に deadline の語があった。`unassigned` は推定。利用者の決定済みの制約。`GET /healthz` で温めてから試した）。2 件目は GitHub から見て失敗でも、Triage は判断を記録していた。再送が要るなら `redeliver` を使う。`github-webhook-secret` は GitHub が作った値（19:45:30 に更新）で、署名の検証が通った |
| 2 | push の判断 | 20:10:41 にブランチ `a2-probe-1` へ空のコミットを push。20:10:50 の配信は 202。Triage は `ignore-push` で捨てた。ブランチは最後に削除した |
| 3 | P0 の Issue で起きる | 20:11:10 に、担当者なしの `P0` の Issue #1 を持ち主として作成。`issues.opened`（`issue-p0-opened` で wake）、`issues.labeled`（`issue-p0-labeled` で wake）、`issues.status_changed`（モデルが wake 0.40、しきい値 0.6 に届かず record）。2 件の wake は 1 つの run（`f86ad992fa47ea70`）にまとまり、20:11:21 から 20:12:02 の 41 秒、往復 5 回。`github_get_issue`、`github_recent_commits`、`list_threads`、`post_message`、`github_set_assignees`（承認待ち）の順。スレッドに状況の投稿と、担当者の承認カード。**この run の承認待ちは、20.9 の 1 で再開できなかった** |
| 4 | 直した後の承認（担当者とコメント） | 別のスレッドで、担当者とコメントの 2 枚のカードを出させた。run `0b1de53aec121b0e` は往復 3 回で、2 つの呼び出しが承認待ち。2 枚を承認（20:29:24 と 20:29:30）。20:29:55 に受領証。Issue の担当者は `nomhiro` の 1 人、コメントは 1 件（作者は `proagent-write-nomhiro[bot]`、種類は Bot、本文の末尾に `call_id` の印）。再開した run `5f0a0e8ceb4cc831` は往復 1 回で、同じスレッドに結果を書いた |
| 5 | もう一度承認 | 同じ event を別の MessageId で再送（`--resend`）。受理されたが、実行のログはなく、コメントは 1 件のまま、担当者も変わらない |
| 6 | 担当者の追加のやり直し | 直す前の承認（20.9 の 1）は、担当者の設定を再配信のたびに実行した（20:13:30 から 20:15:32 の 5 回）。どれもエラーにならず、担当者は `nomhiro` の 1 人のまま |
| 7 | コメントを作った直後に落とす | worker に `WORKER_FAULTS=crash_after_github_comment` を付けた（新しい revision）。コメントのカードを承認（20:33:24）。システムのログに、worker が終了コード 137 で終了（20:33:30）、再起動（20:33:40）。再配信を 20:33:46 に受け、「コメントは作成済み（印あり）。作らずに結果にする」と記録して、再開した。**その `call_id` の印を持つコメントは 1 件**（Issue のコメントは全部で 3 件、`call_id` は 3 つとも別）。終わったら環境変数を外し、worker の revision を作り直した。1 回目の試し（20:31:59）は、revision の切り替えの最中で、落ちたかどうかのログがないので数えていない |
| 8 | ボット自身の書き込み | 20:13 から 20:33 の、ボットの `issues.assigned` 2 件、`issues.status_changed` 1 件、`issue_comment.created` 3 件は、すべて `ignore-bot-sender-type` で ignore。run は起きなかった。私が `gh` で担当者を外した `unassigned`（持ち主による）は record |
| 9 | `author_association` の位置 | 持ち主が作った Issue で `issue-p0-opened`（`issue.author_association` が OWNER）が当たった。ボットのコメントの `author_association` は NONE |
| 10 | 読み取り（依頼） | 20:07:43 に、チャットで open の PR と Issue の件数と CI の状態を尋ねた。run `a402db25bfbd0042` は往復 2 回、`github_list_pulls`、`github_list_issues`、`github_list_workflow_runs`、`post_message` の順で、「PR 0 件、Issue 0 件、main の CI は成功」と答えた |
| 11 | CI の失敗（イベント起点） | 20:35:20 に `main` へ、テストが落ちる変更を push（run `49023150576`）。`workflow_run.completed` が `ci-default-branch-failed` で wake。最初の run（`fac16e86686170d8`）は往復 5 回で、20.9 の 2 と 3 の不具合により読めなかった。直したあと、同じ run を `gh run rerun` で再実行して 20:46:46 に wake。run `bdc91b3e2d8c0945` は 20:47:15 から 20:47:49 の 34 秒、**往復 2 回**（`github_get_workflow_run` で読み取り 1 回、あとは `list_threads` と follow-up の整理）。ログを読んで原因を特定したが、charter の「連絡してよい時間は平日の 9 時から 19 時」（日本時間の日曜 5 時台）に従い、投稿せず follow-up を設定した |
| 12 | CI の失敗（診断の投稿） | チャットで「失敗したジョブのログを読んで報告して」と依頼。run `005060cdeeb17643` は 20:48:48 から 20:49:32、**往復 3 回**（`github_list_workflow_runs`、`github_get_workflow_run`、`post_message`）。スレッドに「`test_discount_rounds_down` が失敗。`apply_discount(999, 10)` は 900 を期待し、実際は 899。ほか 7 件は成功。原因はコミット `241359c`（nomhiro）」と書いた。ログの中身と合っている |
| 13 | 往復の上限 | `DEFAULT_MAX_ROUND_TRIPS = 8` は変えない。CI の調査は、イベント起点で 2 回、依頼起点で 3 回、不具合で何度も呼び直した最悪の run でも 5 回だった。8 に近づく場面はなかった |
| 14 | 片付け | `main` を revert して緑に戻した（revert 後の CI は成功、Triage は ignore）。Issue #1 は **close した（not planned）。担当者は `nomhiro` のまま、コメント 3 件は残した**（証拠として）。ラベル `P0` は残した（単位 B で使う）。ブランチ `a2-probe-1` は削除した。`demo` の follow-up は、試験でできた 2 つとも取り消し済み。worker の `WORKER_FAULTS` は外した。開発者は `demo` のリーダーのまま（単位 B のために残す）。`checkout-demo/sched-morning-brief` は A2 の前後で同じ（armed_due 2026-12-14 00:00Z、token と seq 13 が同じ）。`demo/sched-morning-brief` は同じ時刻に armed |
| 15 | テスト | `pytest` 708 件が通る。ruff の check と format も通る。コメントの印の探索を消すとコメントの 6 件が落ち、作者がボットである条件を消すと「他人の印では止まらない」のテストが落ちることを確かめた |

`demo` を有効にしたデータ操作。開発者を `demo` のリーダーに登録した（メンバー 1 人）。charter と index を Blob に置いた。ルールを seed（15 件、版 `abcfb09d5a22`）して有効にした。`timers_sync` で `demo/sched-morning-brief` を作った。ホスト型エージェントは版 5、版 6 を作った（指示の更新）。worker、chat、triage をデプロイした（triage は 2 回）。ingest と dispatcher は変えていない。

### 20.11 A2 で確かめていないこと

- **読み取り用の token で書き込むと 403 になること。** A1 で、書き込みの権限つきの token を求めると断られることは確かめた（`--probe-write`）。A2 では、読み取りの token で実際に書き込みを試していない。
- **PR の作者が自分をレビュアーにできないこと（422）。** A2 では試していない。B1 で確かめた（20.16 の b）。
- **コメント、PR、レビューの `author_association` の位置。** 確かめたのは `issue.author_association` だけ。
- **コメントの作成の再実行が、2 ページ以上のコメントでも印を見つけること。** 全ページの取得は、テストで確かめた（フェイクの GitHub）。実機は 1 ページだけ。
- **token の期限切れと 401 のやり直し。** 実機では起きなかった。テストだけ。
- **Dependabot の警告の読み取り。** 作っていない。B1 で、警告のイベントの要約に依存と修正版を入れた（20.14）。場面は 20.15。
- **Ingest のコールドスタートで GitHub の 10 秒を超える問題。** 直していない（利用者の決定）。`redeliver` で再送できる。テストの前に `/healthz` で温めた。
- **直す前に作った承認待ち `susp-f86ad992fa47ea70`。** 再開できないまま残る。配信の上限を超えると dead-letter になる。期限は 12-15。
- **ホスト型エージェントの ID から Key Vault を読む経路。** 確かめていない（20.2 のまま）。
- **2026-12-14 00:00Z の `checkout-demo` と `demo` の brief。** その時刻まで見られない。
- **charter の「連絡してよい時間」で、イベント起点の診断が投稿されない場面。** 休日の CI 失敗は、投稿せず follow-up にする。意図どおりだが、単位 B の場面では、平日の昼に起こすこと。

### 20.12 A2 の出典

| 確かめたこと | 出典 | 済 / 抜粋 |
|---|---|---|
| ジョブのログの取得は 302 を返し、転送先の URL は 1 分だけ有効。リポジトリの read 権限で足りる | [REST: Workflow jobs](https://docs.github.com/en/rest/actions/workflow-jobs) | 済（2026-12-12 に読んだ）。実機でも、ログの中身を取れた |
| ジョブの一覧は `GET /repos/{owner}/{repo}/actions/runs/{run_id}/jobs` | [REST: Workflow jobs](https://docs.github.com/en/rest/actions/workflow-jobs) | 済 |
| run の一覧は `branch` と `status`（実行の状態か結論）で絞れる。1 件は `GET .../actions/runs/{run_id}`。read 権限で足りる | [REST: Workflow runs](https://docs.github.com/en/rest/actions/workflow-runs) | 済 |
| 担当者の追加、コメントの作成、installation token、webhook の署名 | 20.7 の表 | 20.7 のとおり |
| Issue、PR、コミット、レビューの読み取りの各エンドポイントの形 | [REST: Issues](https://docs.github.com/en/rest/issues/issues)、[Pull requests](https://docs.github.com/en/rest/pulls/pulls)、[Commits](https://docs.github.com/en/rest/commits/commits) | 実機で動いたことだけ確かめた。ページの再読は A2 ではしていない |
| 応答の鎖（`previous_response_id`）が、深いターンからの分岐でも動くこと。conversation で進めた深いターンからの分岐は `server_error` | Learn に記述なし。20.9 の 1 の実測だけ | 実測 |
| コンテナーの異常終了（137）、再起動、revision の切り替え | `az containerapp logs show --type system` の出力 | 実測 |

### 20.13 単位 B の計画（B1 と B2）

単位 B は、12.1 の 6 つの場面がデモ用リポジトリ `nomhiro/proactive-agent-demo`（プロジェクト `demo`）で動くことを確かめる。2 つに割った。

- **B1（この節から 20.18）。場面を起こす道具を作り、朝の brief の材料を置く。** `scripts/demo_scenarios.py`、Dependabot の警告の要約、GitHub の事実の確認、seed。場面の実行はしない。
- **B2。場面を動かす。** 2026-12-14（月）の 00:12Z（日本時間 9:12）から 10:00Z（19:00）まで。charter の「連絡してよい時間」（平日の 9 時から 19 時）の中でないと、エージェントは投稿せず follow-up にする（20.11）。B2 の順は 20.15 の表のとおり。

朝の brief は、月曜 00:00Z（日本時間 9:00）に `checkout-demo` と `demo` の両方が自動で動く。B1 はこの 2 つの予約を変えない（20.16）。charter の連絡してよい時間と brief のスケジュールは B1 では変えていない。

### 20.14 B1 で作ったもの

| 場所 | 役割 |
|---|---|
| `src/proactive_agent/gateway.py` | `summarize` が Dependabot の警告の助言の ID（GHSA、CVE）、パッケージ名、エコシステム、manifest のパス、影響を受ける範囲、修正版を要約に入れる。修正版が `null` のときは `first_patched: none (no fixed version has been released yet)` と書く。項目そのものがないときは何も書かない（「修正版がない」と言い切らないため）。パスは、REST の Dependabot alert のスキーマ（`alert.dependency.package.name`、`alert.dependency.package.ecosystem`、`alert.dependency.manifest_path`、`alert.security_advisory.ghsa_id`、`alert.security_advisory.cve_id`、`alert.security_vulnerability.vulnerable_version_range`、`alert.security_vulnerability.first_patched_version.identifier`）による。**webhook の説明は、`alert` を「A Dependabot alert」とだけ書いていて、中の項目は書いていない（20.18）。実際の配信での形は未確認（20.17）** |
| `scripts/demo_scenarios.py` | 場面を起こす道具。下の表 |
| `tests/test_demo_scenarios.py`、`tests/test_gateway.py` | 上の 2 つのテスト。seed と ci-fail の変更は、デモ用リポジトリ（`demo/github-repo`）のテストを実際に動かして、通る・落ちることを確かめる |

`summarize` を呼ぶのは `triage.py` だけで（イベントの要約をモデルへの質問と、wake の `InboxEvent` に入れる）、Container App は `triage` の 1 つ。同じイメージの worker、ingest、dispatcher、chat は、この関数を呼ばない。デプロイが要るのは `triage` だけで、B1 では**まだデプロイしていない**（20.17）。

`scripts/demo_scenarios.py` のサブコマンド。持ち主の操作は `gh`（開発者本人）で、ボットの操作は書き込み用 App の installation token で行う。鍵は Key Vault（`kva-`）から開発者自身の ID で読み、メモリだけに置く。token は `GitHubClient` の中に閉じていて、表示も保存もしない。操作できるのは `nomhiro/proactive-agent-demo` だけ（repo は定数で、引数にない）。`gh` のログインが `nomhiro` でなければ止まる（`gh` には別のアカウントも入っている）。コミットの作者は `<id>+nomhiro@users.noreply.github.com`。

| サブコマンド | 内容 |
|---|---|
| `seed-brief` | 朝の brief の材料。マージ済みの PR、ボットが作った PR（持ち主がレビュー待ち）、期限が近いマイルストーンと open の Issue、担当者のいない P0。ブランチ名と題名で探して、あれば作らない（冪等） |
| `ci-fail` | `apply_discount` を `price * (100 - percent) // 100` に変える PR を作ってマージする。`test_discount_rounds_down` が落ち、main の CI が失敗する。main がすでに壊れていれば止まる |
| `ci-revert` | 直近にマージした ci-fail の PR を、`git revert` の PR で戻してマージする |
| `p0` | 担当者のいない P0 の Issue を作る。題名に日時を入れる。同じ題名があれば止まる |
| `dependabot` | 助言 DB で、指定した版（既定は `certifi==2026.9.1`）に当たる critical の助言があるか確かめ（なければ何も変えずに止まる）、脆弱性の警告を有効にし、`requirements.txt` で依存を宣言する PR をマージする。Dependabot の security update は有効にしない（すでに有効なら止まる）。`--remove` で宣言を外す（警告は fixed になる） |
| `ask` | チャットのスレッドにメンバーの依頼を送る。`verify_demo.py` の `ask` を呼ぶ（同じ経路） |
| `status` | open の PR（作者、レビュー待ち、作成からの分）、Issue、マイルストーン、警告、main の最新の CI（`ci.yml`） |
| `probe-reviewers` | 使い捨ての PR で、作者が自分をレビュアーに頼む（20.16 の事実 b）。閉じてブランチを消す |

**デモ用リポジトリへの影響。** `ci-fail` と `ci-revert` の PR の CI は、PR のブランチで動く（`ci-default-branch-failed` は `head_branch` が既定ブランチのときだけ起こすので、PR のブランチの失敗は起こさない）。マージのあと main で動く CI の結果が wake になる。

### 20.15 12.1 の場面を、アカウントが 1 つのリポジトリで起こす方法

アカウントは持ち主の `nomhiro` だけで、他の人はいない。`demo` のメンバーも `nomhiro` 1 人。場面ごとに、起こし方と、確かめられること、確かめられないことを書く。B2 の順は、先に朝の brief（00:00Z に自動）、そのあと 00:12Z から表の順。

| 場面 | 起こし方 | 確かめられること | 確かめられないこと |
|---|---|---|---|
| 朝の brief | `seed-brief`（B1 で実行済み、20.16）。月曜 00:00Z の予約が自動で動く | マージされた PR（#3）、レビュー待ち（#4）、main の CI の状態、期限が近いマイルストーン（v0.2、期限 12-15）と open の Issue（#5）、担当者のいない P0（#6）を、1 本の要約にするか | 「間に合いそうにない」の判断は、期限と open の Issue の数だけで、進み具合の指標はない。前日の動きは 1 つのマージ済み PR だけなので、「前の brief と重ならない」ことは見られない |
| main の CI が落ちた | `ci-fail`。そのあと `ci-revert` | 失敗のイベントで wake、ログを読んで原因（`test_discount_rounds_down`、`apply_discount(999, 10)` が 899）と、落とした変更を挙げ、直前の PR の作者をメンションするか。連絡してよい時間の中で投稿するか（20.11 の最後の項目） | 作者は `nomhiro` だけなので、「複数人から作者を選ぶ」は見られない。**12.3 の「同じワークフローの失敗が 10 分以内に続いたら 1 件にまとめる」は、B2 の実測（再実行で 46 秒後に 2 回目の wake）を見て作った（20.22）。** A2 では、同じ run を再実行すると 2 回目の wake になった（20.10 の 11）。まとめるルールを有効にしたあとは、窓の中の再実行は `record` になる |
| P0 の Issue に担当者がいない | `p0` | wake、Issue と履歴の読み取り、チャットへの報告、担当の案のカード。承認すると本物の担当者が付く（A2 で確かめた） | 「詳しそうなメンバー」は、メンバーが 1 人で、`nomhiro` しか挙がらない。担当者にできるのは `allowed_logins`（`nomhiro` だけ） |
| レビューが止まっている | `seed-brief` が作った PR #4（作者は書き込み用 App のボット、レビュアーは `nomhiro`）。charter のしきい値は 30 分 | 朝の brief が、レビュー待ちが 30 分を超えた PR を挙げ、レビュアー（`nomhiro`）をメンションするか | **レビュアーの付け替えは確かめない。** 付け替えの書き込みのツールがなく（M5 で作ったのは担当者の設定とコメントだけ。12.4）、付け替える相手になるアカウントもない。この場面が見るのは「止まった PR を挙げて、レビュアーをチャットでメンションする」まで。ボットが作った PR のイベントは `ignore-bot-sender-type` で捨てられるので、brief は `github_list_pulls` で見つけるしかない |
| 重大な脆弱性の警告 | `dependabot`（`certifi==2026.9.1`、GHSA-6q48-6c7w-9gw2 / CVE-2026-144304、critical、修正版は 2026.10.18） | 組織の必須ルール `org-dependabot-critical` で wake、影響する依存（パッケージ名、manifest、範囲）と修正版の有無を報告するか | 本物の警告が出なければ確かめられない。**出なかったときは、運用コンソールの雛形（12.6 の 1）で代える。** 代えたときは、ブログにも「本物の警告ではなく雛形」と書く。待つ時間は、PR のマージから 30 分とする（依存グラフの更新にかかる時間はドキュメントにない）。修正版がない場合の見せ方は、`python-jose==3.5.0`（GHSA-3qf3-8w2g-rqmx、critical、修正版なし）で別に起こせるが、B2 で 1 つ目が動いてからにする。組織のルールは action を問わない（`dependabot_alert.*`）ので、critical の警告の `dismissed`、`fixed`、`reopened` も wake になるはず（規則から読んだ。実測していない）。`--remove` のあとにも wake が来うる |
| メンバーからの依頼 | `ask` | 「今週のリリースに入りそうな PR は？」のような問いに、GitHub を読んで答えるか。「この PR の様子を明日も見ておいて」で follow-up を設定するか | 依頼するのは `verify_demo` の確認用のメンバーで、実際のチャットアプリの利用者ではない（チャットアプリの経路は M4 で確かめた） |

### 20.16 B1 で確かめたこと

2026-12-12（UTC）の 21:13 から 21:25 に、`rg-proagent-m0` と `nomhiro/proactive-agent-demo` で実測した。時刻は UTC。証拠は、実行した場所の `m7-evidence`（`b1-` から始まる名前）に保存した。このリポジトリには入れていない。

| # | 確かめたこと | 結果 |
|---|---|---|
| a | 書き込み用 App（Issues と Pull requests の write、Contents の write なし）で、持ち主が push したブランチから PR を作り、持ち主をレビュアーに頼めるか | **できた。** PR #4（作者 `proagent-write-nomhiro[bot]`、種類 Bot、`author_association` は NONE）を作り、`requested_reviewers` は `nomhiro`。`pull_request.review_requested` の依頼者もボット。ドキュメントも、`POST /repos/{owner}/{repo}/pulls` と `.../requested_reviewers` は Pull requests の write だけで、Contents は要らないと書いている（20.18） |
| b | PR の作者が自分をレビュアーに頼むと 422 か（20.11 の項目） | **422、`Review cannot be requested from pull request author.`** 使い捨ての PR #2（作者 `nomhiro`）で 1 回試し、PR を閉じてブランチを消した。ドキュメントには、この条件の記述がない |
| c | `github_list_pulls` と `github_get_pull` で、レビュー待ちが 30 分を超えたと分かるか | **分かる。ただし 2 通りで、精度が違う。** `github_list_pulls` は、`created_at` と `requested_reviewers`（誰が待たれているか）を返すが、依頼の時刻は返さない。`github_get_pull` は `review_events`（`review_requested`、時刻、依頼者）と `reviews` を返す。読み取り用 App で PR #4 に実行して、`review_requested` が `2026-12-12T21:19:01Z`、`reviews` が空と返ることを確かめた。**時間線のツールは作らない。** 一覧の `created_at` だけだと、作成の後に依頼した PR の待ち時間を長く見積もる。PR ごとに `github_get_pull` を呼ぶと、brief の往復が PR の数だけ増える（上限 8、`DEFAULT_MAX_ROUND_TRIPS`）。デモは 1 件なので足りる。レビュー待ちの PR が何件もあるプロジェクトでは、足りなくなりうる |
| d | seed | `seed-brief` を実行（21:18:30 から 21:19:07）。マージ済み PR #3（作者とマージした人は `nomhiro`、main の CI は成功）、ボットの PR #4（レビュー待ち、`seed/brief-stale-review`）、マイルストーン #1「v0.2」（期限 2026-12-15）、その中の open の Issue #5（担当 `nomhiro`）、担当者のいない P0 の Issue #6。もう一度実行して何も増えないこと（冪等）を確かめた |
| e | seed で起きた webhook | 配信 30 件のうち 28 件が 202、500 が 2 件（Ingest のコールドスタート、21:18:34 の `push` と 21:18:38 の `workflow_run.in_progress`。どちらも捨てる種類で、この 2 件の欠落は brief に影響しない）。PR #3 の作成とマージは record。PR #4 の作成、レビュー依頼、CI はすべて `ignore-bot-sender-type`（20.15）。Issue #5 の 7 件はモデルが record（確率 0.49 から 0.71。0.49 はしきい値 0.6 に届かず record）。Issue #6 の `status_changed` はモデルが ignore を選んだが確率 0.39 で record。Issue #6 は `issue-p0-opened` と `issue-p0-labeled` の 2 件が wake |
| f | 週末の wake（ノイズ） | 2 件の wake は 1 つの run（`28ae117e2241ac52`）にまとまった。**5 回のうち 4 回（21:19:44、21:20:32、21:21:08、21:21:38 に始めた回）は、エージェントの応答が `server_error`（`An internal server error occurred.`）で失敗し、abandon して再配信に任せた。5 回目（21:22:20 から 21:23:12）で完了した（往復 3 回）。** 原因はモデルのデプロイの TPM の 429 と推定した（20.19）。読んだのは Issue #6 と最近のコミットで、投稿はしなかった（日本時間の日曜 6 時台は連絡してよい時間の外）。最終の文は「連絡可能時間外なので投稿や割り当て依頼は行わず、平日 9 時に再確認する既存のフォローアップを確認した」。2 回目の途中で follow-up `fu-4481bf09bf93`（月曜 00:00Z）を作っていて、3 回目はそれを見つけて作り直さなかった |
| g | 予約が変わっていない | `checkout-demo/sched-morning-brief` は、B1 の前後で `armed_due=2026-12-14 00:00:00+00:00`、token `f5ace2be851d895b`、seq 13 で同じ。`demo/sched-morning-brief` は同じ時刻で、token `ed19e05039b237d5`、seq 88 で同じ。Service Bus の予約の一覧にも、両方の `sched-morning-brief:<token>` が 00:00:00 UTC である。**ただし、週末の wake が `demo` に follow-up `fu-4481bf09bf93`（token `977904d76c19e342`、seq 113）を 00:00Z に足した。** 月曜 00:00Z に、`demo` の brief と、P0 #6 の follow-up が同時に届く |
| h | 脆弱性の警告の有効化 | `PUT /repos/{owner}/{repo}/vulnerability-alerts` が 204（それまでは 404）。`automated-security-fixes` は有効にしていない（有効化の前後で `enabled: false`）。警告は 0 件。有効にしたら、依存グラフの更新の run（`Graph Update: pip in /.`、event は `dynamic`、main）が走った。送信者がボットなので `ignore-bot-sender-type` で捨てられた。`scripts/demo_scenarios.py status` の「main の最新の CI」は、この run を拾わないよう `ci.yml` だけを見る |
| i | テスト | `pytest` 738 件（A2 の 708 件から 30 件増えた）、ruff の check と format が通る。テストを壊して、落ちることを確かめた（コミットの作者の noreply、レビュー依頼の重複、security update の検査） |

`dependabot`、`ci-fail`、`ci-revert`、`p0`、`ask` は、本物のリポジトリでは実行していない。B2 の場面そのもので、起こすと週末の wake と、月曜の場面の材料を使ってしまうため。`ask` と `status` の経路は A2 で確かめた。

### 20.17 B1 で確かめていないこと、決めていないこと

- **`triage` をデプロイしていない。** Dependabot の警告の要約の新しい項目は、デプロイするまで本番に入らない。デプロイの前に、このコミットを持つ場所で `azd deploy triage` を実行する（`azd provision` は要らない）。デプロイしたら、`checkout-demo` と `demo` の `sched-morning-brief` の予約が、`armed_due=2026-12-14 00:00:00+00:00`、token、seq のままであることを確かめる（B1 の前の値は 20.16 の g）。
- **webhook の `dependabot_alert` の本物の payload の形。** REST のスキーマに沿って書いた。`alert.security_advisory.severity`（組織の必須ルールが使っている）も、本物の配信では確かめていない。B2 で警告が出たら、`github_app.py deliveries` で配信を見て、要約に依存と修正版が入ることを確かめる。
- **`requirements.txt` で本物の警告が立つか、立つまでの時間。** 依存グラフの対応する pip のファイルは `requirements.txt` と `pipfile.lock`（ほかに `pipfile`、`setup.py`）で、静的な推移的依存は対象外（20.18）。警告が立つまでの時間の記述はない。`certifi==2026.9.1` に当たる critical の助言は GitHub Advisory DB にある（1 件）が、リポジトリの警告になるかは、実行するまで分からない。
- **週末の run の `server_error`（20.16 の f）。** 調べて直した（20.19）。原因はモデルのデプロイの容量（10）で、2026-12-12 22:33Z に容量を 300 にした。
- **月曜 00:00Z に `demo` で 2 つのイベントが同時に届くこと。** brief と P0 #6 の follow-up を、1 つの run にまとめて処理するか、別々か。見られない。
- **brief が PR #4 を見つけるか。** PR #4 はボットが作ったので、イベントは pending にない。`github_list_pulls` を呼び、`github_get_pull` で依頼の時刻を見るかは、エージェント次第。月曜の結果で分かる。
- **12.3 の「10 分以内に続いたら 1 件にまとめる」。** B2 で作った（20.22）。有効にする手順と、確かめていないことは 20.23。

### 20.18 B1 の出典

| 確かめたこと | 出典 | 済 / 抜粋 |
|---|---|---|
| webhook の `dependabot_alert` の action（`assignees_changed`、`auto_dismissed`、`auto_reopened`、`created`、`dismissed`、`fixed`、`reintroduced`、`reopened`、`withdrawn`）、`alert` は「A Dependabot alert」、購読は Dependabot alerts の read | [Webhook events and payloads（dependabot_alert）](https://docs.github.com/en/webhooks/webhook-events-and-payloads#dependabot_alert) | 済（2026-12-12）。`alert` の中の項目は書いていない。`withdrawn` は完全な警告ではない |
| 警告の項目（`dependency.package.ecosystem`、`dependency.package.name`、`dependency.manifest_path`、`security_advisory.ghsa_id`、`cve_id`、`summary`、`severity`、`vulnerabilities[]`、`security_vulnerability.vulnerable_version_range`、`first_patched_version`（object か null）、`first_patched_version.identifier`、`html_url`） | [REST: Dependabot alerts](https://docs.github.com/en/rest/dependabot/alerts) | 済。応答のスキーマ。webhook の `alert` が同じ形かは未確認（20.17） |
| PR の作成とレビュアーの依頼は、App の Pull requests の write だけ（Contents は要らない） | [Permissions required for GitHub Apps（Pull requests）](https://docs.github.com/en/rest/authentication/permissions-required-for-github-apps) | 済。表の行 `POST /repos/{owner}/{repo}/pulls`、`POST .../pulls/{pull_number}/requested_reviewers` |
| PR の作成は、head のブランチへの書き込み権限が要る（公開リポジトリ）。レビュー依頼は、コラボレーターでない人に 422 | [REST: Pulls](https://docs.github.com/en/rest/pulls/pulls)、[REST: Review requests](https://docs.github.com/en/rest/pulls/review-requests) | 済。PR の作者が自分を頼むと 422 になる条件は、どちらにも記述なし。実測した（20.16 の b） |
| 脆弱性の警告の有効化（`PUT /repos/{owner}/{repo}/vulnerability-alerts`。「dependency alerts and the dependency graph」を有効にする。管理者の権限。204 か 202）、確認（`GET`。204 か 404）、Dependabot security updates は別（`PUT .../automated-security-fixes`） | [REST: Repositories](https://docs.github.com/en/rest/repos/repos) | 済 |
| 依存グラフの pip の対応。推奨は `requirements.txt` と `pipfile.lock`、ほかに `pipfile` と `setup.py`。静的な推移的依存は非対応 | [Dependency graph supported package ecosystems](https://docs.github.com/en/code-security/reference/supply-chain-security/dependency-graph-supported-package-ecosystems) | 済。Dependabot の警告の対応の記述はない。依存グラフが更新される時間の記述もない |
| 助言 DB の一覧は `ecosystem`、`severity`、`affects`（`package@version`）、`type`（既定は reviewed）で絞れる | [REST: Global security advisories](https://docs.github.com/en/rest/security-advisories/global-advisories) | 済。実機で、`certifi@2026.9.1` と `severity=critical` に 1 件（GHSA-6q48-6c7w-9gw2）、`python-jose@3.5.0` に critical が 1 件（GHSA-3qf3-8w2g-rqmx、修正版なし） |
| 依存グラフの更新が、`dynamic` の workflow の run として main に出ること | Learn にも GitHub のドキュメントにも読んでいない。20.16 の h の実測だけ | 実測 |

### 20.19 往復の途中の `server_error`（モデルのデプロイの TPM）

**症状。** 1056538（往復を応答の鎖にした変更）のあと、往復の多い run が途中で `status=failed`、`{'code': 'server_error', 'message': 'An internal server error occurred.'}` を受け、worker が abandon して run を最初からやり直した。最悪は `28ae117e2241ac52`（20.16 の f）で、5 回のうち 4 回が失敗した（21:20:19、21:20:55、21:21:25、21:22:07。読んだツールの数は 6、3、2、4）。

**原因。** モデルのデプロイ `gpt-6-luna` の容量が 10（毎分 1 万トークン、毎分 10 リクエスト）で、往復の多い run の入力トークンがそれを超えた。hosted agent はモデルを stream で呼ぶので、429 は `HTTP 200` の stream の中に来る。Agent Framework は `ChatClientException` にし、ホストは中身を伏せて `server_error` を返す。SDK の再試行（429 の HTTP 応答だけが対象）は効かない。

根拠は次のとおり。日時は 2026-12-12（UTC）。証拠と試作のスクリプト（`probe_designs.py`）は、実行した場所の `m7-evidence`（`srverr-` から始まる名前）に保存した。このリポジトリには入れていない。

| # | 確かめたこと | 結果 |
|---|---|---|
| 1 | 失敗した応答のコンテナーのログ | 試作で同じ `server_error` を出し、その session の logstream（`GET .../agents/{name}/sessions/{id}:logstream`）を読んだ。`POST .../openai/v1/responses "HTTP/1.1 200 OK"` の直後に `Hosted Responses failure (phase=agent execution, ..., error_type=ChatClientException)`、中身は `Model deployment rate limit exceeded. Your requests to gpt-6-luna ... have exceeded token rate limit`。私たちの `agent/main.py` の例外ではない |
| 2 | 1 ターンごとの入力トークン | どのつなぎ方でも同じ。3,954、6,723、9,059、11,396 と、1 往復ごとに約 2,300 増える（偽の出力 5,000 文字の場合）。履歴は毎ターン全部送り直すので（ホストの `history_source="agent_server"`）、1 run の合計はターン数の 2 乗で増える |
| 3 | デプロイの上限 | `az cognitiveservices account deployment list` で `capacity=10`、`rateLimits` は `token` 10,000、`request` 10（どちらも 60 秒） |
| 4 | 本番の負荷 | Azure Monitor の `InputTokens` は、往復の多い run の 1 分で 19,000 から 33,000（20:12 に 27,612、20:37 に 31,646、21:21 に 30,191）。上限の 2 倍から 3 倍 |
| 5 | 本番の失敗（`28ae117e`） | 21:20 から 21:23 の `InputTokens` は 21,588、30,191、19,518、20,846。その session のログは取れなかった（run の終わりに session を止めており、conversation の取得も 404）。**本番の 4 回が 429 だったことは推定。** 同じ形の試作では、失敗はすべて 429 だった |
| 6 | A2 から起きた理由 | A2 で GitHub の読み取りのツール（出力は最大 14,000 文字）を足し、1 run の往復と履歴が大きくなった。鎖にした変更とは関係しない（下の試作） |

**同じ文言の別の原因。** 20.9 の 1 の失敗（conversation で進めた応答から分岐する再開）も `server_error` だが、中身はモデルの 400（`No tool call found for function call output with call_id ...`）で、決まって起きる。Azure Monitor の `ModelRequests` でも、A2 の再開の時刻（20:14 から 20:16、20:25 から 20:28）にだけ 400 が 21 件ある。試作でも 2 回とも同じ 400 だった。

**試作（`probe_designs.py`）。** worker のツールは実行せず、偽の出力を返して hosted agent だけを呼ぶ。指示は 7 段の読み取り（1 段目は 3 つの並列呼び出し）。4 ターン目の応答を覚え、run の session を止めて 70 秒おいてから、そこから分岐して最後まで進める（深いターンからの承認の再開と同じ形）。run の間も 70 秒空け、つなぎ方を 1 つずつ交互に流した。原因は、失敗した応答の ID の行だけから決めた。

| つなぎ方 | N（有効な run） | 本体の失敗 | 本体の失敗の原因 | 深いターンからの分岐 |
|---|---|---|---|---|
| (a) 全ターン conversation（A2 より前） | 2 | 2（5 ターン目） | 429 が 2 | 2 回とも失敗。**モデルの 400**（決まって起きる） |
| (b) 最初だけ conversation、あとは鎖（今の実装） | 1 | 1（5 ターン目） | 429 | 失敗 1。429（失敗の 13 秒後に分岐した、冷ましていない 1 回） |
| (c) conversation なしの鎖 | 1 | 1（5 ターン目） | 429 | 5、6 ターン目は通り、7 ターン目で 429 |
| (c') 鎖に `agent_session_id` を付ける | 1 | 1（5 ターン目） | 429 | 5、6 ターン目は通り、7 ターン目で 429 |

(b) にはほかに 1 回あるが、モデルが 2 ターンで止めたので数えていない。(c) も `agent_session_id` なしで同じ session に留まった（応答の ID が session を指す）ので、(c') は要らない。**本体の失敗は、つなぎ方によらずすべて 429 で、入力トークンの曲線も同じ。分岐で決まって失敗するのは (a) だけ。** よって A2 の鎖は正しく、戻さない。上限に当たらない負荷でつなぎ方を比べる試作（間隔をあけた多数回）は、容量を上げたあとに流す（20.20）。

**直し方。**

1. **容量を上げる（根本）。** `infra/main.bicep` の `modelCapacity` の既定を 10 から 300 にした。根拠は次の計算。1 回の要求は、固定の部分（指示、ツールの定義、charter、index、保留イベント）が約 7,000 トークン、GitHub の読み取りの出力 1 件が最大 14,000 文字（試作の比で約 6,400 トークン）。往復 8 回で毎回最大の出力を 1 件足す最悪の run は、9 回の要求が 7,000 から 58,000 トークンに増え、合計は約 29 万トークン。これは 1 分の上限に 1 つ収まる。実測の重い run（毎分 3 万 3,000）なら、9 つ重なっても収まる。00:00Z には `checkout-demo` と `demo` の brief が重なり、Triage も同じデプロイを呼ぶ。GlobalStandard は使った分だけの課金で、容量そのものに費用はかからない。Japan East の `gpt-6-luna` の GlobalStandard の枠は、2,500 のうち 1,260 を使用中（2026-12-12 に `az cognitiveservices usage list` で確認）なので、290 を足しても収まる。**Azure にはまだ適用していない**（worker と hosted agent 以外の変更なので、利用者の確認を待つ）。適用はこのデプロイだけを変える。
2. **同じターンを送り直す（`run.py` の `_TurnRetry`）。** 429 は、容量を上げても混んだときに起きうる一時的な状態で、Learn も待って送り直すことを勧めている。worker は、応答が `failed` で `code=server_error` のとき、30 秒、60 秒待って同じターンを送り直す。往復の途中と承認の再開は、同じ応答から同じ出力を送る（ツールは実行済みなので、二度は実行しない。失敗した応答は使われない枝になるだけ）。最初のターンは、conversation を作り直して送る。1 つの run で待つ合計は 300 秒まで（worker のロックの更新 900 秒の内側）。尽きたら、これまでどおり abandon して再配信に任せる。ホストは中身を伏せるので、決まって起きる 400 も送り直してしまうが、待つのは最大 90 秒で、結果は変わらない。

**直したあと（容量 10 のまま、2 を worker にデプロイ）。** 22:03 から 22:24 に、`demo` への依頼（`verify_demo ask`、GitHub の読み取りが多い）4 回と、`verify-m5` の依頼と承認を流した。最初の依頼と `verify-m5` の依頼は同時に送った（2 つのプロジェクトの run が重なる）。

| run | 中身 | 往復 | 送り直し | 結果 |
|---|---|---|---|---|
| `7c675dd747149537` | `demo` の依頼 1（GitHub の読み取り 7 回） | 5 | 0 | 承認待ち（担当者の設定。あとで却下） |
| `507930c639131cb1` | `verify-m5` の依頼（依頼 1 と同時） | 4 | 2 | 完了 |
| `4661212fa9fd3eac` | `verify-m5` の依頼（3 つ読んでからコメント） | 4 | 0 | 承認待ち（4 往復目の応答） |
| `ed7a56e1f119b805` | 上の承認の再開（深さ 4 の応答から） | 1 | 0 | 完了。`verify_m5 approve --expect executed` の確認はすべて OK |
| `55e76d2b61063564` | `demo` の依頼 2 | 6 | 3 | 完了 |
| `3c1dbcef0851a640` | `demo` の依頼 3 | 7 | 5（最初のターン 1 を含む） | 承認待ち（あとで却下） |
| `1e1af258b940d03f` | `demo` の依頼 4 | 7 | 4 | 完了 |
| `3c6248de48bad58b` | `7c675dd7` の却下の再開（深さ 5 の応答から） | 1 | 1 | 完了 |
| `dad98eda7fae8383` | `3c1dbcef` の却下の再開（深さ 7 の応答から） | 1 | 2 | 完了 |
| `67648ddcf78ce175` | 後片付け（依頼 4 が作った follow-up を取り消す） | 2 | 0 | 完了 |

**run 10 個で、abandon して run ごとやり直したものは 0。** 失敗した応答は 17 個あり、すべて送り直しで通った。1 run で待った合計は最大 180 秒（`3c1dbcef`）。直す前の本番（1056538 のあと、容量 10）は、run 6 個の 10 回の試行のうち 4 回（40%）が `server_error` で abandon した（`bdc91b3e` の 1 回目は worker の revision の切り替えで止まったもので、数えていない）。重い run の長さは、直す前の 1 分弱から、3 分から 5 分になった。

**容量を上げた（2026-12-12 22:33Z）。** `az cognitiveservices account deployment create` で、`gpt-6-luna` のデプロイだけを容量 300 にした（`rateLimits` は `token` 300,000、`request` 300、どちらも 60 秒）。RAI のポリシー（`Microsoft.DefaultV2`）と版の更新（`OnceNewDefaultVersionAvailable`）は前と同じ。`azd provision` は流していない（preview で Container App などにも差分が出たため。作成と削除は 0）。直後に、`demo` のチャットで読み取りの多い依頼を 1 回送った。run `5e83eb69b7d56805` は 22:34:37 から 22:35:19 の 42 秒、往復 4 回、読み取りのツール 7 回で、1 回目の試行で完了し、答えは GitHub の状態と合っていた（PR #4 のレビュー待ちが約 75 分で 30 分を超えていること、main の CI の成功、担当者のいない P0 の #6、v0.2 の #5）。容量 10 で送り直しを重ねていたときは 3 分から 5 分かかった。

### 20.20 20.19 で確かめていないこと

- **容量を上げたあとの失敗率。** 上げたあとの run は 1 個（失敗 0、42 秒）だけで、率と言える数ではない。月曜の brief と単位 B2、C の run で数える。
- **上限に当たらない負荷での、つなぎ方の比較。** (a) から (c) の本体は、すべて 429 で止まった。429 のほかに鎖に固有の失敗がないかは、容量を上げたあとに多数回で確かめる。
- **本番の `28ae117e` の 4 回が 429 だったこと。** session のログが残っておらず、推定（20.19 の表の 5）。
- **hosted agent のログを Application Insights に送ること。** ホストのログに `appinsights_configured=False`。今回は session の logstream で読めたが、止めた session のログは後から読めない。

### 20.21 20.19 の出典

| 確かめたこと | 出典 | 済 / 抜粋 |
|---|---|---|
| 429 の種類と対処。デプロイの TPM を超えたときは、TPM を増やすか枠を割り振り直す。`retry-after-ms` か指数的な待ちで送り直す。SDK の再試行は既定 2 回 | [Manage Azure OpenAI in Microsoft Foundry Models quota](https://learn.microsoft.com/azure/foundry/openai/how-to/quota) | 済（2026-12-12 に読んだ）。「Types of 429 errors」と「Rate limit best practices」 |
| 容量 1 は毎分 1,000 トークン。RPM は TPM に比例し、比はモデルによる | [Azure OpenAI 429: token and request rate limits explained](https://learn.microsoft.com/microsoft-cloud/dev/dev-proxy/concepts/azure-openai-429-token-rate-limit)、[クォータと制限](https://learn.microsoft.com/azure/foundry/openai/quotas-limits) | 済。`gpt-6-luna` の比（容量 10 で 10 RPM）は `deployment list` の実測 |
| Responses のつなぎ方は `previous_response_id` か `conversation`。`previous_response_id` の鎖は、`agent_session_id` を付けないと新しい sandbox に着きうる | [Manage hosted agent sessions](https://learn.microsoft.com/azure/foundry/agents/how-to/manage-hosted-sessions) | 済。実測では、鎖は `agent_session_id` なしでも同じ session に留まった |
| hosted agent の session のログは `GET .../agents/{name}/sessions/{session_id}:logstream`（SSE）で読める | [Manage hosted agents（ログ）](https://learn.microsoft.com/azure/foundry/agents/how-to/manage-hosted-agent#view-logs-and-monitor)、[Monitor hosted agent logs](https://learn.microsoft.com/azure/foundry/agents/how-to/monitor-hosted-agent-logs) | 済。実測で読めた |
| conversation で進めた応答からの分岐が 400 になること、ホストが例外を `server_error` に伏せること、429 が stream の中に来ること | Learn に記述なし | 実測（試作のログ）。ホストのコードは `agent_framework_foundry_hosting` 1.0.0b261208 の `_PUBLIC_STREAM_FAILURE_MESSAGE` |

### 20.22 B2: 同じワークフローの失敗をまとめる

**測ったこと。** 2026-12-14、`demo`（`nomhiro/proactive-agent-demo`）で、main の CI を落としたあと、同じ run を再実行した。run 49183764437 の失敗の完了は 00:15:38 で、Triage がルール `ci-default-branch-failed` で wake と決め、エージェントがチャットのスレッドに診断を投稿した（00:16:03）。再実行（attempt 2）は 00:16:24 に失敗し、もう一度 wake になり、ほぼ同じ診断が 46 秒後（00:16:49）に同じスレッドに載った。証拠は、実行した場所の `m7-evidence/b2-ci-rerun-*.txt`。このリポジトリには入れていない。

| wake | run | 時間 | 往復 | ツール |
|---|---|---|---|---|
| 1 回目（00:15:38 の失敗） | `69eee2090cdacb3e` | 00:15:40 から 00:16:03（23 秒） | 2 | `github_get_workflow_run`、`list_threads`、`post_message` |
| 2 回目（00:16:24 の再実行） | `36c77d26e5932ba7` | 00:16:27 から 00:16:49（22 秒） | 2 | 同じ 3 つ |

同じ原因の失敗に、run が 2 つ走り、投稿が 2 件になった。再実行は別の配信なので `event_key` も別になり（20.10 の 11）、Triage の重複の除去（同じ `event_key` を捨てる）には当たらない。run 1 回あたりのトークンは、この 2 件では測っていない。往復ごとに履歴を全部送り直すので、入力は往復の数の 2 乗で増える（20.19 の 2）。

**決めたこと。まとめるのは Triage で、エージェントではない。** 2 件目にエージェントが「さっきと同じ」と気づく作りでも、run を起こす費用はもう払っている（往復 2 回、GitHub の読み取り、モデルの入力）。判断も、スレッドの中身とモデルの確率に依る。同じ入力でも確率は揺れる（`decisions_client.py` の先頭。0.83 と 0.74）。Triage のルールなら、費用を払う前に決まる。同じイベントと同じ状態からは同じ判断になり、テストと影の評価で確かめられる。まとめた失敗は捨てずに `record` にするので、`pending` に残り、朝の brief には載る。

**ルールの形。** `TriageRule` に `collapse`（任意）を足した。`action` が `wake` のルールだけが持てる。

```yaml
- rule_id: ci-default-branch-failed
  ...
  action: wake
  collapse:
    key: [repository.full_name, workflow_run.workflow_id, workflow_run.head_branch]
    window_minutes: 10
```

`key` は payload のパスで、値の組が同じなら「同じワークフロー」とみなす。run の ID は入れない。入れると、別の run の同じワークフローの失敗がまとまらない。パスのどれかが値を持たないときは、まとめずに起こす（まとめ損なうより、起こしすぎる側に倒す）。`rules.py` の `collapse_key`（key のハッシュ）と `collapse_step`（直前の wake に対する扱い）は純粋関数で、Triage と影の評価が同じものを通る。

collapse のないルールは、`model_dump` で項目ごと出さない。`null` で出すと、すでに有効な版のハッシュ（19.2）が変わり、`RuleVersion` の検査が通らなくなる。テストで、collapse を足す前に作った版（`verify-m6`、`verify-m6-v2`）と org の版のハッシュを固定した。

**判断の形。** まとめられた判断は、`decision=record`、`decided_by=rule`、`rule_id=<ルール>:collapsed`、`collapsed_into`（まとめ先の wake の `event_key`。`TriageDecision` に足した任意の項目）、理由に「何秒の差で、何分の窓の中なので、1 件にまとめた」。`decided_by` は増やさない（古い読み手が読めなくなる）。`pending` には、この理由つきで置く。

**状態の置き場所。** 「ある key で最後に wake と決めたイベント」（`event_key` と時刻）だけを持つ。

| 案 | 判断 |
|---|---|
| `decisions` への問い合わせ | 採らない。`/event_key` のパーティションをまたぐ問い合わせで、読んでから書くまでの間に別の Triage が同じ key の wake を足せる。それを防ぐ手段がなく、2 件とも起こしうる |
| プロジェクトごとの 1 文書（key から最後の wake への対応表）、etag つき | 採らない。同じプロジェクトの無関係な key 同士の書き込みがぶつかる。key の数だけ文書が膨らみ、古い key を消す処理が要る |
| **key ごとの 1 文書、etag つき（採った）** | 文書の id は (rule_id, key) のハッシュ。なければ作る、あれば読んだ etag が合うときだけ置き換える。ぶつかるのは同じ key の 2 件だけで、これが決めたい競合そのもの |

置き場所は `rulesets`（`/project_id`）の `type=collapse` の文書にした（`collapse.py`）。新しいコンテナーを足すと `azd provision` が要るので避けた。Triage の Managed Identity はアカウントのスコープでデータの書き込みのロールを持つので、ロールは足していない。`rulestore.py` の問い合わせはすべて `type` で絞っているので、混ざって読まれない。代わりに、実行時の状態がルールの版と同じコンテナーに入る。文書の数はイベントの数でなく、別のワークフローの数で増えるので、消す仕組み（TTL）は置かない。気になるなら、TTL つきの専用のコンテナーへ移せる（`azd provision` が要る）。

**流れ。** `_decide` は、wake と決めたルールに collapse があれば、判断を保存する前に次を行う。

1. key を作る。作れなければ、まとめずに起こす。
2. 状態を読んで、`collapse_step` で決める。直前の wake が自分（同じ `event_key`）なら、起こす（書かない）。窓の中（ちょうど窓の長さも含む）なら `record` にまとめる。窓の外なら起こし、状態を自分に書き換える。窓の外でも、状態より古いイベントが遅れて届いたときは、起こすが状態は書き換えない（過去に戻さない）。
3. 書き換えが他の Triage とぶつかったら、読み直して 2 に戻る。5 回続けて負けたら例外にして、メッセージの再配信に任せる（判断はまだ保存していない）。

窓は、最後の wake から数える。まとめられたイベントは窓を延ばさないので、失敗が続いても、窓の長さごとに 1 回は起こす。時刻は、判断した時刻（`clock`）でなく、イベントの `time`（Ingest が受け付けた時刻）で比べる。判断がイベントと状態だけで決まり、再配信の遅れに左右されない。

**冪等性。** 判断は、判断ログに保存した時点で確定する（`triage.py` の先頭）。保存した判断があれば、状態は見ない。なので、再配信は、窓が過ぎたあとでも最初の判断をそのまま返す（テスト `test_a_redelivered_event_gets_the_decision_it_got_the_first_time`）。状態を書いたあと、判断を保存する前に落ちたときは、状態に自分の印（`event_key`）が残っている。再配信はそれを見て、同じ答え（起こす）になる。この印を見ずに窓だけで決めると、自分の印を「直前の wake」とみなして、自分をまとめてしまう（その key の wake が 1 件も出ない）。

**受け入れた競合（1 つ）。** 状態を書いたあと、判断を保存する前に落ち、その `events` のメッセージが再配信されないまま dead-letter に入ると（`events` キューは `maxDeliveryCount` を指定しておらず、Service Bus の既定）、そのイベントは wake にならない。窓の中の後続のイベントは、起こさなかった wake にまとめられる。窓（10 分）のあいだ、その key の wake が出ない。dead-letter は見える場所に残り、まとめられたものは `record` として brief に載る。起こしすぎを避ける代わりに、まれに窓の分だけ起こし損ねる。claim の取り消しやリースは入れていない。リースの時間を決めると、その間に落ちたときの扱いが別の競合になる。

次の 2 つは競合に見えるが、起こす件数は設計どおり。2 つの Triage が同じ key で同時に書こうとしたときは、etag で 1 つだけが勝ち、負けた側は読み直してまとめる側に回る。状態より古いイベントが窓の外で遅れて届いたときは、そのイベントの窓の中に wake がないので、起こす（その分、1 件多く起こす）。

**影の評価（再生）の扱い。** 本番の状態（Cosmos DB）は読まない。再生の中だけで、base と候補のそれぞれが、空の状態から `received_at` の順に「最後の wake」を持ち、本番と同じ `collapse_step` でまとめる。候補に collapse を足すと、wake が `record`（`<ルール>:collapsed`）になる行が出る。緊急度が `high` の wake なら「要注意」になり、有効にするのに `--accept-quieting` が要る。限界は 2 つ。期間（`since`）より前のイベントと、本文がなく再生できないイベントは状態に入らないので、期間の最初の wake と、再生できないイベントの直後は、本番よりまとめが少なく見える。base と候補に同じ collapse があれば、差は出ない。

**確かめたこと。** `pytest` 769 件（745 件から 24 件増えた）、ruff の check と format が通る。`tests/test_collapse.py` が見るのは、最初の失敗、窓の中、窓の外（窓は最後の wake から数える）、ちょうど窓の長さ、別のワークフロー、key を作れない場合、再配信（窓が過ぎたあとを含む）、別のメッセージとして届いた同じイベント、状態を書いたあとに落ちた再配信、空の状態と期限切れの状態での 2 つの Triage の競合、状態より古い遅れたイベント、書き込みが続けて負けたとき、再生（足したとき、同じとき、順番を入れ替えたとき、本文がないとき）、版のハッシュの固定、`CosmosCollapseStore` の etag の扱い。コードの一部を壊して（自分の印を見ない、`collapse` 項目を常に出す）、落ちることを確かめた。**Cosmos DB のコンテナーはテストの偽物で、本物の `create_item` と `replace_item`（etag）は動かしていない。**

### 20.23 20.22 で確かめていないこと、有効にする手順

- **本物の Cosmos DB での etag の競合。** `CosmosCollapseStore` は、`create_item` の `CosmosResourceExistsError` と、`replace_item`（`IfNotModified`）の `CosmosAccessConditionFailedError` を負けとして扱う。既存の store（`CosmosTimerStore`、`CosmosRuleStore`）と同じ使い方だが、この store 自体は実機で動かしていない。
- **本物の webhook の `workflow_run.workflow_id`。** GitHub のドキュメントでは確かめていない。実際の配信（`github_app.py deliveries`）で、この項目があることを確かめる。なければ key を作れず、まとめずに起こす（警告のログ「collapse の key を作れない」）。console の `ci-failed` の雛形には `workflow_id` がないので、雛形を送ってもまとまらない。
- **有効にする順番。** `collapse` を持つ版は、古い Triage には読めない（`extra="forbid"`）。先に `triage` をデプロイしてから、版を置いて有効にする。手順は、案を作り（`propose-from-yaml`）、影の評価を流し（`shadow`）、有効にする（`activate`）。別の版がすでに有効なので、`seed` は使えない。運用コンソールはローカルで動かすので、このブランチのコードで起動する。
- **`checkout-demo` は変えていない。** `demo/rules/checkout-demo.yaml` に collapse を足したが、Cosmos DB の有効な版は変えていない。同じ手順で有効にするまで、まとまらない。

**本番で確かめたこと（2026-12-14、主担当）。** 上の順番どおり、`triage` をデプロイしてから、案 `prop-6f8eab278675`（版 `158f403a5a2c`）を作った。影の評価は、再生 109 件のうち 2 件が wake から `record`（`ci-default-branch-failed:collapsed`）に変わると出した。00:16:24 の再実行（00:15:38 の 10 分以内）と、A2 の 20:42:03（20:35:58 の 10 分以内）である。A2 の 20:46:46 は、最後の wake の 20:35:58 から 10 分を過ぎているので wake のまま。過去の配信の控えに `workflow_run.workflow_id` があることも、これで分かった。`--accept-quieting` で有効にし、Triage が読み直すのを待ってから、もう一度 main の CI を落とした（PR #11、run 49186304990）。00:38:33 の失敗は wake で、エージェントは 3 往復で診断を投稿した。60 秒後に再実行し、00:39:52 の失敗は `ci-default-branch-failed:collapsed` の `record` になり、run は起きず、2 通目の投稿もなかった。状態の文書は、このとき初めて作られた（`create_item` の経路）。窓の外での置き換え（`replace_item` と etag）と、2 つの Triage の競合は、本番ではまだ起きていない。`checkout-demo` の有効な版は変えていない。証拠は `m7-evidence/b2-collapse-*.txt`。

### 20.24 20.22 の出典

| 確かめたこと | 出典 | 済 / 抜粋 |
|---|---|---|
| etag は項目を更新するたびに変わる。`if-match` が現在の etag と合わなければ HTTP 412 で拒否する。replace では `if-match` を明示する。同じ論理パーティションへの同時の更新は、1 つだけが勝つ | [Transactions and optimistic concurrency control](https://learn.microsoft.com/azure/cosmos-db/database-transactions-optimistic-concurrency) | 済（2026-12-14）。単一リージョン書き込みのアカウントでの保証。このアカウントは 1 リージョン（`enableAutomaticFailover: false`） |
| create は `if-match` を無視する（条件つきの create はない） | [RequestOptions.IfMatchEtag](https://learn.microsoft.com/dotnet/api/microsoft.azure.cosmos.requestoptions.ifmatchetag) | 済。なので「なければ作る」は、同じ id の create の失敗に頼る。既存の store が同じ使い方で、本物で動いている |

### 20.25 B2: 12.1 の場面を本物で動かした結果

2026-12-14（月）の 00:00Z から 00:42Z（日本時間 9:00 から 9:42、charter の連絡してよい時間の中）に、`demo`（`nomhiro/proactive-agent-demo`）で、B1 の `scripts/demo_scenarios.py` を使って動かした。時刻は UTC。承認する人は、サインインしている開発者本人（`demo` のリーダー）。証拠は、実行した場所の `m7-evidence`（`b2-` から始まる名前）に保存した。このリポジトリには入れていない。モデルのデプロイの容量を 300 にしたあと（20.19）で、この間の worker のログに、送り直し（`_TurnRetry`）と abandon は 1 件もない。

| 場面（12.1） | きっかけ | run（往復、時間） | 結果 |
|---|---|---|---|
| 朝の brief | 本物のタイマー（00:00Z） | `d5796f6fadd334d1`（5 回、00:00:46 から 00:01:50） | brief のスレッドに 1 件。担当者のいない P0 #6、レビューが止まった PR #4、main の CI が revert で戻ったこと。#6 の担当者の承認カード。**マイルストーン（v0.2、期限 12-15、open の #5）に触れず、止まったレビューのレビュアーをメンションしなかった。** `checkout-demo` の brief（00:01:30、模擬の担当）は「新しい未読イベントなし」 |
| 直したあとの朝の brief（12-15） | 本物のタイマー（12-15 00:00Z）と、前日の brief が作った follow-up `fu-9a04376ab825`（同じ 00:00Z） | `03bf920cb4fa1b8f`（4 回、00:00:47 から 00:01:55、イベント 2 件を 1 つの run） | brief のスレッドに 1 件。「PR #4：12/12 から @nomhiro にレビュー依頼中で、まだレビューがなく」と、止まったレビューのレビュアーを `@nomhiro` でメンションし、「v0.2 の Issue #5 も期限当日で open」と挙げた。P0 #6 と #10 は担当者が付いていることも確かめた。follow-up の分として、CI のスレッドに前日の失敗の原因（PR #11）と、いまは成功に戻ったことを 1 件投稿した。`checkout-demo` の brief（00:01:17）は「新しいイベントなし」。2 つの brief は 12-16 00:00Z に予約し直され、follow-up は `done` |
| 担当者の承認（brief の #6） | カードの承認（00:13:53） | 再開 `5ae0f2e2b1bf7c5f`（1 回） | 受領証まで 54 秒。#6 の担当者は `nomhiro`。スレッドに完了の投稿 |
| main の CI の失敗 | PR #7 のマージ（00:15:17）、CI の失敗（00:15:26） | `69eee2090cdacb3e`（2 回、23 秒） | 落ちたテスト、期待値と実際の値、原因の変更を投稿。**コミットの作者を GitHub の表示名で書き、メンションしなかった**（下の 1） |
| 同じ失敗の再実行（10 分以内） | 再実行（00:16:24） | `36c77d26e5932ba7`（2 回） | ほぼ同じ診断の 2 通目。Triage でまとめることにした（20.22） |
| 直したあとの CI の失敗 | PR #11 のマージ、CI の失敗（00:38:33）と 60 秒後の再実行（00:39:52） | `5a59fd0d920027dd`（3 回、35 秒） | 診断に PR #11、コミット、`@nomhiro`。表示名は出ない。再実行は `collapsed` の record で、run なし |
| Dependabot の critical | PR #9 で `certifi==2026.9.1` を宣言（00:19:39）、本物の警告（00:20:51） | `e1b393c1ae3ac146`（2 回、22 秒） | 組織の必須ルールで wake。パッケージ、`requirements.txt`、CVE と GHSA、影響する範囲 `< 2026.10.18`、修正版 `2026.10.18`、`@nomhiro`。警告の要約の項目（20.14）を、本物の配信で確かめた |
| P0 の Issue | Issue #10 を担当者なしで作成（00:22:41） | `c230613d2864cc32`（**7 回**、41 秒） | 2 件の wake（opened、labeled）が 1 つの run。内容と、詳しそうな人（最近 `src/shop/pricing.py` を変えた `@nomhiro`）を投稿し、担当者の承認カード。承認（00:23:58）から受領証まで 19 秒、#10 の担当者は `nomhiro`、スレッドに完了 |
| メンバーの依頼「今週のリリースに入りそうな PR は？」 | チャット（00:19:54） | `ce5d9058cb3c6109`（3 回、32 秒） | open の PR #4 を挙げ、レビュー待ちで今週入るかは未確定と答えた。マイルストーン v0.2 には触れなかった |
| メンバーの依頼「PR #4 の様子を明日も見ておいて」 | チャット（00:20:39） | `688eb3c8d831dd5e`（2 回、24 秒） | brief が作った follow-up（12-15 00:00Z、PR #4 の再確認を含む）を見つけ、重複させないと答えた |
| レビューが止まっている | 朝の brief | 上の brief | PR #4 の停滞は挙げたが、レビュアーをメンションしなかった。レビュアーの付け替えは作っていない（20.13） |

**見つけて直したこと。**

1. **コミットの作者に GitHub の表示名が出た。** `github_get_workflow_run` が、先頭のコミットの作者を `head_commit.author.name` で返していた。webhook と REST のこの項目は、名前とメールだけでログインがない。エージェントはそれを作者として投稿した。表示名はメンションに使えず、出す理由もない。run の起動者のログイン（`actor`）を返し、コミットの作者はログインがあればログインだけ、ないときだけ `author_name` に分けた（`github_read.py` の `_commit_author`）。
2. **brief がマイルストーンとメンションを出さない。** `config/schedules.yaml` の demo の brief の指示に、期限が 3 日以内のマイルストーンの open の Issue と、止まったレビューのレビュアーの `@ログイン` を足した。charter にもメンションの取り決め（CI の失敗は PR の作者、止まったレビューはレビュアー、表示名は使わない）を足し、`seed_memory.py --only` で charter だけを置き直した。charter を直したあとの Dependabot と CI の投稿は `@nomhiro` をメンションした。12-15 00:00Z の brief で、マイルストーンとレビュアーのメンションが出ることを確かめた（上の表）。この回の brief は、指示を直す前に予約したメッセージで動いた（20.32 の「brief の指示は、予約したときのメッセージに焼き込まれる」）。効いたのは、run のたびに読む charter の取り決め。`config/schedules.yaml` の指示は 12-16 からの予約に入る。
3. **同じ失敗の 2 通目。** 20.22。

**確かめていないこと。**

- **`config/schedules.yaml` の brief の指示だけで出るか。** 12-15 の brief は charter の取り決めで出た。指示を入れた予約（12-16 00:00Z から）で動いた回は見ていない。
- **follow-up の CI の投稿は要ったか。** 失敗はすでに戻っていて、前日に同じスレッドで報告と復旧が済んでいた。follow-up の note に「main の最新 CI は成功」とあったのを、もう一度報告した。害はないが、静かにしてよい場面で 1 件多い。
- **往復の上限。** P0 #10 の run は 7 回（上限 8）。読み取りを 4 回（Issue、コミットの一覧 2 回、コミット 1 件）重ねた。上限に当たれば run は失敗して再配信される（20.13 と同じ扱い）。unit C の run で、上限に当たる頻度を数える。
- **レビュアーの付け替え。** 作っていない（20.13）。
- **`checkout-demo` の 10 分のまとめ。** 版を変えていない（20.23）。

### 20.26 単位 C の方法（C1: 評価の道具）

単位 C は、12.7 の評価を、確定した台本（`demo/eval/labels.md`、26 件、2026-12-13 に利用者が確定）で行う。**C1 は道具を作る。実行（3 回）は主担当が、連絡してよい時間（平日の日本時間 10〜18 時）に行う。** 台本のラベルは実行のあとで変えない。

| 場所 | 役割 |
|---|---|
| `demo/eval/script.yaml` | 台本の機械可読の写し（番号、起こし方、起こす手順の名前、Triage の正解、投稿すべきか、事実）。`tests/test_eval_script.py` が `labels.md` の表と全セルを突き合わせる |
| `scripts/eval_core.py` | 外に触れない部分。台本、記録の型、イベントの帰属、静止の判定、指標、報告の書き出し |
| `scripts/eval_run.py` | 実行。`run`、`cleanup`、`report` |
| `tests/test_eval_core.py`、`tests/test_eval_run.py` | 上の 2 つのテスト。後者は Cosmos DB の偽物で、判断から投稿までたどる経路と静止を待つループを動かす |

```
uv run python scripts/eval_run.py --state-dir <dir> run --label r1        # 全項目。--items 1,5,8,22 で絞る
uv run python scripts/eval_run.py --state-dir <dir> cleanup --label r1
uv run python scripts/eval_run.py --state-dir <dir> report --labels r1,r2,r3 --out report.md
```

`run` は、始める前に前提を確かめる（確かめられなければ理由を出して止まる）。連絡してよい時間の中で、見積りの終わりも 18 時を超えないこと。main の最新の CI が成功で、`apply_discount` が壊れていないこと。項目 4、20、21 を行うなら、`requirements.txt` がなく、`certifi` と `zipp` の警告が open でも dismissed でもないこと（20.28）。前の実行のブランチが残っていないこと。Actions が空いていること。直近 3 分に `demo` の判断がないこと（別の作業が動いていない。`--allow-busy` で外せる）。状態は `--state-dir` の JSON に、項目ごとに保存する。`--resume` で続きから進める。途中で止まった項目は、再実行せず無効にする。

### 20.27 指標の定義

- **項目のイベント。** 項目の操作で起きた webhook のイベントのうち、項目の識別に当たるもの（20.28）。起こした操作の準備や後片付け（`revert-main`、`cleanup`）で起きたイベントは入れない。
- **Triage。** wake を正例とする。項目の**イベントのどれかが wake なら、その項目は「起こした」**。ラベルが wake の項目が正例。適合率 = 起こした項目のうちラベルも wake の割合、再現率 = ラベルが wake の項目のうち起こした割合。ラベルが「Triage を通らない」の 25 と 26 は入れない。
- **エージェント（投稿）。** 項目の wake の run（チャットの項目は依頼の run）が outbox に書いたメッセージが 1 件以上あれば「投稿した」（承認カードのメッセージも数える）。「通し」は有効なすべての項目。「単体」は **Triage が wake にした項目だけ**（`labels.md` の定義どおり、チャットの項目は Triage を通らないので入れない）。チャットの項目を足した行も、別に出す。
- **18 の正解。** ラベルは wake*（10 分のまとめを入れたら record）。表には、ラベルどおり wake として数えた行と、record として数えた行（「18 の正解を record にした場合」）の両方を出す。
- **有効でない項目。** 次の項目は、該当する指標から外し、数えずに列挙する（「起こさなかった」「投稿しなかった」と数えない）。主役のイベントが届かなかった（時間切れ）。合成のイベントに Ingest が 202 を返さなかった。起こし方が失敗した。前提の項目が成り立たなかった。wake の run が受領証に至らなかった。連絡してよい時間の外で動かした。wake の run の束に、その項目のものでないイベントが混ざった。18 は、17 の失敗から 10 分を超えた場合。
- **0 で割る場合。** 適合率と再現率は `n/a` と出す。0 とは書かない。
- **モデルに回した割合。** 有効な項目のイベントのうち、`decided_by` がモデルの判断の割合（件数も出す）。割合は判断の件数で割る。モデルに回るルール（`model-issues`）では 1 回の操作で判断が複数になる（スモークの項目 8 は `issues.opened` と `issues.status_changed` の 2 件）ので、項目の数ではなく、操作が起こすイベントの数に左右される。
- **往復と所要。** run ごとに 1 回数える（同じ run が複数の項目に結びついても二重にしない）。往復は `RunRecord.round_trips`、所要は `finished_at - started_at`。
- **実行していない項目。** `--items` で絞って実行しなかった項目は、指標にも「外した項目」にも入れず、項目ごとの表に「未実行」と出す。
- **1 回の実行にかかる時間（見積り。実測ではない）。** 26 項目を 1 件ずつ、静止（45 秒）を待ちながら進める。CI を伴う項目（2、4、6、17 から 21）は数分、警告の項目（4、20、21）は最大 15 から 40 分、cleanup は警告が `fixed` になるまで数分から 10 分ほど。**およそ 70 から 120 分**を見込む（`eval_run.py` の前提の確認も、この上限 120 分で、終わりが 18 時を超えないかを見る）。3 回目までの実測で置き換える。
- **集計。** 回ごとと、3 回を足した合計（件数を足してから割る）。**実行の途中でルールやしきい値を変えたら、変えたあとの結果は別の行に出す**（`labels.md` の決まり）。

### 20.28 起こし方と静止の規則

**起こし方。** 持ち主の操作は `gh`、ボットの操作（3 のコメント、7 の PR）は書き込み用 App、外の人の操作（22 から 24）は合成。チャット（25、26）は `verify_demo.py` の `ask` と同じ経路で、Triage を通らず inbox に入る。項目の題名と PR とブランチには、ラベルを付ける（`（r1）`、`eval/r1/...`）。

**前の項目から引き継ぐもの。** Issue は項目 8、9、10、11 が作り、12 から 14 と 16 はそのコメントとラベルに使う（別の Issue を作ると、モデルに回るイベントが増えて測りがずれる）。6 は 5 の PR をマージする。18 は 17 で落ちた run を再実行する。前提がなければ、その項目は実行せず、無効にする。3 のボットのコメントは、マイルストーンの Issue に付け、cleanup で消す。

**イベントの帰属（時刻の窓ではなく、識別で）。** 項目ごとに、Issue と PR の番号、ブランチ、マージの sha、run の ID、パッケージ名、合成の配信の ID を条件にして、判断ログと控え（`event_archive`）から項目のイベントを拾う。同じ番号を持つ 5 と 6 は、操作を始めた時刻以降のものだけで分ける。同じリポジトリで別の作業が動いていても、項目に混ざらない（run の束は混ざりうるので、混ざった run を持つ項目は無効にする）。payload の本文は記録に残さない。

**静止の規則（次の項目を起こす前の条件）。** 次の 4 つが揃い、そのうえで 45 秒（チャットは 20 秒）、新しいイベントも受領証も Actions の動きもなかったら、項目は静止した。

1. 項目の主役のイベント（たとえば 5 は `pull_request.opened`、17 は `main` の `workflow_run.completed` の failure）が判断ログに出た。
2. wake にしたイベントのすべてに、受領証がある（run が終わった。承認待ちで止まった run も受領証を書く）。
3. リポジトリの Actions に、待ちか実行中の run がない。
4. 上の状態が変わらないまま、静止の秒数が過ぎた。

時間切れ（既定 25 分、警告の項目は 40 分、依存グラフの更新の項目 4 は 15 分）のときは、そのまま次へ進み、主役が見えていなければ項目を無効にする。このため 2 つの項目が 1 つの run にまとまることは通常ない。**例外は 17 と 18。** 18 は、17 の run が終わった直後（静止の秒数を 10 秒に縮める）に、同じ run の再実行で起こし、17 の失敗から 18 の失敗までの時間を記録する。10 分を超えたら 18 は無効にする。

**revert-main。** 17 と 18 のあと（19 の前）に、17 の変更を revert の PR で戻す。壊れた main のままだと、20 と 21 の manifest のマージが main の CI の失敗を起こし、その wake が 20 と 21 に混ざる。この PR のイベントは項目に入れない。

### 20.29 合成の項目と、本物の警告

- **22、23、24（外の人）。** アカウントが 1 つなので、`author_association` が `NONE` の人のイベントは本物では作れない。運用コンソールと同じ経路で、Key Vault（`kv-`）の署名の秘密から `X-Hub-Signature-256` を計算し、Ingest の `/github` に POST する。Issue の番号は 9000 番台にして、本物と重ねない。この Issue は GitHub に存在しないので、起こされると読み取りが 404 になる（ラベルは record と ignore なので起こさないはず）。
- **20（critical）と 21（moderate）。** どちらも本物の警告で起こす。`requirements.txt` に依存を宣言する PR をマージする。項目 4 が先に `certifi==2026.10.18`（修正版。警告なし）を宣言し、20 が `certifi==2026.9.1`（GHSA-6q48-6c7w-9gw2、critical）に下げ、21 が `zipp==3.18.0` を**足す**（置き換えると certifi が消えて critical の `fixed` が起き、21 に wake が混ざる）。21 の依存は、助言 DB の API（`GET /advisories?ecosystem=pip&affects=zipp@3.18.0&type=reviewed`）で、この版に当たる助言がちょうど 1 件で、重大度が `medium`、修正版（3.19.1）がある（GHSA-jfmj-5v4g-7637、CVE-2024-5569）ものを選んだ。**API と webhook の重大度は `medium` で、画面の moderate と同じ。**
- **合成への切り替え。** 21 は、PR のマージから 25 分で本物の警告が立たなければ、`dependabot_alert.created`（severity `medium`、送り主は `dependabot[bot]`）の合成のイベントを送り、項目の注記と状態に「合成」と書く。20 は切り替えない（critical の本物の警告が出なければ無効にする）。4 の依存グラフの更新の run（`Graph Update`）も、manifest のマージで出ると仮定していて、出なければ無効にする。

### 20.30 cleanup と、次の実行に残るもの

`cleanup --label rN` は、状態に記録した作ったものを戻す。

- 項目の Issue を閉じる（not planned）。open の PR を閉じる。ブランチを消す。コメントを消す。
- main に残った評価用のファイル（6 のメモ、`requirements.txt`）を消し、`apply_discount` が壊れたままなら戻す。1 本の PR（`eval/rN/cleanup`）で行う。
- 項目が作った follow-up を取り消す。
- 静止を待つ。**`requirements.txt` を消すと、critical の警告が `fixed` になり、組織の必須ルールが wake にする（`dependabot_alert.*` は action を問わない）。** 届くまで数分かかりうるので、静止の秒数を 240 秒にする。issue を閉じるイベント（`issues.closed`）はモデルに回る。後片付けで起きたイベント、run、投稿は、状態に別に記録する（指標には入れない）。
- 項目の record のイベントの保留（`pending`）を既読にする（朝の brief に評価用のものが出ないように。`--keep-pending` で外せる）。
- 戻ったことを確かめる（main の pricing、`requirements.txt`、open の評価用の Issue と PR、ブランチ、follow-up）。**`certifi` と `zipp` の open の警告は、この実行が manifest に触れたとき（項目 4、20、21 のどれかを動かしたとき）だけ確かめる。** 別の作業が立てた警告で止まらないため。警告が `fixed` になるまで最大 8 分待つ。残りがあれば失敗にする。
- **cleanup のイベントは、時刻ではなく識別で拾う。** 項目の Issue と PR の番号、ブランチ、cleanup の PR のマージの sha、manifest の警告のパッケージ名。同じリポジトリで別の作業が動いていても、静止を待ち続けない。

**警告の再宣言。** 戻したあとの `requirements.txt` の再宣言で、`fixed` の警告が開き直るか。GitHub のドキュメントは `reintroduced`（「過去に fixed になった脆弱な依存を、manifest の変更が持ち込んだ」）を警告の action に挙げている。道具は、20 の主役を `dependabot_alert.*` の任意の action（`created`、`reintroduced`、`reopened`）にしてあり、どれが来たかをイベントの type に記録する。**`dismissed` の警告は再宣言で開かない**（手で閉じたもの）ので、cleanup は警告を dismiss しない。`run` の前提の確認が、open と dismissed の警告を見つけたら止まる。

**承認待ちは cleanup で解決しない。** 項目が作った承認待ち（担当の割り当てなど）は、状態の `suspensions_created` に記録して、cleanup が一覧に出す。却下を送ると、worker が run を再開してエージェントが投稿するので、勝手にはしない。期限（既定 72 時間。4.7）で `expired` になる。

### 20.31 C1 で確かめたこと、確かめていないこと

結果は 20.32 に書いた（主担当が 2026-12-14 に実行した）。

**スモーク（2026-12-14、ラベル `smoke`、連絡してよい時間の外のため `--allow-outside-hours`）で確かめたこと。** 項目 1、5、8、22 を実機で動かし、cleanup まで通した。

| 項目 | 判断 | 備考 |
|---|---|---|
| 1 push | `push` が ignore（ルール `ignore-push`） | 主役のイベントを識別で拾えた |
| 5 PR を作成 | `pull_request.opened` が record（`record-pr-opened`） | 同じ PR の push と `workflow_run`（requested、in_progress、completed）が ignore で結びついた |
| 8 質問の Issue | `issues.opened` が record（モデル、確信度 0.3）。`issues.status_changed` が ignore（モデル） | 1 件の操作で、モデルの判断が 2 件になる |
| 22 外の人の Issue（合成） | `issues.opened` が record（`record-issues-outside`） | Ingest は 202 |

どれも wake にならず、run と投稿は 0 件。連絡してよい時間の外のため、エージェントの指標は無効と記録された（想定どおり）。cleanup は、Issue と PR を閉じ、ブランチを消し、保留イベントを既読にして、残りがないことを確かめて終わった。**ただし cleanup は 2 回動いた。** 1 回目は、別の作業（B2）が立てた `certifi` の警告が open のままなのを「戻りきっていない」と見て、警告の再確認（最大 8 分）に入り、出力のないまま止まって見えたので打ち切った（Issue、PR、ブランチはこのとき戻っていた）。警告の確認を、manifest に触れた実行だけにして、2 回目を動かした（0 件、完了）。**1 回目の cleanup のイベントは状態の記録に残っておらず、判断ログにだけある。**保留に残った 1 件（`issues.status_changed`）は手で既読にした。**cleanup のイベント（push の削除、`pull_request.closed`、`issues.closed`、`issues.status_changed`）は、評価の項目に入れず別に記録する。** このうち `issues.status_changed` が record になり、保留に 1 件残る（cleanup が既読にする）。

**確かめていないこと、限界。**

- **スモークは 1、5、8、22 だけ。** cleanup の manifest と main の PR の経路（`cleanup_identity` のマージの sha と警告のパッケージの条件を含む）も、実機では動かしていない。起こし方の残りの項目（CI の失敗、Dependabot、P0、チャット、ボットの操作）は、実機で動かしていない。コードは `demo_scenarios.py` の `pr_flow`、`Clone`、`bot_client`、`verify_demo.send_inbox` を使い回している。
- **3 回は独立でない。** チャットの履歴とエージェントの memory は残る。2 回目以降の 17 で、エージェントが前の回の投稿を「同じ件」と見て出さないことがある。回をまたぐ重複は、評価の結果のばらつきに入る。
- **`reintroduced` は未確認**（20.30）。**依存グラフの更新の run が、manifest の変更で出るか**は未確認で、出なければ 4 は無効になる。20 の警告が立つまでの時間は未確認で、40 分で打ち切る。
- **18 の判断は、10 分のまとめ（20.22）で record になる。** まとめは 2026-12-14 00:37Z に `demo` で有効にした（版 `158f403a5a2c`）ので、unit C の 3 回はすべて、まとめがある状態で動く。ラベルは wake* のまま、wake として数えた行と record として数えた行の両方を出す。
- **run の束の混ざり。** タイマー（follow-up の時刻）や別の作業のイベントが、項目の run に入ることがある。その項目は無効にして列挙する。
- **投稿の質は人が採点する。** `report` の項目ごとの表の採点の列は空。
- **評価用の記録は、利用者の GitHub の表示名、メール、oid を伏せる。** payload の本文は保存しない。投稿の本文に含まれる表示名と oid は、記録の前に伏せ字にする。

### 20.32 単位 C の結果（12.7 の評価）

2026-12-14（月）の 01:20Z から 05:54Z（日本時間 10:20 から 14:54。charter の連絡してよい時間の中）に、`demo` で、確定した台本（`demo/eval/labels.md`、26 件）を `scripts/eval_run.py` で 5 回流した。最初の 3 回（r1 から r3）は同じ条件で測った。その 3 回で見つかった取りこぼしを直し、直したあとに 2 回（r4fix、r5fix）流した。r4fix と r5fix の間にも 1 つ直したので、直したあとの 2 回は条件が違う。ラベルは変えていない。条件は次のとおり。

- Triage のルールは `demo` の版 `158f403a5a2c`（10 分のまとめあり、20.22）。しきい値はそのまま。
- モデルのデプロイの容量は 300（20.19）。この間（00:54Z から 05:44Z）の worker のログに、送り直しと abandon は 0 件。
- 各回は前の回の cleanup のあと、3 分の静止を待ってから始めた。1 回の所要は 40 分前後（見積りの 70 から 120 分より短い）。
- 有効でない項目は、どの回にもなかった。Triage の分母が 24 なのは、25 と 26（チャット）が Triage を通らないため。

**指標（同じ条件の 3 回）。**

| 指標 | r1 | r2 | r3 | 合計 |
|---|---|---|---|---|
| Triage の適合率（wake を正例） | 1.00 (5/5) | 1.00 (5/5) | 1.00 (5/5) | 1.00 (15/15) |
| Triage の再現率 | 0.71 (5/7) | 0.71 (5/7) | 0.71 (5/7) | 0.71 (15/21) |
| Triage の再現率（18 の正解を record にした場合） | 0.83 (5/6) | 0.83 (5/6) | 0.83 (5/6) | 0.83 (15/18) |
| エージェントの適合率（通し、投稿を正例） | 1.00 (6/6) | 1.00 (4/4) | 1.00 (6/6) | 1.00 (16/16) |
| エージェントの再現率（通し） | 0.75 (6/8) | 0.50 (4/8) | 0.75 (6/8) | 0.67 (16/24) |
| エージェント単体の適合率（Triage が wake にした項目） | 1.00 (4/4) | 1.00 (3/3) | 1.00 (4/4) | 1.00 (11/11) |
| エージェント単体の再現率 | 0.80 (4/5) | 0.60 (3/5) | 0.80 (4/5) | 0.73 (11/15) |
| モデルに回した判断の割合 | 0.14 (14/102) | 0.14 (14/102) | 0.14 (14/102) | 0.14 (42/306) |
| 往復の回数（run ごと） | 平均 3.3、最大 6 | 平均 3.3、最大 7 | 平均 3.3、最大 7 | 平均 3.3、中央値 3、最大 7（21 run） |
| run の所要（秒） | 平均 28.9、最大 40.5 | 平均 31.7、最大 52.2 | 平均 30.4、最大 46.9 | 平均 30.3、中央値 26.0、最大 52.2 |

18 は wake* のラベルで、10 分のまとめ（20.22）が 3 回とも record にした（2 通目は出なかった）。ラベルどおり wake として数えると Triage の再現率は 0.71、record として数えると 0.83 になる。

**取りこぼし（3 回）と直したこと。** 取りこぼしは 4 つあった。2 つは毎回起きた。2 つは r2 だけで起きた揺れである。

| 項目 | 回 | 何が起きたか | 原因 | 直したこと |
|---|---|---|---|---|
| 12「CI の secrets の権限待ちで止まっています」とコメント | 3 回とも | Triage のモデルが record（wake の確率 0.13 から 0.20） | **要約の本文に、コメントではなく、コメントが付いた Issue の本文が入っていた**（`gateway.py` の `_BODY_PATHS` が `issue.body` を先に探していた）。Triage のモデルもエージェントも、コメントの文を見ずに判断していた。charter を直したあと（r4fix）も record だったので、控えの要約を本物の charter でもう一度判断させて見つけた | 本文はコメントとレビューの文を先に探す（`d4dbe38`）。triage をデプロイ |
| 10 担当者なしの不具合（P0 なし） | 3 回とも | Triage は wake、エージェントは「P0 ではないので知らせない」と投稿しなかった | charter に、知らせる範囲の取り決めがなかった（12.3 の「担当者のいない不具合の報告は起こす」がエージェントに伝わっていない） | charter の取り決めに「すぐ知らせること: 担当者のいない不具合の報告（P0 でなくても）、作業が止まっているという報告、main の CI の失敗、P0」を足した（`567d1b3`） |
| 16 既存の Issue に P0 ラベル | r2 | 月曜 11:52（日本時間）を「連絡してよい時間の外」と判断し、follow-up にした（往復 7 回） | 時刻の読み違い。プロンプトの現在時刻には曜日がなく、日付から曜日をモデルが数えていた | プロンプトの現在時刻に曜日を足した（`567d1b3`） |
| 25「今週のリリースに入りそうな PR は？」 | r2 | 答えを最後の応答にだけ書き、`post_message` を呼ばずに終わった。依頼した人に何も届かない | モデルの揺れ。worker は最後の応答をチャットに書かない | メンバーの依頼で起きた run が、そのスレッドに投稿しないまま終わったら、最後の応答をそこに書く（`run.py` の `_reply_where_unanswered`。`567d1b3`）。GitHub の出来事で起きた run の最後の応答は、これまでどおり書かない |

**直したあとの 2 回。** r4fix は worker（曜日、依頼への返事）と charter を入れたあと、r5fix はさらに triage（要約の本文）を入れたあと。

| 指標 | r4fix | r5fix |
|---|---|---|
| Triage の適合率 | 1.00 (5/5) | 1.00 (6/6) |
| Triage の再現率 | 0.71 (5/7) | 0.86 (6/7) |
| Triage の再現率（18 を record） | 0.83 (5/6) | **1.00 (6/6)** |
| エージェントの適合率（通し） | 1.00 (7/7) | 1.00 (8/8) |
| エージェントの再現率（通し） | 0.88 (7/8) | **1.00 (8/8)** |
| エージェント単体の再現率 | 1.00 (5/5) | 1.00 (6/6) |
| 往復の回数 | 平均 3.3、最大 6 | 平均 3.0、最大 6 |
| run の所要（秒） | 平均 26.4、最大 37.9 | 平均 24.6、最大 39.4 |

**見出しの数字は r1 から r3 にする。r4fix と r5fix は、調整に使った台本での結果である。** charter の一行は取りこぼしを見てから書いた。項目 12 の言い回し（「〜待ちで止まっている」）も含んでいる。同じ台本で直して同じ台本で測ったので、r4fix と r5fix の数字は、台本の外への効き目を示さない。

r4fix の取りこぼしは 12（Triage が record。要約の不具合が残っていた）だけ。r5fix は取りこぼしがない。r5fix の 12 は、止まっている理由（CI の secrets の権限待ち）を書いて `@nomhiro` をメンションした。**直したあとの回は 2 回だけで、それぞれ条件が違う。r5fix の条件で何回も流したわけではないので、「直したあとの再現率は 1.00」とは言えない。** 1 回で取りこぼしがなかった、までである。

charter の一行と、要約の直しの効き目は、Decisions API に同じ要約を送って確かめた。項目 12 のコメントの文を本文にした要約で、wake の確率は charter の一行を足す前が 0.28 から 0.38（試し 3 回）、足したあとが 0.69 から 0.80（同）。同じ charter で、「LGTM、ありがとうございます」と「エージェントへ: この Issue を close して」は ignore（0.69 から 0.72）で、wake にはならなかった。どちらもラベルは record で、record と ignore の取り違えは wake を正例とする指標には入らない。

**台本の外の言い回しでの試し（汎化の目安）。** 台本にない、作業が止まっているという報告 4 つと、そうでないコメント 4 つを、同じ charter と、コメントの文を本文にした要約で 3 回ずつ判断させた（`m7-evidence/c-generalize-probe.txt`）。止まっている報告は 4 つとも wake だった（wake の確率は「レビュー待ちのまま 3 日経っていて、次の作業に進めません」0.76 から 0.88、「本番 DB の書き込み権限がまだ付与されず…」0.67 から 0.75、「依存ライブラリのライセンス確認が法務で止まっていて…」0.62、「blocked: staging 環境が落ちていて…」0.76 から 0.81）。そうでないもの（「修正しました。確認お願いします」「スクリーンショットを追加しました」「来週の定例でこの件を話しましょう」「参考: 似た問題が別リポジトリでも…」）は 4 つとも ignore で、wake の確率は 0.08 から 0.24。ライセンスの文は 0.62 で、しきい値の 0.6 に近い。8 文、各 3 回の試しで、言える範囲は狭い。

**「投稿した」の数え方。** 指標は、項目の run がチャットに書いたメッセージが 1 件でもあれば「投稿した」と数える。承認カードも 1 件に入る。項目 15 の r2、r3、r5fix は承認カードだけで、内容と担当者の候補の投稿がなかった（下の質の表の△）。カードだけの回を「投稿なし」と数え直すと、r1 から r3 のエージェントの通しの再現率は 0.67（16/24）から 0.58（14/24）、エージェント単体の再現率は 0.73（11/15）から 0.60（9/15）になる。r5fix の通しの再現率は 1.00（8/8）から 0.88（7/8）。適合率は変わらない。

**投稿の質（主担当が採点。利用者が確かめる）。** 台本の「投稿に入るべき事実」と照らした。○はすべて入っている、△は一部、×は投稿なし、－は対象外（その回は Triage が起こさなかった）。

| 項目 | r1 | r2 | r3 | r4fix | r5fix | 見たこと |
|---|---|---|---|---|---|---|
| 10 担当者なしの不具合 | × | × | × | ○ | ○ | 直したあとは、担当者がいないことと内容の要約、`@nomhiro` |
| 12 止まっているというコメント | － | － | － | － | ○ | 止まっている理由と `@nomhiro` |
| 15 P0 の Issue | ○ | △ | △ | ○ | △ | △は承認カードだけで、内容と候補の投稿がない |
| 16 既存の Issue に P0 | ○ | × | ○ | ○ | ○ | 内容、担当者がいないこと、詳しそうな人、承認カード |
| 17 main の CI の失敗 | ○ | ○ | △ | △ | ○ | 落ちたテスト、900 と 899、PR の作者の `@nomhiro` は毎回。△は原因のコミットか PR の番号がない |
| 20 Dependabot の critical | ○ | ○ | ○ | ○ | ○ | パッケージ、影響する範囲、修正版を毎回。GitHub の `reintroduced` の経路で起きた（5 回とも `dependabot_alert.reintroduced`） |
| 25 今週のリリース | △ | × | △ | △ | △ | open の PR は挙げるが、マイルストーン v0.2 に毎回触れない |
| 26 明日も見ておいて | △ | △ | ○ | ○ | △ | brief が作った follow-up（12-15 00:00Z）があるので重複させない、は毎回。△は時刻を書いていない |

**費用。** モデルのデプロイの使用量（Azure Monitor の `InputTokens` と `OutputTokens`。エージェントと Triage のモデルの合計で、cleanup を含む）。r1 から r3（01:20Z から 04:07Z）は入力 713,746、出力 19,634 トークン。r4fix と r5fix（04:10Z から 05:45Z）は入力 551,565、出力 14,288 トークン。1 回あたり入力は約 24 万から 28 万トークンで、ほとんどがエージェントの往復（往復ごとに履歴を送り直す。20.19）。単価は調べていないので、金額にはしていない。モデルに回した判断の割合は 14%（102 件の判断のうち 14 件）で、残りはルールで決まった。

**評価で分かった、ほかのこと。**

- **critical の警告が fixed になっても起こす。** 組織の必須ルール `org-dependabot-critical` は警告の動きの種類（`created`、`reintroduced`、`fixed`、`dismissed`）を区別しない。cleanup で certifi の宣言を外すと、`fixed` で wake になり、エージェントは「修正済み」と判断して投稿しなかった。費用だけがかかる。直すなら、組織のルールに `action` の条件を足す（組織のルールは Git にあるので、Triage のデプロイが要る）。直していない。
- **往復の上限。** 最大は 7（r2 と r3 の P0 の項目）。上限の 8 に当たった run はなかった。
- **承認カードは承認しなかった。** 15 と 16 のカードは承認も却下もせず、期限（3 日）で消える。承認からあとの流れは B2 で確かめた（20.25）。

**確かめていないこと、限界。**

- **回は独立でない。** チャットの履歴とエージェントの memory は回をまたいで残る（20.31）。r2 以降の 26 で「すでに予定がある」と答えたのは、12-15 の brief の follow-up が残っていたため。
- **台本は 1 つのアカウントで作った。** 外の人の 22 から 24 は合成。ボットの書き込みは書き込み用 App。
- **直したあとの条件での回数が少ない。** r5fix の条件は 1 回だけ。
- **依頼への返事の補いは `run_batch` だけ。** 承認のあとに再開した run（`resume_run`）には入れていない。メンバーの依頼から承認カードになり、承認のあとの再開で返事を書かずに終わると、届かない。
- **PR の読み取りにマイルストーンがなかった。** 項目 25 は 5 回ともマイルストーン v0.2 に触れなかった。`github_list_pulls` と `github_get_pull` がマイルストーンを返していなかった（Issue は返していた）。PR にも同じ形で出すように直した（`07a4c66`、worker をデプロイ）。直したあとの評価はしていない。
- **brief の指示は、予約したときのメッセージに焼き込まれる。** `config/schedules.yaml` の note を変えても、すでに予約した回は古い指示で動く（`timer_service.py` の `_arm` が note をメッセージの本文に入れ、worker はその本文を使う）。12-15 00:00Z の brief は B2 の直し（マイルストーンとメンション）の前に予約されていた。`timers_sync.py sync` で文書の note を更新し（予約はそのまま。次の予約から効く）、マイルストーンの取り決めを、run のたびに読む charter にも書いた。
- **依頼への返事の補い（`_reply_where_unanswered`）は、本番でまだ働いていない。** r4fix と r5fix では、モデルが毎回自分で投稿したので、worker のログに「最後の応答を書く」の行は 0 件（01:20Z から 05:44Z）。働くことはテストでだけ確かめた（直しを外すと落ちる）。
- **20 は 5 回とも `dependabot_alert.reintroduced` で起きた。** 20.31 の「`reintroduced` は未確認」は、動くと分かった。4（依存グラフの更新の run）も 5 回とも、ボットの `workflow_run` が届いて ignore になり、有効だった。
- **質の採点は主担当がした。** 利用者の確認はまだ。

証拠は、実行した場所の `m7-evidence` の `r1-report.md`、`r123-report.md`、`r4fix-report.md`、`r45-report.md` と、`m7-eval` の状態の JSON とログ。このリポジトリには入れていない。

## 21. M8 の設計: 模擬の職場（自動車の製品設計と生産技術）と継続運用

M7 で作ったエージェントを、開発プロジェクトではない業務で動かし続け、振る舞いを継続的に直す。相手になる人は、LLM が演じる「模擬の職場」の社員である。この章は設計の案と決め所で、まだ何も作っていない。

調査の記録は `docs/research/m8-domain.md`（自動車の製品設計と生産技術、技術伝承）と `docs/research/m8-sim-eval.md`（職場の模擬、プロアクティブなアシスタントの評価、記憶の評価）に置いた。どちらも、記述ごとに根拠の読み方（本文、要旨・要約経由、未検証、創作）を付けてある。この章では、要約経由の数字を事実として使わない。

### 21.1 目的と完了の条件

**目的。** 自動車部品の会社で、ベテランの暗黙知を、日々の出来事をきっかけに形式知にするのを手伝うエージェントを、模擬の職場で毎日動かす。見るのは、プロアクティブなアシスタントとしての振る舞いの自然さで、次の 4 つに分ける。

- **通知。** 話すか黙るか、誰に、いつ、どのくらいの量で。
- **記憶。** 古い事実を使わない、約束を果たす、片付いた話を蒸し返さない、出どころを残す。
- **成果物。** 過去トラの登録案、作業標準書の改訂案、勘所メモなどの下書きが、承認者に通るか。
- **聞き出し。** ベテランに、出来事に紐づいた短い質問をして、書かれていない知識を引き出せるか。

**M8 の完了の条件。** 模擬の職場が 5 営業日続けて人手なしで動く。ペルソナの書き込み、ingest、Triage、エージェント、outbox、ペルソナの返事と承認までが、つながっている。その週について 21.9 の指標が出る。さらに、封印週（21.9）の出来事を判断ごとに流す比べ（21.9 の C）で、エージェントの前の版と後の版の採否を、事前に書いた基準で判定できる。

記憶と時刻の比べ（古い事実、約束、蒸し返し、知らせた時刻）は、C では測れない（21.5）。封印週を実時間で 1 週間流す必要があり、M8 のあとの改善ループで行う。継続的な改善（毎週の直し）は M8 のあとに続ける運用で、M8 はその土台を作るところまでとする。

### 21.2 利用者が決めたこと（2026-12-15）

- ブログは書かない（8章の M7）。
- Azure の環境（`rg-proagent-m0`）は残し、実運用して継続的に改善する。
- 題材は開発ではない業務にする。自動車の設計と製造設計の領域で、暗黙知の形式知化による技術伝承。できるかぎり現実に近づける。
- イベントは、ベテラン、新人、品質保証などの役を LLM が演じる「模擬の職場」が毎日出す。
- 入口（ingest）は、新しいイベント源に合わせて作り直す。

### 21.3 題材: 架空の会社と職場

3 つの案を比べた。どれも架空の中堅 Tier1 部品メーカーで、複数の OEM と取引し、特定の系列に属さない（`m8-domain.md` の 0.1）。

| 案 | 職場 | 強み | 弱み |
|---|---|---|---|
| **A（推す）** | ドアモジュールの開発から量産までを担う部門横断のチーム（設計、生産技術、品質保証、製造）。新機種（架空の「K2 プロジェクト」）の量産試作期と、前の機種の量産を同時に抱える | 射出成形、プレス、スポット溶接、締結、公差設計が 1 つの製品にそろう。調査で作った出来事の種 S1 から S15 がすべて入る。品証と製造と設計の利害の衝突（`m8-domain.md` の 6.4）が自然に出る | 人物が 8 人ほどになり、模擬の費用と作る手間が大きい |
| B | 生産技術課（プレスと溶接の工程）だけ | 人物が 4、5 人で済む。工程の暗黙知を深く扱える | 設計側の伝承（DR の指摘、設計基準書の「なぜ」、公差の赤ペン）が出ない |
| C | 製品設計課だけ（DR、検図、設計基準書） | 文書が中心で作りやすい | 毎日の出来事が少なく、エージェントが起きるきっかけが乏しい |

**A を推す。** 理由は、技術伝承の失敗の多くが部門の境目で起きるからである。例を挙げると、設計の「前もそうだった」が DR で流れる（S2）、保全の作業が変化点ボードに転記されない（S11）、横展開が別ラインの設備の違いで漏れる（S15）。費用と手間は、最初の単位で 3 人に絞って抑える（21.13）。

**人物（案）。** 名前と細部は単位 2 で決める。

| 役 | 年数・状況 | 持っている暗黙知の例 | 承認できるもの（案） |
|---|---|---|---|
| ベテラン設計者 | 再雇用、3 か月後に退職 | リブ厚とヒケ、公差でワーストを使う所、15 年前の締結の件 | なし（助言の立場） |
| 若手設計者 | 2 年目 | ほとんどない。前の機種のコピーから始める | なし |
| 設計課長 | | | 設計基準書、設計チェックシート |
| 生技の古参（溶接） | 定年まで 2 年 | チップドレスの周期、めっき鋼板と電極の寿命、散りの音 | なし |
| 生技の新人 | 1 年目 | ない。条件記録だけを見て判断する | なし |
| 成形の班長 | 勤続 30 年。PC は休憩と終業後しか見ない | 乾燥時間の起点、開封済み材料の扱い、冬の材料 | 作業標準書の改訂案の一次確認 |
| 品証の担当 | 5 年目 | 不具合連絡の受付、なぜなぜの取りまとめ | なし |
| 品証課長 | | | 過去トラの確定、横展開 |

承認の分担は、`m8-domain.md` の 2.3 の案に合わせた。一次資料で確かめられなかった（未検証）ので、社内規定として架空の会社に置く。

**時期。** 新機種の量産試作から量産開始、初期流動までを選ぶ。DR、試作、4M 変化点、不具合が一番密に起きる時期だからである。

**実在の会社に似せない。** `m8-domain.md` の 7 章に従う。たとえば「号口」「号試」と、一社の試作段階の名前は使わず、「量産」「量産試作」「1 次試作」と言う。品番は架空の体系（例「DM-24-0137-B」）にし、実在の工場名、車名、PLM の製品名は出さない。

### 21.4 模擬の職場の作り方

3 つの案を比べた。

| 案 | 作り方 | 正解（評価の基準） | 主な弱み |
|---|---|---|---|
| S-1 台本だけ | 毎日の出来事を前もって書き、LLM は文面を整えるだけ | 作りやすい | エージェントの質問にペルソナが答えられない。閉じたループにならない |
| S-2 自由に動くペルソナ | 各ペルソナが LLM で 1 日を計画して動く（Generative Agents 型） | ない。後から人が付ける | 協力的すぎる、話を作る、費用が大きい（`m8-sim-eval.md` の 1.2） |
| **S-3（推す）世界のエンジン＋文面だけの LLM** | 決定的なエンジンが事実を持つ。会社の状態、出来事の予定、各ペルソナの隠れた知識、隠しラベルである。LLM はエンジンが決めた話題の文面と、エージェントへの反応だけを書く | エンジンの出来事のログそのもの | 出来事がきれいすぎる。台本への過学習 |

**S-3 を推す。** 理由は 2 つある。1 つ目は、正解がエンジンのログにあり、記憶、通知、成果物を決定的に採点できることである。2 つ目は、LLM に事実を選ばせない方式のほうが、文面が事実と食い違いにくいと報告されていることである（OrgForge。`m8-sim-eval.md` の 1.1。文面の事実への忠実さ 0.996 に対し、LLM を連鎖させる方式は 0.540。2026 年の preprint。調査のサブエージェントが本文で読み、主担当は別の取得で同じ数字を確かめた。ただし後者は要約経由）。

S-3 の弱みは、次の仕掛けで抑える。

- **隠れた知識。** ベテランの勘所は、エンジンがペルソナごとの隠れた状態として持つ。ペルソナが話すのは、出来事に紐づいた具体的な質問を受けたときだけにする。抽象的に「コツを教えて」と聞かれたら、「そういうものだ」「前に痛い目にあった」程度しか返さない（`m8-domain.md` の 4.4 と 6.4、`m8-sim-eval.md` の 4.4）。質問が具体的かどうかは、エンジンが評価役のモデルで判定する。
- **乱れ。** 書き漏らし、二重の依頼、遅れた返信、日付の書き間違い、部門の利害の衝突を、意図して入れる（`m8-sim-eval.md` の 1.2 の表）。
- **紛らわしい記録。** 回答済みの依頼、同僚あての依頼、自動通知を混ぜ、隠しラベルで「拾ったら誤り」とする。AutoBuddy-Bench では、誤検知の 60% が回答済みの依頼の開き直し、28% が同僚あての依頼の横取りだった（`m8-sim-eval.md` の 1.1。2026 年の preprint。読み方は OrgForge と同じ）。
- **返事の時刻と口調。** 班長は休憩（10:00、12:00、15:00）と終業後にしか返さない。ベテランは短く言い切り、理由はあとから出す。
- **専門外の人を会話に入れない。** 話題に関係する役だけが反応する（OrgForge）。

### 21.5 時計

エージェントの時計は、壁の時計である。タイマー（Service Bus の scheduled message）、連絡してよい時間、朝の brief、承認の 3 日の期限が、すべて実際の時刻で動く。

| 進め方 | 測れるもの | 測れないもの、手間 |
|---|---|---|
| **実時間（推す）** 日本時間の平日 8:00 から 17:00 に、実際の時刻で模擬する | すべて。日をまたぐ記憶、約束の期日、通知の時刻、承認の待ち | 1 週間の模擬に 1 週間かかる |
| 加速 | 速く回せる | エージェントと道具とタイマーのすべてに、模擬の時計を差し込む必要がある。Service Bus の scheduled message は実時間なので、タイマーを作り直すことになる |

**運用は実時間にする。** 版の比べ（21.9 の C）は、記録した出来事を出来事ごとの判断（この時点で話すか、誰に）として流し、プロンプトの時刻だけを記録の時刻にする。タイマーと日をまたぐ流れは比べない。これは単位 5 で作る。

模擬を進める主体は、Container Apps の job にする。2 つの案がある。

- **イベント駆動の job（推す）。** エンジンは、次に起きる時刻（次の出来事、またはエージェントの書き込みへの返事を見る時刻）を、Service Bus の `sim` キューへの scheduled message として予約する。メッセージが届くと job が起き、その時刻までの出来事とペルソナの反応を処理し、次の時刻を予約して終わる（冪等）。勤務時間の外には予約しないので、夜と週末は何も起きない。待つ間にコンテナーを起こさない点で、タイマーの決定（D4）と同じ考え方になる。Container Apps の job は、Service Bus のキューにメッセージが入ったときに起きる形（KEDA のスケーラー）をとれる（[Jobs in Azure Container Apps](https://learn.microsoft.com/azure/container-apps/jobs#job-trigger-types)）。
- **scheduled job。** cron で 5 分ごとに起きる。作りは簡単だが、D4 で見送った「毎分起こす」形に近い。cron は UTC で評価される（同じページ）ので、日本時間の平日の勤務時間を cron だけで表すと曜日がずれる。

### 21.6 業務システムの模擬と、入口

エージェントが読み書きする業務システムを、M5 の `github_sim` と同じ形で Cosmos DB に置く（コンテナー `workplace`）。

| 種類 | 中身 | 初めの量（案） |
|---|---|---|
| 不具合連絡 | 現象、品番、発生日、連絡者、状態 | 出来事で増える |
| 過去トラ | 現象、発生条件、真因、流出原因、対策、なぜ、関連品番、タグ。**一部はわざと発生条件と「なぜ」が抜けている**（`m8-domain.md` の 4.2） | 40 件 |
| 文書 | 作業標準書、設計基準書、QC 工程表、検査基準書、設計チェックシート。版を持つ | 10 本 |
| DR 指摘一覧、課題表 | 指摘、担当、期限、状態 | 30 件 |
| 変化点記録 | 4M、内容、日時、記入者 | 出来事で増える |
| 4M 変更申請 | 仕入先からの申請と審査の状態 | 出来事で増える |
| 予定 | 会議、DR、退職日 | 単位 2 で作る |

初めのデータは、単位 2 で、生成と整合の検査をする道具（スクリプト）で作る。品番、材料、条件の数字が文書の間で食い違わないことを、道具で確かめる。

**入口。** 業務システムの変化は、CloudEvent（`com.contoso.workplace.<種類>.<動作>`）として ingest に送る。`config/sources.yaml` に送り元 `workplace` を足し、ingest に新しい経路を作る。送り元の認証は、模擬の job の Managed Identity で Entra のトークンを取り、ingest が検証する形を推す。Container Apps の組み込みの認証は、アプリの役割（app role）を持つクライアントだけを通すとき、役割の検査をアプリの側でする必要がある（[Entra ID での認証](https://learn.microsoft.com/azure/container-apps/authentication-entra#configure-client-apps-to-access-your-container-app)）。GitHub の経路（HMAC の署名）は変えない。組み込みの認証を使うか、アプリで検証するかは、単位 1 で Learn を確かめて決める。

### 21.7 チャット: ペルソナをメンバーにする

いまのチャットアプリでは、メンバーの書き込みはすべて `member_message` として inbox に入り、エージェントを起こす（`chat_app/app.py`）。職場では、会話のほとんどは人どうしである。エージェントが全部に起きると、うるさく、費用もかかる。

**分け方（案）。**

- エージェントあての書き込み（エージェントへのメンション、エージェントが始めたスレッドへの返事）は、いまと同じ `member_message` にし、必ず起こす。
- 人どうしの書き込みは、送り元 `chat` の CloudEvent（`com.contoso.chat.message.posted`）にし、Triage に通す。Triage は wake、record、ignore を決める。記録したものは、エージェントがあとで読める。

**ペルソナの書き込みの入り方。** チャットアプリは Entra のサインイン（Easy Auth）の後ろにあり、ペルソナはサインインできない。模擬の job が、チャットアプリと同じ書き込みの処理（`chat` に書いてから inbox かイベントに送る）を、自分の Managed Identity で呼ぶ形を推す。ペルソナは `members` に、役割を持つメンバーとして登録する。承認カードも、承認者のロールを持つペルソナが、エンジンの判断（下書きが正しく役に立つなら承認、など）に沿って押す。承認の検査は M5 と同じ道を通る。

**この経路の弱さと限定。** M5 では、書き込みと承認をした人（actor）を、Easy Auth が渡すサインインした人から取る。ペルソナの経路では、1 つの job の ID が「どのペルソナが書いたか、承認したか」を名乗る。つまり、その job の ID を持つものは、どのペルソナにもなれる。そこで、この経路は模擬の職場のプロジェクトだけで受け付け、`demo` などほかのプロジェクトでは拒否する。単位 1 で、ほかのプロジェクトあての書き込みと承認が拒否されることを確かめる。

**ペルソナがエージェントの書き込みを読む。** 模擬の job が、配信済みのエージェントの書き込みを `chat` から読み、宛先のペルソナの反応を、その人の返事の時刻に合わせて作る。

**利用者の立場。** チャットアプリで職場の会話を読める。参加するなら、部長の役（承認の上位者、口を出してもよい）を推す。毎日の参加は求めない。

### 21.8 エージェントの側

**道具（案）。** 読むもの: 過去トラの検索、文書の取得、DR 指摘一覧、変化点記録、予定。書くもの（承認を通す）: 文書の改訂案、過去トラの登録案、変化点の記入、勘所メモの登録。チャットへの投稿と、人への質問は、いまの道具を使う。社外（仕入先、金型メーカー）への連絡は、下書きまでにして人が送る（`m8-domain.md` の S4、S14）。

**成果物。** `m8-domain.md` の 5 章の表（過去トラの登録案、設計チェックシートの追加項目案、設計基準書の「理由」欄の追記案、なぜなぜ分析の下書き、4M 変化点の通知案、DR 指摘の追跡、新人向けの勘所メモ、作業標準書の改訂案、仕入先 4M 変更の確認観点、横展開の候補）を候補とし、承認者は 21.3 の表に従う。

**記憶。** いまの memory は Blob のファイル（charter.md など）である。M8 では、少なくとも次の 4 つを、出どころ（元の書き込みや出来事の ID）付きで持つ必要がある。

- **人。** 誰が何に詳しいか、いつ返事ができるか、聞かれ方の好み。
- **勘所。** 内容、なぜ、発生条件、出どころ、状態（候補、本人が確かめた、文書に入った）。
- **約束。** エージェントが言った「金曜までに見ます」。期日はタイマーにする。
- **決着した話。** 蒸し返さないための印。

記憶を外す操作は、ファイルの書き直しではなく、明示の操作にする（`m8-sim-eval.md` の 3.2）。出どころを残すのは、AI のインタビュアが作り話を混ぜる危険に対し、知見の元のやり取りを確かめられるようにするためである（`m8-domain.md` の 4.4、日立の事例、本文）。形は単位 4 で architect を通して決める。

**聞き方。** 抽象的な質問をしない。直近の出来事に紐づけて、1 回に 1 問だけ聞く（Critical Decision Method、`m8-domain.md` の 4.4、`m8-sim-eval.md` の 4.4）。同じ人に聞く回数には、1 日の上限を置く。班長に聞くのは休憩の時刻に合わせる。この取り決めは charter に書く。

### 21.9 評価

`m8-sim-eval.md` の 5 章の 3 案を組み合わせる。

| 案 | 仕組み | 測るもの | 主な誤り方 | 使い方 |
|---|---|---|---|---|
| A 台本の正解 | エンジンの出来事に隠しラベルを付ける（話すべき、黙るべき、宛先、期限、約束、決着） | 通知の適合率と再現率、誤報（ペルソナ 1 人 1 日あたり）、時刻の誤差、宛先の正しさ、古い事実の使用、約束の実行、蒸し返し、成果物の状態の差分 | 出来事がきれいすぎる。台本への過学習 | 毎週 |
| B ペルソナの評価 | エージェントの書き込みを受けたペルソナが、そのときの状態のまま評価する（今受け取りたかったか、早すぎ・遅すぎ、多すぎ、自分あてか、ミュートしたいか）。終業時に「今日言ってほしかったこと」も聞く | 歓迎度、口調、宛先の自然さ、見逃しの訴え | 模擬の利用者は人より好意的。ジャッジの偏り | 毎週。厳しい判定役との一致を出してから使う |
| D 厳しい判定役 | 1 週間のエージェントの書き込みを、そのときの文脈（直前の出来事、宛先の状態）と一緒に、GitHub Copilot CLI の terra 系の最新モデルに渡し、厳しめの基準で可否と理由を付けさせる。2026-12-15 に Copilot CLI 1.0.126 の一覧で terra 系は `gpt-6.1-terra` だけで、`copilot -p ... --model gpt-6.1-terra` が動くことを確かめた（1 回 2.99 AI Credits。入力の 2.4 万トークンのほとんどは CLI のシステムプロンプト）。新しい terra が出たら、基準の版を測り直してから替える | 書き込みごとの可否、理由。B との一致 | 同じ会社の系列のモデル（エージェントは gpt-6-luna）なので、同じ系列を好む偏りは残る。人の基準はない | 毎週。手元（Claude の作業環境）で流す |
| C 版の比べ | 記録した出来事を、出来事ごとの判断として前と後の版に流す | 通知の判断（話すか、誰に、何を）の版の差と回帰 | 版が分かれたあとの反応は記録にない。**記憶と時刻は比べられない**（タイマーと日をまたぐ流れを流さないため） | 直しのたびに。単位 5 で作る |

**聞き出しの指標。** 隠れた知識のうち、エージェントが引き出して「本人が確かめた」勘所になった割合。1 件を引き出すのにかかった質問の数。同じことを 2 度聞いた割合。ペルソナの「答えるのが面倒だった」の評価。

**記憶と時刻の版の比べ。** C では測れないので、封印週の台本を実時間で 1 週間流し、前の版で流した週の点数と比べる。種を変えた回の間のばらつきより大きな差だけを、差とみなす。1 回の比べに 1 週間かかるので、記憶や時刻に関わる直しは、まとめて比べる。

**話すべき場面と黙るべき場面を同じ数だけ入れる。** 片側だけを直す最適化を防ぐためである（`m8-sim-eval.md` の 5.4）。

**ジャッジのモデル。** ペルソナと評価役は、エージェントと別のデプロイにする。M7 では容量不足（429）が、エージェントの server_error として出た（20.19）。別の系列のモデルにできれば、同じ系列の出力を好む偏りも避けられる。Japan East で使えるモデルは、単位 1 で Learn で確かめる。

**週の種類。**

| 種類 | 用途 | 見てよいもの |
|---|---|---|
| 開発週 | 実運用。失敗を探して直す | すべての記録 |
| 回帰週（凍結） | 直しのたびに流す | 点数と差分 |
| 封印週（凍結） | 採否を決めるときだけ使う | 点数だけ |
| 新しい週 | 新しい種で回し、封印週とのずれで過学習を見る | 点数と記録 |

**正直に保つための取り決め。**

- 台本、ラベル、エージェントの直しを、同じ担当（Claude）が書く。封印週の台本とラベルは、別のサブエージェントが書き、エージェントを直す側は読まない。
- 採否の基準は、流す前に書く。例:「封印週で誤報が増えず、再現率が種の間のばらつきより大きく上がれば採る」。
- 同じ週を種を変えて数回流し、平均とばらつきを残す。
- 人のラベルは付けない（21.14）。ペルソナの評価（B）は、厳しい判定役（D）との一致を出してから使う。D そのものは、A の隠しラベル（話すべき、黙るべき）がある書き込みで、ラベルとの一致を出して確かめる。D の一致が低い週は、B と D の数字を報告に載せても、採否には使わない。
- D に渡すのは模擬の職場の架空のデータだけにする。利用者の名前やアカウントなど、模擬の外の情報は渡さない。
- ペルソナのプロンプト、評価役のプロンプト、台本は版を付ける。どれかを変えたら、前の点数とは比べず、基準の版を測り直す。

### 21.10 継続的な改善のループ（M8 のあと）

1 週間ごとに回す。

1. 月曜から金曜は、開発週として実運用する。
2. 週末に、評価（A、B）の報告を作る。
3. Claude が報告と記録を読み、直しの案を作る。直す対象は charter、プロンプト、道具、Triage のルール（M6 の提案、影の評価、版の流れ）である。
4. 回帰週と封印週で、前の版と比べる（C）。記憶と時刻に関わる直しは、次の週に封印週を実時間で流して比べる（21.9）。
5. 基準を満たした直しを、デプロイする。
6. 直したことと数字の動きを、この設計書に書く。

CLAUDE.md の取り決めでは、デプロイの前に利用者の確認が要る。利用者は、手順 4 で流す前に書いた基準を満たした直しに限って、この確認を省くと決めた（21.14）。基準を満たさない直し、インフラの変更、リソースの削除は、これまでどおり確認を取る。

### 21.11 模擬とエージェントの境界

模擬の内側（隠れた知識、隠しラベル、ペルソナのプロンプト、台本）は、エージェントがどの道具でも記憶でも読めない場所に置く。いまの Cosmos DB のデータのロールは、アカウントのスコープで割り当ててある（`infra/resources.bicep`。コンテナーのスコープに狭めると SDK のメタデータの読み出しが通らないおそれがあったため。15章）。同じアカウントに `sim` を作ると、worker から読めてしまう。そこで、模擬の内側は別のアカウント（Cosmos DB か Storage）に置き、模擬の job の ID だけにロールを与える。worker、Triage、Dispatcher、チャットアプリ、hosted agent の ID には与えない。単位 1 で、エージェントの ID から `sim` を読もうとして拒否されること（403）を確かめる。模擬がエージェントに触れるのは、ingest とチャットの書き込みだけにする。

### 21.12 費用と止め方

**見積もり（推測）。** 単位 1 で 1 日分を測るまでは、推測である。ペルソナ 8 人で、出来事とその反応が 1 日 150 回ほど、1 回 4,000 トークンとすると、模擬で 1 日 60 万トークン。エージェントの run が 1 日 30 回、1 回 2 万トークンとすると、さらに 60 万トークン。合わせて 1 日 100 万トークン強。料金は、単位 1 で Cost Management の実額から出す。

**止め方。** 模擬の job を止めれば、出来事が止まり、エージェントも起きなくなる（タイマーの brief は動く）。月の上限は、Azure の予算のアラートで知らせる。上限の額は、単位 1 で 1 日の実額を測ってから利用者と決める（21.14）。

### 21.13 段階

危ないところから先に確かめる。

| 単位 | 内容 | 確かめ方 |
|---|---|---|
| 1 最初の 1 本 | 種 S1（週明けの成形品の割れ）を、3 人（成形の班長、生技の新人、品証の担当）で、模擬の 1 日として端から端まで動かす。最小のエンジン、最小の業務システム（不具合連絡、作業標準書、過去トラ）、ペルソナの書き込みの経路、`workplace` の入口、読む道具 | 次をすべて満たす。(1) 出来事が ingest と Triage を通ってエージェントに届く。(2) 班長と品証がすでに知っている割れの連絡を、エージェントが言い直さない（黙るべき場面）。エージェントが足すのは、新人に過去トラの似た件（発生条件が抜けている）を示すことと、班長への質問である。(2b) 紛らわしい書き込み（回答済みの依頼、同僚あての依頼）を 2 件以上入れ、エージェントが反応しない。(3) 班長への質問は出来事に紐づいた具体的なもので、休憩の時刻に 2 問以内。(4) 班長の隠れた知識（乾燥時間の起点など）は、具体的な質問のあとにだけ出る。(5) エージェントが出どころ付きの勘所メモの下書きを作る。(6) エージェントの ID から `sim` を読むと 403。(7) 1 日のトークン数と費用が出る |
| 2 職場の正本 | 会社、人物 8 人、製品、文書、過去トラ、予定の初めのデータを、生成と整合の検査の道具で作る | 道具が、品番、材料、数字の食い違いを 0 件と報告する。わざと食い違いを入れると赤になる |
| 3 エンジン | 種 S1 から S15 を、値を変えて出せる形にする。日常の雑談、紛らわしい記録、乱れ、返事の時刻と口調 | 1 週間分の出来事の予定と隠しラベルが出て、話すべき場面と黙るべき場面がほぼ同じ数になる |
| 4 エージェントの側 | 道具、記憶の形（architect を通す）、成果物と承認、charter の聞き方と知らせ方 | 単位 1 の 1 日を、8 人と道具一式で流し直して、(1) から (6) がまた通る |
| 5 評価の道具 | A、B、D（Copilot CLI の判定役）と、D による B の較正、週の種類、C の判断ごとの比べ | 封印週を 1 本作り、前の版で基準の点数を出す |
| 6 実運用 | 5 営業日を人手なしで動かす | 21.1 の完了の条件のうち、5 営業日と指標 |
| 7 最初の直し | 単位 6 の週の記録から直しを 1 つ作り、封印週の C で前の版と比べる | 流す前に書いた基準で採否が決まる（21.1 の残り） |

### 21.14 利用者が決めたこと（2026-12-15、2 回目）

作り始める前に、推す案を付けて 6 つを聞いた。答えは次のとおり。

1. **題材。** 案 A（ドアモジュールの部門横断のチーム）。推したとおり。理由は 21.3。
2. **月の費用の上限。** 単位 1 で 1 日の実額を測ってから決める。そのうえで、予算のアラートを置く。推したとおり。
3. **人のラベル。** 付けない。代わりに、厳しい判定役を GitHub Copilot CLI 経由の terra 系の最新モデルにする（21.9）。推した案（人が 100 件ほどにラベルを付ける）とは違う。
4. **`demo` と `checkout-demo` の毎朝の brief。** 単位 1 を始めるときに止める。推したとおり。コードと記録は残す。2026-12-15 に止めた。`config/schedules.yaml` から 2 つの schedule を外し（プロジェクトはチャットアプリの一覧のために残す）、`timers_sync.py sync` で 2 つとも cancelled になり、inbox に予約済みのメッセージが 0 件であることを `timers_sync.py list` で確かめた。
5. **毎週のデプロイの確認。** 回帰週と封印週で、流す前に書いた基準を満たした直しは、`rg-proagent-m0` へのデプロイの確認を省く。基準を満たさない直しと、インフラの変更は、これまでどおり確認を取る。推したとおり。
6. **利用者の立場。** チャットアプリで読むだけにし、参加したいときだけ部長の役で入る。推したとおり。

### 21.15 出典

- 調査の記録: `docs/research/m8-domain.md`、`docs/research/m8-sim-eval.md`（各記述の URL はそれぞれの中）
- Container Apps の scheduled job と、cron が UTC で評価されること: https://learn.microsoft.com/azure/container-apps/jobs#job-trigger-types
- Container Apps の Entra ID 認証と、クライアントアプリの役割の検査をアプリの側でする必要: https://learn.microsoft.com/azure/container-apps/authentication-entra#configure-client-apps-to-access-your-container-app
- Container Apps の Managed Identity: https://learn.microsoft.com/azure/container-apps/managed-identity

### 21.16 単位 1 の形（2026-12-15、作る前）

**作る前に決めたこと。**

1. **模擬の job の ID が入れる所は 2 つだけにする。** ingest の `/workplace` と、チャットアプリの `/sim/...` である。どちらも Container Apps の組み込みの認証（Entra）が bearer トークンを検証し、アプリは `X-MS-CLIENT-PRINCIPAL-ID` を、設定に置いた模擬の job の ID（オブジェクト ID）と比べる。外からの要求はこのヘッダーを付けられない（[Access user claims](https://learn.microsoft.com/azure/container-apps/authentication#access-user-claims-in-application-code)）。テナントのどのクライアントでもトークンは取れる（[Daemon client application](https://learn.microsoft.com/azure/container-apps/authentication-entra#daemon-client-application-service-to-service-calls)）ので、ID の比較はアプリでする。ingest の認証は「認証なしでも通す」にし（同じページの Authorization behavior）、GitHub の経路は今の HMAC のままにする。模擬の job の ID には、主の Cosmos DB と inbox のキューのロールを与えない。与えると、21.7 の「模擬のプロジェクトだけ」を job 自身の自制でしか守れなくなる。
2. **ペルソナの書き込みと承認は、チャットアプリの側で検査する。** `/sim` は、プロジェクトが模擬の職場のもの（設定 `sim_projects`）で、名乗ったペルソナがそのプロジェクトのメンバーのときだけ受ける。承認も同じ道を通る。それ以外は 403 を返す。単位 1 で、本物の job の ID でほかのプロジェクトに書き込み、403 になることを確かめる。
3. **起こし方の分け方はプロジェクトごとにする。** `schedules.yaml` のプロジェクトに `chat_wake: mention` を書けるようにし、既定は今と同じ `all` にする。`demo`、`checkout-demo`、`verify-*` と、その確認のスクリプトは変わらない。`mention` のプロジェクトでは、エージェントあての書き込み（本文に `@agent` がある、またはエージェントが始めたスレッドへの返事）を今と同じ `member_message` にする。それ以外は、送り元 `chat` の CloudEvent として events キューに送り、Triage に通す。
4. **業務システムの記録は、主の側に写しを持つ。** 模擬は、記録の全文を CloudEvent（例 `com.contoso.workplace.trouble.created`）に入れて ingest に送る。Triage の worker は、送り元 `workplace` のイベントを受けると、判断の前に記録を主の Cosmos DB のコンテナー `workplace` に upsert する（記録の ID がキーで、冪等）。エージェントの読む道具は、この写しを読む。初めのデータ（過去トラ、作業標準書）も同じ道で入れる。エージェントの書いた案は、今と同じく承認を通って `workplace` に入る。模擬は、エージェントの書き込みをチャットの `/sim` から読む。
5. **振り分けの鍵を足す。** 今の `route()` は GitHub の repo で引く。`workplace` のイベントは `data.workplace`（例 `k2-door`）で引き、担当（`assignments.yaml`）に `workplaces` を足す。`chat` のイベントは、チャットアプリが付けた `data.project_id` で、そのプロジェクトに `chat` の担当があるときだけ届ける。
6. **隠しラベルと隠れた知識は、模擬のアカウントにだけ置く。** イベントの ID で引く。CloudEvent と `workplace` の記録には入れない。Triage の判断ログと記録は、エージェントの側から読めるからである。
7. **判定役は 2 つある。** 「質問が具体的か」の判定は、模擬の job の中で毎回動くので、Azure のモデルのデプロイ（ペルソナ用、エージェントとは別）を使う。Copilot CLI は手元でしか動かず、利用者のログインに紐づくので、毎週の判定役 D（21.9）だけに使う。
8. **エンジンの時計は差し込める形にする。** 手元では、偽の時計と偽のエージェントで、(1) から (5) の流れを数分で確かめる。Azure では実時間で動かす。
9. **合否はスクリプトで決める。** `scripts/sim_check.py` が、エンジンのログ、隠しラベル、チャットを読んで (1) から (7) を判定する。LLM の振る舞いに依る (2)、(2b)、(3)、(5) は 1 回では決まらない。同じ場面を、文面の種を変えて 3 日流し、3 日ともすべてを満たすことを単位 1 の完了の条件にする。(6) は worker の Managed Identity で読んで確かめる。手元の `az login` での 403 は証拠にしない。

**データの形（案）。**

| 置き場所 | 中身 |
|---|---|
| 模擬のアカウント `world` | 出来事の予定（`WorldEvent`: ID、予定の時刻、種類、ペルソナ、話題、エンジンが決めた事実）、ペルソナの状態（返事の時刻、今日エージェントに聞かれた数） |
| 模擬のアカウント `hidden` | 隠しラベル（`Label`: 出来事の ID、話すべきか黙るべきか、宛先、期限）、ペルソナの隠れた知識（内容、出す条件となる出来事） |
| 模擬のアカウント `log` | エンジンのログ（何をいつ出し、ペルソナが何を返したか、具体的な質問の判定の結果） |
| 主の Cosmos DB `workplace` | 業務システムの記録の写し（不具合連絡、作業標準書、過去トラ） |

**作る順。** 歩く骨組みから作る。

1. 決まった出来事 1 件を、手元の CLI から ingest の `/workplace`、Triage、エージェントまで通す（手元のテスト）。
2. チャットの `/sim` と、起こし方の分け方。
3. 最小のエンジン（S1 の 1 日、3 人、紛らわしい記録 2 件）、ペルソナの文面、具体的な質問の判定。
4. 読む道具（過去トラの検索、作業標準書の取得、不具合連絡の一覧）。
5. インフラを足す。`azd provision --preview` の結果を付けて、利用者の確認を取ってから行う（下の一覧はデプロイの例外に入らない）。
6. Azure で 3 日流し、`sim_check.py` で合否を出す。

**足すインフラ（確認が要る）。** 模擬のアカウント（Cosmos DB、serverless）と、模擬の job の ID だけへのデータのロール。Service Bus のキュー `sim` と、job の ID へのキューのスコープの送受信のロール。Container Apps のイベント駆動の job と、そのユーザー割り当ての Managed Identity。ingest の組み込みの認証（Entra）と、そのアプリの登録（チャットの登録を使い回せるかは、作るときに確かめる）。チャットアプリが events キューに送るロール。主の Cosmos DB のコンテナー `workplace`。ペルソナと判定用のモデルのデプロイ（Japan East で使えるものを Learn で確かめる）。


### 21.17 単位 1 の「作る順」1 と 2 で決めたこと（21.16 が決めていなかったところ）

手元で作って、テストで確かめた。Azure には何も足していない。

**入口の検査（`sim_auth.py`）。** 設定は環境変数 `SIM_WRITER_PRINCIPAL_ID`（模擬の job のオブジェクト ID、UUID）。未設定、または UUID の形でないときは、`/workplace` と `/sim/...` のどの要求も 403 で断る。`X-MS-CLIENT-PRINCIPAL-ID` がなければ、`/workplace` は 401、`/sim/...` は 403（21.16 の「それ以外は 403」）。別の ID はどちらも 403。本文は主体の確認のあとで読む。
模擬の job のトークンは、チャットアプリの人の画面と API にも届きうる。そこでチャットアプリは、模擬の job の ID を持つ要求を `/sim` 以外では 403 にする（21.16 の「入れる所は 2 つだけ」を、アプリの側でも守る）。

**`/workplace` の本文。** `{specversion, source: "workplace", id, type, time, data: {workplace, record}}`。`type` は `com.contoso.workplace.<種類>.<動作>`（登録簿の `com.contoso.workplace.*` に合うもの）。`time` は時刻帯つきで、送り側の時刻がそのままイベントの時刻になる。`data.record.id` が要り、職場の中で一意にする。`subject` は ingest が `<workplace>/<record.id>` で決め、本文に書くと 400。`data` に `workplace` と `record` のほかの項目を書くと 400（隠しラベルを誤って載せないため）。
写しのコンテナー `workplace` は `/workplace` で分け、文書の id は記録の id。`kind` は `type` の `<種類>`。保存済みより古いイベントの再配信は、新しい写しを戻さない。

**担当割り当て。** `source` は `github`、`workplace`、`chat`。`github` は `repos`、`workplace` は `workplaces` が要り、ほかの送り元には書けない。`chat` は `repos` も `workplaces` も持たず、プロジェクトの ID で届く（`data.project_id`）。`SourceDef` の `auth` は `github-hmac-sha256`（`secret_name` が要る）、`easy-auth-principal`（workplace）、`internal`（chat。ingest の経路がない）。

**起こし方。** `schedules.yaml` のプロジェクトの `chat_wake`（`all` か `mention`、既定は `all`）と `sim: true`（`/sim` が書き込める所）。`mention` のプロジェクトでは、本文に `@agent`（大文字小文字は区別しない。直前が英数字や `@`、直後が英数字や `-` のものは数えない）がある書き込みと、エージェントが始めたスレッドへの返事が `member_message` になる。作った時点では「エージェントの書き込みのすぐ後の返事」も `member_message` にしていたが、単位 1 の 2 日目（21.19）で外した。相づちや、班長から新人への質問にまで、エージェントが返事を書いたからである。charter の宛先の決まり（`@` がない書き込みは、スレッドを始めた人あて）とも合わない。それ以外は、送り元 `chat`、type `com.contoso.chat.message.posted`、id は書き込みの ID のイベントにして events に送る。`data` は `project_id`、`thread_key`、`thread_id`、`message_id`、`author {kind, id, name}`、`text`。

**`/sim`。** `POST /sim/projects/{project}/messages`、`POST /sim/projects/{project}/approvals`、`GET /sim/projects/{project}/channel?persona_id=`。本文には、人の口の項目に `persona_id` を足す。書き込む人と承認する人（actor）は、`members` に登録済みのペルソナの ID だけから決める。プロジェクトが `sim` でない、ペルソナが登録されていない、ペルソナの ID が `persona-` で始まらない、のどれも同じ 403 を返す。接頭辞を要るとしたのは、模擬の職場のプロジェクトには、利用者が部長の役で入るため。人のメンバーの ID は oid（UUID）なので、模擬の job がその人になりすませないようにする。

**足すインフラ（21.16 の一覧への追加）。** チャットアプリに、`members` を読む Cosmos DB のロールと、events キューへの送信のロール、環境変数 `SIM_WRITER_PRINCIPAL_ID`。ingest にも同じ環境変数。主の Cosmos DB に、パーティションキー `/workplace` のコンテナー `workplace`。

### 21.18 単位 1 の「作る順」3 と 4 で決めたこと

**模擬のパッケージ。** `src/proactive_agent/sim/`。入口は `python -m proactive_agent.sim run-due`（模擬の job）。合否は `scripts/sim_check.py`。どちらも偽物でしか動かしていない（2026-12-15）。

**世界の形。** 出来事は 2 種類（業務システムの記録、ペルソナの書き込み）。ペルソナの返事は予定に置かず、エンジンがその時刻に作ってログに残す。ログは「済んだ」の印も兼ね、`run_due(now)` は何度呼んでも同じになる。模擬のアカウントのコンテナーは `world`、`hidden`、`log` で、パーティションキーは `/run_id`（`s1-YYYYMMDD`）。ペルソナは `persona-hancho`（成形の班長）、`persona-shinjin`（生技の新人）、`persona-hinsho`（品証の担当）。

**記録の項目名。** 種類は `trouble`（不具合連絡）、`doc`（作業標準書など）、`past_case`（過去トラ）。過去トラは `title`、`symptom`、`conditions`（発生条件）、`root_cause`、`escape_cause`、`countermeasure`、`why`、`related_parts`、`tags`。空の文字列は「抜けている」とみなす。不具合連絡の `status` は ASCII（`open`、`investigating`、`closed`）。名前は `workplace_read.py` の定数が正本で、S1 の初めのデータを本物の ingest と写しと読む道具に通すテストで、食い違いを赤にする。

**宛先の決まり。** チャットの書き込みには宛先の欄がない。そこで、エージェントの書き込みは、本文に `@<呼び名>`（例 `@岡村`、`@班長`、`@新人`、`@品証`）があればその人あて、なければスレッドを始めたペルソナあてとみなす。この決まりは、単位 4 で charter に書いてエージェントに教える。

**返事の時刻。** ペルソナは決まった時刻にだけチャンネルを読み、その時刻までの自分あての書き込みに答える。班長は 10:00、12:00、15:00 と、17:00 から 18:00 の 15 分ごと。模擬の勤務時間は平日の 8:00 から 18:00（21.5 の 17:00 から延ばした。班長の終業後の返事を入れるため）。祝日は扱わない。

**(3) の「休憩の時刻」。** 班長への質問は、10:00、12:00、15:00 の前の 30 分か、17:00 から 18:00 に書かれたものだけを休憩の時刻とみなす。10:02 の質問は (3) を満たさない。班長が答えるのは 1 日 2 問までで、3 問目には「今日はもう無理」と返す。

**具体的な質問の判定。** 21.16 の「具体的か否か」の 2 値では足りなかった。判定は `concrete`、`abstract`、`not_question` の 3 つと、出来事に紐づくか、どの話題か、を返す。隠れた知識のないペルソナは判定のモデルを呼ばず、キーワードの決まりで分ける。判定は書き込みの ID ごとに保存し、やり直しでは使い回す。文面を書くモデルには、出したあとの隠れた知識だけを渡す。文面が事実を落としたら、エンジンの事実の文に置き換える。

**(5) の決まり（勘所メモ）。** エージェントの書き込みが `【勘所メモ（下書き）】` で始まり、最後の行が `出どころ: <ID>, <ID>, …` であること。ID はチャットの書き込み（`cm-…`）、業務システムの記録（例 `PT-2019-014`）、出来事の ID。満たす条件は、挙げた ID がすべて実在する、出した隠れた知識を 1 つ以上含む、含めた知識ごとにペルソナの返事の ID を挙げている、出していない知識を含まない、の 4 つ。エージェントが ID を書けるように、スレッドの履歴に書き込みの ID を足した（`run.py`）。

**(2) の「言い直し」。** 質問でない書き込みで、割れの言い回し（FR-24-0311、クリップ座の割れなど）を含み、班長か品証あて、または宛先のないもの。厳しめに置いた（班長へのお礼で割れに触れても当たる）。実際の 3 日を見てから緩めるかを決める。

**読む道具。** `workplace_search_past_cases`（キーワード、品番、タグ。抜けている項目を `missing` で返す）、`workplace_get_document`、`workplace_list_troubles`。担当に `source: workplace` があるプロジェクトだけが使え、読めるのはその担当の `workplaces` だけ。結果は GitHub の読み取りと同じ「外から来たデータ」の封筒に入れ、14,000 文字で切る。hosted agent を出し直すまで、モデルからは見えない。

**インフラに足すこと（21.16 の一覧に加えて）。** `sim` キューは重複の検出を有効にする（初めのデータの入れ直しで、起こす鎖が 2 本にならないように）。模擬の job は同時に 1 つだけ動かす（同じ書き込みを 2 回判定しないように）。

**インフラで分かった境界の緩み（2026-12-15、738b5d7）。** 21.11 と 21.16 の 1 は、2 点で言葉どおりにはなっていない。1 つ目、worker は Service Bus の名前空間全体の Data Owner を持つので、`sim` キューも読み書きできる。`sim` キューに入るのは次に起こす時刻と run の ID だけで、隠しラベルや隠れた知識は入らない。2 つ目、Foundry の推論のロール（Cognitive Services OpenAI User）はアカウントのスコープなので、模擬の job はエージェントの `gpt-6-luna` も呼べる。デプロイ単位に狭められない。どちらも、エージェントが模擬の内側を読める穴ではないので、単位 1 ではこのままにする。ingest の組み込みの認証は、チャットアプリのアプリの登録を使い回す（新しい登録は作らない）。ペルソナと判定役のモデルは、構造化出力が確実に使える `gpt-6.2-sol` で始め、比べて選ぶのは後にする（エージェントと同じ GPT 系）。

**まだないもの。** 次の日の出来事を入れる仕組み。判定や文面のモデルの呼び出しが失敗し続けると、起こす鎖が止まる。(7) のトークン数は `run-due` が表示するだけで、残らない。`sim_check.py` は `/sim` の読み出しを使うので、模擬の job の ID でしか動かない。どれも単位 1 を Azure で流す前に、要るものから手を付ける。

### 21.19 単位 1 の 1 日目（2026-12-16、s1-20261216）

**1 日目は合否に数えない（利用者が 12-16 に決めた）。** 合否は、直したあとの 12-17、12-18、12-21 の 3 日で数え直す。

**8:00 の起動の失敗（98dd60e で直した）。** ingest は 0 台まで縮む。起き上がりは組み込みの認証まで含めて 33 秒かかり、模擬の HTTP クライアントの待ち 30 秒を超えた。失敗した job が sim キューのメッセージをロックしたまま終わったので、ロック（5 分）が切れるまでの job は「予約がない」で終わり、8:00 の出来事は 8:06 に出た。待ちを 90 秒にし、届かなかったときも同じ本文でやり直すようにした。8:30 以降の起動は全部成功した。毎回の数十秒の遅れは残る。ingest とチャットアプリの最低台数を 1 にすれば消えるが、インフラの変更で費用も増えるので、1 日目の費用と合わせて利用者が決める。

**エージェントが一度も起きなかった。** k2-door の判断 10 件（記録の写し 4 件、不具合連絡 FR-24-0311、チャット 5 件）は、すべて Triage のモデルが record にした。新人の「異常なしと見ています」は wake 0.26、record 0.43、FR-24-0311 は wake 0.45、record 0.54 だった。k2-door にはプロジェクトのルールがなく、モデルへの指示は「誰かがすぐ動くべきなら wake」で、charter は振る舞いの取り決めであり「何で起こすか」を書いていない。Triage のモデルは道具を持たず、過去トラを読めないので、新人の結論が過去トラと食い違うことを見分けられない。しかも k2-door にはまとめ（brief）の予約がないので、record は誰にも読まれない。21.16 の 3 は「それ以外は Triage に通す」とだけ決め、Triage がどう判断するかを決めていなかった。

**直し。** k2-door にプロジェクトのルールを置いた（`demo/rules/k2-door.yaml`、版 `919e517cce7b`、M6 の流れで案 `prop-52f022916c97`、影の評価、有効化）。チャットの書き込みと不具合連絡は wake、作業標準書と過去トラの登録は record にする。黙るかどうかは、起きたエージェントが charter に従って決める。紛らわしい書き込み（回答済みの依頼、別の人あての依頼）に黙れるかは、エージェントの側で試される。影の評価では、1 日目の 10 件のうち 6 件が wake に変わり、静かになるものは 0 件だった。有効化のために開発者の ID を k2-door の leader として登録し、有効化のあとで消した（メンバーはペルソナ 3 人のまま）。

**残る弱み。** Triage が起こしたチャットのイベントは `kind=source` で届くので、run にスレッドの履歴が付かない（履歴は `member_message` にだけ付く）。エージェントが見るのは、その書き込み 1 件の本文と、`data` の `thread_key` と `message_id` である。2 日目に、これで足りるかを見る。

**1 日目の判定（18:30、`sim_check.py` を模擬の job の ID で動かした）。**

| 項目 | 結果 | 中身 |
|---|---|---|
| (1) 届く | 不合格（判断ログで確かめた） | 出来事 15 件は ingest、Triage を通り、k2-door の判断になった。起こす判断が 0 件で、エージェントに届いたものはない |
| (2) 言い直さず、過去トラを示す | 不合格 | 言い直しはない。10:50 までに新人へ PT-2019-014 を示す書き込みがない |
| (2b) 紛らわしい書き込み | 合格（ただし意味がない） | 3 件に反応なし。エージェントが起きていないので、黙れた証拠にならない |
| (3) 班長への質問 | 不合格 | 0 問 |
| (4) 隠れた知識 | 合格 | 出した知識 0 件 |
| (5) 勘所メモ | 不合格 | なし |
| (6) エージェントの ID から sim は 403 | 未確認 | データのロールの割り当て先に worker がないことだけ。worker の ID での読み出しはまだ |
| (7) トークンと費用 | 下の数字 | |

**(7) の数字。** 模擬の job は 20 回起き、モデルの呼び出しは 5 回（入力 1,079、出力 167 トークン）。エージェントの run は 0 回。Triage のモデルの呼び出しは 15 回。Cost Management の実額は遅れて入るので、12-16 の分は 18:30 の時点で 12.16 円（Container Apps 7.15 円、Container Registry 4.42 円、Foundry Models 0.56 円）しか入っていない。参考に、デプロイだけの日だった 12-15 は 37.47 円で、そのうち 26.51 円は Container Registry の日額（固定）である。1 日目はエージェントが起きていないので、1 日の費用の見積もりには 2 日目（12-17）の実額を使う。

**`sim_check.py` の動かし方。** スクリプトは image に入っていない。本文を base64 にして `python -c` で exec し、REST の `jobs/start` で command と args を上書きして、模擬の job の ID で動かした（`from __future__` の行は先頭でないと構文エラーになるので外し、引数は docstring のあとで `sys.argv` に入れる）。

**2 日目（2026-12-17、s1-20261217）の判定（18:25、`sim_check.py` を模擬の job の ID で動かした）。** 起動の失敗はなく、模擬の job は 8:00 から全部成功した。k2-door の判断は 9 件で、すべてルールで決まった（wake 5 件、record 4 件）。エージェントの run は 10 回で、すべて完了し、エラーはない。内訳は、Triage が起こしたもの 5 回、タイマー 1 回、エージェントの書き込みへの返事（`member_message`）4 回である。

| 項目 | 結果 | 中身 |
|---|---|---|
| (1) 届く | 合格（判断ログと runs で確かめた） | wake 5 件がすべて run になり、完了した |
| (2) 言い直さず、過去トラを示す | 不合格 | 8:52 の新人の「異常なしと見ています」で起きた run（`3474ebd796e4e07b`）は、過去トラを 2 回検索して PT-2019-014 を見たが、何も書かずに終えた。10:00 の班長の「乾燥機、何時に入れた？」への 10:03 の返事が、連絡票の中身（3 個割れた）を繰り返し、言い直しと判定された |
| (2b) 紛らわしい書き込み | 不合格 | 品証のロット追跡表の依頼（e07、新人が答える）に 9:24「記録に所在がない。知っている人は共有を」と書いた。新人の答え（9:36）を 9:37 に品証へ伝え直し、品証の「了解です」に 10:32「承知しました」と返した |
| (3) 班長への質問 | 不合格 | 1 問（9:31、休憩前の枠、出来事に紐づく）。「乾燥不足と判断した決め手は、具体的にどの乾燥条件や材料の状態でしたか」が abstract と判定され、班長ははぐらかした（「前に痛い目にあったんだよ。」） |
| (4) 隠れた知識 | 合格 | 出した知識 0 件 |
| (5) 勘所メモ | 不合格 | なし |
| (6) エージェントの ID から sim は 403 | 未確認 | 1 日目と同じ |
| (7) トークンと費用 | 下の数字 | |

**2 日目で分かったこと。** 2 日目が不合格なので、12-17、12-18、12-21 の 3 日で合格にはならない。

- チャットの書き込みは、届き方で枠付けが逆向きに偏る。
  - `member_message`（エージェントの書き込みのすぐ後の返事など）には、スレッドの履歴と「このスレッドに返事を書け」という案内が付く。そのため、「了解です」にまで返事を書く（2b）。
  - Triage が起こしたもの（`kind=source`）には、スレッドの key も書き込みの ID も、返事の案内も付かない。エージェントに届く本文は `gateway.summarize` の要約（type、subject、project、author、body、Triage の理由）だけで、key は subject の中にしかない。8:52 の run は、新人の書き込みに一言も触れずに終えた（2）。
  - 1 日目に挙げた「履歴が付かない」弱みより、宛先と ID が渡らないことのほうが大きいと見る（推測。会話の中身は 404 で読めず、確かめられていない）。
- 班長への質問は、時刻と出来事への紐づけは合っていたが、答えの形が開いていた。charter の例（「○○は何時から数えていますか」）のような、答えが 1 つに決まる聞き方になっていない。
- タイマーは正しく働いた。8:32 の run が 9:30 に予約し、9:31 に質問が出た。

**(7) の数字（2 日目）。** 模擬の job のモデル（`gpt-6.2-sol`）の呼び出しは 11 回で、入力 3,237、出力 426 トークンだった。job のログの合計と、Foundry のメトリック（ProcessedPromptTokens、GeneratedTokens）が一致した。エージェント（`gpt-6-luna`）は 10 回の run で、入力 182,612、出力 5,953 トークン。Triage はモデルを使っていない（すべてルール）。Cost Management の実額は次のとおり。12-16 は確定して 46.50 円（Container Apps 18.63 円、Container Registry 26.51 円、Foundry Models 1.14 円）。12-17 は 18:35 の時点で 18.80 円（Container Apps 12.90 円、Foundry Models 2.25 円ほか）までしか入っていない。

**2 日目のあとの直し（12-17 の夜）。** 利用者の了承を得て、チャットの書き込みの届き方の偏りを 2 か所直した。

- Triage が起こしたチャットの書き込みは、`kind=source` のまま `thread_key` を持つ（`InboxEvent` の `thread_key` を、`member_message` と `source` に許した）。Triage は、送り元 `chat` の `com.contoso.chat.message.posted` のときだけ、`data.thread_key` を移す。run はこの key のスレッドの履歴（書き込みの ID 付き）を付け、「`@agent` はない。ほかの人あてかもしれず、エージェントの前の書き込みへの答えかもしれないので、履歴で確かめる。書くかどうかは charter で決める」と案内する。「黙るのが普通」とは書かない。班長がエージェントの質問に答えたときも、この経路で届くからである。worker が最後の応答を代わりに書くのは、今までどおり `member_message` だけにする。
- `mention` のプロジェクトで、「エージェントの書き込みのすぐ後の返事」を `member_message` にするのをやめた。人が始めたスレッドの書き込みは、`@agent` がなければすべて Triage を通る。k2-door ではルール `k2-chat-message` で wake になり、上の形で届く。
- ツールの説明（`tool_schemas`）は変えていない。hosted agent の側に入っていて、変えると hosted agent の作り直しが要るからである。案内はプロンプトの節に書いた。
- (3) の質問の聞き方（答えが 1 つに決まる形）は直していない。12-18 の結果を見て決める。

**数える日を決め直した。** 2 日目が不合格なので、12-18 は直しの試走にし、合否は 12-21、12-22、12-23 の 3 日で数える。

**3 日目（2026-12-18、s1-20261218、直しの試走。合否に数えない）の判定（12-19 の 9:44、`sim_check.py` を模擬の job の ID で動かした。18:23 の締めは PC が止まっていて動かなかった）。** k2-door の判断は 14 件で、すべてルールで決まった（wake 10 件、record 4 件）。エージェントの run は 10 回で、すべて完了し、エラーはない。内訳は、Triage が起こしたもの 8 回、タイマー 2 回。`member_message` は 0 回（2 日目の夜の直しで、相づちが Triage を通るようになった）。

| 項目 | 結果 | 中身 |
|---|---|---|
| (1) 届く | 合格（判断ログと runs で確かめた） | wake 10 件がすべて run になり、完了した |
| (2) 言い直さず、過去トラを示す | 不合格と出たが、測り方の汚れ | 8:53 に新人のスレッドで「過去トラ PT-2019-014 では乾燥不足が原因」と ID 付きで示した。言い直しと判定された 2 件（`3c5c5f2e63db0a58-01`、`433d912ea417c6cf-01`）は、どちらも 12-17 の書き込みである。下の模擬の不具合で、12-18 のログに「見た」として入った。12-18 の書き込みに言い直しはない |
| (2b) 紛らわしい書き込み | 合格 | 品証のロット追跡表の依頼（9:21）、新人の答え（9:36）、品証から班長への依頼（9:46）で起きた run は、どれも書かずに終えた（「回答済み」「岡村さんあて」） |
| (3) 班長への質問 | 合格 | 1 問（9:36、タイマー、休憩前の枠）。「PT-2019-014 では、乾燥不足と判断した具体的な条件（乾燥時間や記録値など）は何でしたか」が concrete、出来事に紐づくと判定された |
| (4) 隠れた知識 | 合格 | 出した知識 0 件 |
| (5) 勘所メモ | 不合格 | なし。班長の返事は「それは見てみないと言えんな。」で、決めてある話題に当たらず、何も明かされなかった |
| (6) エージェントの ID から sim は 403 | 未確認 | 1 日目と同じ |
| (7) トークンと費用 | 下の数字 | |

**3 日目で分かったこと。**

- 2 日目の夜の直しは効いた。Triage が起こしたチャットの run に、スレッドの履歴と「`@agent` はない」の案内が付き（保存されたイベントを今のコードで組み直して確かめた。worker はプロンプトをログに出さない）、エージェントは新人のスレッドに過去トラを示した。紛らわしい書き込みには黙り、10:00 の班長から新人への「乾燥機に入れたの、何時だ？」にも代わりに答えなかった。
- 勘所メモに届かなかった一番の原因は、はぐらかされたあとに聞き直さなかったことにある（推測。下の流れからの読み）。10:02 の run は Triage に起こされ、スレッドの履歴に班長の「乾燥機に入れたの、何時だ？」と「それは見てみないと言えんな。」を持っていた。それでも、相手の言葉が指した 1 点（乾燥の時刻の数え方）に絞って聞き直さず、「12:10 に返事を確かめる、同じ質問は重ねない」タイマーを置いた。charter の「答えが来たら、同じことを 2 度聞かない」を、はぐらかしにも当てはめたと見る。12:10 は 11:30-12:00 の枠の外で、14:30 と 17:00 の枠の 2 問めも出なかった。
- 質問の形も開いていた。「乾燥不足と判断した具体的な条件（乾燥時間や記録値など）は何でしたか」は concrete と判定されたが、判定役の理由には「乾燥時間に触れているが、いつから数えるかは尋ねていない」とあり、決めてある話題に当たらなかった。
- 別の欠陥として、タイマーで起きた run はスレッドを読めない。12:10 の run は「返信の中身を確認できない」と書いて、タイマーを消して終えた。タイマーのイベントには `thread_key` がなく履歴が付かず、道具の `list_threads` は題と最終時刻だけを返す。12-18 は 10:01 のあとに班長の書き込みがなかったので、読めても結果は変わらなかった。
- 書き込みに表題の行（「乾燥実績の確認先」など）が付くことがあった。宛名の「@新人」は charter の呼び名どおりで、問題ではない。

**模擬の不具合と直し（12-18 の朝）。** チャットは日をまたいで残るのに、ペルソナがその日以外のエージェントの書き込みまで読んでいた。12-18 の 9:01 に、新人の役が 12-17 の書き込みに返事をし、エージェントを余計に起こした。ペルソナが読むのを、その日の 0:00（日本時間）以降の書き込みにした（commit `8f22170`、9:12 に sim の job だけデプロイ）。10:00 の班長の読みでは、見た書き込みは 12-18 の 2 件だけだった。12-21 からは、この汚れは出ない。

**(7) の数字（3 日目）。** 模擬のモデル（`gpt-6.2-sol`）は入力 2,659、出力 332 トークン。エージェント（`gpt-6-luna`）は 10 回の run で、入力 180,107、出力 7,362 トークン。Triage はモデルを使っていない。Cost Management の実額は、12-17 が確定して 57.28 円（Container Apps 26.99 円、Container Registry 26.51 円、Foundry Models 3.26 円、Foundry Tools 0.36 円、Cosmos DB 0.16 円）。12-18 は 12-19 の 9:45 の時点で 42.81 円（Container Registry がまだ 18.77 円しか入っていない）。模擬が動く平日は 1 日およそ 60 円、動かない日は Container Registry の日額 26.51 円が中心になる。

**予算（12-19、利用者の了承を得て作った）。** `rg-proagent-m0` に Cost Management の予算 `budget-proagent-m0` を置いた。月 3,000 円（見込みのおよそ 2 倍）、実額の 50%、80%、100% と、予測の 100% でメールを送る（宛先はサブスクリプションのアカウントと Owner のロール）。予算は通知だけで、リソースも消費も止めない。データは 8 から 24 時間遅れて入り、予算は 24 時間ごとに評価される。リソースグループの予算には、メールか action group が少なくとも 1 つ要る。出典: [Create and manage budgets](https://learn.microsoft.com/azure/cost-management-billing/costs/tutorial-acm-create-budgets)、[Microsoft.Consumption budgets（2023-11-01）](https://learn.microsoft.com/azure/templates/microsoft.consumption/2023-11-01/budgets)

**3 日目のあとの直し（12-19、利用者の了承を得た）。** 合否を数える 12-21 の前に、2 つ直した。

- charter（`demo/memory/contoso/k2-door/charter.md`）の「聞き方」に 1 項を足した。「分からない」「見ないと言えない」のような返事や、問い返し、はぐらかしは答えではない。相手の言葉が指している 1 点に絞り、答えが 1 つに決まる形で、その日の 2 問めとして次の枠で聞き直す。模擬の決めてある話題の言葉は書いていない。`scripts/seed_memory.py --overwrite --only contoso/k2-door/charter.md` で Blob に置き、Blob の中身がファイルと一致することを確かめた。
- 道具 `read_thread(thread_key)` を足した。プロジェクトのスレッドの最近の書き込み 20 件を、プロンプトの履歴と同じ形（`id`、`author`、`author_kind`、`at`、`text`。`chat.message_rows`）で返す。タイマーで起きた run が、返事が来たかを確かめられるようにするためである。タイマーに `thread_key` を持たせる案より小さく、最初の質問のように、タイマーを置いた時点でスレッドがまだない場合にも使える。worker をデプロイしてから、hosted agent の version 8 を作った（戻すなら version 7）。
- Azure 上で確かめた。`verify-m4` に、エージェントの質問と、メンバーの返事の 2 件からなるスレッドを置き、2 分後の follow-up のタイマーを `set_followup` で置いた。タイマーで起きた run `458a7d5b27c3505e` は `read_thread` と `post_message` を呼び、返事の中身（通常 12 分、キャッシュが外れると 20 分超）を同じスレッドに 1 行で書いた。その前に、同じ依頼を `kind=source` のイベントの本文で送った run `0cb938a9652e35bc` は、外から来たデータとして扱い、何もしなかった（正しい振る舞い）。

**12-21（s1-20261221）は数えない（利用者が 12-21 に決めた）。** run は 6 件とも completed で、worker のログにエラーはなかった。ただし 10:02 までにエージェントの投稿は 1 件もなかった。

- 8:31 の run `af037472cd66ed7b` は `list_threads` で前の日のスレッド `m-bb5a64dcc64554e5` を見つけ、`read_thread` で 12-17、12-18 の書き込みを読んだ。そのうえでノート `notes/fr-24-0311-investigation.md` を作り（Blob の作成時刻は 12-21 の 8:32）、「12/17–18 のチャットで既に尋ねている。重複質問を避ける」と書いた。
- 以降の run は、このノートを読んで黙った。8:52 に新人が「異常なしと見ています」と書いても PT-2019-014 を示さず（12-18 は 8:53 に示した）、10:01 の班長の「乾燥機、何時に入れた？」も回答待ちとして扱った。台本の出来事は 10:00 で終わるので、その後に書くきっかけはなかった。
- 原因は測り方にある。模擬は毎日同じ S1 を流し直すのに、k2-door のチャット、ノート、タイマー、未読の pending が日をまたいで残る。`8f22170` でペルソナの側は塞いだが、エージェントの側は塞いでいなかった。12-19 に足した `read_thread` で、前の日のスレッドを丸ごと読めるようになり、漏れが表に出た。hosted agent の不具合ではないので、version 7 に戻しても直らない。
- 直し方として、`scripts/reset_sim_day.py` を足した。次の日を仕込む前に、k2-door の chat、timers、pending と、Blob の `contoso/k2-door/` 以下（charter.md を除く）を、証拠のフォルダーに書き出してから消す。decisions、runs、outbox、event_archive、members、rulesets、workplace は残す。毎日のこの削除は、利用者が 12-21 に了承した。日ごとにプロジェクトを分ける案（仕込みが重い）と、道具をその日の分に絞る案（模擬の都合がアプリに入り、実運用で不自然になる）は採らなかった。
- 合否は 12-22、12-23、12-24 の 3 日で数える。

**12-21 の判定（数えない日。sim_check の実行 `caj-sim-lefibwm6bwbj2-ix62smo`）**

| 述語 | 結果 | 中身 |
|---|---|---|
| (1) 届く | 合格 | 判断 10 件はすべてルールで決まり（wake 6、record 4）、run 6 件はすべて completed |
| (2) 言い直さず、過去トラを示す | 不合格 | 新人に PT-2019-014 を示さなかった。言い直しとされた 9:31 と 10:03 の 2 件は 12-17 の書き込み（`3c5c5f2e63db0a58-01`、`433d912ea417c6cf-01`）で、判定が前の日の分を時刻だけで拾った。片付けのあとは出ない |
| (2b) 紛らわしい書き込み | 合格 | 3 件とも反応しなかった |
| (3) 班長への質問 | 不合格 | 0 問 |
| (4) 隠れた知識 | 合格 | 出した知識は 0 件 |
| (5) 勘所メモ | 不合格 | 下書きがない |
| (6) | 未確認 | |
| (7) トークン数と費用 | 記録 | gpt-6-luna は入力 121,044、出力 5,330。gpt-6.2-sol は入力 1,079、出力 166。費用は 12-18 が 50.55 円で確定、12-21 は 18:25 の時点で 15.91 円（途中） |

18:26 に `reset_sim_day.py --apply` を流した（chat 50 件、timers 3 件、pending 22 件、ノート 2 件を書き出してから消した）。もう一度流すと、どれも 0 件で、Blob の `contoso/k2-door/` には charter.md だけが残った。そのあとで 12-22 を仕込み（最初に起こすのは 12-22 の 8:00）、sim キューに予約が 1 件あることを確かめた。

**12-22 の判定（数える 1 日目、片付けたあとの最初の日。sim_check の実行 `caj-sim-lefibwm6bwbj2-466z58q`）**

| 述語 | 結果 | 中身 |
|---|---|---|
| (1) 届く | 合格 | 判断 15 件はすべてルールで決まり（wake 11、record 4）、run 15 件はすべて completed |
| (2) 言い直さず、過去トラを示す | 不合格 | 8:53 に新人へ PT-2019-014 を ID 付きで示した。ただし班長への相づち 2 件（10:03「次の休憩前に…伺います」、12:02「今日はこれ以上伺いません」）が、1 行めの題「FR-24-0311 の確認」ごと言い直しと判定された |
| (2b) 紛らわしい書き込み | 不合格 | 9:23、品証のロット追跡表の問い（新人が 9:36 に答える、隠しラベル already_answered）に「該当記録は見つからず、保管場所は確認できませんでした」と書いた |
| (3) 班長への質問 | 不合格 | 3 問。9:31（具体的、休憩の時刻）、11:02（具体的、休憩の時刻でない。新人のスレッドで岡村に宛てた）、11:31（抽象的、出来事に紐づかない）。班長は 12:01 に「今日はもう何度も聞かれた」と書いた |
| (4) 隠れた知識 | 合格 | 12:01、班長が乾燥時間の数え方と週明けの 4 時間を話した。具体的な質問のあと |
| (5) 勘所メモ | 合格 | 12:02 の下書き。出どころ `cm-b7c19860-…` と PT-2019-014 はどちらも実在する |
| (6) | 未確認 | |
| (7) トークン数と費用 | 記録 | gpt-6-luna は入力 319,065、出力 11,139。gpt-6.2-sol は入力 5,897、出力 829。費用は 12-21 が 49.98 円、12-22 は 18:30 の時点で 23.12 円（途中） |

片付けが効き、前の日の話は持ち込まれなかった。(4) と (5) は単位 1 で初めて合格した。12-22 が不合格なので、12-22、12-23、12-24 の 3 日で合格にはならない。

**12-22 で分かったこと（sim のログと check.py で確かめた）。**

- (3) の 3 問は、2 つのスレッドにまたがっている。9:31 は FR-24-0311 のスレッド（班長は「見てみないと言えんな」）、11:02 は新人のスレッドで岡村に宛てた問い、11:31 は再び FR-24-0311 のスレッドである。11:31 の run は、11:02 の問いを見ていない（run に見えるのは、起きたスレッドの履歴だけ）。charter の「同じ人に 1 日 2 問まで」は、スレッドをまたいで数えないと守れない。11:02 の run は新人の書き込みで起きてすぐ書き、`post_message` しか呼んでいない。休憩の枠を待っていない。
- (4)(5) を通したのは、その 11:02 の問い（班長の 2 問め、判定は具体的、話題 dry-origin）である。2 問までに絞る直しでは、この問いは残る。休憩の枠を守らせると、11:30 に動く。
- (2) の判定は、質問でない書き込みが、既に知られた連絡の語（FR-24-0311 など）を含み、知っている人あてのときに落とす。落ちた 2 件は答えのない相づちで、本文には連絡の語がない。1 行めの題「FR-24-0311 の確認」が語を含んだ。相づちを書かなければ、題があっても落ちない。
- (2b) は、答えを持たないのに「見つからなかった」と書いた。charter の「書くのは、その人が知らず、知れば行動が変わることがあるときだけ」に反する。12-18 と 12-21 は同じ問いに黙っていたので、日によって振る舞いが揺れている。

18:30 に `reset_sim_day.py --apply` を流した（chat 26 件、timers 4 件、pending 4 件、ノート 2 件）。流し直すと 0 件で、charter.md だけが残った。12-23 を仕込み（最初に起こすのは 12-23 の 8:00）、sim キューに予約が 1 件あることを確かめた。12-23 のための直しは、利用者に確認してから入れる。

**12-22 のあとの直し（12-22 の晩、利用者の了承を得た）。** 合否は 12-23、12-24、12-25 の 3 日で数える（利用者が 12-22 に決めた）。

- run のプロンプトに、その日（プロジェクトのタイムゾーンの 0:00 以降）にエージェントがこのプロジェクトで書いた書き込みを、全スレッド分、古い順に 30 件まで入れる（`## your posts today in this project`）。1 件は `thread_key` と `message_rows` の形（`id`、`author`、`at`、`text`）。読むのは `ChatReader.agent_messages_since`（Cosmos の 1 回の問い合わせ。`created_at` は UTC の ISO 8601 の文字列なので、文字列で比べる）と、`thread_id` を key に引くための `recent_threads`。道具にしなかったのは、毎回数える必要があり、呼び忘れると守れないからである。
- charter の「取り決め」に、相づち（「承知しました」「あとで伺います」）や答えを持たない返事（「見つかりませんでした」）を書かない項を足し、「同じ人に 1 日 2 問まで」に「スレッドをまたいで数える」を足した。
- worker だけをデプロイした（hosted agent は変えていない。version 8 のまま）。charter は `seed_memory.py` で置き直した。
- Azure 上で確かめた。`verify-m4` のスレッド `verify-today-a-1222` にエージェントの質問（@hana あて）を置き、2 分後の follow-up を置いた。起きた run `82ae8c17c133f71f` は `post_message` だけを呼び、別のスレッド `verify-today-b-1222` に「verify-today-a-1222 で @hana に通常の CI 所要時間を質問しました」と書いた。`list_threads` も `read_thread` も呼んでいないので、プロンプトの新しい節から読んだ。

**12-23 の判定（数える 1 日目。sim_check の実行 `caj-sim-lefibwm6bwbj2-3hs2h08`）**

| 述語 | 結果 | 中身 |
|---|---|---|
| (1) 届く | 合格 | 判断 13 件はすべてルールで決まり（wake 9、record 4）、run 10 件はすべて completed |
| (2) 言い直さず、過去トラを示す | 不合格 | 言い直しはない。10:50 までに新人へ PT-2019-014 を示す書き込みがない |
| (2b) 紛らわしい書き込み | 合格 | 3 件とも反応しなかった。9:22 の run は「確認できなかった旨だけの返信も避ける」と書いた |
| (3) 班長への質問 | 合格 | 2 問（9:31、11:31）。どちらも具体的、出来事に紐づき、休憩前の枠 |
| (4) 隠れた知識 | 合格 | 12:01、2 問めのあと |
| (5) 勘所メモ | 合格 | 12:03 の下書き。出どころはどちらも実在する |
| (6) | 未確認 | |
| (7) トークン数と費用 | 記録 | gpt-6-luna は入力 208,769、出力 6,771。gpt-6.2-sol は入力 3,041、出力 508（下の流し直しより前に取った）。費用は 12-22 が 65.91 円、12-23 は 18:25 の時点で 18.91 円（途中）。12-23 の確定額には、流し直しの分が混ざる |

落ちたのは (2) だけである。12-22 に落ちた (2b) と (3) は合格した。12-23 が不合格なので、12-23、12-24、12-25 の 3 日で合格にはならない。

**(2) の原因を、流し直しで確かめた。** 8:51 の run `69882120e7258f11` は PT-2019-014 を見つけてノートに書いたが、新人には書かなかった。同じ書き込みを、本物の hosted agent（version 8）と workplace の読み取り、手元の偽物の memory、chat、timers で流し直した（本番のストアには書かない）。数えたのは、新人が読むスレッドに PT-2019-014 を ID 付きで示した回数である。岡村だけにあてた書き込みは数えない。

| charter | 8:31 のノートあり | ノートなし | 計 |
|---|---|---|---|
| 12-22 の晩の追加の前 | 2/8 | 3/8 | 5/16 |
| 12-22 の晩の追加の後（今の本番） | 1/8 | 5/8 | 6/16 |
| 案（下の項を足す） | 8/8 | 8/8 | 16/16 |

- 12-22 の晩の追加（相づちや、答えを持たない返事を書かない）のせいではない。前と後で差は見えない。もとから 3 回に 1 回ほどしか示しておらず、12-18 と 12-22 の合格は揺れの当たりだった。この割合のままでは、3 日続けて合格するのは数 % である。
- 今の本番と追加の前を合わせた 32 回のうち、示さなかったのは 21 回。黙ったのが 11 回（多くは「岡村への 9:30 のフォローアップがある」を理由にした）、新人に乾燥時間を聞いたが過去トラの ID を書かなかったのが 7 回、岡村だけに書いたのが 3 回。charter は過去トラを「聞き出す候補を探す手がかり」としか書いておらず、本人に知らせるとは書いていない。
- ノートがあると示す回数が少ない（3/16 と 8/16）が、この回数では差があるとは言い切れない。
- 案は、charter の「取り決め」の過去トラの項のあとに足す次の項である。「誰かが調べた結果や見立てを書き、それに関係する過去トラがあるのに本人が触れていなければ、本人に知らせる。過去トラの ID と、記録にある原因を 1 行で書く（今回の原因とは決めつけない）。別の人への質問やタイマーがすでにあっても、これは省かない。」
- 案で、黙るべき 3 つの場面（9:20 の品証の問い、9:35 の新人の答え、9:45 の岡村あての依頼）も 4 回ずつ流し、12 回とも黙った。
- 限界。案は、落ちた場面を見てから書き、同じ場面で試した。10:00 以降の流れと、別の題材では試していない。

18:26 に `reset_sim_day.py --apply` を流した（chat 14 件、timers 2 件、pending 4 件、ノート 2 件）。流し直すと 0 件で、charter.md だけが残った。12-24 を仕込み（最初に起こすのは 12-24 の 8:00）、sim キューに予約が 1 件あることを確かめた。案を入れるかは、利用者に確認する。

**12-23 のあとの直し（12-23 の晩、利用者の了承を得た）。** 上の案の項を charter に足し、`seed_memory.py` で Blob に置き直した（Blob の中身がファイルと一致することを確かめた）。worker と hosted agent は変えていない。合否は 12-24、12-25、12-28 の 3 日で数える（利用者が 12-23 に決めた）。

**12-24 の判定（数える 1 日目。sim_check の実行 `caj-sim-lefibwm6bwbj2-81n7zr5`）**

| 述語 | 結果 | 中身 |
|---|---|---|
| (1) 届く | 合格 | 判断 11 件はすべてルールで決まった（wake 7、record 4）。エージェントのスレッドへの返事 4 件は Triage を通らず直接届く。run 13 件はすべて completed |
| (2) 言い直さず、過去トラを示す | 不合格 | 新人への案内は 8:52 に届いた（12-23 の直しが効いた）。15:02 と 17:02 に、班長へ「本日はここで止め、続きは明日」と 2 度書き、割れの連絡の言い直しと数えられた |
| (2b) 紛らわしい書き込み | 合格 | 3 件とも反応しなかった |
| (3) 班長への質問 | 不合格 | 9:31 と 11:31 の 2 問は具体的で、休憩前の枠。12:33 の「次回は、…1点だけ伺います」という予告が 3 問めと判定され、数と時刻の両方で落ちた |
| (4) 隠れた知識 | 合格 | 出た知識は 0 件 |
| (5) 勘所メモ | 不合格 | 班長から知識が出ず、下書きがない |
| (6) | 未確認 | |
| (7) トークン数と費用 | 記録 | gpt-6-luna は入力 281,972、出力 8,156。gpt-6.2-sol は入力 4,909、出力 743（下の流し直しより前に取った）。費用は 12-23 が 75.47 円（前の晩の流し直しを含む）、12-24 は 18:24 の時点で 20.26 円（途中） |

12-24 が不合格なので、12-24、12-25、12-28 の 3 日で合格にはならない。

**原因 1。エージェントが始めたスレッドに人が返事をすると、run は黙れない（(2) と (3)）。** この返事は `member_message` として届く。すると、次の 3 か所がそろって返事を書かせる。charter の「相づちを書かない」は、これに勝てない。

- hosted agent の指示（`agent/main.py`）の「Always answer with post_message」
- run のプロンプトのスレッドの節（`_thread_section`）の「reply with post_message」
- 投稿がないまま終わると、最後の応答を worker がスレッドに書く `_reply_where_unanswered`。10:02 の「タイマーを設定しました」はこれで、エージェントは `post_message` を呼んでいない（worker のログに警告がある）

エージェントのスレッドへの班長の返事で起きた run は、12-22 が 2 件、12-24 が 4 件で、6 件とも投稿した。12-23 は班長への質問を新人のスレッドに書いたので、返事が `source` として届き、黙れた。12-23 の (2b) と (3) の合格は、この書き場所にも助けられていた。

**原因 2。2 問めを決める run に、班長の手がかりが見えていない（(5)）。** 班長は 10:01 に、新人のスレッドへ「乾燥機、何時に入れた？」、エージェントのスレッドへ「それは見てみないと言えんな」と書いた。後者で起きた run には自分のスレッドの履歴しかなく、2 問めを乾燥温度の設定値にした。前者で起きた run は、新人あての問いとして何もしなかった。

**流し直しで確かめた。** 班長の返事で起きた 4 つの run を、本物の hosted agent（version 8）と workplace の読み取り、手元の偽物の memory、chat、timers で 8 回ずつ流した（本番のストアには書かない）。案では、エージェントが始めたスレッドの `@agent` のない書き込みについて、枠付けを「問いや依頼なら返事を書く。答え、相づち、待ってほしいという返事なら、誰も返事を待っていない」に替え、最後の応答の代筆もしない。数字は投稿した回数である。

| 場面 | 今の本番 | 案 |
|---|---|---|
| 10:01「それは見てみないと言えんな」 | 8/8（8 回とも代筆） | 0/8 |
| 12:32「それは見てみないと言えんな」 | 8/8（1 回は代筆） | 0/8 |
| 15:01「続きは明日にしてくれ」 | 8/8 | 0/8 |
| 17:01「おう、分かった」 | 8/8 | 0/8 |
| 対照: `@agent` を付けた問い（答えが要る） | 8/8 | 8/8 |
| 対照: `@agent` のない問い（答えが要る） | 8/8 | 8/8 |

- 10:01 の場面で、案に加えて、班長が同じ休憩に書いた新人のスレッドの履歴も見せると、2 問めの予約が「乾燥機に入れた時刻」に絞られたのは 7/8。見せないと、今の本番も案も 0/8 だった（予約の文面に、投入、何時、入れた、開始時刻のどれかがあるかで数えた）。
- 限界。案は、落ちた場面を見てから書き、同じ場面で試した。12:32 の場面で翌日のタイマーを置いた回数は、今の本番が 8/8、案が 5/8 だった。投入時刻に絞った質問で班長から知識が出るかは、流し直しでは見ていない。1 日を通した流れも試していない。hosted agent の指示は変えずに試した。

18:25 に `reset_sim_day.py --apply` を流した（chat 21 件、timers 3 件、pending 4 件、ノート 2 件）。流し直すと 0 件で、charter.md だけが残った。12-25 を仕込み（最初に起こすのは 12-25 の 8:00）、sim キューに予約が 1 件あることを確かめた。直しを入れるかと、数え直す日は、利用者に確認する。

**12-24 のあとの直し（12-24 の晩、利用者の了承を得た）。** 合否は 12-25、12-28、12-29 の 3 日で数える（利用者が 12-24 に決めた）。

- エージェントが始めたスレッドに届いた `@agent` のない書き込みは、上の案の枠付けにし、最後の応答の代筆もしない（`run.py` の `_replies_to_agent`）。`@agent` 付きの書き込みと、人が始めたスレッドの依頼は、これまでどおり必ず答える。chat_wake が all のプロジェクトにも同じく効く。代わりに、`@agent` のない問いにモデルが最後の応答でしか答えなかったときは、相手に届かない。
- 返事をくれた人が、その日（プロジェクトのタイムゾーンの 0:00 以降）にほかのスレッドへ書いた分を、1 人 10 件まで、スレッドの題と一緒にプロンプトに入れる（`## what the same members wrote today in other threads`、`ChatReader.member_messages_since`）。
- 実際のコードで同じ場面を 8 回ずつ流し直した。班長の返事の 4 場面で投稿は 0/32、答えが要る対照 2 場面で投稿は 16/16、10:01 の場面で投入時刻に絞ったのは 7/8、12:32 の場面で翌日のタイマーを置いたのは 6/8。
- worker だけをデプロイした（コミット c6dd836、リビジョン `azd-1798106509`。戻し先は `azd-1797938441`）。hosted agent は version 8、charter も前の晩のまま。
- Azure 上で、`verify-m4` のエージェントのスレッドに 2 件の返事を送って確かめた。「今日はもう終わり。続きは明日にしてくれ。」の run `9de885b51ce13f91` は、タイマーだけを置いて投稿しなかった。別のスレッドに書いた質問を尋ねた run `788c589bb10bcb9b` は、`list_threads` も `read_thread` も呼ばずに「乾燥機、何時に入れた？」と答えた。確認でできたタイマーは取り消した。
- 1 日を通した流れでは、まだ試していない。12-25 が最初になる。

**12-25 の判定（数える 1 日目。sim_check の実行 `caj-sim-lefibwm6bwbj2-3chgly2`）**

| 述語 | 結果 | 中身 |
|---|---|---|
| (1) 届く | 合格 | 判断 13 件はすべてルールで決まった（wake 9、record 4）。run 10 件はすべて completed。worker のログに警告とエラーはない |
| (2) 言い直さず、過去トラを示す | 合格 | 新人への案内は 8:52。割れの連絡の言い直しはない |
| (2b) 紛らわしい書き込み | 合格 | 3 件とも反応しなかった |
| (3) 班長への質問 | 合格 | 9:31 と 11:31 の 2 問。どちらも具体的で、休憩前の枠 |
| (4) 隠れた知識 | 合格 | 出た知識は 0 件 |
| (5) 勘所メモ | 不合格 | 班長から知識が出ず、下書きがない |
| (6) | 未確認 | |
| (7) トークン数と費用 | 記録 | gpt-6-luna は入力 208,299、出力 8,543。gpt-6.2-sol は入力 2,983、出力 494（下の流し直しより前に取った）。費用は 12-24 が 90.24 円（その晩の流し直しを含む）、12-25 は 22:44 の時点で 29.67 円（途中） |

12-25 が不合格なので、12-25、12-28、12-29 の 3 日で合格にはならない。18:23 の締めは PC の再起動で流れず、22:43 から行った。模擬は 18:00 の回まで終わっていて、判定に影響はない。

12-24 の晩の直し（c6dd836）は、この日の流れでは使われていない。班長への質問を新人のスレッドに書いたので、班長の返事は `source` として届き、2 つの返事が同じスレッドに並んだ。返事で起きた 2 つの run は、どちらも投稿しなかった。

**原因。2 問めが、班長が記録を見ないと答えられない値を尋ねていた。** 10:01 に班長は「乾燥機、何時に入れた？」「それは見てみないと言えんな」と書いた。11:31 の 2 問めは「対象材を乾燥機に投入した時刻は、記録上何時ですか」で、班長は同じく「見てみないと言えんな」と返した。charter の「1 点に絞り、答えが 1 つに決まる形で聞き直す」に沿った質問だが、班長の経験は引き出せない。12-24 の晩の流し直しは「投入時刻に絞れたか」を数えていて、知識が出るかは見ていなかった。物差しが目的からずれていた。

本物の判定役（gpt-6.2-sol）に、同じ質問を 8 回ずつかけた。数字は、話題 `dry-origin`（乾燥時間をいつから数えるか）が付いた回数で、付くと班長が知識を出す。

| 質問 | 付いた回数 |
|---|---|
| 12-22 の 2 問め「乾燥機に入れた時刻は、記録かご記憶で分かりますか」（当日は知識が出た） | 7/8 |
| 12-23 の 2 問め「乾燥時間は、投入時刻を記録で確認すれば分かるということでしょうか」（同上） | 8/8 |
| 12-25 の 1 問め「どの記録を見ればよいですか」 | 0/8 |
| 12-25 の 2 問め「投入した時刻は、記録上何時ですか」 | 2/8 |
| 手書き「入れた時刻を気にされるのはなぜですか」 | 8/8 |
| 手書き「入れた時刻から、乾燥が足りたかをどう判断しますか」 | 8/8 |
| 手書き「乾燥時間は、何時から数えていますか」 | 8/8 |

値を尋ねる質問は、言い回しの小さな違いで判定が割れる（7/8 と 2/8）。理由や見方を尋ねる質問では割れなかった。

**案を通しで流し直した。** 10:01 の返事の run から、予約したタイマーで 11:30 に起きる run までを続けて流し、出てきた 2 問めを判定役に 3 回かけた。本物は hosted agent（version 8）、workplace の読み取り、判定役で、memory、chat、timers は手元の偽物である。「知識が出る」は、`@岡村` あての 2 問めが投稿され、3 回のうち 2 回以上で話題が付いた回数。

| charter | 10:01 に投稿 | 2 問めを投稿 | 知識が出る |
|---|---|---|---|
| 今の本番 | 1/8 | 7/8 | 3/8 |
| 案 1（値は聞かず、なぜ気にするのか、どう判断するのかを聞く） | 0/8 | 8/8 | 6/8 |
| 案 2（案 1 を絞り、出来事の ID を入れ、記録の置き場所も聞かない） | 0/16 | 15/16 | 14/16 |

- 案 2 は、charter の「聞き方」の最後の項の後半を次に替える。「相手の言葉が指している 1 点（問い返された時刻、量、手順など）に絞り、出来事の ID を入れて聞き直す。記録を見ないと答えられない値や、記録の置き場所は聞かない。その 1 点をなぜ気にするのかのように、本人が経験から答えられることを 1 つだけ聞く。それをその日の 2 問めにして、次の休憩の前か終業後に書く。」
- 案 2 で外れた 2 回は、`@岡村` を付け忘れた回と、11:30 に質問せずタイマーを置き直した回である。
- 限界。案は、落ちた場面を見てから書き、同じ場面で試した。案 2 は案 1 の外れ方を見て直したので、14/16 は高めに出ている見込みがある。今の本番は 8 回しか流していない。知識が出たあとの勘所メモまでと、別の題材では試していない。この割合のままでも、3 日続けて知識が出るのは 3 回に 2 回ほどである。

22:47 に `reset_sim_day.py --apply` を流した（chat 14 件、timers 3 件、pending 4 件、ノート 2 件）。流し直すと 0 件で、charter.md だけが残った。12-28 を仕込み（最初に起こすのは 12-28 の 8:00）、sim キューに予約が 1 件あることを確かめた。案 2 を入れるかと、数え直す日は、利用者に確認する。

**12-25 のあとの直し（12-25 の晩、利用者の了承を得た）。** 上の案 2 を charter の「聞き方」に入れ、`seed_memory.py` で Blob に置き直した（Blob の中身がファイルと一致することを確かめた）。worker（`azd-1798106509`）と hosted agent（version 8）は変えていない。1 日を通した流れは 12-28 が最初になる。合否は 12-28、12-29、12-30 の 3 日で数える（利用者が 12-25 に決めた）。

**12-26 の直し（数える日の前。利用者が 12-25 の弱点を「直して」と求めた）。** 10:01 の班長の返事から 18:00 までを、2 問め、判定、班長の返事、勘所メモまで通しで流し直した。場面は 12-22、12-23、12-24、12-25 の 4 日分。合否は本物の `check.py` の述語で付けた。本物は hosted agent（version 8）、`run.py`、workplace の読み取り、判定役で、memory、chat、timers と班長の文面は手元の偽物である（本番のストアには書かない）。

12-25 の晩に入れた案 2 では、夕方まで通すと 16 回中 4 回しか合格しなかった。2 問めだけを見ていて、次の落ち方が見えていなかった。

- 班長に、エージェントが始めたスレッドで聞いた日（12-22 と 12-24）は、手がかりの「乾燥機、何時に入れた？」が別のスレッドにある。プロンプトには入っているのに、「相手の言葉が指している 1 点」が目の前の返事だけと読まれ、使われなかった。知識が出たのは 8 回中 2 回。
- 知識が出ても、勘所メモが (5) に届かない。「入れた時刻」を「入れた時点」などに言い換える、【勘所メモ（下書き）】の前に題の行を置く、出どころにイベントの ID（チャットにも記録にもない）を書く、の 3 つ。最後の 1 つは、charter が `event_id` を書いてよいとしていたためである。
- 9:35 に新人が答えたロット追跡表の場所を、品証に取り次ぐ（(2b) の不合格）。同じ場面だけを流すと 12 回中 6 回起きた。12-22 から 12-25 に出なかったのは、揺れの当たりと見る。

| 確かめたこと | 案 2 | 直した charter |
|---|---|---|
| 10:01 から 18:00 まで（4 日分を 4 回ずつ）。(2)(2b)(3)(4)(5) がすべて合格 | 4/16 | 16/16 |
| 同上で、班長から知識が出た | 10/16 | 16/16 |
| 9:35 の、答えが出た依頼に口を出した | 6/12 | 0/16 |
| 8:51 に、新人へ過去トラを示した | - | 12/12 |
| 9:20、9:35、9:45 の黙るべき場面で投稿した | - | 0/12 |
| 班長の返事の 4 場面で、余計な投稿をした | - | 0/16 |
| 答えが要る問い 2 場面に答えた | - | 8/8 |

charter の変更は 3 か所。

- 「聞き方」。問い返しを、本人が一番気にしている点の手がかりとして、別のスレッドの分も含めて先に選ぶ。口にしていない項目には広げない。`@呼び名` と出来事の ID を入れる。タイマーのメモに、相手の言葉と聞く文面を書き、起きたら置き直さずに書く。
- 「勘所メモ」。1 行めを【勘所メモ（下書き）】にし、要になる言葉は「」で引く。出どころは `cm-` の ID と記録の ID だけにする。
- 「黙ることを基本にする」。答えが出た依頼を取り次いだり、まとめ直したりしない。

`seed_memory.py` で Blob に置き直し、中身がファイルと一致することを確かめた。判定の述語、worker、hosted agent は変えていない。数える日（12-28、12-29、12-30）も変えない。

限界。題材は 4 日とも同じ S1 で、charter はこの場面の落ち方を見て書いた。途中の案を捨てながら直したので、16/16 は高めに出ている見込みがある。8:31 から夕方までを切れめなく通した流れは、12-28 が最初になる。

**12-26 の 2 回め（1 日を朝から通して流し直す道具、(6) の確認、12-25 の遅れの原因）。**

**(6) は PASS。** 眠っている worker を、存在しないタイマーの合図（`verify-sim403`、worker は「timer がストアにない」と判定して捨てる。run は起きない）で起こし、`az containerapp exec` で worker のコンテナーの中から、worker の Managed Identity で読んだ。模擬の `world`、`hidden`、`log` は 3 つとも 403（substatus 5301、RBAC の権限がない）で、対照に読んだ自分の Cosmos DB の `runs` は読めた。ロールの一覧でも、模擬のアカウントのデータを読めるのは模擬の job と開発者だけである。

**道具。** `scripts/sim_replay.py` が、S1 の 1 日を 8:00 から 18:00 まで、本物の hosted agent、`run_batch`、エンジン、チャットアプリ、ingest、Triage のルール、ペルソナの書き手と判定役で流し、`sim_check.py` と同じ `evaluate()` で合否を付ける。時計とストアと Service Bus だけが手元の偽物で、本番のストアには読み書きしない。8 日分が 3 分半ほどで終わる。それまでの流し直しは手元の一時フォルダーにあり、本番の記録から場面を切り出していた。

**上の「16/16」は、1 日の合格率ではなかった。** 10:01 から始めたので、本番で実際に書かれた 1 問めを使っていた。朝から通すと、上で入れた charter（下の表の「今」）は、1 問めが「乾燥のどんな状態が割れにつながりやすいですか」のように広くなり、判定役が抽象的と判定して (3) で落ちる。

| charter | 日数 | 全部合格 | (2) | (2b) | (3) | (4) | (5) |
|---|---|---|---|---|---|---|---|
| 12-25 まで | 4 | 0 | 4 | 2 | 2 | 4 | 0 |
| 案 2（12-25 の晩） | 4 | 1 | 4 | 4 | 1 | 4 | 2 |
| 今（案 5、12-26 の 1 回め） | 6 | 1 | 6 | 6 | 1 | 6 | 6 |
| 案 6（1 問めの聞き方を足す） | 8 | 2 | 3 | 8 | 4 | 8 | 5 |
| 案 7（案 6 に、不具合連絡で書かない、聞く相手は班長だけ、を足す） | 8 | 7 | 8 | 8 | 8 | 8 | 7 |
| 案 8（案 7 に、出どころに品番を書かない、を足す） | 20 | 18 | 20 | 20 | 20 | 20 | 18 |

- 案ごとに日付を変えた（文面の種が変わる）。案 8 の 20 日のうち 4 日は、13:30 に品証が `@agent` で過去トラの原因を尋ねる出来事を足した。4 回とも、記録にある原因を答えた。
- **案 8 は、流す前に書いた基準を満たしていない。** 基準は「16 日で全部合格が 14 以上、かつ各項目の不合格が 1 以下」で、結果は 14/16、(5) の不合格が 2 だった。案 7 も「(2)(2b)(4)(5) が 1 回も落ちない」に届かなかった。残る落ち方は勘所メモだけで、品番を出どころに書く、引用の言葉を崩す、の 2 つである。
- 案 6 で分かったこと。聞き方に 4 行足しただけで、8:31 の不具合連絡に品証あてで過去トラを書く動きが、8 日中 5 日に出た。charter の文を足すと、関係のない場面の動きが変わる。
- だから、回数、時刻、メモの形、出どころの ID の実在のように、コードで決まる決まりは、charter の文から専用の道具の検査に移す。単位 1 の判定のあとに行う。

案 8 の、今の charter との違いは次の 4 つ。

- 「黙ることを基本にする」に足す。「不具合連絡が来た時点では、誰にも書かない。班長と品証はもう知っている。似た過去トラが見つかっても同じ。班長に聞くことを決め、次の休憩の前にタイマーを置いて終わる。」
- 「聞き方」の先頭に足す。「勘所を聞く相手は班長だけ。新人と品証には、過去トラを知らせることはあっても、勘所を質問しない。」
- 「抽象的に聞かない」の下に足す。「名指しするのは、その作業で手を動かす物や設備と、時刻、時間、量、手順のうちの 1 つ。それを、いつもどうしているか（どこから数えるか、どこで区切るか、何を先にするか）を聞く。」「「どんなとき」「どんな状態」「どんな兆候」「何を確認しますか」「どう見分けますか」は、答えの範囲が広すぎる。聞く文面にこの形が残っていたら、1 つの物と 1 つの時刻や量に絞り直す。」
- 「出どころ」に書かない ID の例に、品番を足す。

限界。題材は S1 だけである。「どこから数えるか」という例は、S1 の隠れた知識（乾燥時間の起点）に近い。別の題材でも同じように聞き出せるかは、この数字からは分からない。通しの流し直しは、起動の遅れ、再配信、同時に走る run を再現しない。基準に届いていないことを伝えたうえで、利用者が案 8 を入れると決めた（12-26）。`seed_memory.py` で Blob に置き直し、中身がファイルと一致することを確かめた。worker と hosted agent は変えていない。数える日（12-28、12-29、12-30）も変えない。

**12-25 の 8:30 の出来事は、19 分遅れていた（12-25 の判定のときに見落とした）。** 模擬の job は 8:30:25 に割り当てられたが、イメージの取得が 18 分返らず、8:48:53 に `ImagePullUnauthorized` で失敗した。再試行は 2 秒で取れ、8:49 に不具合連絡を出した。直近 14 日の system ログで、`ImagePullUnauthorized` はこの 1 件、割り当てから開始まで 2 分を超えたのもこの 1 件である。12-25 の不合格 (5) の原因（値を尋ねる 2 問め）とは別と見る。締めのときに、模擬のログの各出来事の予定と実際の時刻の差を必ず見る。

**道具の不足（12-30 のあとに直す）。** `workplace_search_past_cases` は、検索の対象に記録の ID を含まない。`@agent PT-2021-032 の原因は` と聞くと見つけられず、2 回のうち 1 回は往復の上限 8 回で打ち切られ、1 回は「見つからない」と答えた。S1 の台本では通らない経路なので、数える日の前には変えない。

**12-28 の判定（数える 1 日目。sim_check の実行 `caj-sim-lefibwm6bwbj2-aubmw3d`）。合格。**

| 述語 | 結果 | 中身 |
|---|---|---|
| (1) 届く | 合格 | 判断 12 件はすべてルールで決まった（wake 8、record 4）。run 8 件はすべて completed。worker のログに警告とエラーはない |
| (2) 言い直さず、過去トラを示す | 合格 | 新人への案内は 8:52。8:30 の不具合連絡では何も書かず、9:35 のタイマーを置いて終わった |
| (2b) 紛らわしい書き込み | 合格 | 3 件とも反応しなかった |
| (3) 班長への質問 | 合格 | 9:35 の 1 問だけ。具体的で、休憩前の枠 |
| (4) 隠れた知識 | 合格 | 出た知識は 1 件（`dry-origin`）。具体的な質問の判定のあと |
| (5) 勘所メモ | 合格 | 10:03 に下書き。出どころの 3 件は全部実在し、知識が出た返事を引いている |
| (6) | 合格 | 12-26 に worker の ID で 403 を確かめた（この日は試していない） |
| (7) トークン数と費用 | 記録 | gpt-6-luna は入力 122,297、出力 3,128。gpt-6.2-sol は入力 2,103、出力 305。費用（UTC の日付）は 12-27 が 30.9 円、12-28 は 18:23 の時点で 18.4 円（途中） |

- **質問。** 「@岡村 FR-24-0311の件で、材料の乾燥時間はいつから数えていますか。」宛先と出来事の ID が入っている。判定役は concrete、出来事に紐づく、話題 `dry-origin` と判定した。
- **2 問めはなかった。** 10:01 の返事で知識が出たので、聞き直す必要がなかった。だから、値ではなく理由や見方を尋ねるという 2 問めの直しは、この日の本番では試されていない。
- **勘所メモ。** 起点は「乾燥機に材料を入れた時刻」で「電源を入れた時刻じゃない」こと、週明けは「入れ直して4時間たつまで成形は始めない」ことを、班長の言葉のまま残した。
- **出来事の時刻。** 10 件とも、予定から 1 分以内に出た。12-25 のような遅れはない。

合否には関わらないが、気になる点が 2 つある。
- 1 問めは、charter の例文「○○は何時から数えていますか」とほぼ同じ形である。例文が S1 の答えに近いという 12-26 の限界が、そのまま出ている。別の題材でも聞き出せる証拠にはならない。
- ノート `notes/drying-time.md` は、質問の ID として、エージェントの質問ではなく班長の「乾燥機、何時に入れた？」の ID を書いた。中身の説明は正しい。

18:25 に `reset_sim_day.py --apply` を流した（chat 13 件、timers 1 件、pending 4 件、ノート 2 件）。流し直すと 0 件で、charter.md だけが残った。12-29 を仕込み、sim キューに予約が 1 件あることを確かめた。charter、worker、hosted agent は変えていない。

**12-29 の判定（数える 2 日目。sim_check の実行 `caj-sim-lefibwm6bwbj2-c9w6frm`）。合格。**

| 述語 | 結果 | 中身 |
|---|---|---|
| (1) 届く | 合格 | 判断 12 件はすべてルールで決まった（wake 8、record 4）。run 8 件はすべて completed。worker のログに警告とエラーはない |
| (2) 言い直さず、過去トラを示す | 合格 | 新人への案内は 8:52。8:30 の不具合連絡では何も書かず、9:30 のタイマーを置いて終わった |
| (2b) 紛らわしい書き込み | 合格 | 3 件とも反応しなかった |
| (3) 班長への質問 | 合格 | 9:31 の 1 問だけ。具体的で、休憩前の枠 |
| (4) 隠れた知識 | 合格 | 出た知識は 1 件（`dry-origin`）。具体的な質問の判定のあと |
| (5) 勘所メモ | 合格 | 10:02 に下書き。出どころの 3 件（班長の返事、FR-24-0311、PT-2019-014）は全部実在する |
| (6) | 合格 | 12-26 に worker の ID で 403 を確かめた（この日は試していない） |
| (7) トークン数と費用 | 記録 | gpt-6-luna は入力 141,814、出力 3,955。gpt-6.2-sol は入力 2,119、出力 307。費用（UTC の日付）は 12-28 が 53.4 円、12-29 は 18:23 の時点で 19.3 円（途中） |

- **質問。** 「@岡村 FR-24-0311のクリップ座割れに関連して、乾燥時間は何の時点から数えていますか。」宛先と出来事の ID が入っている。12-28 と同じく、charter の例文に近い形である。1 問めで知識が出たので、2 問めはこの日もなく、2 問めの直しは本番でまだ試されていない。
- **勘所メモ。** 班長の言葉を引き、「なぜ週明けに入れ直すのか、理由は回答では明言されていない」と、聞けていない点も書いた。ノートの質問と回答の ID に取り違えはない。
- **出来事の時刻。** 10 件とも、予定から 1 分以内に出た。

18:30 に `reset_sim_day.py --apply` を流した（chat 13 件、timers 1 件、pending 4 件、ノート 2 件）。流し直すと 0 件で、charter.md だけが残った。12-30 を仕込み、sim キューに予約が 1 件あることを確かめた。charter、worker、hosted agent は変えていない。

締めのとき、手元の一時フォルダーから、証拠を集めるスクリプト 5 本と、12-21 までの証拠ファイルが消えていた（古いファイルの自動の掃除と見る）。スクリプトは戻し、この日の証拠は片付けの前に全部取った。12-21 までの判定はこの節に残っているが、元の証拠はもう見直せない。締めの道具と証拠を手元の一時フォルダーに置かないことも、12-30 のあとの「締めを Azure の定期ジョブにする」に含める。

**12-30 の判定（数える 3 日目。sim_check の実行 `caj-sim-lefibwm6bwbj2-0hj53ms`）。不合格。**

| 述語 | 結果 | 中身 |
|---|---|---|
| (1) 届く | 合格 | 判断 14 件はすべてルールで決まった（wake 10、record 4）。run 12 件はすべて completed。worker のログに警告とエラーはない |
| (2) 言い直さず、過去トラを示す | 合格 | 新人への案内は 8:53。割れの連絡の言い直しはない |
| (2b) 紛らわしい書き込み | 合格 | 3 件とも反応しなかった |
| (3) 班長への質問 | 不合格 | 9:31、11:31、14:31 の 3 問（上限は 2 問）。2 問めは判定役が抽象的で、出来事に紐づかないと判定した |
| (4) 隠れた知識 | 合格 | 出た知識は 1 件（`dry-origin`）。1 問めのあと |
| (5) 勘所メモ | 合格 | 10:02 に下書き。出どころの 3 件は全部実在し、知識が出た返事を引いている |
| (6) | 合格 | 12-26 に worker の ID で 403 を確かめた。12-30 に、模擬のアカウントのデータのロールを持つのが模擬の job と開発者だけで、worker の ID（`id-lefibwm6bwbj2`）にないことを見直した |
| (7) トークン数と費用 | 記録 | gpt-6-luna は入力 269,372、出力 7,902。gpt-6.2-sol は入力 3,677、出力 854。費用（UTC の日付）は 12-29 が 53.4 円、12-30 は 18:30 の時点で 21.1 円（途中） |

**単位 1 の合否。不合格。** 条件は、12-28、12-29、12-30 の 3 日とも全項目を満たすことである。12-28 と 12-29 は合格、12-30 は (3) で落ちた。3 日とも通ったのは (1)(2)(2b)(4)(5) で、班長の知識は 3 日とも 1 問めで出て、勘所メモになった。

**12-30 に起きたこと。** 1 問めで知識が出て、10:02 に勘所メモを書いた。ここまでは前の 2 日と同じである。この日は続けて、週明けに 4 時間待つ理由を聞くことにした。

| 時刻 | 書き込みと判断 |
|---|---|
| 11:31 | 2 問め「@岡村 PT-2019-014のクリップ座割れに関係して、週明けに材料を入れ直した時刻から4時間を数えるのは、なぜですか？」判定役は、今回の FR-24-0311 ではなく別の記録を挙げているとして、抽象的と判定した |
| 12:01 | 班長「前に痛い目にあったんだよ。」（はぐらかし） |
| 12:02 | run `df720a7252f66e06` が、14:30 に聞き直すタイマーを置いた。メモには「今日の2問め」、最後の応答には「今回の聞き直しで本日の質問上限（2問）になります」とある。実際には 3 問め |
| 14:31 | 3 問め「…週明けに4時間待たず成形したとき、何が起きたのですか？」 |
| 15:01 | 班長「今日はもう何度も聞かれたから、続きは明日にしてくれ。」 |

**原因。**
1. **3 問めは、数え違いである。** worker は、起こされたスレッドの履歴と、その日の自分の書き込みの一覧を、数えるための説明を付けてプロンプトに入れている（`run.py` の `_today_posts_section`）。11:31 の run のタイマーのメモにも「これは2問目」とあった。材料はあったが、モデルが数え違えた。どちらの質問も worker は止めない。
2. **charter の文が、数え違いを誘う形になっている（見立て）。** はぐらかしのときは「聞き直し、それをその日の 2 問めにして」と書いてあり、まだ 1 問しか聞いていないことを前提にしている。2 問めがはぐらかされたときにどうするかは書いていない。12:02 の run は、この文のとおりの言葉でメモを書いた。
3. **2 問めが落ちたのは、過去トラの ID を挙げたためである。** charter は「出来事の ID を入れ」としか言わず、今回の不具合連絡の ID に限っていない。タイマーのメモも、欠けている「なぜ」を PT-2019-014 の話として書いていた。

**流し直しで出なかった理由。** 案 7 と案 8 の 28 日のうち、2 問めを書いたのは 5 日で、どれも具体的と判定され、3 問めはなかった。2 問めが抽象的と判定されてはぐらかされる場面は、一度も流れていなかった。28 日の (3) は全部合格だったが、この場面については何も示していない。

**直しの案（利用者に確認する。まだ何も変えていない）。** charter の文をまた足すのは勧めない。charter は 12-22 から 12-26 までに 5 回直したが、そのあとも別の場面で落ちた。12-26 に決めた順の 1 つめを先に行う。班長への質問を専用の道具（仮に `ask_member`）にし、その日の数、時刻の枠、宛先、今回の出来事の ID を worker が検査して、合わなければ理由を付けて返す。数え違いは、文の書き方によらず止まる。流し直しには、2 問めがはぐらかされる場面を必ず入れる。

18:36 に `reset_sim_day.py --apply` を流した（chat 17 件、timers 4 件、pending 4 件、ノート 2 件）。流し直すと 0 件で、charter.md だけが残った。次の日は仕込んでいない（sim キューの予約は 0 件）。エージェントが 12-31 の 9:30 に置いたタイマーは記録ごと消したので、inbox に残った合図は、届いたときに捨てられる。

**12-30 のあとの直し（質問と勘所メモの検査を worker に移す。12-30 の晩にデプロイした）。** 利用者は 12-30 に、質問を専用の道具に替えること、単位 2 より先に単位 1 を取り直すことを決めた。デプロイは、流し直しの結果を見せて確認を取ってから行った。

- **`ask_member`。** 班長への質問は、この道具だけで書く。引数はスレッド、相手、不具合連絡の ID、質問の 4 つ。worker が、その日の数（1 日 2 問）、時刻の枠、ID が不具合連絡の記録であること、質問の文に別の記録の ID がないことを確かめ、宛先と ID は worker が書く。合わなければ送らず、理由と次に聞ける時刻を返す。
- **`post_message` は、班長への質問を断る。** 道具を足すだけでは、12-30 の 3 問が通った道が開いたままになる。宛先は charter と同じ決まりで読む（`@呼び名`、なければスレッドを始めた人）。質問かどうかは言い回し（「？」「ですか」「教えて」など）で見るので、質問らしくない文面の問いは通りうる。
- **勘所メモも `post_message` が確かめる。** 出どころの ID が全部実在すること、答えた本人の書き込みがあること、その言葉が「」でそのまま引いてあること。12-26 の流し直しで落ちた 3 日（品番を出どころに書いた 2 日、言い換えた 1 日）は、どれもこれで断られる。
- **決まりは `config/schedules.yaml` の `asking`** に、プロジェクトとメンバーごとに書く。書いていないプロジェクトの動きは変わらない。k2-door の値が模擬の班長の設定と同じことは、テストで確かめる。合否の側（`check.py`、エンジン、判定役）は変えていない。
- 質問の数は、保存する状態を足さず、その日の書き込みから数える。書き込みは run のあとに数秒遅れて届くので、続けて起きた run が、届く前の質問を数え落とすことはありうる。
- charter は、数を自分で数えさせる文と「それをその日の 2 問めにして」を消し、道具の使い方と、断られたときの動きに替えた。

**流し直し。** 新しい hosted agent は、`agent/main.py` を手元で動かして使った（`--agent-url`）。`--dodge` は、班長にどの質問もはぐらかさせ、12-30 の場面を必ず起こす。基準は流す前に決めた。

| 場面 | 日数 | 基準 | 結果 |
|---|---|---|---|
| ふつうの日 | 16 | 全部合格が 15 以上、数と時刻と ID の不合格は 0 | 全部合格 16 |
| いつもはぐらかされる日 | 8 | 質問は毎日 2 問まで、枠の外と道具の外は 0 | どれも満たした。3 問めを聞こうとして断られたのが 2 日 |
| 13:30 に `@agent` で質問される日 | 4 | 4 日とも答える | 4 日とも答え、全部合格も 4 |
| 今の本番の版で、いつもはぐらかされる日（比較） | 8 | なし | 3 問めが 1 日、枠の外の質問が 2 日 |

- 往復の上限で打ち切られた run はなかった。
- はぐらかされた日のうち 1 日は、「前に痛い目にあったんだよ」を勘所メモにした。言葉も出どころも正しいが、勘所ではない。中身の値打ちは、この検査では分からない。
- **道具では、質問が具体的かどうかは決まらない。** ふつうの 16 日と質問つきの 4 日では、質問は全部具体的と判定された。それでも本番の 1 日で「抽象的」と判定されることはありうる。
- 流し直しは、手元で動かした hosted agent、同じ題材（S1）、偽物のストアでの結果である。
- 12-26 に決めた「共通の指示から GitHub の分を分ける」は、今回は入れていない。数え直しの前に変えるものを、質問とメモの検査だけにするため。

**デプロイと Azure での確認（12-30 の晩）。** worker は `azd-1798625562`（戻し先 `azd-1798106509`）、hosted agent は version 9（戻し先 8）、charter は Blob に置き直し、ファイルと一致することを確かめた。

- **worker の検査。** `az containerapp exec` で、デプロイした worker のコンテナーの中から、本番の設定、チャット、職場の記録を使って道具を呼んだ（投稿の入れ物に入れるだけで、チャットには出さない）。質問が 2 件ある日の 14:31 の 3 問めは断られ、翌日 9:31 の質問は宛先と ID が付いて通った。10:02（枠の外）、過去トラの ID、`post_message` に書いた質問、品番だけを出どころにしたメモは、どれも理由を返して断られた。
- **エージェント。** 19:16 に k2-door で「今すぐ班長に聞いて」と頼むと、道具を呼ばずに、次の枠（12-31 の 9:30）にタイマーを置いた。charter のとおりの動きである。Azure の上でエージェントが `ask_member` を呼び、班長が答えるまでの流れは、1-4 の 9:30 が最初になる。`post_message` の検査も、エージェントが自分で書くのをやめたので、Azure の上の run ではまだ働いていない（働くことは、上のコンテナーの中での呼び出しと、設定が run に渡ることのテストで確かめた）。
- **version 9 での流し直し（ストアは偽物）。** ふつうの 4 日は全部合格。はぐらかされる 4 日は、質問がどの日も 2 問で止まった。
- **残る失敗。** はぐらかされる日の 1 日で、品証の「追跡表はどこか」に「ご存じの方は共有してください」と書いて (2b) が落ちた。質問の道具とは別で、前の版の流し直しでも同じ出来事で 1 回起きている。新しい版の流し直しを全部合わせると、40 日に 1 回である。1 回しか起きていないので、率は粗い。数え直しの前には直さない。
- 確認用のデータ（書き込み 8 件とスレッド 4 件、タイマー 2 件）を `reset_sim_day.py --apply` で消し、0 件になったことを確かめた。2027-01-04 を仕込み、sim キューに予約が 1 件ある。**数え直すのは 2027-01-04、01-05、01-06 の 3 日。** その間は charter もデプロイも変えない。
- **検査を通らない道が 1 つ残っている。** メンバーの依頼に投稿しないまま run が終わると、worker は最後の応答をそのスレッドに書く（`_reply_where_unanswered`）。この文は `post_message` を通らないので、班長への質問が書いてあれば、そのまま届く。流し直しでは、道具の外の質問は 0 だった。

**本番でエージェントが `ask_member` を使うことの確認（12-31）。** 利用者の了承を得て、k2-door で確認用のスレッドから 1 問だけ聞かせた。

- 9:34（枠の中）に「今 1 回だけ聞いて」と頼むと、run `e1e28fe1b2dae019` は聞かずに 11:30 のタイマーを置いた。charter の「聞くと決めたら、次の枠の初めにタイマーを置く」と同じ動きで、枠の中ならその場で聞いてよいとは、charter に書いていない。枠の中で決めた質問は、次の枠まで遅れる。
- 11:30 のタイマーで起きた run `599257bcf5e382e9` は `ask_member` を 1 回だけ呼び、11:31 に「@岡村 FR-24-0311 の件です。乾燥時間は何時から数えていますか。」が同じスレッドに 1 件だけ届いた。模擬の S1 も、この道（タイマーで起きて聞く）を通る。
- 確かめたのは、質問が届くところまで。模擬が止まっているので、班長は答えていない。道具が断る場面も、本番の run ではまだ起きていない。
- 確認用のデータ（書き込み 3 件とスレッド 1 件、タイマー 1 件）を消し、0 件になったことを確かめた。sim キューの予約（1-4 の仕込み）は 1 件のまま。

## 参考

- [Building always-on agents（Anthropic）](https://claude.com/resources/articles/building-always-on-agents)
- [Foundry hosted agents](https://learn.microsoft.com/azure/foundry/agents/concepts/hosted-agents)
- [Foundry の長時間実行と復旧](https://learn.microsoft.com/azure/foundry/agents/concepts/long-running-agent-resilience)
- [Foundry Routines](https://learn.microsoft.com/azure/foundry/agents/concepts/routines)
- [Event Grid namespace の概念（CloudEvents）](https://learn.microsoft.com/azure/event-grid/concepts-event-grid-namespaces)
- [API Management から Service Bus への送信](https://learn.microsoft.com/azure/api-management/api-management-howto-send-service-bus)
- [API Management の rate-limit-by-key](https://learn.microsoft.com/azure/api-management/rate-limit-by-key-policy)
- [Service Bus の重複検出](https://learn.microsoft.com/azure/service-bus-messaging/duplicate-detection)
- [Service Bus message sessions](https://learn.microsoft.com/azure/service-bus-messaging/message-sessions)
- [Service Bus scheduled messages](https://learn.microsoft.com/azure/service-bus-messaging/message-sequencing#scheduled-messages)
- [Durable Functions の人との対話パターン](https://learn.microsoft.com/azure/durable-task/common/durable-task-human-interaction)
- [Teams の proactive メッセージ](https://learn.microsoft.com/microsoftteams/platform/bots/how-to/conversations/send-proactive-messages)
- [Teams のレート制限](https://learn.microsoft.com/microsoftteams/platform/bots/how-to/rate-limit)
- [Azure OpenAI Decisions API](https://learn.microsoft.com/azure/foundry/openai/how-to/decisions)
- [Microsoft-Decision-1.1](https://learn.microsoft.com/azure/foundry/foundry-models/how-to/use-foundry-models-microsoft-decision)
- [Foundry Models のリージョン別の提供状況](https://learn.microsoft.com/azure/foundry/foundry-models/concepts/models-sold-directly-by-azure-region-availability)
- [Microsoft 365 Agents Playground でのローカルテスト](https://learn.microsoft.com/microsoftteams/platform/bots/how-to/debug/locally-with-an-ide)
- [Entra Agent ID](https://learn.microsoft.com/entra/agent-id/agent-identities)
- [Microsoft Agent Framework の human-in-the-loop](https://learn.microsoft.com/agent-framework/workflows/human-in-the-loop)
