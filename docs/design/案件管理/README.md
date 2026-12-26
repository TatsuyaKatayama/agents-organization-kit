# 案件管理

案件単位で依頼、実行、成果の所在をたどる。常駐サービスに委託すると秘書がポーリングを続ける必要がない。

## 詳細設計

project は案件、job は担当作業、session は会話、service の実行IDは委託の単位。親子のjobと担当を記録する。同期実行ではCLIが呼出元、委託ではキューに依頼と版を記録しワーカーが起動する。

指定時刻、間隔、毎週、毎月の予定を登録できる。待機中は次回照会を予約する。通知対象を絞ってもイベントは後から取得できる。

## 異常系

実行ID、状態、構成版、処理済みの工程を照合する。親手順の再開と会話の再開は別操作。業務の最終判断は組織が決める。

## 参照

[操作](../../manual/業務運用.md) · [RTM](../../rtm/実行基盤の補強.md) · [jobs](../../../src/agokit/jobs.py) · [service_queue](../../../src/agokit/service_queue.py) · [service_worker](../../../src/agokit/service_worker.py) · [scheduler](../../../src/agokit/scheduler.py) · [試験](../../../tests/test_service.py)
