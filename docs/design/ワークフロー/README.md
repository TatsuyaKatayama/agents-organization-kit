# ワークフロー

標準手順を部品としてPythonで組み合わせる。分岐、ループ、相談先、再提出回数はユーザー手順が決める。YAMLは対応範囲でPythonへ変換する。

## 詳細設計

ユーザー手順の入口は `async def run(ctx, task)`。`ctx.consult`、`instruct`、`audit`、`meeting` は標準手順の簡易呼出し。`ctx.standard` は名前と入力を指定し、`ctx.run` は別のユーザー手順を呼ぶ。明示的な依存先は `<手順>.dependencies.yaml` に列挙する。

実行時は権限と版を照合し、工程ごとに結果を保存する。ユーザー定義があれば同名の標準手順に優先する。組織設計の独立レビューは専用の入口を使う。会議は参加者全員の意見を再共有し、全員の統合案を得て議長が判断する。記録者が議事録を作り、主催者側が次の行動を決める。

## 異常系

常駐サービスに委託したPython手順は中断時に実行プロセスを止め、再開時に先頭から実行する。完了済みの標準操作は記録を再利用する。中断時に送信済みで結果が未確定の対応ACP操作には、外部の状況を確認する旨を元の依頼に添える。他の未確定操作は証拠を照合する。任意のPythonによる直接の書込みや外部ジョブまで一度限りの実行を保証できない。

## 参照

[操作](../../manual/ワークフロー構築.md) · [RTM](../../rtm/実行基盤の補強.md) · [workflows](../../../src/agokit/workflows.py) · [library](../../../src/agokit/library.py) · [run_store](../../../src/agokit/run_store.py) · [dependencies](../../../src/agokit/dependencies.py) · [試験](../../../tests/test_library.py)
