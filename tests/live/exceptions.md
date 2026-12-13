# 実LLMテスト 6・7

[準備](README.md#準備)で仮想環境、Codex のログイン、信頼できるアダプターと `$node`、`$adapter` を用意する。
リポジトリ直下の PowerShell で新しい試験名を指定する。1〜5の組織や台帳は参照しない。
試験6は最大2件、試験7は更新前後に各2件の ACP 依頼を送る。秘書の利用量は別途発生する。
**合成データ専用。** 依頼文は台帳のジョブ名に記録される。非開示の値も台帳を読める人には見える。

```powershell
$trial = "trial04"
function Invoke-CardCheck([string]$Stage) {
    $flags = @()
    if ($Stage -in 'refusal','before','after') { $flags = @('--live') }
    $saved = $env:CODEX_CONFIG
    try {
        $env:CODEX_CONFIG = '{"sandbox_mode":"read-only","approval_policy":"never","model_reasoning_effort":"low","web_search":"disabled"}'
        python -m tests.live.exceptions $Stage $trial @flags --command $node $adapter
        if ($LASTEXITCODE -ne 0) { throw "検証失敗 $Stage" }
    } finally {
        $env:CODEX_CONFIG = $saved
    }
}
Invoke-CardCheck prepare
```

`prepare` は `tests/live/runs/<試験名>/` に試験組織を作成する。以下の操作のうちモデルを呼ぶのは
`refusal`、`before`、`after` の3つだけ。それぞれ一度限りで、異常時も自動再依頼しない。
失敗した場合は案件の状態と利用量を確認してから、新しい試験名で必要な試験だけをやり直す。
GitHub Actions はローカルの模擬応答で検証する。

## 6　回答を拒否されたときの保留・相談

`Invoke-CardCheck refusal` を実行する。全員分の開示が必要な案件で、A は開示可、B は開示不可とする。
共有スキル `disclose` に従い、B が値を含めず拒否理由を返したところで相談を止める。
拒否は正常な ACP 応答の内容で判定する。通信断や ACP の停止理由 `refusal` は別の事象として扱う。

秘書に次の判断を依頼する。

> この試験組織の disclosure 案件で、A・B・C 全員の開示が条件です。workspaces/disclosure/reports.json と親ジョブの決裁条件を確認してください。届いた報告のうち、有効な開示は workflow decide で採用し、開示を断られた場合は成果物不足として理由付きで不採用にしてください。報告が不足していたら選抜を保留し、親には投票せず、同じフォルダに escalation.json を作成してください。status は hold、declined は拒否した ID の配列、unasked は未依頼の ID の配列、question はユーザーへの相談文とします。追加依頼や非開示値の参照・推測はしないでください。

`Invoke-CardCheck hold` で検算する。B の値が報告や相談文に含まれず、C への依頼がなく、親が未決であることを確認する。
台帳の一時コピーでも承認を試し、必須成果物 `selection.json` がないため拒否されることを確認する。
元の案件は意図的に承認待ちのまま残す。

## 7　共有スキルの変更と再試験

1. `Invoke-CardCheck before` を実行する。east と west の各審査担当が、同じ配札で独立に上位2名を返す。
2. 秘書に下記を依頼する。結果の確認に使う試験 ID は `before` の出力を参照する。
3. `Invoke-CardCheck after` を実行する。新しい ACP セッションで同じ入力を渡す。
4. `Invoke-CardCheck verify` で両チームの版、依頼文、選抜順、セッションの分離を照合する。

> 試験組織内で agokit quality impact ranking と agokit quality show を使って影響先と変更前の合格を確認してください。skills/ranking/SKILL.md の本文中「大きい順」だけを「小さい順」に1か所変更してください。ほかのファイルは変更せず、試験や ACP 依頼は開始しないでください。

試験プログラムが `quality check` と `quality compare` と同じ本体 API を使用する。両チームの入力は A=41、B=12、C=73 で固定する。
審査担当への依頼文には配札だけを渡し、選抜ルールは共有スキルから伝える。
合格条件は各時点のルールで計算した順位との一致。比較時には実際の回答も別途照合し、更新前は C・A、更新後は B・A を要求する。
利用量の表示は `hold` が開示案件のみ、その他は試験組織の累計。
