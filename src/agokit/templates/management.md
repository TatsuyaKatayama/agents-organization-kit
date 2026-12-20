---
name: agokit-management
description: agokit CLI で組織、案件、セッション、ジョブを確認・記録する。
---

# 案件の記録手順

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
- pause は中断点で保留。cancel 後は外部の停止と精算を確認する。停止確認は stopped、未実施の裏付けがある場合のみ absent、実施済みは confirmed を使い、管理者が service reconcile に証跡を指定する。未照合の間は別IDでも再投入しない。stop 後は handoff と未確定の予約を確認する。

### エージェントからの標準手順依頼

- `service library` の category が entry のものだけを候補とする。request_inputs と request_bindings、チームの requests、起案権、配置、消費予算を照合する。依頼者の代わりに秘書の権限で再実行しない。
- 公開を許可した案件で `agokit --json ask 配置ID 依頼文 --project 案件 --procedure-team チーム` を使う。採用済み案件では ProjectRoute と procedure_bridge を併用する。担当が request_procedure を返したら management.value.id で受領を確認し、必要なときだけ request_result または管理者の service show で照会する。
- 会議では主催、議長、審議者、議事担当、決裁者を確認する。全員二巡の途中で欠席が出たら保留する。議長判断を正式決裁として扱わない。変更前には対象版の承認証跡を確認する。

## 担当者の追加と Python 手順の作成

ユーザーがチーム作成を依頼したら目的、成果物、起案者、決裁者を整理する。
`agokit agent list`、`agokit skill list`、`agokit runtime list` を確認し、既存の資産を優先する。
以下は例。作成だけを依頼されたときは実行せず、生成したファイルの場所と内容を報告する。

1. `agokit skill add review --instructions "根拠と判定を返す"` で共有手順を用意する。
2. `agokit agent add checker --skill review --instructions "成果物を独立に検証する"` で登録する。
3. `agokit runtime add local --command codex-acp` と `agokit deployment add checker-local --agent checker --runtime local` で配置する。
4. `agokit team add analysis --member reviewer=checker-local --proposer secretary --proposer reviewer` で編成する。
5. `agokit workflow create inspect --team analysis --step reviewer` で手順を生成する。
   複数の --step は順次実行する。既存手順の呼び出しは --step "@inspect" と指定する。
   前の回答を次の担当に渡してよいか、作業範囲と情報共有の条件を確認する。
6. `agokit workflow check inspect` で構文を検査し、Python の内容と配置を確認する。
   分岐や固有の評価基準は生成された手順を編集して反映する。配布には packages/ への追記が必要。

組織のルートまたはその配下で実行する。構造化出力には `agokit --json status` のように
サブコマンドの前に `--json` を付ける。例の名前と番号は実際の値に置き換える。

1. `agokit project list` で既存案件を探し、新規なら `agokit project create cfd-01` で作る。
2. `agokit session list --project cfd-01` で作業文脈を確認する。新しい対話には
   `agokit session open cfd-01` を実行し、返された ID とワークスペースを使う。
3. `agokit job create "解析条件を整理する" --session 1` で依頼を登録する。
   子ジョブは `--parent` で親 ID を指定する。引き継ぐ場合は `agokit job attach 1 --session 2` で関連付ける。
4. 作業開始時に `agokit job update 1 running --session 1` を実行する。
   進捗は同じ状態に `--note` を添えて記録する。判断待ちは `approval`、失敗は `failed`、
   中止は `cancelled`、状態が追えない場合は `unknown` とする。秘密情報は記録しない。
5. 子ジョブと成果物を確認し、`agokit job update 1 completed --session 1 --artifact report.md`
   で完了を記録する。成果物の参照先は案件のワークスペースを基準にする。
6. `agokit job show 1` で履歴を確認する。対話の終了時には `agokit session close 1` で台帳を閉じる。

`session open` と `session close` は台帳のみを操作する。秘書のアプリや会話はそのまま残る。
完了・失敗・中止した仕事の再試行は新規ジョブに記録する。

## ACP 担当者への依頼

1. `agokit deployment list` と `agokit deployment show checker-local` で担当、起動コマンド、
   共有スキルを確認する。ユーザーが信頼している実行基盤だけを使う。
2. `agokit ask checker-local "条件を検証してください" --project cfd-01 --parent 1` のように依頼する。
   親がない場合は `--parent` を省く。依頼文は台帳に残る。秘密情報は含めない。
3. 応答本文はコマンドの出力で確認する。台帳には通知種別と終了理由が残る。
   一回の依頼で ACP セッションは閉じる。承認待ちのジョブを秘書のセッションへ
   `job attach` で関連付け、成果を確認してから `job update` で判定を記録する。
4. 状態が unknown の場合は結果を確認するまで再実行しない。

## セッション継続と利用量

案件を確認して `agokit session list --project demo` の最新の内部 ID を使う。
`agokit session resume 1 "続きの依頼"` で同じ外部セッションを復元する。
復元できない場合に限り、共有してよい事実を要約して
`agokit session resume 1 "次の依頼" --handoff "引き継ぎ要約"` で新しい文脈を開始する。
この場合は以前の会話を復元したとは報告しない。利用量は `agokit --json usage --session 1` で
取得し、報告のない費用やトークン数は不明と伝える。

## チームとワークフロー

`agokit team list` と `agokit workflow list` で候補を確認する。
信頼済みの Python 手順を `agokit workflow run request "確認" --team demo --project demo --by reviewer`
のように実行する。役割の指定はユーザーが認めた範囲に限る。担当者が起案した場合は
`agokit job show 1` から子をたどり、決裁者が末端から順番に
`agokit workflow decide 3 accept --by secretary --reason "提出条件を確認"` で採否を記録する。
判断材料が足りなければ保留し、ユーザーに相談する。

## 子手順を使う前の確認

組織Pythonで `ctx.run` や `ctx.standard` を使うときは、分岐先を含む全候補を
`workflows/<親名>.dependencies.yaml` に列挙し、親と一緒に配布する。
例として `ctx.run("verify", task, role="reviewer")` と標準の待機を使う場合は次のように書く。

```yaml
children:
  - {name: verify, role: reviewer}
  - {name: wait, kind: standard}
```

`agokit workflow check <親名>` で孫まで調べる。警告があれば別名や補助関数も点検する。
子なしのPythonは宣言不要。既存の親に宣言を追加した場合は再試験・再承認する。
実行中に版が変わった場合は旧実行の送信・投入実績を照合するまで再依頼しない。

## 相談と決裁

起案前に `team show` で相談・作業委任・技能・成果物の条件を確認する。相談には Python の
`ctx.consult`、別担当の工程には `ctx.run(..., role=...)` を使う。
`job show` の decision_policy と votes で必要な票と投票履歴を確認する。
一人が他の役割の判断を推測して投票しない。単独決裁は許された候補に限って
`agokit workflow delegate 1 --by secretary --to reviewer --reason "現場判断に委ねる"`
のように当該案件のジョブ単位で委譲できる。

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

組織設計時と振り返り時に、承認の位置、責任者の交代、再利用、復旧の単位から構成を提案する。複数工程の案件では親子構成を第一候補とする。単発で独立した作業は単一手順でよい。
親に案件目標、予算の照合、工程順、差戻し上限、承認対象版、待機と再開の条件、最終検収を置く。子に担当、入力、出力、検証条件を設定する。工程ごとにタスク権限と配布版を確認し、子の成果物ID・版・ハッシュ・実作者を次の検証に渡す。子の受領とオーナー承認を区別する。
公開前に親子ID、権限外の拒否、差戻し、承認前停止、再開時の二重依頼防止を試験する。変換可能な工程と人が判断する工程を明示する。独立起動を選ぶ場合は理由と引渡し責任を記録する。

## 設立前の組織設計

1. 管理案件、利用枠、秘書のACP配置を確認する。既存組織は必要に応じて agokit design install で標準資産を追加する。専用の organization-reviewer を秘書と同じ runtime の別配置にし、接続を確認する。審査のために対象組織のチームを作る必要はない。
2. skills/dacum-analysis/SKILL.md に従い原資料から抽出する。agokit design validate で不備を直し、確定した分析を design record で版別保存する。
3. agokit design knowledge で設計9項目と調整6手段を調べ、出典と適用例を区別する。各案で選択理由、代替案、保留条件を残す。公開済みなら search_docs、search_capabilities、inspect_capability で既存の手順と利用条件を確認する。未公開の機能を実行できると推定しない。
4. 設計案を固定して agokit design review-organization に --designer、--expected-version、--expected-sha256 とともに渡す。指摘は秘書が回収し、改版と差分・影響を前回の依頼IDに結び付けて再審査する。不明時はジョブを照合し、無条件で再送しない。
5. owner_pending になった版とハッシュ、審査根拠をオーナーに提示する。承認証跡を照合してから配置する。設計変更時は再審査する。
