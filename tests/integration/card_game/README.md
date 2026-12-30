# カード選抜の結合テスト

agokit のコア層を、同じ課題を解く9通りのチームで検証する。A〜D に整数を1枚ずつ配り、値の大きい順に2人を選ぶ。同点では ID の昇順を使う。

実 LLM、API キー、外部サービスは不要。秘書の操作は Python で再現する。他の担当者はローカルの ACP モックで、agokit 本体が stdio 通信、権限判定、ジョブ・セッション記録、決裁を行う。検証対象は組織ごとに指定した手順が成立すること。組織の優劣や自律的な協働能力は評価しない。

## 実行

[本体の手順](../../../README.md)で仮想環境を用意し、リポジトリのルートから実行する。
通常のテストコマンド `python -m unittest discover -s tests -v` に含まれる。
カード選抜のテストだけを実行する場合は次のコマンドを使う。

```console
python -m unittest discover -s tests -p test_cards.py -v
```

## 実行記録を残す

自動テストは一時組織を使い、実行後に破棄する。台帳とレポートを残すには次のように実行する。

```console
python -m tests.integration.card_game.cards
python -m tests.integration.card_game.cards --team peer --cards 8 8 3 10
```

毎回 `tests/integration/card_game/runs/<ID>/` に新しい組織を作る。`--out` で空の出力先を指定できる。既定の配札 A=4、B=9、C=2、D=7 なら全チームで B、D が選ばれる。上の peer の例は D、A になる。

- `report.md` に選抜順、起案者、決裁者、ジョブ数、依頼順をまとめる。
- `report.json` に親子ジョブ、担当者、ACP セッション ID、活動通知の件数を残す。同じWFの同じ担当は直前の内部IDから継続し、モックの外部IDを維持する。担当間とWF外の起案は会話を分ける。
- `workspaces/<チーム名>/selection.json` に各チームが提出した選抜と投票内容を残す。
- 生成した組織の直下で `agokit job show <親ジョブ番号>` や `agokit usage --project peer` を実行できる。

## チームと検証項目

| チーム | 主に確認する動作 |
|---|---|
| topdown | 秘書が4人に照会して決裁 |
| bottomup | A に起案を依頼し、A の権限で全員の立候補を取りまとめ、秘書が決裁 |
| peer | A → B → C → D → A の順に、その時点の上位2件までを受け渡す |
| hierarchy | A 班と C 班に子ワークフローを委任し、各班の上位2人を上申 |
| council | 全員が推薦案を再計算し、4人の一致で決裁 |
| procedure | 指定した手順で集計担当 clerk が許可された sort-two ツールを実行 |
| output | 必須成果物 selection.json の存在を決裁時に確認 |
| qualified | clerk の必須共有スキル comparison を実行前に確認 |
| delegated | 秘書から clerk に最終決裁権を移す |

## 検証の仕組み

`organization.py` が `policies.yaml` を読み、チーム・配置・共有スキル・ツール環境を生成する。各モックは `.hands/<自分のID>/card.json` と受信した情報だけを読む。秘書や集計担当に手札はない。ファイルは同じ案件内にあり、OS のアクセス権では隔離していない。

`workflows/select.py` と `workflows/unit.py` が役割に従って依頼する。モック間の受け渡しも agokit を経由する。`mock_acp.py` は受信した操作と共有スキルに応じて応答し、チーム名や正解を知らない。`cards.py` が実行後に配札から独立に正解を求め、実際の台帳と照合する。実行時に選抜や経路が違えば異常終了する。

[`test_cards.py`](test_cards.py) は同点、同じ班の上位独占、権限外の相談・起案・ツール実行、重複投票、多数決、委譲、成果物やスキルの欠落、拒否、通信断、セッション復元を試す。共有スキルの同点規則を逆転させる試験では、影響するチームを抽出し、異なる2チームで誤選抜を検出して配布先を旧版に戻す。配布試験は同一マシン内で行い、Python とモックスクリプトの絶対パスを使う。
