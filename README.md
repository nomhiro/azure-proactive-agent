# azure-proactive-agent

エンタープライズの業務で使う、プロアクティブ（always-on）なエージェントを Azure 上に構築するリファレンス実装です。人が話しかけなくても、イベントや時刻をきっかけに自分で起きて仕事をし、人の判断が必要なときだけ知らせてきます。設計は Anthropic の「Building always-on agents」の5要素（inbox、timers、memory、permissions、outbox）を下敷きにしており、言語は Python、モデルは Microsoft Foundry の GPT 系を使います。設計の全体は [docs/design.md](docs/design.md) にあります。

現在は M1 まで進んでいます。inbox（Service Bus の session）からイベントを受け取る worker（Container Apps）と、memory を読み書きする hosted agent（Foundry）が動きます。次の項目は M2（Event Gateway と Triage）です。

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
