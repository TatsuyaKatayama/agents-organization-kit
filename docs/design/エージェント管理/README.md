# エージェント管理

担当者の定義、起動方法、実際の配置を別々に管理し、同じ役割を異なる環境に配置できるようにする。

## 詳細設計

agents の指示と skills の参照を解決し、deployment で runtime、実行環境、ホストを結び付ける。チームは役割名から配置名を参照する。

対応するネイティブ構成ではCodex用に `AGENTS.md`、Kiro用に `.kiro/agents/agokit-<担当>.json`、スキルに `.agents/skills/<名前>/SKILL.md` を準備する。役割別の起動先を使う。汎用ACPでは定義の伝達方式が異なる。

## 異常系

配置先や構成版が異なれば配布候補を取り直す。配布の成功だけではハーネスによる全スキルの使用を確認できない。旧組織の定義は自動更新されない。

## 参照

[操作](../../manual/エージェント配置.md) · [RTM](../../rtm/ユーザー層の分離.md) · [deployment](../../../src/agokit/deployment.py) · [harness](../../../src/agokit/harness.py) · [delivery](../../../src/agokit/delivery.py) · [試験](../../../tests/test_harness.py)

[配置後の業務開始（概要設計案）](配置後の業務開始.md)　KASのツール公開、利用実績、関係者紹介、提出確認
