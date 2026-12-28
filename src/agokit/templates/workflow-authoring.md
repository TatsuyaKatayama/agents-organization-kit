---
name: agokit-workflows
description: agokit の標準手順を探し、組織固有の Python 手順を組み立てて模擬確認する。
---

1. `agokit team show チーム` で役割・相談先・委任先を確認。`agokit workflow parts 監査` などで検索し、選んだものだけ `--detail review` で読む。
2. `agokit workflow create design --team dev --step instruction:author --step review:auditor:要求一致` で草案を生成。既存手順は `--step @手順名`。会議は `--step meeting:chair:recorder:a,b`。
3. 差し戻し・回数・相談先を Python で決める。再開時も順序と入力を同じにする。ログ・再送制御を重ねない。直接のファイル変更は自動復旧対象外。決裁の要否は組織設定を確認。
4. workflow check で構文・依存を確認。独自分岐や反復には必要に応じて `agokit workflow mock design --team dev --draft` を使う。未対応の構文は専用の試験へ。役割の権限や実機の動作は別に確認する。

`ctx.workspace / "outline.json"` は Path。workspace は属性。`await ctx.run("verify", task)` は子手順。相談・指示の結果は辞書で `reply["response"]` が本文。監査は `result["review"]["checks"]` が条件別の辞書。型と失敗時の扱いは `workflow parts --detail` に workspace、run、consult、instruction、review、meeting を指定する。

標準の依頼には関係者の公開責務が付く。追加の照会は ctx.organization_lookup を使う。相談・指示は work_result と業務条件で分岐し、未確認を完了扱いしない。検収や再試行は必要な場合だけ組む。
