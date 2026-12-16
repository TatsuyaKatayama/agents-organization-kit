# YAMLワークフローの生成と公開

[使用例](workflow-generated.yaml)は kas が作業し、必要な場合だけ codex に相談する。チーム pair にこの2役があり、起案者からの相談を許可していることが前提。手順名 assess は既存の手書きPythonと重複させない。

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
- limit は各工程の最大実行回数で、省略時は32回。未対応の meeting・approval・change が1件でもあれば生成を拒否する。業務の終了後は従来どおり承認待ちになる。

## 版と障害時の扱い

公開後の実行には元の手順YAMLを必要としない。通常の組織定義と配置は必要。生成物は .agokit/compiled、試験・承認・正本の保存先は管理台帳の workflow_releases。改訂時はYAMLの version を変更し、再生成・試験・承認を行う。旧版の実行中に新版を公開しても開始済みの関数は切り替わらない。旧RouteEngineの業務は同じ旧版で完了させる。

`agokit workflow withdraw assess --by secretary` で新規開始を停止する。旧版に自動で戻らない。生成物の直接編集は不可。復旧時は新しい版で再試験・再承認する。

generated_steps はジョブ・試行・工程の通番で送信予約と回答を保持する。同じ実行の再生時は確定した回答を再利用し、予約だけ残った場合は保留する。新しい workflow run は別ジョブになる。結果不明のまま別ジョブで再送しない。プロセス停止後に元のジョブを再開する専用CLIは未提供。
