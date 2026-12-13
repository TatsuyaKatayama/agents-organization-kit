# リリースノート

## v0.1.0（2026-12-13）

Agents Organization Kit（agokit）の初回リリースです。
秘書一人の組織から始めて、複数の担当者に仕事を依頼し、案件ごとに進捗と決裁の経緯を追えます。
Windows と Linux（WSL を含む）で利用できる Python 3.11 以上向けの CLI です。ライセンスは MIT です。

### 使い始める

仮想環境を有効にして、GitHub Releases からダウンロードした wheel のあるディレクトリで実行します。

```console
python -m pip install agents_organization_kit-0.1.0-py3-none-any.whl
agokit --version
agokit init MyOrganization
cd MyOrganization
agokit status
```

作成した組織を Codex などで開き、「`agents/secretary.md` を読んで、私の指示に従って」と依頼します。
既存の組織では再初期化せず、`agokit guide` で管理手順を確認してください。

### 主な機能

- **組織の作成**　担当者ごとに Markdown で役割を定め、共有スキル、ツール実行環境、接続先を組み合わせて配置できます。
- **案件と履歴**　案件別のワークスペースを作り、セッション、親子ジョブ、活動通知、成果物への参照を SQLite に記録します。
- **ACP 連携**　標準入出力で担当者に依頼し、対応先では会話を再開できます。Windows から WSL の Kiro Agent Server V3 を使う場合は、案件パスを Linux 形式に変換します。
- **チーム運用**　Python の手順を入れ子にし、現場からの起案、担当者間の相談、委任、単独決裁・多数決・全員一致を組み合わせられます。
- **配布と検証**　チームと依存資産を ZIP で配布し、更新・復元できます。共有スキルの変更が影響するチームを調べ、同じ課題で構成ごとの試験結果を比較できます。

### 検証範囲

- 自動テストではローカルの ACP モックを使い、9通りのチームによるカード選抜、Codex 役と KAS 役の対話、履歴の分離、異常時の停止などを検証します。実 LLM や API キーは不要です。
- 実 LLM を使った確認は別途実施しています。[Codex ACP の手動試験記録](https://github.com/TatsuyaKatayama/agents-organization-kit/blob/v0.1.0/tests/live/results.md)には7項目の結果があります。KAS V3 では新規依頼と履歴復元を確認しました。両製品間の往復試験はモックで実施しました。
- 講習会のチームを変換した一時組織で、計算担当と検証担当にそれぞれツールを設定し、Windows から WSL 上の OpenFOAM 2606 で `pitzDaily` を実行しました。`checkMesh` は合格し、`simpleFoam` は282反復で収束しました。12,225セルの速度と圧力が有限値であること、結果の受け渡し、親子5ジョブの完了を確認しました。物理モデルの精度は評価対象外です。

### 利用上の注意

- 外部のモデル、ACP アダプター、業務ツールは別途用意します。利用量は接続先が報告した分だけ集計します。
- 単一ユーザー向けです。チームの役割は本人認証を行いません。信頼できる Python ワークフローとツール定義だけを実行してください。
- 依頼文はジョブ名として平文で保存されます。秘密情報を含めず、同じ台帳への Windows と WSL からの同時書き込みは避けてください。

詳しい使い方は [v0.1.0 の README](https://github.com/TatsuyaKatayama/agents-organization-kit/blob/v0.1.0/README.md) を参照してください。
