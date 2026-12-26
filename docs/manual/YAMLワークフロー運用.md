# YAMLワークフローの生成と公開

[使用例](../examples/workflow-generated.yaml)は kas が作業し、必要な場合だけ codex に相談する。チーム pair にこの2役があり、起案者からの相談を許可していることが前提。手順名 assess は既存の手書きPythonと重複させない。

## 操作

組織のディレクトリで実行する。例の YAML は手元に保存し、そのパスを指定する。

```powershell
agokit workflow generate assess --team pair --source workflow-generated.yaml
```

生成だけでは担当に送信しない。表示された file のPython、lines の工程位置、契約、分岐を確認し、隔離した試験用組織でテストする。承認者は試験した candidate の値を控え、試験記録と承認記録を用意する。以下の山括弧の部分は実際の値に置き換える。

```powershell
agokit workflow publish assess --team pair --source workflow-generated.yaml --by secretary --tested "<candidate>" --tests "<試験記録ID>" --approval "<承認記録ID>"
agokit workflow check assess
agokit workflow run assess "作業依頼" --team pair --project demo
```

公開操作は信頼された管理者が行う。by は単独決裁者の役割を照合する。CLIは呼出者の本人認証や外部の試験記録・承認記録の真偽判定を行わない。組織の管理台帳と手書きPythonを変更できる利用者を限定する。

## 担当との契約

- work と consult は起案者から該当役割へ相談する。order は工程名と同名の既存子手順をその役割に委任する。応答は JSON 文字列で返す。例は `{"choice":"consult","value":"検討内容","reason":"専門家の確認が必要"}`。choice は choices にあるキー、value は次工程への文字列、reason は判断の理由とする。
- 依頼の task は前工程の value または初回入力、contract.options は選択肢。inputs と handoff を要求した場合は各項目名をキーに根拠を示す文字列を evidence に入れる。参照先の内容や閲覧権限は別途確認する。contacts は案内情報で、送信権の付与には使わない。
- limit は各工程の反復上限で、省略時は32回。現行の生成手順は超過する送信の前に保留する。旧生成物には再生成と再承認が必要。
- meeting と approval は [会議・決裁の例](../examples/meeting-example.yaml) のように policy を設定する。会議の定足数だけでは成立しない。参加者全員の意見と統合案を集める。approval_required が真ならすべての行先を決裁工程にする。決裁はチームの単独決裁者を指定する。policy のない両工程と change は生成を拒否する。定義の構文検査と生成の可否を分けて確認する。
- 会議、正式決裁、最終成果の採否は別々に記録する。[主催者・参加者・決裁者の操作](../archive/相談・会議・正式決裁と業務再開の詳細設計.md#操作手順)を参照。

## 版と障害時の扱い

公開後の実行には元の手順YAMLを必要としない。通常の組織定義と配置は必要。生成物は .agokit/compiled、試験・承認・正本の保存先は管理台帳の workflow_releases。改訂時はYAMLの version を変更し、再生成・試験・承認を行う。旧版の実行中に新版を公開しても開始済みの関数は切り替わらない。旧RouteEngineの業務は同じ旧版で完了させる。

`agokit workflow withdraw assess --by secretary` で新規開始を停止する。旧版に自動で戻らない。生成物の直接編集は不可。復旧時は新しい版で再試験・再承認する。

generated_steps はジョブ・試行・工程の通番で送信予約と回答を保持する。同じ実行の再生時は確定した回答を再利用し、予約だけ残った場合は保留する。新しい workflow run は別ジョブになる。結果不明のまま別ジョブで再送しない。保存済みの待機点からは同じ起案条件と元の入力に `--resume ジョブ番号` を付ける。次の例の42は実際の番号に置き換える。

```powershell
agokit workflow actions 42 --by kas
agokit workflow run assess "作業依頼" --team pair --project demo --resume 42
```

照会は担当の応答待ちや会議・決裁中に使う。再開は待機条件が満たされたときに行う。上限保留なら再開に `--release "追加1回の根拠"` を加える。公開版変更後の旧ジョブは同一性の照合に失敗するため、待機案件を確認してから改訂する。任意の強制終了地点からは復元できない。

## 差し戻し後の回答を訂正する

生成手順で回答を受領し、JSON形式・選択肢・必要証跡の検査に失敗すると、親は `waiting`、応答種別は `invalid_response` となる。返された `job` と `event` を控える。不正な本文を工程の回答として採用せず、担当、子ジョブ番号、文字数、SHA-256を記録する。業務の実行や依頼送信を繰り返さず、担当者が既存の結果を照合して訂正JSONを作成する。確認できない場合は待機を維持する。

```powershell
agokit workflow correct 42 --event "<待機イベントID>" --by kas --file corrected.json
agokit workflow run assess "作業依頼" --team pair --project demo --resume 42
```

`--by` は元の工程の役割。ローカルCLIの役割指定は本人認証を提供しない。訂正は同じ契約のJSONを一度だけ登録し、作業を再送しない。元の起案条件・版・入力で再開すると、訂正済み回答から分岐する。子手順内の待機は該当する子を訂正して親を再開する。送信結果が不明な場合、または旧版で待機点が残らなかった場合には使えない。

既存のチェックポイント機構に合わせ、訂正対象は試行番号1の待機点に限る。同じ試行内の差し戻しで工程の通番が増えても訂正できる。別試行への回答転用はできない。
