# agokit 開発組織 A案の配置記録

2026-12-16 に [設計案](../../docs/開発組織案.yaml) と [役割別の指示とスキル](roles.yaml) を元に6担当を配置した。[詳細設計](../../docs/agokit開発組織の詳細設計.md) を参照。

2026-12-17、[親子ワークフローの運用手順](workflows/README.md)を適用した。通常は dev-cycle から起案する。

2026-12-17、A案の版2で独立監査の設定を minimax-m2.5 から claude-haiku-5.5 に試験変更。試験担当と同じモデルを使うが、担当者、配置、セッション、ツール権限と成果物の独立性検査は従来どおり分離する。

| 配置ID | 役割 | 接続試験時の設定 | 報告先 |
|---|---|---|---|
| codex-win | coordinator | Windows Codex ACP 既定（確認時 gpt-6.3-astra） | オーナー |
| kas-architect | architect | gpt-5.6-sol | coordinator |
| kas-lead | lead、acceptance | claude-sonnet-5.5 | coordinator |
| kas-implementer | implementer | qwen3-coder-next | lead |
| kas-tester | tester | claude-haiku-5.5 | lead |
| kas-reviewer | reviewer | claude-haiku-5.5 | coordinator |

## 保存先と確認手順

製品リポジトリと同階層の agokit-development が運用する組織のルート。候補定義は agents、skills、tools、runtimes、deployments、teams にある。配布・適用済みの版と管理台帳は .agokit に保存する。roles.yaml はこの配置の元データであり、Git上の変更だけでは稼働構成は変わらない。更新時は差分確認と再配布、試験、再適用が必要。

組織のルートから PowerShell で次を実行する。上の3操作は状態の照会のみ。最後の操作は対象先に接続する。

```powershell
$agokit = '..\agents-organization-kit\.venv\Scripts\agokit.exe'
& $agokit --json status
& $agokit --json team show development
& $agokit --json budget show --deployment kas-architect
& $agokit --json deployment standby kas-architect
```

## 検証結果と運用条件

- 組織 agokit-development、案件 agokit、分析 dev-cycle v1。A/B両案で9項目と予算を検査し、Aの版1を採用。14作業に24件の担当・決裁割当、指揮線5本を確認。全作業で決裁役の一致を検査した。成果物のない独立検証要求が保留されることも確認した。
- 6配置で配布物、モデル設定の読み戻し、接続試験が成功。適用した配置世代は全て1。Windowsはローカル、KASはWSL直接起動。待機確認は24時間有効。WSLからリポジトリへの読み書きと、試験担当の仮想環境でモデル選択と配布の5テストを確認した。
- 初期状態は受付停止。開始前に各配置の有効期限と予算を確認する。予算設定は2026年12月分で、2027年1月1日日本時間に更新が必要。契約の実残高と台帳内の実績を区別する。
- 初期配置では開発案件を送信していない。採用済み案件ではタスクと権限判定を伴う ProjectRoute が必要。単発の ask、無条件の自動起動、常駐プロセスを前提にしない。独立評価には別担当の成果物を登録し、そのIDを渡す。
- レビュー担当にはツール定義を配らず、新規セッションに資料を渡す。KASの5担当は同一WSL利用者のもとで動く。役割上の禁止事項はOSのアクセス制御とは別である。

## 開発案件の資料管理と進捗確認

[詳細設計](../../docs/管理スキルとACP進捗観測の詳細設計.md)に従う。業務開始日に案件内で未使用の3桁連番を選ぶ。翌日も同じ業務名を使う。統括が [workspace.py](workspace.py) の record を使用して共有許可済みの写しを保存し、management/index.yaml に追記する。原本は試行別出力に残す。記録の created_at は写しの登録日時。受領時はタイムゾーン付き received を指定する。成果物IDのない運用記録は null とする。

後任は閲覧権限を確認し、指示にあるIDで entries から対象を選ぶ。read_copy に指示された version、revision、digest を渡す。照合失敗または閲覧不可なら再開せず統括へ戻す。管理表の同時更新は行わない。写し保存後に索引更新が失敗したら原本と写しを照合し、未登録の写しを根拠に着手しない。

ACPは通常 timeout を省略する。agokit --json job show <子ジョブID> の progress を確認する。連続する同種の本文通知は最大毎秒1回を目安に記録する。予測時刻を過ぎても自動で中止しない。完了見込みや誤差が null なら欠測として扱う。レビューでは応答の choice、reason、value を確認し、本文が空なら判断理由も保存する。

時間切れの場合は実行先の終了記録と契約の消費明細を確認する。budget reconcile は消費だけを確定する。単発ACPの結果は [復旧試験](../../tests/test_metering.py) と同じ JobManager.transition の reconcile で証拠と操作IDを指定して照合する。job control は手動ジョブ用。親ワークフローの照合には workflow reconcile を使う。未確定なら処理を保留し、取消確認後は未完の部分だけを session resume で依頼する。

管理対象の組織では、ジョブを照合しても受付記録が unknown のまま残ることがある。status で対象の呼出しIDを照合し、確定した結果に応じて agokit reconcile <呼出しID> --outcome failed --evidence <根拠> を実行する。成功確認時は succeeded とする。ジョブ・消費・受付のすべてを確認してから再開または配置変更する。

## 監査モデルの比較（2026-12-17）

JSON形式不備となった過去の3件について、台帳の依頼本文が当時の入力ハッシュと一致することを確認。現行の監査担当に同じ本文を新規ACPセッションで各1回ずつ送り、MiniMaxからHaikuの順で比較した。両モデルの送信文字数は各25,112字。過去のJ40・48は付加指示を含む送信量が今回と異なる。業務の再決裁には使用していない。

| 元の依頼 | MiniMax M2.5のジョブと消費 | Haiku 5.5のジョブと消費 |
|---|---:|---:|
| J40 概要 | J82　0.08584 | J85　0.03230 |
| J48 詳細 | J83　0.06467 | J86　0.01768 |
| J65 実装監査 | J84　0.16043 | J87　0.02687 |
| 合計クレジット | 0.31094 | 0.07685 |
| セッション所要時間合計 | 55.22秒 | 54.35秒 |

両方で3件ともJSON契約を満たし、判定本文も空でなかった。今回のHaiku消費は約75.3%低かった。過去の違反を再現できず、モデルと業務のどちらに起因するかは未確定。MiniMaxは3件とも差戻し、Haikuは詳細だけ差戻し。品質の同等性は未確認。ACPの設定読戻しを確認した。実行モデルの独立した通知とトークン総数は取得できなかった。原回答は組織側 .agokit/reviewer-ab に保管する。

## 開発親の一時停止と再開

2026-12-17、親手順 dev-cycle.py を更新。入力待ちで `{"choice":"pause"}` を渡すか端末の標準入力を閉じると、承認待ちを維持して停止する。同じ依頼書で `python -m operations.development.start_cycle 依頼書 --resume 親ジョブ番号` を実行し、表示された対象を確認して回答する。設計・監査の差戻し上限に達した場合は統括が `--release "追加検討の根拠"` を付けて再開する。新規の親には引き継がない。中止時は組織側で `agokit workflow cancel 親ジョブ番号 --by coordinator` を使う。終了済みの旧案件には遡及しない。
