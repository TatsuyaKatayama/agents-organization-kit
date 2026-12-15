# agokit 開発組織 A案の配置記録

2026-12-16 に [設計案](../../docs/開発組織案.yaml) と [役割別の指示とスキル](roles.yaml) を元に6担当を配置した。[詳細設計](../../docs/agokit開発組織の詳細設計.md) を参照。

| 配置ID | 役割 | 接続試験時の設定 | 報告先 |
|---|---|---|---|
| codex-win | coordinator | Windows Codex ACP 既定（確認時 gpt-6.3-astra） | オーナー |
| kas-architect | architect | gpt-5.6-sol | coordinator |
| kas-lead | lead、acceptance | claude-sonnet-5.5 | coordinator |
| kas-implementer | implementer | qwen3-coder-next | lead |
| kas-tester | tester | claude-haiku-5.5 | lead |
| kas-reviewer | reviewer | minimax-m2.5 | coordinator |

## 保存先と確認手順

製品リポジトリと同階層の agokit-development が運用する組織のルート。候補定義は agents、skills、tools、runtimes、deployments、teams にある。配布・適用済みの版と管理台帳は .agokit に保存する。roles.yaml はこの配置の元データであり、Git上の変更だけでは稼働構成は変わらない。更新時は差分確認と再配布、試験、再適用が必要。

組織のルートから PowerShell で次を実行する。上の3操作は状態の照会のみ。最後の操作は対象先に接続する。

```powershell
$agokit = '..\agents-organization-kit\.venv\Scripts\agokit.exe'
& $agokit --json status
& $agokit --json team show development
& $agokit --json budget show --deployment kas-architect
& $agokit --json deployment standby kas-architect
```

## 検証結果と運用条件

- 組織 agokit-development、案件 agokit、分析 dev-cycle v1。A/B両案で9項目と予算を検査し、Aの版1を採用。14作業に24件の担当・決裁割当、指揮線5本を確認。全作業で決裁役の一致を検査した。成果物のない独立検証要求が保留されることも確認した。
- 6配置で配布物、モデル設定の読み戻し、接続試験が成功。適用した配置世代は全て1。Windowsはローカル、KASはWSL直接起動。待機確認は24時間有効。WSLからリポジトリへの読み書きと、試験担当の仮想環境でモデル選択と配布の5テストを確認した。
- 初期状態は受付停止。開始前に各配置の有効期限と予算を確認する。予算設定は2026年12月分で、2027年1月1日日本時間に更新が必要。契約の実残高と台帳内の実績を区別する。
- 初期配置では開発案件を送信していない。採用済み案件ではタスクと権限判定を伴う ProjectRoute が必要。単発の ask、無条件の自動起動、常駐プロセスを前提にしない。独立評価には別担当の成果物を登録し、そのIDを渡す。
- レビュー担当にはツール定義を配らず、新規セッションに資料を渡す。KASの5担当は同一WSL利用者のもとで動く。役割上の禁止事項はOSのアクセス制御とは別である。
