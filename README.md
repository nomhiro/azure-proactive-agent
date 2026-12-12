# azure-proactive-agent

エンタープライズの業務で使う、プロアクティブ（always-on）なエージェントを Azure 上に構築するリファレンス実装です。人が話しかけなくても、イベントや時刻をきっかけに自分で起きて仕事をし、人の判断が必要なときだけ知らせてきます。設計は Anthropic の「Building always-on agents」の5要素（inbox、timers、memory、permissions、outbox）を下敷きにしており、言語は Python、モデルは Microsoft Foundry の GPT 系を使います。設計の全体は [docs/design.md](docs/design.md) にあります。

現在は M3 まで進んでいます。GitHub の webhook を受けて署名を検証する Ingest（Container Apps）、ルールとモデル（Foundry の Decisions API）でイベントの行き先を決める Triage、イベントを送って判断を見る運用コンソール（ローカル）を足しました。判断された起こすイベントは、M1 の inbox、worker、hosted agent の run にそのまま流れます。M3 では Timers を足しました。朝の brief（`config/schedules.yaml`）と、エージェント自身が設定するフォローアップが、Service Bus の予約メッセージで期限に起きます。M4 では Outbox と Dispatcher、チャットの保存先を足しました。エージェントの通知は outbox に溜まり、dispatcher がプロジェクトのチャットのスレッドに配信し、メンバーの書き込みにはエージェントが同じスレッドで返事します。メンバーが使うチャットアプリ（Entra ID でサインインする Web 画面）も足しました（Teams ボットは作らず、チャット以外のチャネルとして後から足せる形にしました）。

## 必要なもの

- Azure サブスクリプション。リソースグループの作成とロールの割り当てを含むので、サブスクリプションの Owner が確実です。Owner を使わない場合は、リソースを作れるロール（Contributor など）に加えて、ロールの割り当てができるロール（Role Based Access Control Administrator など）が要ります。
- Japan East の Global Standard で `gpt-6-luna` の枠（既定は容量 10）。残りは `az cognitiveservices usage list -l japaneast` で確かめられます。
- [Azure Developer CLI（azd）](https://learn.microsoft.com/azure/developer/azure-developer-cli/install-azd)
- [Azure CLI](https://learn.microsoft.com/cli/azure/install-azure-cli)（Bicep の確認に使います）
- [uv](https://docs.astral.sh/uv/)（Python 3.12 以上は uv が用意します）

## Azure にインフラを作る

作るもの（Foundry、Service Bus、Cosmos DB、Storage、Key Vault、Container Apps の環境ほか）と設定は [docs/design.md の13章](docs/design.md) に書いてあります。キーや接続文字列は使わず、Entra ID と Managed Identity で認証します。

```bash
azd auth login
azd env new <環境名>              # リージョンは japaneast を選ぶ
azd provision --preview           # 変更の予測だけを見る（何も作らない）。すべて新規作成であることを確かめる
azd provision                     # リソースを作る
azd env get-values                # エンドポイントと名前を見る
```

リソースグループは `rg-proagent-<環境名>` になります。予行の結果に既存のリソースの変更が出たら、同じ名前のリソースがすでにあるので、別の環境名にしてください。

作ったものを消すときは `azd down --purge` を使います。Key Vault と Foundry のアカウントはソフト削除されるので、`--purge` を付けないと名前が残り、同じ環境名で作り直すと衝突します。

Key Vault のパージ保護は、作り直しやすさを優先して無効にしています。本番で使うときは `infra/resources.bicep` の `enablePurgeProtection` を true にしてください。

## エージェントと worker を動かす（M1）

上の `azd provision` のあとに行います。構成と確かめた結果は [docs/design.md の14章](docs/design.md) にあります。

```bash
# 1. hosted agent を Foundry にデプロイする（ビルドは Foundry 側。数分かかる）
uv run python scripts/deploy_agent.py

# 2. デモ用の memory（demo/memory）を Blob に置く。charter.md はエージェントが書けないので、ここから置く
uv run python scripts/seed_memory.py

# 3. worker を Container Apps にデプロイする（イメージは Container Registry の中でビルドする）
azd deploy worker

# 4. inbox にイベントを送る。worker は 0 から起き、同じプロジェクトの2件を1回の run にまとめる
uv run python scripts/send_event.py --text "PR #14 のレビューが止まっている" --text "CI が失敗している"
az containerapp logs show -g <リソースグループ> -n <worker のアプリ名> --tail 50 --format text
```

worker をローカルで動かすこともできます（自分の Entra ID で Azure に入ります）。`--azd-env` で `azd env get-values` の内容を読みます。

```bash
uv run python -m proactive_agent.worker --azd-env      # inbox を待つ。Ctrl+C で止める
uv run python scripts/run_once.py --text "PR #12 が止まっている"   # Service Bus を通さずに1回の run だけ動かす
```

自分の Entra ID で動かすには、Service Bus、Storage、Foundry のデータプレーンのロール（`azd provision` が付けます）が要ります。

## イベントを受けて判断する（M2）

上の `azd provision` と M1 の手順（hosted agent のデプロイ、memory の用意）のあとに行います。構成と確かめた結果は [docs/design.md の15章](docs/design.md) にあります。

```bash
# 1. 3つのアプリ（worker、ingest、triage）を Container Apps にデプロイする。同じイメージを使い、環境変数 PROACTIVE_ROLE で役割を分ける
azd deploy
azd provision   # もう一度。deploy はイメージだけを差し替えるので、Ingest の ingress のポートを 80 から 8080 に直すために要る

# 2. GitHub の webhook の共有秘密を Key Vault に作る（値は表示しない。ローテーションは --rotate）
uv run python scripts/set_webhook_secret.py

# 3. 運用コンソールをローカルで動かす（az login の ID で Key Vault と Cosmos DB を読む。http://127.0.0.1:8765）
uv run python -m proactive_agent.console
```

コンソールの画面で雛形のイベントを選んで送ると、Key Vault の秘密で署名して Ingest の公開 URL に POST します。署名を壊して送る、同じイベントをもう一度送る、もできます。送ったイベントが、ルールで決まったか、モデルが決めたか、重複として捨てられたかは、同じ画面のタイムラインに出ます（判断と、起こした場合の run が `event_key` でつながります）。判断のルールのうち、組織のものは `config/rules.yaml`、プロジェクトのものは Cosmos DB（`scripts/rules.py` で案を作り、影の評価をして、有効にします。コンソールの「ルール」の画面（`/rules`）でも、版と履歴、案と影の評価を見て、有効化と切り戻しができます。[19章](docs/design.md)）、受け付ける送り元は `config/sources.yaml`、リポジトリとプロジェクトの対応は `config/assignments.yaml` にあります。

通しの確認は、コンソールを動かしたまま `uv run python scripts/verify_m2.py batch --state <JSON のパス>` で行います（`wait`、`late`、`report` が続きます。窓の外の重複は 12 分以上あけて `late` で送ります）。

## 決まった時刻と期限に起きる（M3）

上の手順のあとに行います。構成と確かめた結果は [docs/design.md の16章](docs/design.md) にあります。

```bash
# 1. Cosmos DB に timers を足す（変更の予測を見てから）
azd provision --preview && azd provision

# 2. worker、triage をデプロイし、ツールが増えた hosted agent の version を作り直す
azd deploy worker && azd deploy triage
uv run python scripts/deploy_agent.py

# 3. config/schedules.yaml（平日の朝9時の brief）を Timer ストアに反映して、次の回を予約する。何度実行してもよい
uv run python scripts/timers_sync.py sync
uv run python scripts/timers_sync.py list     # ストアの内容と、inbox に予約されているメッセージ
```

完了条件の確認は `uv run python scripts/verify_m3.py brief`（短い cron の仮の schedule で、brief が続けて2回起き、保留イベントが1回目だけに渡ること）、`followup`（フォローアップが期限に起き、取り消したものは起きないこと）、`scale`（予定の間は worker が 0 のままで、期限に起きること）、`arm`（本番の brief の予約時刻）で行います。

## 通知をチャットに届ける（M4）

上の手順のあとに行います。構成と確かめた結果は [docs/design.md の17章](docs/design.md) にあります。

```bash
# 1. Cosmos DB の outbox と chat、Service Bus の outbox キュー、dispatcher を足す（変更の予測を見てから）
azd provision --preview && azd provision

# 2. worker を先に、そのあと dispatcher をデプロイし、投稿のツールが増えた hosted agent の version を作り直す
azd deploy worker && azd deploy dispatcher
uv run python scripts/deploy_agent.py

# 3. 確認用のプロジェクト（連絡する時間帯の制約がない charter）を memory に置く
uv run python scripts/seed_memory.py
```

完了条件の確認は `uv run python scripts/verify_m4.py wake`（起こすイベントで、通知がチャットのスレッドに届くこと）、`related`（続報が同じスレッドに返るか）、`reply`（メンバーの書き込みにエージェントが同じスレッドで返事すること）、`dispatch`（合成した outbox の行を dispatcher に配信させる。dispatcher の環境変数 `DISPATCH_FAULTS` に `transient=2` や `crash_after_deliver=1` を付けると、再試行と、落ちたあとの再配信が1件で済むことを確かめられる）で行います。`DISPATCH_FAULTS` は確認のための障害の注入で、既定は無効です。確認のあとは必ず外してください。運用コンソールには、outbox の状態とチャットのスレッドが出ます。

## メンバーが使うチャットアプリ（M4）

プロジェクトのメンバーが、エージェントと同じチャネルで話す Web 画面です。Container Apps 組み込みの認証（Easy Auth）で Entra ID にサインインし、プロジェクトのスレッドを読み、新しいスレッドを始め、返信します。書き込みは inbox に `member_message` として入り、エージェントが同じスレッドに返事します。ディレクトリにサインインできる人は、全プロジェクトを読み書きできます。承認が要る操作は、スレッドに出る承認カードのボタンで承認します。押したことは inbox に `approval_result` として入り、承認できるロールを持つ人かどうかは worker が確かめます（M5。[18章](docs/design.md)）。

```bash
# 1. Entra のアプリ登録を作る（冪等。クライアントシークレットは作らない。個人アカウントでは Graph の Bicep が使えないため script）
uv run python scripts/setup_chat_auth.py

# 2. chat の Container App を足す（アプリ登録の client ID が AZURE_CHAT_CLIENT_ID に入っていないと通らない）
azd provision --preview && azd provision
azd deploy chat
azd provision        # 初回だけ。イメージを載せたあとで、待ち受けのポートを 8080 に直す（ingest と同じ）

# 3. 確認（az login した本人の bearer トークンで API を呼ぶ）
uv run python scripts/verify_chat.py edge     # 未認証の扱い、偽の見出し
uv run python scripts/verify_chat.py post     # 新しいスレッドと返信、エージェントの返事
uv run python scripts/verify_chat.py retry    # 同じ message_id の再送が二重にならないこと
uv run python scripts/verify_chat.py origin   # 別のオリジンからの POST を断ること

# 4. 承認カードのボタン（M5。承認待ちを作ってから、本人のロールを scripts/members.py で付け外しして押す）
uv run python scripts/verify_m5.py request
uv run python scripts/verify_m5.py chat-card --negatives
uv run python scripts/verify_m5.py chat-approve --expect denied-missing-role   # ロールがなければ実行されない
```

URL は `azd env get-values` の `AZURE_CHAT_URL` です。ブラウザーで開くとサインインに転送されます。構成と確かめた結果は [docs/design.md の17章](docs/design.md) にあります。

## ローカルでの開発

```bash
uv sync                                 # 依存を入れる
uv run ruff check .                     # lint
uv run ruff format --check .            # 書式の確認
uv run pytest                           # テスト（Azure には出ない。偽の agent と偽の memory で run の振る舞いを確かめる）
az bicep build --file infra/main.bicep --stdout > /dev/null   # Bicep の確認
az bicep lint --file infra/main.bicep
```

CI（GitHub Actions）は上と同じ確認を行います。Azure へのデプロイは CI ではしません。

## ライセンス

[MIT](LICENSE)
