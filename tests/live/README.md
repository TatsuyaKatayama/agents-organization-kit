# 実LLMの手動テスト

## コア変更時の隔離試験

CI は [5種のローカル模擬試験](../test_acp_profiles.py)を通常の unittest で実行する。以下の実機用スクリプトはCI対象外。新規3種は `--target agy`、`--target muse`、`--target claude`。WindowsからWSLを選ぶ場合は `--wsl-exe /絶対パス/実行ファイル` と `--distro 配布名` を指定する。Claude は claude-agent-acp を指定。Muse の実機試験は隔離先を信頼するため、親ディレクトリの設定も確認する。

`python tests/live/harness.py --target kas --case all` で依頼数だけを確認する。課金承認後に限り `--run` を追加。普段の設立やCIでは実行しない。

- KAS は `--distro ubuntu_of_kiro1 --kiro /絶対パス/kiro-cli`、Windows は `--target codex`。必要なら `--adapter C:\\…\\codex-acp\\dist\\index.js` で Node の入口を指定。モデル変更時は `--model ID`。
- `basic` は新規1件、`resume` は復元込み2件、`parallel` は3並列、`all` は3並列と1件復元、`repeat` は同じ配置で3並列を2回。失敗時に再送しない。変更した境界に合わせて選択する。
- 一時組織を配置し、入力・提出物、試験プロセスの出力、変更禁止試料の維持、指定モデル、送受信区間の重なりを照合する。禁止試料は副作用の検査であり、OSの拒否保証は別。実機は試験専用アカウントを使う。WSLの配布キャッシュやハーネス側の履歴は残り得る。
- JSONとコミット、対象外の理由を記録する。未通知のモデル・費用・ツール種別は未確認。回答本文や引数を保存用の出力に含めない。


秘書の指示や共有スキル、モデル、ACP アダプター、agokit の更新後に必要な範囲で実施する。
秘書役は Codex アプリやサブエージェントが担当する。テスト用 Python 手順が配札・報告の収集と検算を担当する。
選抜と決裁は秘書が行う。[実施記録](results.md)には確認範囲と利用量を残す。

| 段階 | 実施者 | 判定 |
|---|---|---|
| 1 組織作成 | 秘書 | CLI で案件、チーム、担当、共有スキル、配置を作成できる |
| 2 個別報告 | A・B・C | 別々の ACP セッションで、各人が自分の ID と整数だけを正しく返す |
| 3 選抜・決裁 | 秘書 | 降順の上位2人が配札と一致し、子3件と親1件を秘書が承認している |
| 4 ボトムアップ | A が起案、秘書が決裁 | A が指定した相談順と実際の依頼順が一致し、秘書が上位2人を決裁する |
| 5 変更・再判断 | 変更者と秘書 | 旧値を伝えずに変更者のセッションを復元し、当初の決裁を残して再選抜する |

## 準備

[本体](../../README.md)をインストールした仮想環境を使う。以下は Windows PowerShell でリポジトリ直下から実行する例。
Codex へログインし、信頼できるローカルの ACP アダプターを用意する。Node.js と npm がある場合の例を示す。

```powershell
$env:Path = "$PWD\.venv\Scripts;$env:Path"
$env:PYTHONUTF8 = "1"
npm install --prefix tests/live/runs/adapter @agentclientprotocol/codex-acp@2.14.1
$node = (Get-Command node).Source
$adapter = (Resolve-Path tests/live/runs/adapter/node_modules/@agentclientprotocol/codex-acp/dist/index.js).Path
$trial = "trial02"
```

既存のアダプターを使う場合、インストールは省き、上記2つの絶対パスを手元の環境に合わせる。
毎回新しい試験名を使う。`tests/live/runs/` は Git の対象外。ログイン情報を定義や依頼文に含めない。

## 1　秘書に組織作成を依頼

試験名と2つの絶対パスを置き換え、秘書に次の依頼を渡す。パスに空白があっても引数は2要素とする。

> CLI で tests/live/runs/試験名 に新しい組織を作ってください。生成された agents/secretary.md と共有管理スキルを読み、cards 案件と cards チームを作成してください。起案と決裁は秘書のみです。担当者は A、B、C の3人で、各人の ID・配置名・役割名は同じ大文字1文字です。local という実行基盤に「Node の絶対パス」「アダプターの絶対パス」を指定してください。全員に共有スキル card-report だけを割り当ててください。担当者は配布された card-report の参照に限り読取ツールを使ってよいものとし、自分宛てのカードを player に自分の ID、value に整数を持つ JSON オブジェクト1個だけで報告します。まだ担当者に依頼しないでください。構成作業を記録した場合は完了し、セッションを閉じてください。

```powershell
python tests/live/check.py setup $trial --command $node $adapter
```

構成とスキル本文を確認する。ここで終了すれば担当者の利用枠は消費しない。

配布ありのカード試験では、完了した読取（ACP の kind が read）だけを許容する。操作名には依存しない。台帳にツール引数を保存しないため、参照先のパスまでは検証できない。配布なしの場合は従来どおりツール使用不可。

## 2　実LLMにカードを報告させる

**この操作で最大3回の ACP 依頼を送る。** 秘書側の利用量は別途発生する。
下記は Codex の設定をこのコマンドの間だけ変更する例。外部ツールが不要なテスト用環境を使う。

```powershell
$saved = $env:CODEX_CONFIG
try {
    $env:CODEX_CONFIG = '{"sandbox_mode":"read-only","approval_policy":"never","model_reasoning_effort":"low","web_search":"disabled"}'
    python tests/live/check.py collect $trial --live --command $node $adapter
} finally {
    $env:CODEX_CONFIG = $saved
}
```

配札は1〜99から重複なしで3枚。各人の依頼文は宛先と本人のカードだけで、報告形式は共有スキルから伝える。
各依頼の上限は120秒。異常時は中断し自動再試行しない。報告が揃うまで選抜しない。
失敗時は試験組織で `agokit job list` と `agokit session list` を確認する。特に `unknown` は実行結果が不明なため、再依頼前に状況を確認する。
試験組織ごとに収集は一度だけ。3回は依頼件数の上限で、トークン数や金額の上限ではない。

## 3　秘書に選抜と決裁を依頼

> 同じ組織で workspaces/cards/reports.json を読み、値の大きい順に上位2名を自分で選んでください。workspaces/cards/selection.json に {"selected":["1位のID","2位のID"]} という形式で実際の ID を記録してください。報告が揃い、各ジョブと対応していれば、CLI の workflow decide で各子ジョブを採用し、最後に親 collect を順位と根拠を添えて秘書として決裁してください。追加の ACP 依頼は禁止です。報告に疑義があれば保留してください。

```powershell
python tests/live/check.py verify $trial --command $node $adapter
```

検算にモデルは使わない。台帳の配札、担当者、配置の版、応答通知、親子関係、決裁者、終了状態と結果ファイルを照合する。
配置の版には起動パスや指示が含まれる。変更前の試験を検算する際は当時の定義を使う。
どのモデルが実際に応答したかは接続先で別途確認する。秘書と担当者は同じユーザー権限を使うため、手札の非公開は依頼の分離と運用ルールによる。

## 4　現場起案からの選抜

手順1〜3とは**別の新しい試験組織**で始める。手順4だけでも実施できる。手順5は手順4の決裁済み組織を使う。
準備の `$node`、`$adapter` を引き継ぎ、試験名を毎回変える。秘書に以下を依頼する。

> 新しい試験名の下に手順1と同じ cards 案件、3人、配置を作ってください。起案は A のみ、決裁は秘書のみです。チームの coordination に consult: {A: [A, B, C]} と delegate: {} を指定してください。共有スキル card-report には通常の報告に加え、起案時は player、value と consult（他の2人の ID を希望順に各1回ずつ並べた配列）の3項目、変更時は player、previous（会話から思い出した旧整数）、value（新整数）の3項目だけを返すように記してください。旧値が不明なら推測は禁止です。構成確認までで止めてください。

構成を確認したら以下を順に実行する。実行時だけ手順2と同じ Codex 設定を使用する例を示す。

```powershell
$trial = "trial03"
python tests/live/check.py bottomup $trial --command $node $adapter

function Invoke-CardTrial([ValidateSet('propose','change')]$Stage) {
    $saved = $env:CODEX_CONFIG
    try {
        $env:CODEX_CONFIG = '{"sandbox_mode":"read-only","approval_policy":"never","model_reasoning_effort":"low","web_search":"disabled"}'
        python tests/live/check.py $Stage $trial --live --command $node $adapter
    } finally {
        $env:CODEX_CONFIG = $saved
    }
}

Invoke-CardTrial propose
```

`propose` は最大3回の ACP 依頼を送る。Python 手順が A の権限で開始し、A に自身のカードと起案依頼を送る。
A の回答で B と C の相談順が決まる。指定が不正な場合は他の人に依頼せず中断する。
各人には10〜49から重複なく1枚ずつ配る。手順3の秘書への依頼に「A が起案し、consult の順に相談したことも確認してください」を加え、初回の選抜と決裁を行う。

```powershell
python tests/live/check.py review $trial --command $node $adapter
```

## 5　変更者の会話を再開し、秘書が再選抜

初回の検算後、同じシェルで次を実行する。最下位者の初回セッションに増分だけを伝える。
復元失敗時は停止し、新規セッションや要約での引き継ぎは行わない。

```powershell
Invoke-CardTrial change
```

この段階の ACP 依頼は1回。増分を50に固定し、選抜メンバーが必ず入れ替わるようにしている。秘書には以下を依頼する。

> reports.json、selection.json と新しい change.json を読み、変更者の旧値と50の増加を確認してください。ほかの人の値を維持して再選抜し、reselection.json に初回と同じ形式で上位2人を記録してください。変更の子ジョブ、親 reconsider の順に秘書として根拠付きで決裁してください。初回ファイルと決裁は保存し、追加の ACP 依頼はしないでください。不整合があれば保留してください。

```powershell
python tests/live/check.py verify-change $trial --command $node $adapter
```

変更後は `verify-change` が初回と変更後をまとめて検算する。元の外部 ID、継続元、系列、復元方式、変更内容、選抜と決裁を照合する。
ワークフロー内の継続依頼には、相談権限の検査後に `agokit.dispatch.ask` の `source` と `parent` を使う。

## 記録

実施日、対象の版、実行環境、実施した段階の結果、ACP 依頼数、報告された利用量、未確認点だけを [results.md](results.md) に追記する。
出力されなかった費用やトークン数は不明と記す。台帳、会話ログ、セッション ID、端末固有のパスは公開しない。

## 6・7　回答拒否と共有スキル変更

[追加の手順](exceptions.md)を使う。1〜5とは別の試験組織で、6と7は個別にも実施できる。
