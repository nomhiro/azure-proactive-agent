# pstack の使い方（このリポジトリ向け）

このリポジトリでは、AI 駆動開発のワークフローとして pstack を Claude Code に入れている。この文書では、導入した版、セットアップ手順、このプロジェクトでよく使うスキル、注意点をまとめる。

## pstack とは

pstack は Lauren Tan（poteto）が作った、コーディングエージェント向けのワークフロー集である。元は Cursor のプラグイン（`cursor/plugins` の `pstack/`）として公開された。中身は Agent Skills 形式の SKILL.md の集まりで、次の3層でできている。

- **poteto-mode**: 入口のスキル。タスクに合うプレイブック（手順書）を選び、手順を ToDo に写してから作業する。
- **プレイブック 22 本**: Feature、Bug fix、Investigation、Multi-phase plan、Shipping などの作業別の手順。
- **原則 24 本**: Prove It Works、Laziness Protocol、Model the Domain などの設計・検証の原則。それぞれが `principle-*` スキルとして入っている。

狙いは、エージェントが「直りました」と言いながら実は壊れている状態を防ぐことにある。作業の前に深く調べ、実物で動作を確かめてから完了を報告させる。

## 導入した版

| 項目 | 値 |
|---|---|
| 入手元 | [michael-denyer/pstack-claude](https://github.com/michael-denyer/pstack-claude)（非公式の Claude Code 移植版、MIT） |
| プラグイン ID | `pstack@pstack-claude` |
| 版 | 0.9.181（マーケットプレイスのコミット `3e06574`、2026-12-09 時点） |
| スコープ | project（`.claude/settings.json` に記録） |
| 原作 | Lauren Tan（poteto）。公式版は [cursor/plugins](https://github.com/cursor/plugins/tree/main/pstack) |

移植版を選んだ理由は2つある。Cursor 固有の名前をインストール前に Claude Code 向けに変換していること、SessionStart フックで poteto-mode への振り分けを自動で入れてくれることである。公式版の Claude Code 対応は、Cursor 名の読み替えを実行時にエージェントへ任せている。

移植版は第三者が保守しているコードである。導入時にフックのスクリプトを読み、Claude Code 向けのフックがやることを確認した。内容はローカルのモデル設定シートを読むことと、固定の文章を標準出力に出すことだけで、ネットワークへの接続もファイルへの書き込みもしない。

## セットアップ

### 1. プラグインを入れる

リポジトリの `.claude/settings.json` に、マーケットプレイス（`extraKnownMarketplaces`）と有効化（`enabledPlugins`）の設定がすでに入っている。clone したあと Claude Code を起動してフォルダを信頼すると、インストールを促されるはずである（この挙動は未検証）。促されない場合や、手動で入れる場合は次のコマンドを使う。

```powershell
claude plugin marketplace add michael-denyer/pstack-claude --scope project
claude plugin install pstack@pstack-claude --scope project
```

Claude Code の中で行う場合は `/plugin marketplace add michael-denyer/pstack-claude` と `/plugin install pstack@pstack-claude` を使う。

インストールした後は Claude Code を再起動する。起動中のセッションにはスキルが読み込まれない。

### 2. 読み込まれたか確認する

```powershell
claude -p "SessionStart フックで 'You have pstack' という文が入ったか、pstack: で始まるスキルを3つ挙げて答えて" --max-turns 1
```

2026-12-09 に Windows 11 と Claude Code 2.1.340 の組み合わせで実行し、フックが動くこと、`pstack:` で始まるスキルが見えること、原則スキルが 24 本あることを確認した。フックは `session-start.sh` を Git Bash で動かしている。

### 3. モデルの割り当てを決める（任意）

```text
/pstack:setup-pstack
```

対話形式で、役割ごとに使うモデル（opus、fable、sonnet、haiku）と推論の強さを決める。設定の保存先は2つから選べる。

- **ユーザーシート** `~/.claude/pstack-models.md`: 自分のすべてのプロジェクトで使う。
- **プロジェクトシート** `.claude/pstack-models.md`: このリポジトリに commit し、他の開発者にも同じ設定を使わせる。あわせてリポジトリ直下の `CLAUDE.md` に `@.claude/pstack-models.md` を1行足す。

シートを作らなくても、各スキルに書かれた既定値で動く。既定ではパネルレビューに fable も入るので、使用量を抑えたい場合はシートで外す。

### 4. 更新

第三者のマーケットプレイスは自動更新が既定で切れている。手動で更新するときは次のコマンドを使う。

```powershell
claude plugin marketplace update pstack-claude
claude plugin update pstack@pstack-claude
```

更新後は再起動が必要である。

## 基本の流れ

SessionStart フックが毎回、次の条件に当てはまるタスクは `pstack:poteto-mode` を通すよう Claude に指示する。

- 2ファイル以上に手を入れる、または他のファイルから呼ばれるシグネチャを変える
- 設計やアーキテクチャの選択を含む
- 原因がわからないバグ、または性能の問題

小さな修正、質問、1行の編集は poteto-mode を通さずに直接進める。CLAUDE.md の指示やユーザーの直接の依頼は、フックの指示より優先される。

明示的に始めるときは、ゴールと確認方法をつけて呼ぶ。

```text
/pstack:poteto-mode Service Bus の inbox から1ユーザー分のイベントを取り出して run を1回実行する worker を作る。ローカルの Service Bus エミュレーターで、2件のイベントが1回の run にまとまることを確認する
```

poteto-mode はおおむね次の順で進む。

1. ゴールと、それを満たす最小の変更を言い直す
2. タスクに合うプレイブックを選び、手順を ToDo に写す
3. コードを書く前に、扱うデータの形を決める。関数の境界をまたぐ設計は `architect` に回す
4. 実装は必要に応じてサブエージェント（`pstack:poteto-agent`）に任せる
5. 実物で動作を確かめる（Prove It Works）。テストが通る、コンパイルできる、だけでは完了にしない
6. 返答では、判断に効いた原則と、それで何を変えたかを書く

### 自律性について（重要）

poteto-mode の SKILL.md は、自律性を次のように定めている。

- 「Just do it」。MCP ツールは何でも使ってよい。やり直しのきく作業と外部への操作（チームのチャットへの投稿、チケットの更新、評価の実行）は聞かずに進める。
- 取り消せない書き込み（共有ブランチへの force push、デプロイ、データの削除、顧客へのメッセージ）の前では必ず止まる。

つまり、チャットへの投稿やチケットの更新は、既定では確認なしで行われうる。このマシンにはメールやカレンダー、SNS に書き込める MCP コネクタがつながっている。そこでこのリポジトリの `CLAUDE.md` に、外部へのメッセージ送信や投稿の前には必ず確認を取る規則を書いた。フックの指示より `CLAUDE.md` が優先される。

## このプロジェクトでよく使うスキル

全部で 45 本のスキル（原則スキルを除く）があるが、このリポジトリの作業で出番が多いのは次のものである。

### 設計の段階

| スキル | 使う場面 |
|---|---|
| `/pstack:poteto-mode` | 迷ったらまずこれ。適切なプレイブックに振り分ける |
| `/pstack:poteto-help` | どのスキルやプレイブックを使えばよいか相談する |
| `/pstack:in-your-own-words` | 着手前に、エージェントがゴールを正しく理解したか言い直させる |
| `/pstack:sharpen` | 依頼文を、範囲は広げずに深く掘り下げた形に書き直す |
| `/pstack:architect` | 型、シグネチャ、モジュール構成を先に決め、実装中も設計を見張る |
| `/pstack:interrogate` | 設計案や差分を複数のモデルにぶつけ、見落としを探す |
| `/pstack:figure-it-out` | 既存のプレイブックに合わない大きな作業の手順を設計する |

### 実装の段階

| スキル | 使う場面 |
|---|---|
| `/pstack:tdd` | 回帰テストを先に書いてから直す |
| `/pstack:arena` | 難しい実装を複数案で並行して作らせ、良いところを合わせる |
| `/pstack:swarm` | 調査や網羅的な確認を並列ワーカーに分ける |
| `/pstack:how` | 既存コードや Azure SDK の仕組みを読み解く |
| `/pstack:blast-radius` | 変更が差分の外で何を壊しうるかを、実際に動かして確かめる |
| `/pstack:create-verification-skill` | このアプリを実際に動かして確かめるプロジェクト専用の `verify` スキルを作る |

### レビューと出荷の段階

| スキル | 使う場面 |
|---|---|
| `/pstack:deslop` | commit 前に、AI が書きがちな冗長なコードを削る |
| `/pstack:no-comments` | レビュー前に、不要なコメントを洗い出す |
| `/pstack:thermos` | セキュリティと正しさ、保守性の2系統の厳しいレビューを並行して行う |
| `/pstack:make-pr-easy-to-review` | 履歴と PR 説明を整え、レビューしやすくする |
| `/pstack:babysit` | 開いた PR の CI 失敗とレビューコメントに対応する |

### 文章（ブログ・ドキュメント）

| スキル | 使う場面 |
|---|---|
| `/pstack:technical-writing` | ドキュメント、commit メッセージ、PR 説明の書き方の基準 |
| `/pstack:unslop` | 文章から AI っぽい言い回しを削る（英語向け。日本語は `yomiyasu` スキルを併用する） |

### 原則の呼び方

原則はスラッシュコマンドとしても呼べるが、普段は依頼文の中で名前を出せばよい。たとえば「Make Operations Idempotent を守って worker の再試行を設計して」と書く。このプロジェクトで特に効く原則は次のとおり。

- **Make Operations Idempotent**: worker が落ちて同じイベントを再処理しても、結果が同じになるようにする
- **Separate Before Serializing Shared State**: 同じユーザーの run が並行して memory を書き換えないよう、共有そのものをなくす
- **Boundary Discipline**: Webhook やメールなど外から来るデータは境界で検証し、内側では型を信じる
- **Prove It Works**: Azure 上またはエミュレーターで実際に動かして確かめる
- **Never Block on the Human**: やり直しのきく作業では聞かずに進めて結果を見せる

## プロジェクト独自のプレイブック

pstack は、リポジトリの `.agents/playbooks/` に置いた Markdown を独自のプレイブックとして読む。既存のプレイブックを拡張する形で書く。たとえば「Feature の Prove It Works の手順で、Azure へのデプロイ前に Bicep の what-if を必ず実行する」といった規則を足せる。書式の詳細は poteto-mode の SKILL.md の「Project playbooks」節にある。pstack を更新したあとは、次のコマンドで独自プレイブックが新しい版と食い違っていないか確かめる。

```powershell
node "$env:USERPROFILE\.claude\plugins\marketplaces\pstack-claude\plugins\pstack\skills\poteto-mode\scripts\check-playbooks.mjs"
```

## 注意点と制限

- **非公式版である**: Anthropic や Cursor の公式品ではない。更新時はリリースノート（リポジトリの `CHANGES.md`）を見て、フックに変更がないか確かめる。
- **自動の振り分けを止めたいとき**: シートに `session hook: off` を書くか、環境変数 `PSTACK_SESSION_HOOK=off` を設定する。
- **サブエージェントのモデル**: Claude Code の Agent ツールが受け付ける opus、fable、sonnet、haiku の4種類から選ぶ。完全なモデル ID は受け付けない。
- **小さな作業には重い**: 1ファイルの軽い修正にまで poteto-mode を通すと遅くなる。フックの条件どおり、小さな作業は直接進める。
- **Cursor 専用の機能は使えない**: Benny（Slack から PR を作る自動化）や Cursor 組み込みのコマンドに頼る部分は Claude Code にない。
- **使用量**: `arena`、`swarm`、`interrogate`、`thermos` は複数のサブエージェントを並行して動かすので、使用量が増える。難しい作業に絞って使う。

## 参考

- [michael-denyer/pstack-claude](https://github.com/michael-denyer/pstack-claude)
- [cursor/plugins の pstack](https://github.com/cursor/plugins/tree/main/pstack)
- [A deep dive into pstack（Flavio Copes）](https://flaviocopes.com/pstack)
