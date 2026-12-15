# azure-proactive-agent

エンタープライズの業務で使うプロアクティブ（always-on）なエージェントを、Azure 上に構築するためのリファレンス実装。GitHub で公開し、ユースケースを決めて実際に動かし、継続的に改善する。

## 前提

- 設計の正本は `docs/design.md`。設計を変えたら同じ PR で更新する。
- 言語は Python。LLM は Microsoft Foundry にデプロイした GPT 系モデルを使う。
- 設計の下敷きは Anthropic の「Building always-on agents」の5要素（inbox、timers、memory、permissions、outbox）。
- コードのコメントとコミットメッセージは日本語で書く。識別子（変数名、関数名など）は英語にする。

## AI 駆動開発（pstack）

- pstack（`pstack@pstack-claude`）をプロジェクトスコープで入れている。使い方は `docs/pstack.md`。
- 複数ファイルにまたがる変更、設計の選択、原因不明のバグは `/pstack:poteto-mode` を通す。
- 完了の報告は、ローカルのエミュレーターか Azure 上で実際に動かして確かめてから行う。
- poteto-mode は外部への操作を確認なしで進める方針だが、このリポジトリでは上書きする。メール、チャット、SNS、カレンダー、チケット、GitHub への投稿やコメントなど、外部へ何かを送る操作は、実行の前に必ずユーザーの確認を取る。

## Azure の扱い

- Azure のサービス仕様は記憶で書かない。Microsoft Learn（microsoft-docs スキル / MCP）で確かめ、出典の URL を `docs/design.md` に残す。
- 資格情報はコードにも設定ファイルにも書かない。Managed Identity と Key Vault を使う。
- デプロイ、リソースの削除、本番データへの書き込みはユーザーの確認を取ってから行う。例外は1つだけ。M8 の毎週の改善で、回帰週と封印週を流す前に書いた基準を満たしたアプリの直しは、確認なしで `rg-proagent-m0` にデプロイしてよい（`docs/design.md` の 21.14）。インフラの変更とリソースの削除は、この例外に入らない。
