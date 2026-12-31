## 案件と手動ジョブ

project list で案件を探し、新規は project create。session list --project 案件 で文脈を確認し、session open 案件 のIDと作業場所を使う。秘密情報は依頼や記録に含めない。

- `job create "件名" --session 1`、子は --parent 親ID、引継ぎは job attach。進捗は `job update 1 running --session 1 --note "進捗"`。判断待ち approval、失敗 failed、中止 cancelled、不明 unknown。
- job show で子と成果を照合し、completed に --artifact 案件内相対パス を添える。終了後の再試行は別ジョブ。session close は台帳だけを閉じる。

## ACP 担当者への依頼と継続

- deployment show で担当・共有スキルと実行基盤の信頼性を確認する。`ask 配置ID "依頼" --project 案件` に必要なら --parent 親ID を添える。経緯は `session history --project 案件` で差分を確認し、必要時だけ `--body` を使う。単発の承認待ちは job attach 後に成果を確認し job update で判定する。
- session list の最新の内部IDで `session resume 1 "続き"`。復元不能時だけ --handoff に共有可能な要約を渡し、新しい文脈と伝える。usage --session 1 で利用量を確認し、未報告分は不明とする。

- job show の work_result は担当の自己申告。completed、partial、blocked、waiting、unknown を通信終了と区別する。欠測だけで再送しない。JSON専用応答には末尾行を強制しない。

- WF異常は job show / service show の last_fault を確認し、必要時だけ --detail。直前工程と原因を混同せず、障害ID・発生箇所・未決裁の子を報告。自動復旧・再送しない。
