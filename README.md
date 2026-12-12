# Agents Organization Kit（agokit）

秘書エージェント一人から始められる、ローカルの組織・案件管理 CLI です。
ユーザーと秘書が同じコマンドで、案件の作業場所、担当者のセッション、ジョブの進捗を確認できます。

現在は[基本設計](docs/設計書.md)の第1段階です。セッションとジョブは CLI を通じて記録します。
Codex の会話の自動取得、ACP によるエージェント起動、ワークフローの実行は今後の実装範囲です。

## Windows で始める

Python 3.11 以上と Git を使います。本体のリポジトリで、以下を PowerShell から実行します。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
$env:Path = "$PWD\.venv\Scripts;$env:Path"
agokit init ..\MyOrganization
Set-Location ..\MyOrganization
agokit status
```

PATH の変更はその PowerShell でのみ有効です。別のアプリで CLI が見つからない場合は、
本体側の `.venv\Scripts\agokit.exe` の絶対パスを指定してください。

## WSL で始める

WSL では Linux 用の仮想環境を別に用意します。Python 3.11 以上と venv が必要です。

```bash
python3 -m venv .venv-linux
source .venv-linux/bin/activate
python -m pip install -e .
agokit init ../MyOrganization
cd ../MyOrganization
agokit status
```

`init` の引数は新規または空のディレクトリです（`.git` のみ残っていても可）。
省略すると現在のディレクトリを使います。初期化済みの組織では再実行せず、`agokit status` で確認します。
同じ台帳に Windows と WSL の両方から同時に書き込む運用は未検証です。

## 秘書に業務を依頼する

作成した **MyOrganization** を Codex などで開き、以下のように依頼します。

> agents/secretary.md を読んで、私の指示に従ってください。
> cfd-01 という案件を作り、「計算条件の確認」をジョブとして登録してください。

秘書の指示は `agents/secretary.md`、CLI の操作手順は共有の
`skills/agokit-management/SKILL.md` にあります。業務別の指示やスキルは組織側で管理します。

### CLI で同じ操作を試す

新しい組織での例です。コマンドが返すセッション ID とジョブ ID を使ってください。

```console
agokit project create cfd-01
agokit session open cfd-01
agokit job create "計算条件の確認" --session 1
agokit job update 1 running --session 1
agokit job update 1 approval --session 1 --note "境界条件の変更について承認待ち"
agokit job list --project cfd-01
agokit --json job show 1
```

承認後、実際に確認を終えて `workspaces/cfd-01/report.md` を用意した場合の例です。

```console
agokit job update 1 completed --session 1 --artifact report.md
agokit session close 1
```

- 案件 ID は英小文字か数字で始まる64文字以内の英小文字・数字・`-`・`_` です。Windows の予約名は使えません。
- `session open` は既定で秘書を担当にします。別の担当者は `agents/<ID>.md` を定義し、`--agent <ID>` で指定します。
- 子ジョブは `job create` に `--parent <親ID>` を付けて作成します。子を終了してから親を終了します。
- 同一案件内の引き継ぎには `agokit job attach <ジョブID> --session <新セッションID>` を使います。
- `completed`、`failed`、`cancelled` は終了状態です。成果物は参照先を記録し、存在や品質の確認は担当者が行います。
- 詳細は `agokit --help` と各サブコマンドの `--help` で確認できます。機械処理には `agokit --json status` のように指定します。

## 保存と共有

定義の正本は組織の `organization.yaml`、`agents/`、`skills/` にあります。
履歴は `.agokit/management.db`、案件のファイルは `workspaces/<案件ID>/` に保存します。
後者二つは組織側の `.gitignore` で除外されるため、必要に応じて別途バックアップしてください。
台帳は平文です。トークンなどの秘密情報を履歴に含めないでください。

## 開発

本体のリポジトリで、インストールした仮想環境の Python を使いテストします。

```console
python -m unittest discover -s tests -v
```

開発ブランチは `develop` です。機能別に `feature/*` を切り、検証後に `develop` へ統合します。
リリース用の `main` は別に管理します。

[MIT License](LICENSE)
