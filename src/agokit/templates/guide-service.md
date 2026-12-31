## 業務の開始と終了

`agokit --json status` で組織を確認する。受付世代 `generation` がない組織では従来の単発運用を続ける。
受付管理を利用する場合は、初回・更新とも承認済みの構成一式を `agokit update` で適用する。候補を固定する場合は `agokit setup --apply <候補ID>` を使う。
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
- 直接登録した Python WF の approval は末端から決裁。親の確定で依頼も同期する。旧 held で result.state=approval は service sync ID で照合し、承認後だけ --apply。再開・再送しない。
- 常駐実行の Python 手順は `service pause ID` でプロセスを終了。`service show ID` で held・理由 pause を確認し、再開指示後に同じ ID で `service resume ID`。未応答の組込みACPには本体が外部状況の確認を付けて再依頼する。
- 消費不明は記録を残す。予算未設定・努力目標のみなら警告して別操作を継続。厳守・承認枠の凍結時は照合を優先する。
- cancel 後は外部停止と精算を確認。管理者が証跡付きで service reconcile（停止 stopped、未実施 absent、実施済み confirmed）。別IDで再投入しない。stop 後は handoff と未確定予約を確認。

### エージェントからの標準手順依頼

- `service library` の category が entry のものだけを候補とする。request_inputs と request_bindings、チームの requests、起案権、配置、消費予算を照合する。依頼者の代わりに秘書の権限で再実行しない。
- 公開を許可した案件で `agokit --json ask 配置ID 依頼文 --project 案件 --procedure-team チーム` を使う。採用済み案件では ProjectRoute と procedure_bridge を併用する。担当が request_procedure を返したら management.value.id で受領を確認し、必要なときだけ request_result または管理者の service show で照会する。
- 会議は標準の meeting を使う。主催・議長・審議者・議事担当を requests.meeting.defaults に設定済みなら議題と必要な資料だけ渡す。決裁要否はチーム方針と決裁者指定を確認する。全員二巡の途中で欠席が出たら保留する。議長判断を正式決裁として扱わない。変更前には対象版の承認証跡を確認する。
- 親の実行失敗で waiting（reason=child）のときは子の終了を待つ。service resume しない。unknown の親WFは根拠に基づく照合後、依頼が未同期なら service sync ID で確認し、許可後に --apply。詳細は jobs.md。
