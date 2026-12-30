## 設計済みの担当者を複数のマシンに配置する

手順の検証は作成・変更時に guide workflow で行い、起動時に繰り返さない。「設計通り配置して」と依頼されたら、承認済みの設計と組織定義から担当、実行先、実行基盤、モデル、ツールを照合する。先に `agokit --json agent show <担当ID>` と `agokit --json deployment hosts --draft` を使う。SSHのIPは管理PCの登録先と突き合わせ、未登録・重複・不一致なら配置を保留する。WSLは指定の配布名を使う実行基盤を確認する。認証情報を会話で受け取らない。

初回・更新とも構成一式の承認後に `agokit --json update` で配布・接続確認・適用を行う。初回は start で受付開始。必要な受付停止・再開は自動。停止中なら起動しない。適用済み構成での再起動は `agokit restart`。明示的な中断指示なしに --force を使わない。失敗時は原因を報告する。KAS の初期値は @builtin。制限の指定がなければ harness.tools を省略し、既存の制限は維持する。以下は個別操作用。

1. 同じ担当者でも実行先ごとに配置IDを分ける。既存の配置を優先する。新規なら例として SSH は `agokit deployment add x-lan --agent x --runtime linux --host compute --delivery --tool solver`、WSL は `agokit deployment add x-wsl --agent x --runtime wsl-runtime --delivery --tool solver` を使う。固定モデルが設計にあれば --model で指定する。
2. `agokit --json setup` で変更範囲と候補IDを確認する。新しいセッションでも候補の `next_actions` を読み、配置ごとの順序を守る。変更時は next_actions にない再配布・再試験を省く。新規配置について `agokit deployment models <配置ID> --candidate <候補ID>`、`agokit deployment distribute <配置ID> --candidate <候補ID>` で候補と配布対象を確認する。依頼外の変更や機密情報を含めず、配布先・ファイルと適用範囲を利用者に示す。
3. 配布が必要な配置は、一覧確認後に承認範囲でのみ distribute に --apply を付け、配布後に `agokit --json setup` を再取得する。候補IDが変われば一覧確認からやり直す。同じ候補・配置の next_actions に --connect が現れたら試験し、再度 setup を取得する。配布確認に失敗したら接続先・ファイル・ツールを照合し、未確認のまま再配布しない。失敗時は旧版を維持する。承認済み候補を setup --apply で一括適用する。WF・スキル・既存担当の指示文だけの更新は本体が待機中なら受付を継続できる。ほかは受付停止後に候補を取り直す。
4. `agokit --json status` の machines を確認する。期限切れ時は `agokit deployment standby <配置ID>` で再検査する。実行先別に確認結果・未確認項目を報告する。業務開始や案件の割当変更は依頼の範囲に従う。

## 配置後の確認

- 管理構成は必要な配置の配布・接続試験・構成適用を経て起動。個別ツールは配置後に各担当が準備する。共通導入の失敗は報告する。
- setup で定義・スキル・経路とモデル・ツール設定、status で適用版と配置状態を確認する。関係者は team lookup で照会する。起動後の自己紹介や試料操作の依頼は不要。
- team の delegate・consult は依頼経路、KAS の harness.tools は公開範囲（省略時は全組込。再配布前に確認）、ACP は通常の一回許可が一意なら自動許可、ファイル操作の可否は実行先のOS権限にも従う。モデル照会の成功では業務場所の権限を確認できない。

- KAS は必要時だけ harness.tools を絞る。既存配置も setup の harness_tools と作業領域を確認。隔離を推奨する。permission_ambiguous は曖昧な選択による中止。原因の確認前に再送しない。
