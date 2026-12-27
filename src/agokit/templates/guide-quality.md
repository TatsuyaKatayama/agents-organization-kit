## スキルの更新

変更前に `agokit quality impact review` で依存先と試験定義を確認する。
信頼できるテスト用組織で変更前後に `agokit quality check review` を実行し、
各チームの試験 ID を `agokit quality compare 1 2` で比較する。
未実施の項目や劣化を報告し、採用を決定してから配布する。
導入先では `agokit package show` で内容を確認してから更新する。
既存の組織は本体更新だけで定義ファイルが自動更新されないことに注意する。
