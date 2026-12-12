# 実LLMの手動テスト

秘書の指示や共有スキル、モデル、ACP アダプター、agokit の更新後に必要な範囲で実施する。
秘書役は Codex アプリやサブエージェントが担当する。テスト用 Python 手順が配札・報告の収集と検算を担当する。
選抜と決裁は秘書が行う。[実施記録](results.md)には確認範囲と利用量を残す。

| 段階 | 実施者 | 判定 |
|---|---|---|
| 1 組織作成 | 秘書 | CLI で案件、チーム、担当、共有スキル、配置を作成できる |
| 2 個別報告 | A・B・C | 別々の ACP セッションで、各人が自分の ID と整数だけを正しく返す |
| 3 選抜・決裁 | 秘書 | 降順の上位2人が配札と一致し、子3件と親1件を秘書が承認している |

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

> CLI で tests/live/runs/試験名 に新しい組織を作ってください。生成された agents/secretary.md と共有管理スキルを読み、cards 案件と cards チームを作成してください。起案と決裁は秘書のみです。担当者は A、B、C の3人で、各人の ID・配置名・役割名は同じ大文字1文字です。local という実行基盤に「Node の絶対パス」「アダプターの絶対パス」を指定してください。全員に共有スキル card-report だけを割り当ててください。担当者はツールを使わず、自分宛てのカードを player に自分の ID、value に整数を持つ JSON オブジェクト1個だけで報告します。まだ担当者に依頼しないでください。構成作業を記録した場合は完了し、セッションを閉じてください。

```powershell
python tests/live/check.py setup $trial --command $node $adapter
```

構成とスキル本文を確認する。ここで終了すれば担当者の利用枠は消費しない。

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

## 記録

実施日、対象の版、実行環境、3段階の結果、ACP 依頼数、報告された利用量、未確認点だけを [results.md](results.md) に追記する。
出力されなかった費用やトークン数は不明と記す。台帳、会話ログ、セッション ID、端末固有のパスは公開しない。
