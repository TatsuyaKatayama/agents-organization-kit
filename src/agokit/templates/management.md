---
name: agokit-management
description: agokit CLI で組織、案件、セッション、ジョブを確認・記録する。
---

# 案件の記録手順

組織のルートまたはその配下で実行する。構造化出力には `agokit --json status` のように
サブコマンドの前に `--json` を付ける。例の名前と番号は実際の値に置き換える。

1. `agokit project list` で既存案件を探し、新規なら `agokit project create cfd-01` で作る。
2. `agokit session list --project cfd-01` で作業文脈を確認する。新しい対話には
   `agokit session open cfd-01` を実行し、返された ID とワークスペースを使う。
3. `agokit job create "解析条件を整理する" --session 1` で依頼を登録する。
   子ジョブは `--parent` で親 ID を指定する。引き継ぐ場合は `agokit job attach 1 --session 2` で関連付ける。
4. 作業開始時に `agokit job update 1 running --session 1` を実行する。
   進捗は同じ状態に `--note` を添えて記録する。判断待ちは `approval`、失敗は `failed`、
   中止は `cancelled`、状態が追えない場合は `unknown` とする。秘密情報は記録しない。
5. 子ジョブと成果物を確認し、`agokit job update 1 completed --session 1 --artifact report.md`
   で完了を記録する。成果物の参照先は案件のワークスペースを基準にする。
6. `agokit job show 1` で履歴を確認する。対話の終了時には `agokit session close 1` で台帳を閉じる。

セッションは対話を識別する台帳上の記録。CLI は外部アプリを起動・終了せず、
会話やファイル操作も自動収集しない。完了・失敗・中止した仕事の再試行は新規ジョブに記録する。
