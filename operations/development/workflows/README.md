# 開発組織の親子ワークフロー

通常の開発依頼は [dev-cycle.yaml](dev-cycle.yaml) から生成した親を1回起案する。開発統括が担当し、同じ親ジョブの下に公開済みの6種類の子を作る。レビューは毎回新しいセッションとする。

```mermaid
flowchart TD
    A[親 dev-cycle] --> B[dev-outline]
    B --> C[dev-outline-review]
    C -->|revise| B
    C -->|pass| D{オーナー承認待ち}
    D -->|差戻し| B
    D -->|承認| E[dev-detail]
    E --> F[dev-detail-review]
    F -->|revise| E
    F -->|pass| G[dev-split]
    G --> H[実装班の実装・試験・検収と仕様・RTMの確認待ち]
    H --> I[dev-audit]
    I -->|revise| H
    I -->|pass| J[統括による統合・Pushと振り返りの記録待ち]
    J --> K[親の最終検収]
```

## 配置と起案

1. 子を[標準の変換手順](../../../docs/YAMLワークフロー運用.md)で生成、試験、公開する。子のタスクIDは名前から dev- を除いたもの。子だけを単独で起動する場合は復旧等の理由と親IDを記録する。
2. 親は開発組織専用の [build_cycle.build(org)](build_cycle.py) で [Pythonひな形](cycle_template.py) にYAMLの条件と子の公開版IDを埋め込む。返された文字列を組織の workflows/dev-cycle.py に保存する。管理スキル、統括定義と合わせて候補差分、配布、接続試験、適用を確認する。子の更新時は親も再生成する。
3. Windows統括が対象版、共有範囲、予算残高、配置、受付の開始を確認する。リポジトリ直下で対話端末から `.venv/Scripts/python -X utf8 operations/development/start_cycle.py 指示書.md` を実行する。指示書は設計・レビュー担当に共有可能な内容に限る。既存の案件 agokit、採用案A、development チームの coordinator、タスク scope を使う。
4. 親は担当と権限を工程ごとに再確認し、各子の提出回答を試行別に response.json として実作者で登録する。受領とオーナーの設計承認を区別する。概要・詳細・監査の各上限は3回。超過前に保留し、統括が根拠を記録すると1回追加できる。権限・版の不一致は停止する。監査の判定漏れと外側のJSON不正は[扱いが異なる](../README.md#開発親の監査契約)。

## 統括の端末での待機と再開

端末を維持して回答するか、入力待ちに `{"choice":"pause"}` を渡して停止する。標準入力を閉じた場合も一時停止する。[同じ親での再開](../README.md#開発親の一時停止と再開)を参照。親が waiting の間は次のACP送信を行わない。表示される parent と target を管理表で確認し、target.sha256 と一致する sha256、choice、evidence（根拠）を含むJSONを1行で入力する。必須項目は空でない文字列。入力は統括の記録であり、オーナー本人の認証機能は持たない。担当者の回答を端末入力に流用しない。

- owner-gate ではレビュー結果と対象版をオーナーへ提示する。本人の明示回答を得て approve または revise を記録する。ハッシュは提示した概要の response.json が対象。
- handoff では実装責任者へ分担を渡し、実装班の別手順で作成した実装と試験の成果物を受け取る。成果物名は cycle-親ID-implement と cycle-親ID-test、再提出時は版を更新する。実作者 implementer と tester の完了済み成果物IDを implement と test に指定する。acceptance に実装責任者の検収記録、spec に仕様版、trace にRTM、evidence に監査担当が読める差分・試験結果と省略範囲を入れ submit とする。監査にはこれらの記録とマニフェストを渡す。原本の自動転送はしない。
- finish では監査合格を確認した統括がWindowsでマージ・Pushし、振り返りを行う。integrate、push、learn に各証跡を記録し complete とする。親が approval になったら統括が最終検収し workflow decide で閉じる。

実装班の指揮、Git操作、振り返りは統括が実行・確認する。親プロセス終了後の自動復帰はない。停止時はジョブ、実行先、消費、受付と管理表の証跡を照合し、重複送信を防ぐ。
