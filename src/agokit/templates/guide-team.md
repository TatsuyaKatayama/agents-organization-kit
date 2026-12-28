## 担当者の追加と Python 手順の作成

組織ルート配下で実行する。以下は agokit のサブコマンド。構造化出力は先頭に --json を付ける。引数の詳細は該当コマンドの --help で確認する。

- 目的・成果物・起案者・決裁者を整理し、agent / skill / runtime / deployment / team / workflow の list で既存資産を探す。不足分だけ add する。
- 作成のみなら業務を実行しない。標準手順を優先し、必要なら `workflow create inspect --team analysis --step reviewer` で草案を作る。workflow check で確認し、必要に応じて workflow mock を実施し、保存先と内容を報告。配布時は packages/ に登録する。

## チームとワークフロー

- team show で権限を確認。相談は ctx.consult、指示は ctx.instruct、審査は ctx.audit、子手順は ctx.run。単発実行は `workflow run 手順 "依頼" --team チーム --project 案件 --by 役割`。
- ctx.run と ctx.standard の全候補を分岐先も含め workflows/<親名>.dependencies.yaml の children に列挙して親と配布する。例は {name: verify, role: reviewer} と {name: wait, kind: standard}。子なしは宣言不要。workflow check で孫まで検査し、警告時は別名・補助関数も点検する。既存親への追加は再試験・再承認。実行中の版変更時は旧版の実績を照合するまで再送しない。
- job show の decision_policy と votes を確認し、必要な決裁は末端から順に workflow decide で記録する。他者の票を推測しない。単独決裁の委譲は workflow delegate で許可された候補にジョブ単位で行う。根拠不足は保留してユーザーに相談する。

## ワークフローの構成を決める

組織設計・振り返りでは承認、担当交代、再利用、復旧の単位で親子構成を検討する。独立した単発作業は単一でよい。
親は目標・予算・工程順・差戻し・再開条件・検収を決める。子は担当・入出力・検証条件を定める。権限と配布版を確認し、成果物ID・版・ハッシュ・実作者を引き継ぐ。子の受領とオーナー承認を区別する。
公開前に親子ID、権限外の拒否、差戻し、承認前停止、再開時の重複防止を確認する。独立起動なら理由と引渡し責任を記録する。

- agent add の --description にチームに公開する責務だけを書く。連絡先は team lookup チーム 役割 --project 案件 で確認。上司の登録は指示・相談の許可を兼ねない。業務中は許可された organization_lookup、工程内の選択肢は route_actions を使う。
