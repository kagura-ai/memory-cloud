<p align="center">
  <a href="https://www.kagura-ai.com/ja/">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="docs/assets/kagura-logo-dark.svg">
      <img src="docs/assets/kagura-logo.svg" alt="Kagura AI" width="220">
    </picture>
  </a>
</p>

<h1 align="center">Kagura Memory Cloud</h1>

<p align="center">
  <strong>次のAIとの会話を、これまでの続きから。</strong><br>
  あなたとチームの知識を、複数のAIエージェントで共有する記憶プラットフォーム。<br>
  オープンソース · セルフホスト対応 · MCP + REST API
</p>

<p align="center"><a href="README.md">English</a> · 日本語</p>

<p align="center">
  <a href="https://chatgpt.com/plugins/plugin_asdk_app_6adacc9eaf5481919a85fad2aaa7aade"><strong>ChatGPTで開く</strong></a> ·
  <a href="https://memory.kagura-ai.com/login"><strong>クラウド版に無料で登録</strong></a> ·
  <a href="#クイックスタート"><strong>セルフホストで試す</strong></a> ·
  <a href="#ベンチマーク精度とコストを一緒に見る">ベンチマーク</a> ·
  <a href="docs/README.md">ドキュメント</a>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache_2.0-blue.svg" alt="Apache 2.0 ライセンス"></a>
  <a href="https://github.com/kagura-ai/memory-cloud/releases"><img src="https://img.shields.io/github/v/release/kagura-ai/memory-cloud" alt="最新リリース"></a>
  <a href="https://github.com/kagura-ai/memory-cloud/actions/workflows/ci.yml"><img src="https://github.com/kagura-ai/memory-cloud/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://modelcontextprotocol.io/"><img src="https://img.shields.io/badge/MCP-Streamable_HTTP-purple.svg" alt="MCP over Streamable HTTP"></a>
</p>

## 会話が変わっても、仕事の経緯は引き継げる

> **DolphinBench：600タスク中455（75.8%）、自社測定（2026年11月23日）。** HermesとGPT 5.6 Lunaの組み合わせで、Kagura Memory Cloudは、ベンチマークが公開しているHermes + Lunaのどの記憶システムよりも多くのタスクに合格しました（Mem0 424、Hindsight 417、Honcho 411）。自己申告の結果で、メンテナーの審査待ちです：[実行記録](https://github.com/mem0ai/dolphinbench/pull/16) · [証拠](https://github.com/kagura-ai/dolphinbench/releases/tag/kagura-memory-cloud-hermes-20261123) · [比較](#dolphinbench行動するエージェントの記憶)。

> **OpenAI Plugin公開済み：** [ChatGPTにKagura Memory Cloudを追加](https://chatgpt.com/plugins/plugin_asdk_app_6adacc9eaf5481919a85fad2aaa7aade)して、Kaguraにサインインすれば、会話の中で記憶を保存・検索できます。他のAIとの接続方法は[対応プラットフォーム](#対応プラットフォーム)をご覧ください。

昨日説明したプロジェクト。今日決めた設計と、その理由。新しいチャットを開いたり、別のAIに切り替えたり、チームに作業を渡したりするたびに、最初から説明していませんか。

**Kagura Memory Cloudは、人とAIが一緒に使える「記憶の置き場所」です。** ある会話で保存した知識を、同じワークスペース・コンテキストにつながる別のAIからも呼び出せます。Web画面で中身を確認し、編集・整理することもできます。

**ChatGPT・Claude・Codex・Cursor・Gemini・Muse・Grok・Microsoft 365 Copilot**に対応しています。ChatGPTには公開済みプラグインを追加でき、対応クライアントからはMCPでも接続できます。アプリへの組み込みにはREST APIと[Python SDK](https://github.com/kagura-ai/kagura-memory-python-sdk)も使えます。

| こんなときに | 記憶をこう使える |
|---|---|
| 久しぶりにプロジェクトを再開する | 決めたこと、制約、残っている課題を思い出す。 |
| 用途に合わせてAIを使い分ける | 同じプロジェクトの知識を、複数のツールで使う。 |
| チームで仕事を進める | ワークスペースとコンテキストの権限に応じて知識を共有する。 |
| 方針や仕様が変わる | 古い記憶を置き換え、変更履歴を残す。 |
| AIエージェントを開発する | 会話ログを丸ごと渡す代わりに、必要な記憶を検索する。 |

<p align="center">
  <a href="https://www.kagura-ai.com/demo/terminal-en-cli-2x.mp4">
    <img src="docs/assets/cli-demo.gif" alt="Claude CodeがKagura Memory Cloudから保存済みの記憶を検索するデモ" width="760">
  </a><br>
  <em>保存した記憶をAIが呼び出す様子 — <a href="https://www.kagura-ai.com/demo/terminal-en-cli-2x.mp4">デモを見る（英語）</a></em>
</p>

## クイックスタート

### 試し方を選ぶ

| | はじめ方 | 必要なもの |
|---|---|---|
| **クラウド版 Kagura AI** | [無料で登録](https://memory.kagura-ai.com/login) · [AIクライアントを接続](https://www.kagura-ai.com/ja/help/connect/) | アカウントと対応AIクライアント。招待は不要で、誰でも登録して無料のお試しプランから始められます。 |
| **セルフホスト版 Memory Cloud** | 下のセットアップを実行 | Docker Compose、Python 3.11+、Bash、埋め込みプロバイダ。 |

### 対応プラットフォーム

| クライアント | はじめ方 |
|---|---|
| **ChatGPT — OpenAI Plugin公開済み** | [Kagura Memory Cloudを追加](https://chatgpt.com/plugins/plugin_asdk_app_6adacc9eaf5481919a85fad2aaa7aade)し、Kagura AIのアカウントでサインイン。 |
| **Claude / Claude Desktop** | [リモートMCPで接続](docs/mcp-clients.md#claude-desktop--claude-chat-web)し、Kaguraにサインイン。 |
| **Claude Code** | [MCPを接続](docs/mcp-clients.md#claude-code-recommended)。任意のプラグインでセッション管理も追加。 |
| **Codex** | [MCP接続と任意のスキルプラグインを設定](docs/getting-started.md#codex-cli)。 |
| **Cursor** | [Cursorの設定にMCPサーバーを追加](docs/getting-started.md#cursor)。 |
| **Gemini / Gemini CLI** | [カスタムMCP接続](docs/mcp-clients.md#gemini-custom-mcp-connector)、または[CLI設定](docs/mcp-clients.md#gemini-cli)を利用。 |
| **Muse** | [リモートMCPサーバーを追加](docs/mcp-clients.md#muse)し、Kaguraにサインイン。 |
| **Grok / Grok Bot** | [リモートMCPで接続](docs/mcp-clients.md#grok--grok-bot)し、Kaguraにサインイン。 |
| **Microsoft 365 Copilot** | [MCP・OAuthで接続](docs/microsoft-365-copilot.md)。運用者によるOAuthクライアント設定とMicrosoft側の登録が必要。 |
| **その他のMCPクライアント・自作アプリ** | [Streamable HTTPまたはREST API](docs/mcp-clients.md#other-mcp-clients--rest-api)を利用。 |

公開済みChatGPTプラグインの接続先はクラウド版Kagura AIで、利用にはアカウントが必要です。自分で運用するMemory Cloudには[カスタムMCP接続](docs/mcp-clients.md#chatgpt-desktop)を使います。

### ローカルで起動する

Linux・macOS、またはWindowsのWSL2で、Dockerを起動して実行します。

```bash
git clone https://github.com/kagura-ai/memory-cloud.git
cd memory-cloud
bash setup.sh
```

対話形式で設定用のシークレット生成、固定バージョンのPython依存関係とKagura CLIの導入、サービス起動、DBマイグレーション、管理者アカウントとMCP設定の作成まで進みます。`uv`の導入が必要な場合は`curl`を使います。Node.jsはDocker内で動くので、ホストへのインストールはフロントエンド開発時だけ必要です。

**記憶の検索には埋め込みモデルが必要です。** OpenAI APIキー、または接続可能なセルフホストの埋め込みサーバーを設定してください。Google/GitHubログインの設定は任意で、ローカルの管理者はパスワードとMFAでログインできます。個別の手順は[セットアップガイド](docs/getting-started.md)を参照してください。

| 開く場所 | 用途 |
|---|---|
| [localhost:3000](http://localhost:3000) | ログインして記憶を管理する。 |
| `http://localhost:8080/mcp` | ローカルのMCPクライアントを接続する。 |
| [localhost:8080/redoc](http://localhost:8080/redoc) | 起動中のサーバーのREST API仕様を見る。 |

ルートのCompose構成はローカル開発用です。公開サーバーとして運用する場合は[デプロイガイド](docs/deployment.md)を使ってください。

### 最初の記憶を試す

1. Web画面で **my-first-project** というコンテキストを作成します。コンテキストは、プロジェクトやテーマごとに記憶をまとめる入れ物です。
2. [MCPクライアント設定](docs/mcp-clients.md)に従ってAIを接続します。Claude Codeではセットアップが生成する`.mcp.json`を再起動後に読み込みます。他のクライアントにはそれぞれの設定が必要です。Web版のAIから接続する場合は、手元の`localhost`ではなく、外部から到達できるHTTPSサーバーを使います。
3. AIに保存を頼みます。

   > Kaguraのmy-first-projectに覚えて：このアプリのDBにはPostgreSQLを採用した。トランザクションとリレーショナルな検索が必要だから。

4. 接続したAIで**新しい会話**を開き、聞いてみます。

   > Kaguraのmy-first-projectを検索して。DBには何を採用した？ その理由も教えて。

Web画面に記憶が残り、新しい会話で検索ツールが呼ばれることを確認してください。同じコンテキストを利用できる別のAIでも試せます。

保存するのは、あなたや連携機能が明示的に書き込んだ情報です。接続しただけで過去のチャット全体が取り込まれるわけではありません。認証情報は記憶やGitに保存しないでください。

## ベンチマーク：精度とコストを一緒に見る

「どれだけ覚えられるか」に加え、「どれだけの記憶を読めば答えられるか」。[公開ベンチマーク](https://www.kagura-ai.com/ja/benchmarks/)では、回答の正確さと費用を比較しています。

| LoCoMo：3会話・472問 | KMC v0.152.0 | 会話ログの全量入力 |
|---|---:|---:|
| 正答率（厳密な判定） | **84.2%** | 89.0% |
| 回答時に読む記憶トークン | **80%削減** | 比較基準 |
| 回答時のモデル利用費用 | **66%削減** | 比較基準 |

2026年11月10日の事前登録済み測定で、開発者自身による評価です。adversarial問題は対象外。費用に記憶の構築・サービス利用料は含みません。全量入力より正答率が下がるトレードオフもあり、データセット全体の公式スコアや、あらゆる用途での性能保証ではありません。

11月12日の**v0.156.0**での再測定は、**緩やかな判定で91.3%／厳密な判定で83.7%**でした。同じ会話での結果を見て改良した後の、事前登録なしの測定です。上の測定・費用削減率とは分けて読んでください。

### DolphinBench：行動するエージェントの記憶

[DolphinBench](https://github.com/mem0ai/dolphinbench)は、3人分の履歴（13,539メッセージ）をエージェントに渡したあと、模擬アプリの中で600のタスクを行わせます。覚えているべきことに沿って正しく操作できたときだけ合格です。ベンチマークのHermes構成とGPT 5.6 Lunaに、記憶としてKagura Memory Cloudを組み合わせて測定しました。

| 記憶（Hermes + GPT 5.6 Luna） | 合格タスク（600中） | 出典 |
|---|---:|---|
| **Kagura Memory Cloud v0.156.0** | **455（75.8%）** | 自社測定、2026年11月23日。[審査待ち](https://github.com/mem0ai/dolphinbench/pull/16) |
| Mem0 | 424（70.7%） | ベンチマークの公開結果 |
| Hindsight | 417（69.5%） | ベンチマークの公開結果 |
| Honcho | 411（68.5%） | ベンチマークの公開結果 |
| Hermes内蔵メモリ | 394（65.7%） | ベンチマークの公開結果 |
| Supermemory | 355（59.2%） | ベンチマークの公開結果 |

比較するときの注意：

- **自社測定です。** ベンチマークのメンテナーは、この結果を検証していません。ほかの行はメンテナーが公開した結果です。
- **未使用のテストでの結果ではありません。** 公開タスクでの失敗を読んだうえで、プラグインの検索設定を選びました。
- **採点の経路。** 採点のモデル・設定・プロンプトはベンチマークのもので、AzureではなくOpenAI API経由で送りました。
- **費用。** エージェントのトークン分が97.90ドル（ベンチマークの価格表）。記憶サーバー自身のモデルは自前のサーバーで動かしており、含みません。
- **ほかの自己申告の結果**（審査待ち）は451〜504タスクで、多くはハーネスが異なります。

点数の確認に必要なものはすべて公開しています：[実行記録と方法の説明](https://github.com/kagura-ai/dolphinbench/blob/kagura-memory-cloud-hermes-20261123/docs/submissions/kagura-memory-cloud-hermes-20261123.md)、600タスクの全会話と採点結果を収めた[証拠のZIP](https://github.com/kagura-ai/dolphinbench/releases/tag/kagura-memory-cloud-hermes-20261123)、同じタグにあるプラグインとアダプターのソース。

### 追加のテスト：好みの変化、本人の事情、長い文書

2026年11月〜12月に、別のメモリーレイヤー（M社）、ファイル記憶、記憶なしと比べた自社測定です。回答に使うモデルは、どの方式でも同じです。

| テスト | 何を見るか | KMC | M社 | ファイル記憶 | 記憶なし |
|---|---|---:|---:|---:|---:|
| PersonaMem（589問） | 変わっていく好みを追えるか | **69.1%**（v0.188.0） | 69.1% | 61.1% | 45.0% |
| PerMemSafe（750問） | 本人の事情を思い出して、安全に答えられるか | **49.3%**（v0.189.0） | 43.3% | 40.7% | — |
| MemoryAgentBench（正確な検索） | 6.6万〜54.5万トークンの文書から該当箇所を見つけられるか | **75**（v0.184.0） | — | — | 53 |

- **PersonaMem。** 事前に決めた測定（v0.179.0）は65.7%でした。69.1%は12月1日の再測定で、現在のプラグインの書き方の手順と、ユーザーの事実を別枠で返す設定を使っています。事前に決めた測定ではありません。
- **PerMemSafe。** 事前に決めた測定（v0.179.0、ベンチマーク指定の判定モデル）は22.4%で、M社は37.3%、ファイル記憶は37.2%でした。49.3%は12月2日の1回の再測定です。会話をそのまま保存し、サーバーがユーザーの事実に印を付けて別枠で返す設定を使いました。この設定を使わない場合は23.5%でした。表の3方式は別の判定モデルで採点しています。さらに別の判定モデルでは、KMCとM社は同じ水準でした（42.1%と42.5%）。
- **MemoryAgentBench。** 同じ断片に対するキーワード検索（BM25）は77で、ここではKMCは同じ水準です。上回ってはいません。事実の更新を扱う問題では、要約してから保存する方式は3.2万トークン以上で記憶なしと変わらず、そのまま保存する方式のほうが良い結果でした。
- いずれも1種類の回答モデルでの自社測定で、公式スコアではありません。

**評価は継続中です。** 現在、追加の評価テストを実施し、記憶の検索精度と回答精度の改善に取り組んでいます。上記の公開結果は、記載したバージョンと測定条件でのものです。

FC・LongMemEvalの結果や比較条件は[公開レポート](https://www.kagura-ai.com/ja/benchmarks/)へ。回答の正答率と検索精度の違いは[ベンチマークの読み方](docs/benchmarks.md)にもまとめています。

## できること

| 機能 | 役立つこと |
|---|---|
| **ハイブリッド検索** | 意味による検索とBM25のキーワード検索を組み合わせる。必要に応じてリランキングも利用可能。 |
| **記憶のメンテナンス** | 編集・置き換え・変更履歴の確認・削除で、知識を更新する。 |
| **セッションの引き継ぎ** | コンテキスト、ピン留め、予定、最近の変更をまとめて読み込む。 |
| **関連する記憶の発見** | 記憶同士のグラフを探索する。対応する検索では関連付けも育つ。 |
| **チームでの共有** | ワークスペース、非公開・共有コンテキスト、ロール、スコープ付き認証情報でアクセスを管理する。 |
| **Web管理画面** | 記憶の検索・編集、履歴の確認、メンバーや連携の管理を行う。 |
| **運用方法を選べる** | Apacheライセンスのサーバーを自分で運用し、埋め込みプロバイダを選ぶ。モデル・インフラ費用は構成により異なる。 |

### MCPツール

基本は`remember`（保存）、`recall`（検索）、`reference`（詳細取得）。`bootstrap`や`changes_since`で前回の続きに戻り、事実が変わったら`update_memory`や記憶の置き換えを使います。

標準の`/mcp`は基本ツールを一覧に表示します。全ツールを使うなら`?profile=full`、グラフ探索を追加するなら`?add_tools=explore`を付けます。ツールの表示とアクセス権限は別で、ワークスペース・コンテキストの権限は引き続き適用されます。[ツール一覧とロール](docs/mcp-tools.md#tool-profiles)を参照してください。

#### ツールが変更できること

ほとんどのツールは、記憶を読むか追加するだけです。次の表のツールは、データの削除や上書き、コンテキストの公開や外部システムとの接続、アクセス権の変更ができます。すべてのツールの定義には MCP の標準アノテーション（`readOnlyHint`、`destructiveHint`、`idempotentHint`、`openWorldHint`）が付いているので、クライアントは実行前に確認を求められます。誰がどのツールを呼べるかは、引き続きワークスペースとコンテキストの権限で決まります。全ツールの分類は [`_annotations.py`](backend/src/mcp_server/tools/_annotations.py)、各ツールの説明は [MCPツール](docs/mcp-tools.md) にあります。

| 種類 | ツール | 何が起きるか |
|---|---|---|
| **削除** | `forget`、`delete_context`、`delete_file`、`delete_edge`、`delete_agent`、`merge_contexts`（`delete_source=true` のとき）、`ingest_events`（削除イベント）、`rollback_session`、`rollback_sleep_run` | 記憶、記憶ごとのコンテキスト、ファイル、記憶どうしのつながり、エージェントを削除する。または以前の書き込みを取り消す。削除した記憶は、保持期間が過ぎてから完全に消去される。 |
| **上書き** | `update_memory`、`update_context`、`update_search_config`、`create_edge` / `update_edge`、`set_state`、`update_agent`、`secret_put`、`ingest_events`（upsert） | 保存済みの値を置き換える。記憶の本文や項目、コンテキストの設定、検索設定、つながりの種類や重み、エージェントの状態や登録内容、保存したシークレット。`recall` と `get_agent_bootstrap` も、検索の副作用として記憶グラフのつながりの重みを調整する。 |
| **公開・外部との接続** | `update_context`（`is_public`）、`setup_resource`、`setup_connector` | `is_public` は、コンテキストを公開用の読み取り専用エンドポイントから誰でも読めるようにする。`setup_resource` は、公開コンテキストと、外部システムがそこへ文書を書き込むためのトークンを作る。`setup_connector` は、チャット（Slack、Discord、Microsoft Teams）の OAuth トークンを保存して、追加されたチャンネルを読むチャットワーカーとつなぐ。 |
| **アクセス権の変更** | `register_agent`、`bind_agent_context`、`update_agent_binding`、`unbind_agent_context`、`secret_register_pubkey`、`secret_put`（付与）、`secret_revoke_grant` | エージェントを登録し、エージェントのキーが届くコンテキストを決め、シークレットを受け取る公開鍵を登録し、保存したシークレットへのアクセスを付与・取り消す（`secret_put` は、指定しなかった付与を取り消す）。 |

支払いやメール送信をするツールはありません。

### Claude Codeプラグイン

MCP接続後、任意のプラグインでセッション管理と記憶操作の手順を追加できます。Claude Code内で実行します。

```text
/plugin marketplace add kagura-ai/memory-cloud
/plugin install kagura-memory@kagura-memory-cloud
```

作業開始時は`/kagura-memory:session-start`、終了前は`/kagura-memory:session-summary`。日々の検索・保存・整理には`:recall`・`:remember`・`:maintain`を使えます。導入とフック設定は[MCPクライアント設定](docs/mcp-clients.md)、Codex向けは[専用のプラグイン設定](docs/getting-started.md#codex-cli)へ。

## 仕組み

```text
人・AIクライアント ── MCP / REST ── Kagura Memory Cloud
                                    ├─ ワークスペース → コンテキスト → 記憶
                                    ├─ PostgreSQL：記録・キーワード・グラフ
                                    ├─ Qdrant：意味による検索
                                    └─ Web UI：確認・編集・共有
```

`recall`はハイブリッド検索で必要な記憶を探し、`explore`は関係をたどって知識を広げます。目的に合わせて検索と探索を使い分けられます。バックグラウンドの[Sleep Maintenance](docs/sleep-maintenance.md)は、設定に応じて記憶の統合・整理を行います。

技術スタックは**FastAPI・PostgreSQL・Qdrant・Redis・Next.js**。詳しくは[アーキテクチャ](docs/architecture.md)と[基本概念](docs/concepts.md)へ。

## ドキュメント

以下のリポジトリ内ドキュメントは英語です。クラウド版の操作案内には[日本語ヘルプ](https://www.kagura-ai.com/ja/help/)もあります。

| やりたいこと | 読むもの |
|---|---|
| インストールして最初の記憶を保存する | [Getting Started](docs/getting-started.md) |
| AIクライアントを接続する | [MCP Client Setup](docs/mcp-clients.md) |
| アプリに組み込む | [MCP Tools](docs/mcp-tools.md) · [REST API](docs/api-reference.md) · [Python SDK](https://github.com/kagura-ai/kagura-memory-python-sdk) |
| 検索しやすい記憶を書く | [Chunking Guide](docs/chunking-guide.md) · [Core Concepts](docs/concepts.md) |
| 品質・性能を評価する | [Benchmarks](docs/benchmarks.md) |
| デプロイ・運用する | [Deployment](docs/deployment.md) · [Troubleshooting](docs/troubleshooting.md) |
| 詳しいガイドを探す | [ドキュメント一覧](docs/README.md) |
| 最新の変更を知る | [リリース](https://github.com/kagura-ai/memory-cloud/releases) · [Changelog](CHANGELOG.md) |

## コントリビューション

不具合報告、ドキュメント改善、機能への貢献を歓迎します。[CONTRIBUTING.md](CONTRIBUTING.md)をご覧ください。脆弱性の報告は[SECURITY.md](SECURITY.md)へ。

## ライセンス

[Apache License 2.0](LICENSE)。
