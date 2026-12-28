# エージェント管理

担当者の定義、起動方法、実際の配置を別々に管理し、同じ役割を異なる環境に配置できるようにする。

## 詳細設計

agents の指示と skills の参照を解決し、deployment で runtime、実行環境、ホストを結び付ける。チームは役割名から配置名を参照する。

対応するネイティブ構成ではCodex用に `AGENTS.md`、Kiro用に `.kiro/agents/agokit-<担当>.json`、スキルに `.agents/skills/<名前>/SKILL.md` を準備する。役割別の起動先を使う。汎用ACPでは定義の伝達方式が異なる。

## KASのツール公開と作業領域

START-01。Deployment.load が [配置指定](../../manual/エージェント配置.md#kasのツール公開) を検証し、harness.files が 担当ごとのJSONに tools を出力する。setup と distribute で harness_tools を確認できる。生成物のハッシュが候補と配布先に反映され、設定変更後は以前の接続結果を引き継がない。旧候補に公開範囲がない場合は再取得を求める。構築時の読み書き試験は準備した担当定義から起動し、案件ルートを追加する。

通常の業務通信ではローカル、WSL、SSHそれぞれの実行先で案件パスを解決する。新規・復元時の cwd は案件下の .agokit-roles/〈版〉、additionalDirectories は案件ルート。新規は modeId を指定し、復元を含め応答モードを照合する。追加先の指定はアクセス保証ではない。[権限要求の扱い](../ACP通信/README.md#詳細設計)も確認する。

## 異常系

配置先や構成版が異なれば配布候補を取り直す。配布の成功だけではハーネスによる全スキルの使用を確認できない。旧組織の定義は自動更新されない。

## 参照

[操作](../../manual/エージェント配置.md) · [RTM](../../rtm/ユーザー層の分離.md) · [deployment](../../../src/agokit/deployment.py) · [harness](../../../src/agokit/harness.py) · [delivery](../../../src/agokit/delivery.py) · [試験](../../../tests/test_harness.py)

[配置後の業務開始](配置後の業務開始.md)　KASのツール公開、利用実績、組織照会、業務結果
