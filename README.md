# Agents Organization Kit（agokit）

agokit は、複数のマシンや異なるハーネスで動く AI エージェントに役割を割り当て、チームの仕事を Python で組み立てる CLI です。管理 PC からローカル・WSL・SSH 接続先の担当者へ ACP（Agent Client Protocol）で依頼し、案件ごとに進捗・成果物・消費資源を管理します。

例えば「設計担当に原案を依頼し、監査で指摘があれば修正する」という手順を登録できます。相談・指示・審査・会議は標準手順を使い、何回修正するか、誰に相談するかは組織ごとに決めます。

[ドキュメント案内](docs/README.md) · [基本設計](docs/architecture/設計原則.md) · [機能カタログ](docs/reference/機能カタログ.md) · [CLI 操作例集](docs/manual/CLI操作例.md) · [ワークフロー構築](docs/manual/ワークフロー構築.md) · [RTM](docs/RTM.md)

> **試用時の注意**　この版は該当セッションで通常の一回許可が一意なら自動許可します。KASのネイティブ配布は[全組み込みツールが初期値](docs/manual/エージェント配置.md#kasのツール公開)です。[動作条件](docs/design/ACP通信/README.md)を確認し、信頼できる隔離環境で試してください。

## 経済組織論を活かした組織設計

DACUM を参考に、仕事をタスクに分け、必要な能力と達成基準を整理します。次に Mintzberg の9つの設計パラメータを使い、誰が何を担当し、どこまで判断し、どう連携するかを[設計案ごとに比較](docs/design/組織設計/README.md)します。独立レビューを使う場合は、別の担当者がスターモデルの観点から、組織の目標と役割・業務手順・評価・人材の整合性を確認します。

## 開発版をインストールする

以下は `release/v0.2.0` の試用手順です。Python 3.11 以上と Git を使います。v0.1.0 は [リリースノート](CHANGELOG.md) と [配布ファイル](https://github.com/TatsuyaKatayama/agents-organization-kit/releases/tag/v0.1.0) を参照してください。

```sh
git clone --branch release/v0.2.0 https://github.com/TatsuyaKatayama/agents-organization-kit.git
cd agents-organization-kit
```

**Windows（PowerShell）**

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
agokit --version
```

**Linux・WSL（Bash）**

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
agokit --version
```

## LLM や API キーを使わずに試す

リポジトリ直下から実行します。新しい組織に、依頼文をそのまま返すローカルの模擬担当者を追加します。既存の組織と重ならないディレクトリを選んでください。

```sh
agokit init ../DemoOrg
python examples/add_echo.py ../DemoOrg
cd ../DemoOrg
agokit project create demo
agokit workflow parts 相談
agokit workflow create check --team demo --step reviewer
agokit workflow mock check --team demo
agokit workflow run check "計算条件を確認してください" --team demo --project demo
agokit job list --project demo
```

`mock` は担当者に接続せず、対応する Python 構文の範囲で引数や応答の扱いを検査します。`run` は模擬担当者と実際に ACP 通信します。回答に依頼文が含まれ、親手順と担当者のジョブが表示されれば成功です。`approval` は承認待ちです。

## 実際の組織を運用する

[初期セットアップ](docs/manual/初期セットアップ.md)の目的別索引から、必要な節だけ参照してください。[5種のACP配置](docs/manual/エージェント配置.md#ハーネスに定義を読ませる)は KAS、Codex、agy、Muse Code、Claude Code が対象です。[実機確認の範囲](docs/design/ACP通信/ハーネス追加.md#配布対応後の検証)はハーネスごとに異なります。

1. **初期構築**　管理 PC で `agokit init ../MyOrg` を実行し、`cd ../MyOrg` で組織に移ります。秘書・組織設計担当・組織レビュワーのひな形が用意されます。
2. **組織設計**　秘書が目的・予算・役割・決裁権を整理し、[最初の業務手順を検証](docs/manual/ワークフロー構築.md)します。必要に応じて[独立審査](docs/manual/組織設計.md)を利用します。
3. **配置**　[配置と接続](docs/manual/初期セットアップ.md#配置と接続)に沿って定義・スキルを確認し、初回も変更時も `agokit update` で承認済みの構成を配布・接続確認・適用します。
4. **起動と委託**　`agokit start` 後に[稼働状態](docs/manual/初期セットアップ.md#起動と業務開始)を確認します。`agokit service submit 依頼.json` で委託し、`agokit service show 実行ID` で状態を確認します。[依頼の例](docs/manual/業務運用.md#依頼例)
5. **終了**　`agokit status` で未完了の処理と受付世代を確認し、`agokit stop --generation 受付世代 --wait 10` で受付を終了します。

### 中断と再開

常駐実行中の Python 手順は `agokit service pause 実行ID` で対象プロセスを終了できます。`held` と理由 `pause` を確認し、`agokit service resume 実行ID` で再開します。

手順は先頭から実行され、保存済みの標準手順の結果を再利用します。応答が残っていない組込み ACP 操作には、外部の状況を確認する指示を添えて再依頼します。**直接のファイル更新や外部コマンドは重複実行に注意してください。**

### 保存先と予算

組織の定義は `agents/`、`skills/`、`teams/`、`workflows/` などに置きます。リポジトリ直下の `user/` は本体 Git の対象外です。実行履歴の `.agokit/` と案件ファイルの `workspaces/` は別途バックアップしてください。[会話履歴](docs/manual/会話履歴.md)には依頼・回答も平文で残ります。認証情報を入力しないでください。`agokit session history --project demo` で本文を省いて経緯を確認できます。

[消費資源管理](docs/design/資源管理/README.md)では、消費量が不明な場合も記録を残します。予算未設定・努力目標のみの場合は警告して別操作を続けられます。厳守枠の未照合や違反がある契約は照合まで停止します。

## 開発

本体のリポジトリで、インストールした仮想環境の Python を使いテストします。

```console
python -m unittest discover -s tests -v
```

このコマンドには[カード選抜の結合テスト](tests/integration/card_game/README.md)も含まれます。
ローカルの ACP モックを使い、9通りのチームで選抜結果、依頼経路、決裁者を検証します。
実 LLM や API キーは不要です。実行記録を残して確認する場合は次のコマンドを使います。

```console
python -m tests.integration.card_game.cards
```

[実LLMの手動テスト](tests/live/README.md)では、秘書と Codex ACP を使い、組織作成から
個別報告・選抜・現場起案・セッション再開後の再選抜までを試せます。
[回答拒否と共有スキルの更新](tests/live/exceptions.md)も個別に確認できます。
実行にはモデルの利用枠を使います。通常のテストと GitHub Actions は実LLMを呼びません。

### GitHub Actions

[Core tests](.github/workflows/ci.yml) は `feature/**`・`release/**`・`develop`・`main` への push と、
`release/**`・`develop`・`main` 宛てのプルリクエストで実行します。Windows と Ubuntu のそれぞれで
Python 3.11 と 3.14 を使い、パッケージのインストール、依存関係、CLI 起動、全テストを確認します。
[5種のACP試験](tests/test_acp_profiles.py)にはローカルの模擬プロセスを使います。静的検査と書式チェックは Ruff で行います。

ローカルで同じ検査を行う場合は、本体をインストールした仮想環境で以下も実行します。

```console
python -m pip install ruff==0.17.7
ruff check src tests examples
ruff format --check src tests examples
```

安定版は `main` とリリースタグで管理します。開発時は `git switch develop` で開発ブランチへ移り、
機能別に `feature/*` を切って検証後に `develop` へ統合します。

[MIT License](LICENSE)
