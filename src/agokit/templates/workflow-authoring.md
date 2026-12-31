---
name: agokit-workflows
description: agokit の標準手順を探し、組織固有の Python 手順を組み立てて模擬確認する。
---

1. `agokit team show チーム` で役割・相談先・委任先を確認。`agokit workflow parts 監査` などで検索し、選んだものだけ `--detail review` で読む。
2. `agokit workflow create design --team dev --step instruction:author --step review:auditor:要求一致` で草案を生成。既存手順は `--step @手順名`。会議は `--step meeting:chair:recorder:a,b`。
   指示・相談・会議・監査は inputs に参照先、outputs に提出先を案件相対で指定。全文・差分などの読取範囲は業務に合わせて決める。サイズ目安は任意。uncollected_outputs を確認し、同じ保管先なら outputs を次の inputs に渡す。未提出時の再依頼は標準で1回。
3. 差し戻し・回数・相談先を Python で決める。再開時も順序と入力を同じにする。ログ・再送制御を重ねない。直接のファイル変更は自動復旧対象外。決裁の要否は組織設定を確認。
4. 新規・変更時は `agokit workflow mock design --team dev --draft` で構文・依存・役割・経路を一度に確認。実行元が秘書以外なら --by 役割。cases の全合格・差戻し・再審査を見て終端、未通過行、未実行の子と上書きを確認。対象外は隔離試験へ。
5. 必要なら --scenario case.json を追加。例は {"outcomes":{"5:audit:auditor":["revise","pass"]},"expect":{"counts":{"5:audit:auditor":2},"terminal":"提出"}}。工程名は key または cases の step。matched が null なら期待未判定。対象版と不足だけ共有する。

`ctx.workspace / "outline.json"` は Path。workspace は属性。`await ctx.run("verify", task)` は子手順。相談・指示の結果は辞書で `reply["response"]` が本文。監査は `result["review"]["checks"]` が条件別の辞書。型と失敗時の扱いは `workflow parts --detail` に workspace、run、consult、instruction、review、meeting を指定する。

標準の依頼には関係者の公開責務が付く。追加の照会は ctx.organization_lookup を使う。相談・指示は work_result と業務条件で分岐し、未確認を完了扱いしない。検収や再試行は必要な場合だけ組む。

同じWFでは担当別に会話を継続。監査は初回に全件、次は前回指摘と差分・影響を確認。別WFは原則新規。引き継ぐ場合のみ --inherit または --source 役割=ID を指定。

独自検収は任意で `with ctx.stage("検収", job=reply["job"]):` を使う。工程名は固定の短い文字列とし、秘密や本文を含めない。
