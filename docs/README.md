# agokit ドキュメント

目的を一つ選び、該当節だけを読む。エージェントは `rg -n "^#{1,3} " 対象ファイル` で見出しを探し、必要な見出しから次の同階層以上の見出しの直前までを取得する。関連資料を一括で読み込まない。設計変更は[共有原則](architecture/設計原則.md)から変更する層を選ぶ。

| 目的 | 入口 |
|---|---|
| 試す | [インストール](manual/インストール.md) → [初期セットアップ](manual/初期セットアップ.md) |
| ACPを準備する | [KAS・Codex・agy・Muse Code・Claude Code](manual/エージェント配置.md#ハーネスに定義を読ませる) · [認証・配布エラー](manual/初期セットアップ.md#接続時の切り分け) |
| 組織をつくる | [組織設計](manual/組織設計.md) → [エージェント配置](manual/エージェント配置.md) → [組織立ち上げ・照会](manual/組織立ち上げ.md) |
| 業務を組む | [ワークフロー構築](manual/ワークフロー構築.md) · [担当者から会議を依頼](manual/会議の依頼.md) · [YAMLからPythonを生成](manual/YAMLワークフロー運用.md) |
| 任せる・再開する | [業務運用](manual/業務運用.md) · [会話履歴](manual/会話履歴.md) · [トラブルシューティング](manual/トラブルシューティング.md) · [振り返りと改善](manual/振り返りと改善.md) |
| 既存機能を探す | [機能カタログ・CLI一覧](reference/機能カタログ.md) · [ツール](reference/ツール一覧.md) · [スキル](reference/スキル一覧.md) · [標準ワークフロー](reference/標準ワークフロー一覧.md) · [設定](reference/設定ファイル仕様.md) |
| リリース可否を確認する | [基本設計と試験の対応](verification/試験方針.md) · [検証記録](verification/検証記録.md) · [要求別の実装状況](RTM.md) |

## 機能別設計

- [組織設計](design/組織設計/README.md)　分業、比較、採用
- [エージェント管理](design/エージェント管理/README.md)　役割、スキル、配置先 · [配置後の業務開始](design/エージェント管理/配置後の業務開始.md)
- [マシン管理](design/マシン管理/README.md)　遠隔起動、構築、待機
- [ACP通信](design/ACP通信/README.md)　会話、モデル、権限
- [ワークフロー](design/ワークフロー/README.md)　組み合わせ、判断、中断
- [案件管理](design/案件管理/README.md)　履歴、常駐実行
- [資源管理](design/資源管理/README.md)　予算、実績、予測
- [共有ワークスペース](design/共有ワークスペース/README.md)　保存先、受け渡し
- [機能検索](design/機能検索/README.md)　既存機能、公開範囲

リポジトリ直下で `rg -n '^## ' docs/design/ワークフロー` のように見出しを検索できる。[旧資料](archive/README.md)は当時の検討経緯を追う場合に使う。
