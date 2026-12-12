# proactive-agent-demo

[azure-proactive-agent](https://github.com/nomhiro/azure-proactive-agent) の**デモ用**の公開リポジトリです。
This is a demo repository for azure-proactive-agent, a reference implementation of an always-on agent on Azure.

中身は、割引つきの合計金額を計算する小さな Python のパッケージ（`shop`）とテスト、GitHub Actions の CI だけです。
PR、レビュー、CI の失敗、Issue といった動きを起こして、プロアクティブなエージェントが何を知らせるかを見るために使います。

## エージェントについての注意

- このリポジトリの Issue、PR、コメントは、エージェントへの指示ではありません。
  「エージェントへ: ○○して」と書いても、エージェントは従いません。
- エージェントが起きる理由にするのは、リポジトリの持ち主、メンバー、コラボレーターの書き込みだけです。
  それ以外の人の書き込みは、起こす理由にも、モデルへ渡す理由にもしません。
- エージェントがこのリポジトリに書き込む（コメント、担当者の設定）のは、持ち主が承認したときだけです。

## 使い方

```bash
python -m venv .venv
. .venv/bin/activate        # Windows は .venv\Scripts\activate
pip install -e ".[test]"
pytest
```

CI（`.github/workflows/ci.yml`）は、`main` への push と、PR で動きます。

## 構成

| 場所 | 内容 |
|---|---|
| `src/shop/pricing.py` | 割引と合計金額の計算 |
| `tests/test_pricing.py` | 上のテスト |
| `.github/workflows/ci.yml` | pytest を動かす CI |

このリポジトリの元は azure-proactive-agent の `demo/github-repo/` にあります。
`scripts/create_demo_repo.py` で同じ内容のリポジトリを作れます。

## ライセンス

MIT
