# azure-proactive-agent

エンタープライズの業務で使う、プロアクティブ（always-on）なエージェントを Azure 上に構築するリファレンス実装です。人が話しかけなくても、イベントや時刻をきっかけに自分で起きて仕事をし、人の判断が必要なときだけ知らせてきます。設計は Anthropic の「Building always-on agents」の5要素（inbox、timers、memory、permissions、outbox）を下敷きにしており、言語は Python、モデルは Microsoft Foundry の GPT 系を使います。設計の全体は [docs/design.md](docs/design.md) にあります。

現在は M0（リポジトリの骨組みと、共通のインフラ）の段階です。アプリのコードはまだありません。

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

## ローカルでの開発

```bash
uv sync                                 # 依存を入れる
uv run ruff check .                     # lint
uv run ruff format --check .            # 書式の確認
uv run pytest                           # テスト（M1 から。それまでは 0 件で終了コード 5）
az bicep build --file infra/main.bicep --stdout > /dev/null   # Bicep の確認
az bicep lint --file infra/main.bicep
```

CI（GitHub Actions）は上と同じ確認を行います。Azure へのデプロイは CI ではしません。

## ライセンス

[MIT](LICENSE)
