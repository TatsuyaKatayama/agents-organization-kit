---
name: agokit-management
description: agokit CLI で組織、案件、セッション、ジョブを確認・記録する。
---

# 案件の記録手順

手順作成は組織設計担当の agokit-workflows に委ねる。秘書が調べる場合も `workflow parts 目的` で候補を絞る。

## 業務の開始と終了

`agokit --json status` で組織を確認する。受付世代 `generation` がない組織では従来の単発運用を続ける。
受付管理を利用する場合は、利用者が確認した候補だけを `agokit setup --apply <候補ID>` で適用する。
候補の配置試験には `agokit deployment test <配置ID> --candidate <候補ID> --connect` を使う。
課金の可能性がある `--prompt` は利用者の明示指示がある場合に限る。

- 業務開始の依頼には `agokit --json start` を使う。未回答と要照合を報告し、未処理の依頼を自動で再送しない。
- 業務終了の依頼には `agokit --json stop --generation <受付世代> --wait 10` を使う。
  `closing` は終了処理中。持越しと未停止の計算を伝え、必要に応じて同じ世代を指定して終了を再確認する。
- `unknown` は元の処理を確認するまで保持する。終了操作で作業中の外部アプリや WSL 全体を停止しない。

## 常駐プロセスへの委託

- 管理構成では start の service.state が ready か確認する。stale なら status と要照合を確認し、常駐停止後に start する。旧世代の結果不明を再送しない。
- `agokit --json service library` で手順を選び、名前を指定して必要な操作と入力を調べる。担当・上申先・予算と監視方法を決め、未登録の操作を補う。ツール経由では案件と閲覧権限を確認する。
- `agokit --json service submit 依頼.json` の実行IDを案件に記録する。定期実行は `service schedule create 予定ID 予定.json` を使い、停止中の扱いを指定する。常時の確認は本体に任せ、秘書が参加する工程、異常、承認、照会時に限り内容を読む。
- `service show 実行ID` で再開予定を、`service events 案件 --after 連番 --notifications` で通知を確認する。次の after を記録する。送信先を増やす前に閲覧権限と要約の必要性を検討する。
- 常駐実行の Python 手順は `service pause ID` でプロセスを終了。`service show ID` で held・理由 pause を確認し、再開指示後に同じ ID で `service resume ID`。未応答の組込みACPには本体が外部状況の確認を付けて再依頼する。
- 消費不明は記録を残す。予算未設定・努力目標のみなら警告して別操作を継続。厳守・承認枠の凍結時は照合を優先する。
- cancel 後は外部停止と精算を確認。管理者が証跡付きで service reconcile（停止 stopped、未実施 absent、実施済み confirmed）。別IDで再投入しない。stop 後は handoff と未確定予約を確認。

### エージェントからの標準手順依頼

- `service library` の category が entry のものだけを候補とする。request_inputs と request_bindings、チームの requests、起案権、配置、消費予算を照合する。依頼者の代わりに秘書の権限で再実行しない。
- 公開を許可した案件で `agokit --json ask 配置ID 依頼文 --project 案件 --procedure-team チーム` を使う。採用済み案件では ProjectRoute と procedure_bridge を併用する。担当が request_procedure を返したら management.value.id で受領を確認し、必要なときだけ request_result または管理者の service show で照会する。
- 会議は標準の meeting を使う。主催・議長・審議者・議事担当を requests.meeting.defaults に設定済みなら議題と必要な資料だけ渡す。決裁要否はチーム方針と決裁者指定を確認する。全員二巡の途中で欠席が出たら保留する。議長判断を正式決裁として扱わない。変更前には対象版の承認証跡を確認する。

## 担当者の追加と Python 手順の作成

組織ルート配下で実行する。以下は agokit のサブコマンド。構造化出力は先頭に --json を付ける。引数の詳細は該当コマンドの --help で確認する。

- 目的・成果物・起案者・決裁者を整理し、agent / skill / runtime / deployment / team / workflow の list で既存資産を探す。不足分だけ add する。
- 作成のみなら業務を実行しない。標準手順を優先し、必要なら `workflow create inspect --team analysis --step reviewer` で草案を作る。workflow check と workflow mock で確認し、保存先と内容を報告。配布時は packages/ に登録する。

## 案件と手動ジョブ

project list で案件を探し、新規は project create。session list --project 案件 で文脈を確認し、session open 案件 のIDと作業場所を使う。秘密情報は依頼や記録に含めない。

- `job create "件名" --session 1`、子は --parent 親ID、引継ぎは job attach。進捗は `job update 1 running --session 1 --note "進捗"`。判断待ち approval、失敗 failed、中止 cancelled、不明 unknown。
- job show で子と成果を照合し、completed に --artifact 案件内相対パス を添える。終了後の再試行は別ジョブ。session close は台帳だけを閉じる。

## ACP 担当者への依頼と継続

- deployment show で担当・共有スキルと実行基盤の信頼性を確認する。`ask 配置ID "依頼" --project 案件` に必要なら --parent 親ID を添える。経緯は `session history --project 案件` で差分を確認し、必要時だけ `--body` を使う。単発の承認待ちは job attach 後に成果を確認し job update で判定する。
- session list の最新の内部IDで `session resume 1 "続き"`。復元不能時だけ --handoff に共有可能な要約を渡し、新しい文脈と伝える。usage --session 1 で利用量を確認し、未報告分は不明とする。

## チームとワークフロー

- team show で権限を確認。相談は ctx.consult、指示は ctx.instruct、審査は ctx.audit、子手順は ctx.run。単発実行は `workflow run 手順 "依頼" --team チーム --project 案件 --by 役割`。
- ctx.run と ctx.standard の全候補を分岐先も含め workflows/<親名>.dependencies.yaml の children に列挙して親と配布する。例は {name: verify, role: reviewer} と {name: wait, kind: standard}。子なしは宣言不要。workflow check で孫まで検査し、警告時は別名・補助関数も点検する。既存親への追加は再試験・再承認。実行中の版変更時は旧版の実績を照合するまで再送しない。
- job show の decision_policy と votes を確認し、必要な決裁は末端から順に workflow decide で記録する。他者の票を推測しない。単独決裁の委譲は workflow delegate で許可された候補にジョブ単位で行う。根拠不足は保留してユーザーに相談する。

## スキルの更新

変更前に `agokit quality impact review` で依存先と試験定義を確認する。
信頼できるテスト用組織で変更前後に `agokit quality check review` を実行し、
各チームの試験 ID を `agokit quality compare 1 2` で比較する。
未実施の項目や劣化を報告し、採用を決定してから配布する。
導入先では `agokit package show` で内容を確認してから更新する。
既存の組織は本体更新だけで定義ファイルが自動更新されないことに注意する。

## 設計済みの担当者を複数のマシンに配置する

「設計通り配置して」と依頼されたら、承認済みの設計と組織定義から担当、実行先、実行基盤、モデル、ツールを照合する。先に `agokit --json agent show <担当ID>` と `agokit --json deployment hosts --draft` を使う。SSHのIPは管理PCの登録先と突き合わせ、未登録・重複・不一致なら配置を保留する。WSLは指定の配布名を使う実行基盤を確認する。認証情報を会話で受け取らない。

1. 同じ担当者でも実行先ごとに配置IDを分ける。既存の配置を優先する。新規なら例として SSH は `agokit deployment add x-lan --agent x --runtime linux --host compute --delivery --tool solver`、WSL は `agokit deployment add x-wsl --agent x --runtime wsl-runtime --delivery --tool solver` を使う。固定モデルが設計にあれば --model で指定する。
2. `agokit --json setup` で変更範囲と候補IDを確認する。新しいセッションでも候補の `next_actions` を読み、配置ごとの順序を守る。配布不要の配置では配布を省く。各配置について `agokit deployment models <配置ID> --candidate <候補ID>`、`agokit deployment distribute <配置ID> --candidate <候補ID>` で候補と配布対象を確認する。依頼外の変更や機密情報を含めず、配布先・ファイルと適用範囲を利用者に示す。
3. 配布が必要な配置は、一覧確認後に承認範囲でのみ distribute に --apply を付け、配布後に `agokit --json setup` を再取得する。候補IDが変われば一覧確認からやり直す。同じ候補・配置の next_actions に --connect が現れたら試験し、再度 setup を取得する。配布確認に失敗したら接続先・ファイル・ツールを照合し、未確認のまま再配布しない。失敗時は旧版を維持する。受付停止中に承認済み候補を setup --apply で一括適用する。
4. `agokit --json status` の machines を確認する。期限切れ時は `agokit deployment standby <配置ID>` で再検査する。実行先別に確認結果・未確認項目を報告する。業務開始や案件の割当変更は依頼の範囲に従う。

## 組織設計時・振り返り時の資料管理案

業務、成果物、役割、権限、配置先を確認し、保存先・更新者・共有範囲・版の識別・担当交代条件・観測方法を理由付きで利用者に提案する。採用前に作成や権限変更をしない。

- 同じ領域を読めるチームなら、案件の management/index.yaml から試行別の原本を参照する案がある。重複転送を減らすため、識別子、版、参照先、SHA-256 と再開地点を共有する。日付と連番で業務を区別し、成果物には時刻、担当、版を添える。
- 別ホストや閲覧制限がある場合は、承認された配布先に共有可能な抜粋を置き、抜粋の版・ハッシュと省略範囲を明示する。読めない原本の確認を前提にしない。重要な根拠が欠ければ保留する。
- 長い業務は独立検収できる単位に分け、競合しない出力先と交代時に必要な中間成果を決める。保存区分や命名は利用組織に合わせる。後任は権限・版・ハッシュを照合して受領を返す。
- job show の progress で活動と完了見込みを確認する。通知数を進捗率に換算しない。誤差は次回の予測だけに反映する。取消や時間切れの後は結果と消費を別々に照合し、重複依頼を避ける。
- 振り返りでは読み込みを含む消費量、差戻し、交代時間、取消率、復旧時間と無応答時の待機を比較する。欠測は不明とする。まず利用組織の手順改善を示し、共通の問題は再現条件と影響を添えてコア層にも改善要求を出す。

## ワークフローの構成を決める

組織設計・振り返りでは承認、担当交代、再利用、復旧の単位で親子構成を検討する。独立した単発作業は単一でよい。
親は目標・予算・工程順・差戻し・再開条件・検収を決める。子は担当・入出力・検証条件を定める。権限と配布版を確認し、成果物ID・版・ハッシュ・実作者を引き継ぐ。子の受領とオーナー承認を区別する。
公開前に親子ID、権限外の拒否、差戻し、承認前停止、再開時の重複防止を確認する。独立起動なら理由と引渡し責任を記録する。

## 設立前の組織設計

共通導入に失敗したら保留する。相談・再試行はユーザー手順に従う。個別導入は配置後に各担当が行う。

1. 管理案件、利用枠、秘書のACP配置を確認する。既存組織は必要に応じて agokit design install で標準資産を追加する。専用の organization-reviewer を秘書と同じ runtime の別配置にし、接続を確認する。審査のために対象組織のチームを作る必要はない。
2. 設計担当が skills/dacum-analysis/SKILL.md に従い原資料から抽出する。agokit design validate で不備を直し、確定した分析を design record で版別保存する。
3. 設計担当が agokit design knowledge --index で設計9項目と調整6手段を確認し、必要なIDだけ詳細を取得して、出典と適用例を区別する。各案で選択理由、代替案、保留条件を残す。公開済みなら search_docs、search_capabilities、inspect_capability で既存の手順と利用条件を確認する。未公開の機能を実行できると推定しない。
4. 設計案を固定して agokit design review-organization に --designer、--expected-version、--expected-sha256 とともに渡す。指摘は秘書が回収し、改版と差分・影響を前回の依頼IDに結び付けて再審査する。不明時はジョブを照合し、無条件で再送しない。
5. owner_pending になった版とハッシュ、審査根拠をオーナーに提示する。承認証跡を照合してから配置する。設計変更時は再審査する。
