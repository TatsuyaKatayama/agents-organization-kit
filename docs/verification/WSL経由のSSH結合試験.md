# WSLをSSH先にした結合試験

2026-12-18、製品版 fce068b。対象 ubuntu_of_kiro1、Ubuntu 24.04 arm64。実LAN試験とは別の記録。

| 経路 | 確認内容 | 結果 |
|---|---|---|
| Windows OpenSSH → WSLの一時sshd | 公開鍵とホスト鍵を照合し、localhostからOSとKASの版を取得 | 成功。Windows版agokitの結合試験は含まない |
| WSL内の隔離agokit → 同じWSL内のOpenSSHサーバー | LANプロファイルの範囲内にあるループバックのプライベートアドレスを使用。診断、定義と依存スキルの配布、実行ファイルのハッシュ、KAS 3.12.1のACP v3接続、試験依頼とAGOKIT_OK、適用、再接続 | prompt passed、standby ready |
| 同上、codex-acp 2.15.0・codex-cli 0.177.4 | 空の専用CODEX_HOMEでACP initialize後にsession/new | Authentication required。未認証で停止。応答・適用・待機は未確認 |
| 隔離ネットワーク内のSFTPGo 2.8.0 | OpenSSH sftpで提出、試験側で読者領域へコピー、取得とSHA-256照合、同名再提出・読者の提出・提出者の取得を拒否、再度正常通信 | 成功。役割別の2プロセスを使用。本番ACL、別マシン、連続したExchangeとの結合は未確認 |

## 再現条件

試験専用の空のルートを用意する。接続先は管理下の鍵で照合し、SSH alias、実行時の鍵・known_hostsを一致させる。今回は一時的なssh・sftpラッパーで専用鍵とknown_hostsを指定した。サーバーは非特権ユーザーで起動。通常のSSH設定や認証情報を複製しない。

- [SSH試験](../../tests/live/ssh_bootstrap.py) はリポジトリとsrcをPYTHONPATHに入れ、python tests/live/ssh_bootstrap.py 設定.json で実行する。信頼済みJSONに profile（hostsの6項目）、command（絶対パスから始まるACP引数列）、sharing_test（共有試験の引数列）を指定する。prompt は既定false。true は課金可能な実通信を行い、事前に通常配布するため、新規未導入時の仮配置試験とは分ける。KASはpromptなしでも先行して成功した。対象機に試験ファイルが残るため使い捨ての領域を指定する。
- [SFTP試験](../../tests/live/sftp_roles.py) は隔離したネットワークで、共通の試験ルートに submit/sample と read を作る。writer を42320番でlistとupload、reader を42321番でlistとdownloadに制限し、python tests/live/sftp_roles.py 試験ルート を実行する。破棄可能なテストデータのみを扱う。
- agokitの本体通信はCが起動したsshプロセスの標準入出力でACPを双方向に運ぶ。SFTPは別の接続。今回の試験は同じWSL内に管理側と対象側を置いたため、別マシンから管理機への到達性を証明しない。

## 常駐基盤の外部監視（2026-12-19）

8b46920 の monitor.remote と observe を WSL 内の一時 OpenSSH で確認。専用鍵を照合し、試験用シェル処理を nohup で1回起動。接続解放後に50%を3回、完了を1回観測。起動記録1件、成果のSHA-256と再取得した内容が一致。状態ファイル未作成でPID生存の経路も確認した。監視でのLLM呼出しは0回。試験用の投入・取得は外部ハーネスで実施。常駐プロセス全体を別マシンへ接続した試験は含まない。
