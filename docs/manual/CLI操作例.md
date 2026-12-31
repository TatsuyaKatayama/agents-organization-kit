# agokit CLI 操作例集

[README](../../README.md) で開発版を導入してから、目的の節を参照してください。各例は独立しています。案件名や番号は実際の値に合わせてください。

- [初期構築と日常運用](#開発版で組織を起動終了する)
- [秘書と案件を管理する](#秘書に業務を依頼する)
- [ACP で依頼する](#acp-で担当者に依頼する)
- [ワークフローを組む](#チームと入れ子のワークフロー)
- [チームを配布する](#チームの配布更新)

強制中断・再開と標準手順の検索・模擬確認は [ワークフロー構築ガイド](ワークフロー構築.md) を参照してください。

## 開発版で組織を起動・終了する

試用版を取得した管理 PC で Python 3.11 以上の仮想環境を有効にし、リポジトリ直下で `python -m pip install -e .` を実行します。以下は PowerShell の例です。受付管理は組織ごとに選べます。従来の `agokit init` だけで作った組織は単発運用を続けられます。

### 初期構築

まず秘書と確認担当を用意します。新規の組織名と既存のディレクトリ名が重複しないことを確認してください。

```powershell
agokit setup ..\MyOrg
Set-Location ..\MyOrg
agokit agent add checker --instructions "計算条件を確認し、根拠を報告する"
```

WSL 上で導入・認証済みの Kiro Agent Server（KAS）を使う場合は、組織直下に `setup.yaml` を作ります。配布名と実行ファイルは実際の環境に合わせます。秘書一人で始める場合は担当者追加と YAML、配置試験を省略できます。

```yaml
kas:
  checker-kiro:
    agent: checker
    delivery: true
    distribution: Ubuntu
    executable: /home/example/.local/bin/kiro-cli
teams:
  analysis:
    roles:
      reviewer: checker
```

同一 LAN の別 PC では `distribution` の代わりに `host: compute` を書き、管理 PC に `hosts/compute.yaml` を用意します。[配置条件と SSH の設定](../archive/共通ツール・スキル・ワークフロー設計.md#placement)に従い、登録した接続先と実効設定を照合します。接続先は POSIX 環境を想定し、`sha256sum` と書込み可能な専用作業ルートが必要です。LAN の試験では作業ルートに一意な試験用ディレクトリを作成し、検査後も残します。

```powershell
$plan = agokit --json setup | ConvertFrom-Json
$plan | ConvertTo-Json -Depth 6
$plan.next_actions
```

配置ごとに `next_actions` を上から確認します。配布が必要な場合は `deployment distribute` で一覧を確認し、承認範囲で同じコマンドに `--apply` を付けて配布します。配布後は `agokit --json setup` を再取得します。候補が変われば一覧確認からやり直します。同じ候補で `next_actions` に接続試験が現れたら `agokit deployment test checker-kiro --candidate $plan.candidate --connect` を実行します。試験後も候補を再取得します。最後の `setup --apply` は構成承認まで実行しません。

`--connect` は実際に ACP セッションを開き、プロンプトを送らずに閉じます。応答まで確かめる場合だけ `--connect` を `--prompt --test-id check-001` に置き換えます。モデルの利用料が発生する場合があります。同じ試験 ID の再指定では再送しません。

差分と試験結果を確認し、管理 PC の所有者としてその候補の適用を承認する場合に実行します。

```powershell
agokit setup --apply $plan.candidate
```

試験が未実施・不合格の配置は `unavailable` に残ります。試験結果は合格から24時間有効です。組織直下の定義は編集用です。実行中の構成は `.agokit/versions/` に保存され、次の適用まで変わりません。

### 差分更新

初回も変更時も、組織の定義を編集して承認を得たら、組織内で次を実行します。

~~~powershell
agokit --json update
~~~

ローカルの変更一式を承認して更新する操作です。事前に差分だけ確認する場合は agokit --json setup を使います。差分なしは unchanged、成功時は updated と配布先 distributed、接続確認先 tested を返します。接続確認は --connect のみで、モデルには依頼しません。初回適用時は initial が true となり、受付は閉じたままです。業務開始には agokit start を実行します。

稼働中に deployments/*.yaml などの変更で停止が必要な場合、update が受付停止、候補の再取得、更新、受付再開まで行います。再開時は restarted が true になり、generation に新しい受付世代が入ります。適用前に更新が失敗した場合は旧構成で受付を再開します。停止中の組織は起動しません。

実行中・実行待ち・時間待ちの依頼や有効な定期実行がある場合、受付を強制停止しません。承認待ちは記録を維持します。旧版のWFは自動再開しません。

以下は個別に操作するときの手順です。

- WF・スキル・既存担当の指示文だけの変更は agokit --json setup で候補を取得し、next_actions にある操作だけを実行します。変更のない配置は reuse_delivery、引き継げる接続試験は reuse_test で確認できます。スキル本文を変更した場合も配布完了までは適用できません。
- 旧版の常駐プロセスやその他の構成変更では、受付停止後に候補を再取得します。対応版の常駐プロセスなら、実行中・受付済み・待ち時間中の依頼や有効な定期実行がなければ、受付を開いたまま承認済み候補を適用できます。保留・結果不明の旧WFを自動再開しません。
- 適用時は配布先の内容と実行ファイルを再照合します。試験の有効期限は引き継いでも延びません。実行環境が変わった場合は deployment test で再試験します。

### 日常運用

```powershell
$run = agokit --json start | ConvertFrom-Json
agokit status
agokit project create demo  # 案件の作成は初回のみ
agokit ask checker-kiro "計算条件を確認してください" --project demo
agokit stop --generation $run.generation --wait 10
```

管理構成の `start` は受付を開き、委託・定期実行を担当するローカルプロセスを起動します。[常駐実行の操作例](業務運用.md#依頼例)を参照してください。秘書アプリは利用者が開き、KAS は依頼時に起動します。`stop` は受付を閉じ、承認待ちや未確認の計算枠を残します。`closing`（終了コード 2）の場合は処理の完了後に同じ世代で再確認してください。翌日は同じ組織で `agokit start` から再開します。

### 本体の再起動

~~~powershell
agokit restart
agokit --json status
~~~

適用中の構成を維持して受付世代を進め、常駐プロセスを入れ替えます。未適用の定義は読み込みません。承認待ち・保留は残し、実行中・実行待ち・時間待ちや未照合の処理があれば通常の再起動を見送ります。停止中は agokit start を使います。

明示的に中断する場合は agokit restart --force を使います。--generation に現在の受付世代を指定すると別世代への誤操作を防げます。旧本体が指示を受けて自身と管理下のPython WFを終了し、結果未確定の実行を unknown にします。外部計算や別プロセスの単発操作は停止しません。再送前に実行先を照合してください。キュー・時間待ち・定期実行は引き継ぎます。旧版や本体の制御ループが応答しない場合は強制終了できないことがあります。


異常終了で結果が不明な呼出しは `agokit --json status` の `pending` で確認します。元の処理が終了した根拠を得てから `agokit reconcile <呼出しID> --outcome failed --evidence "確認根拠"` で記録します。成功を確認したときは `succeeded` を使います。配置試験の照合には `--test` を付けて試験 ID を指定します。照合した試験を合格に切り替えることはできません。詳細は[運用設計](../archive/共通ツール・スキル・ワークフロー設計.md#operations)を参照してください。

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

ソースから導入する場合はリポジトリ直下で `agokit init user`、続いて `cd user` を実行できます。`/user/` は本体Gitの対象外です。本体ディレクトリを削除すると組織も失われるので、事前にバックアップしてください。パッケージから導入する場合や本体と別に保存したい場合は `agokit init MyOrganization` のように任意のパスを指定します。引数を省略すると現在のディレクトリを使います。強制終了で `.init-*` などが残った場合は、内容を確認して保全し、空の別ディレクトリでやり直してください。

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

### 試行・待機・差分の確認

旧台帳は最初の書込み時に自動移行します。従来のジョブと履歴を試行1に割り当て、
当時の版を復元できない場合は未確認として残します。移行後は旧版の CLI と併用しないでください。

```console
agokit --json status --snapshot
agokit --json status --since <前回のcursor>
agokit --json job snapshot 1 --attempt 1
```

状態と差分の照会は読取り専用です。`has_more` が真なら、返された `cursor` で続きを取得します。
閲覧範囲が変わった場合や90日を超える未取得の履歴がある場合は、`resync_required` が真になります。
表示を破棄して `--snapshot` で再取得してください。履歴自体は残ります。

以下は作成直後の手動ジョブ1で、質問への回答待ちを記録する例です。実際の
`current_attempt`、`revision` と試行の `request_id` は `job show` で確認します。

```console
agokit job control 1 wait --attempt 1 --revision 1 --command-id ask1 --reason user_input --target question1 --checkpoint review
agokit job control 1 resolve --attempt 1 --revision 2 --command-id answer1 --reason user_input --target question1 --request-id job-1-1 --outcome met
```

同じ操作を再通知するときだけ同じ `--command-id` を使います。必須条件がすべて満たされると
`pending` に戻ります。従来の一覧では承認だけを待つ状態を `approval` と表示します。
`suspend` と `resume` は同じ試行、`retry` は新しい試行です。再試行後は新しいセッションを
`job attach` で関連付けます。これらの操作は台帳上の管理で、外部計算の停止や再実行は行いません。
停止を確認できた場合だけ `--stopped` を指定します。

## ACP で担当者に依頼する

### ローカルで試す

本体のルートで仮想環境を有効にし、以下を実行します。Windows では
`$env:Path = "$PWD\.venv\Scripts;$env:Path"` でも同じ手順を試せます。
デモ担当者は別プロセスで動き、受け取った指示をそのまま返します。LLM や外部サービスは使用しません。

```console
agokit init ../DemoOrg
python examples/add_echo.py ../DemoOrg
cd ../DemoOrg
agokit project create demo
agokit deployment show checker-local
agokit ask checker-local "計算条件を確認してください" --project demo
agokit session list
agokit job show 1
```

出力には、作業場所 `demo`、担当者の指示、共有スキル `review` と依頼文が含まれます。
秘書専用の `agokit-management` は含まれません。デモ設定は実行した Python とサンプルの
絶対パスを参照します。本体を移動した場合は `runtimes/echo.yaml` を修正してください。

### 実際の担当者の配置

担当者の定義、配置、接続先を別々に変更できます。上記のデモでは以下を作成します。

| ファイル | 内容 |
|---|---|
| `agents/checker.md` | 担当者の指示と `skills: [review]` |
| `skills/review/SKILL.md` | 共有手順。依存先があればフロントマターの `requires: [base]` などで指定 |
| `deployments/checker-local.yaml` | `agent: checker`、`host: local`、`runtime: echo` |
| `runtimes/echo.yaml` | 接続方式と実行ファイル、引数 |

実際の ACP 対応プログラムを使う場合は、例えば `runtimes/local-agent.yaml` を次の形式で作成し、
配置の `runtime` を `local-agent` に変更します。コマンドは導入済みのアダプターに合わせてください。

```yaml
protocol: acp
transport: stdio
command: ['/absolute/path/to/acp-agent', '--stdio']
```

- `local` は CLI を実行している OS です。Windows と WSL ではそれぞれのパスを使います。
  `deployment show` は起動せずにコマンド、抽出対象、構成のハッシュを表示します。
- **試用版は該当セッションの通常の一回許可が一意なら自動許可します。曖昧な継続質問は中止します。** 子プロセスはOSの実行ユーザー権限で動きます。隔離した環境で信頼するプログラム・組織定義だけを使用し、コマンドや引数に認証情報を書かないでください。
- `delivery: true` で対応するCodex・Kiroのコマンドを指定すると、[配布済みの定義](エージェント配置.md#ハーネスに定義を読ませる)を利用し、担当の指示とスキル本文を毎回の依頼から省きます。
- その他の構成では担当者の指示と共有スキルの本文を初回プロンプトに含めます。依存するスキルに循環や欠落があれば起動前に停止します。
- 一度の `ask` で新しいセッションとジョブを作成し、応答後に接続を閉じます。
  `--parent` で同じ案件の親ジョブを指定できます。`--timeout` は秒単位で既定値は600です。
- 依頼と回答は[会話履歴](会話履歴.md)から取得できます。保護対象は本文を除きます。ジョブの活動履歴には通知種別と終了理由を記録します。
  `end_turn` は `approval`（承認待ち）です。タイムアウトは `unknown` とし、再実行前に結果を確認します。
  `session list` の内部 ID でセッションを識別します。外部 ID は別プロセス間で重複する場合があります。

デモの応答を秘書が確認して完了にする例です。実際の ID は台帳で確認してください。

```console
agokit session open demo
agokit job attach 1 --session 2
agokit job update 1 completed --session 2 --note "応答と共有スキルを確認済み"
agokit session close 2
```

### Windows の秘書から WSL の Kiro Agent Server に依頼する

上記の `DemoOrg` で、配布を使わず単発接続を試します。継続運用で配布済み定義を使う場合は[初期構築](#初期構築)を参照してください。
Windows 側で agokit を実行し、WSL 側では認証済みの [Kiro CLI の ACP](https://kiro.dev/docs/cli/acp/)
を通じて Kiro Agent Server（V3）を起動します。Kiro Crew のインストールは不要です。
PowerShell で配布名を確認し、`$distro` を実際の登録名に置き換えてください。

```powershell
wsl.exe --list --verbose
$distro = 'Ubuntu'
$kiro = (wsl.exe --distribution $distro --exec bash -lc 'command -v kiro-cli').Trim()
agokit runtime add kiro --command wsl.exe --distribution $distro --exec $kiro acp --agent-engine v3 --auth-method cli
agokit deployment add checker-kiro --agent checker --runtime kiro
agokit deployment check checker-kiro --probe
```

この形式では `--exec` の直後に Linux の実行ファイルの絶対パスを指定します。
`--probe` はそのファイルの存在と実行権限を確認します。認証やモデルの応答は次の実通信で確認します。
実行・再開時にWSLが停止していても、案件パスの変換で自動起動します。手動の起動は不要です。配置が検査失敗や期限切れの場合は、`agokit deployment standby <配置ID>` で再確認してください。失敗した依頼は自動再送されません。

同じ組織・同じWSLへの依頼では接続準備だけが順番待ちになります。回答は並列です。`agokit --json session history --project demo` で `not_sent` の `usage.connection_failure` を確認できます。`transfer` は配布先の照合、`executable_hash:TimeoutExpired:15s` は実行ファイル照合の15秒タイムアウトです。

依頼には担当者の指示と共有スキルが含まれ、利用料が発生する場合があります。

```powershell
$first = agokit --json ask checker-kiro '番号は371です。番号だけ返してください。' --project demo | ConvertFrom-Json
$first.response
agokit session resume $first.session '前回の番号に8を加え、結果だけ返してください。'
```

再開後の期待値は 379 です。Kiro CLI 2.34.0 の V3 では `session/load` で復元できました。
利用量の通知がない場合、トークン数や費用は未報告として扱います。
チームで使う場合は、役割に `reviewer=checker-kiro` のように配置を割り当てます。
既存セッションは元の配置に紐づくため、接続先を変更するときは新しい依頼から始めます。

## WF間の引き継ぎ

`workflow run` は毎回新規。継続する場合は `--inherit 前回のWFジョブID` または `--source 役割=セッションID` を追加します。[定期実行と担当別の指定](ワークフロー構築.md#担当別に会話を続ける)を参照してください。
`agokit --json usage --session 81` の `turns` でコンテキスト残量 `context_remaining` と利用量を確認します。キャッシュの読み書きもハーネスが通知した範囲のみ記録し、未取得をゼロとみなしません。

## セッションの再開と利用量

```console
agokit session list --project demo
agokit session resume 1 "先ほどの判定の根拠を説明してください"
agokit --json usage --session 1
agokit usage --project demo --agent checker
```

終了済み ACP セッションの最新の内部 ID を使います。プロセスを起動し直し、接続先が対応する
`session/resume` または `session/load` を利用します。案件、作業ディレクトリ、配置と
構成のハッシュを確認します。各ターンは別ジョブ・別の内部セッションとして記録し、
外部 ID は維持します。再開は前のジョブの完了判定を変更しません。

復元非対応のデモ、旧版の履歴、構成変更後は
`agokit session resume 1 "次の依頼" --handoff "確認済みの条件"` で明示的に新規セッションへ
引き継げます。共有するのは新しい構成の指示と要約、今回の依頼です。秘書アプリ自身の会話は対象外です。

利用量は接続先の報告に基づきます。`tokens` は報告されたターン別値の合計、`context` は各ターンの
直近のコンテキスト使用量と上限です。`session_costs` は各系列で最後に報告された累計費用を
通貨ごとに加算します。未報告は JSON の null で、合計には含みません。
`turns_with_tokens` と `sessions_with_cost` で報告件数も確認してください。
試験の比較でも構成ごとの集計を表示します。利用料金の見積もりや請求確定は行いません。

## ツール・実行環境・配置

配置の任意項目 `environment: local-tools` は `environments/local-tools.yaml` を指します。
その `tools: [python-version]` には利用できるツールの ID を列挙します。任意の
`platforms: [windows, linux]` で対象 OS を絞れます。例の組織で以下を試せます。

```console
agokit environment list
agokit tool list
agokit deployment check checker-local
agokit environment check local-tools --probe
agokit tool run checker-local python-version --project demo
```

`tools/<ID>.yaml` の `command` はランタイムと同形式の固定コマンドです。確認用の
`probe` と、その出力に必要な文字列 `expect` も指定できます。通常の配置確認と ACP 起動前は
OS と実行ファイルを検査します。`--probe` とツール実行時は確認コマンドを組織ルートで実行します。
業務コマンドは案件フォルダーで実行し、終了結果をジョブとして記録します。標準出力と標準エラーは
先頭64 KiB まで返します。ワークフローでは配置済みの役割から `ctx.tool("python-version")`
で呼び出せます。この許可リストの適用先は agokit 経由のツール実行です。外部製品のツール制限は
各実行基盤でも設定してください。信頼済みの定義だけを使用します。

## 秘書から組織を作る

初期化時に秘書、組織設計担当、組織レビュワーの定義を展開します。起動には個別の配置が必要です。[設立前の業務分析・組織設計・独立審査の手順](組織設計.md#秘書が使う手順)を参照してください。

`agokit guide` は基本手順と索引を表示します。組織設計なら `agokit guide design`、手順作成なら `agokit guide workflow` を参照してください。[項目一覧と既存組織への適用](../reference/スキル一覧.md#秘書が必要な手順だけ読む)
既存のファイルは上書きしません。以下は新しい組織の例です。

```console
agokit skill add review --instructions "提出物を根拠と照らして判定する"
agokit agent add checker --skill review --instructions "独立した検証担当"
agokit runtime add local --command codex-acp
agokit deployment add checker-local --agent checker --runtime local
agokit team add analysis --member reviewer=checker-local --proposer secretary --proposer reviewer
agokit workflow create inspect --team analysis --step reviewer
agokit workflow mock inspect --team analysis --draft
```

`--command` の後ろは実行ファイルと引数です。実際の導入先に合わせてください。
`--member` と `--step` は複数指定できます。ステップには役割名または既存手順名
（例 `--step "@inspect"`）を使います。生成した Python は前工程の回答を次の工程へ渡し、
子ジョブの決裁を人または秘書に残します。構文検査では実行時の挙動や安全性は判定できません。

分岐や反復を含む手順は [YAMLから生成・公開](YAMLワークフロー運用.md)できます。公開したPythonも既存の `agokit workflow run` で実行します。[定義例](../examples/workflow-generated.yaml)を参照してください。

## チームと入れ子のワークフロー

上のデモを作成した組織で、以下を試せます。以前のバージョンで作成したデモには新しい定義が
含まれないため、別の空ディレクトリで作成してください。

```console
agokit team show demo
agokit workflow list
agokit workflow run request "条件確認" --team demo --project demo --by reviewer
agokit job list --project demo
```

`request → review → ACP担当者` の三階層でジョブを作ります。`teams/demo.yaml` の
`members` は役割と配置の対応、`proposers` は起案可能な役割、`approver` は決裁者です。
現場の reviewer が起案した場合、秘書が出力を確認し、末端から順に以下のように採否を記録します。
`approval` でも未終了の子がある親は決裁できません。`agokit job show 2` の `decision_guidance` で、`blockers` のID・状態・理由と、`next_jobs` の決裁候補を確認します。`waiting_children` は子待ち、`blocked` は要照合、`candidate` は順序上の候補です。担当の権限と提出物を確認し、決裁後は親を再照会してください。
番号は例です。却下は `reject` を指定します。子の判定は親の判定と別に記録します。

```console
agokit workflow decide 4 accept --by secretary --reason "依頼との一致を確認"
agokit workflow decide 3 accept --by secretary --reason "照合結果を確認"
agokit workflow decide 2 accept --by secretary --reason "案件への採用を決定"
```

秘書が起案すると、このデモは文字列照合を行い子を自動判定します。最上位は承認待ちです。
役割の指定は単一ユーザーの組織実験用であり、本人認証は行いません。

`workflows/<名前>.py` に `async def run(ctx, task)` を定義し、文字列を返します。
子手順を呼ぶ組織Pythonは、[依存定義](ワークフロー構築.md)を
`workflows/<親名>.dependencies.yaml` に用意し、親と合わせて試験・承認してください。

`await ctx.consult(役割, 質問)` で依頼、`await ctx.run(名前, 依頼文)` で子手順を起動し、
`ctx.review(子ID, 真偽値, 理由)` で決裁、`ctx.note(内容, artifact=参照先)` で経過を記録します。
出力先は `ctx.workspace` です。循環と12階層を超える呼び出しは拒否します。
`await ctx.run("verify_case", task, role="verification")` では指定した担当者のセッションで
Python 手順を実行します。LLM への問い合わせには `ctx.consult` を使います。
同じWF内の会話は担当別に自動で続きます。継続元を明示する場合は、最新の内部セッション ID を
`await ctx.consult("reviewer", question, source=previous["session"])` として渡します。
相談権限、案件、配置、構成の版を再確認し、復元できない場合は停止します。
[Codex と KAS の往復テスト](../../tests/integration/dialogue/README.md)では、
秘書が各担当者のセッションを分けたまま、相手の応答を次の依頼に渡します。
**Python ファイルはローカルの権限で実行されます。** 信頼できるコードだけを実行してください。

`ctx.execution` は呼び出しごとの読み取り専用の [ExecutionContext](../../src/agokit/execution.py) です。
起案時は起案役の担当者が依頼者と実行者を兼ね、子手順の `requester_id` は親の実行者になります。
`config_version` は組織名・秘書・チーム定義から算出し、親子で共有します。
手順のファイルと担当者の配置はそれぞれ `version_refs` と `deployment_ref` で追跡します。
現行の Python 手順はジョブごとに1試行で、全体の実行期限はありません。
ワークフローのジョブ名は手順名のみです。ACP 依頼のジョブ名には引き続き依頼文が入ります。

Windows と WSL で案件を共有する場合は同じ組織を各 OS のパスで開き、同時書き込みを避けます。
実行コマンドはリストの代わりに `command: {windows: [...], linux: [...]}` と指定できます。
それぞれの OS の CLI が現在のルートからワークスペースを解決します。

## チームの調整方法と決裁

`teams/demo.yaml` に任意で以下を追記できます。

```yaml
coordination:
  consult: {secretary: [reviewer]}
  delegate: {secretary: [reviewer]}
  procedures: {secretary: [request, review], reviewer: [review]}
  skills: {reviewer: [review]}
  artifacts: [report.md]
  decision:
    rule: unanimous
    voters: [secretary, reviewer]
```

- 相互調整は `consult` で相談可能な相手を、直接監督は `delegate` で作業を委任できる相手を指定します。
  `procedures` は役割別の手順です。この3項目は省略した項目に限り従来通り制限しません。
  指定すると列挙した組み合わせのみ許可します。
- `skills` は共有スキルへの参照を検査します。技能の習熟度には別途テストが必要です。
  `artifacts` は最上位の承認時に案件内で存在を確認するファイルです。内容は決裁者が確認します。
- 最上位は `majority`（全有権者の過半数）、`unanimous`（全員一致）、または既定の
  `single`（approver による単独決裁）です。子ジョブは従来通り approver が判定します。
  `workflow decide` を役割ごとに実行します。同一担当者の重複投票はできません。
  投票規則は起案時に保存し、可決または可決不能になった時点で確定します。
  投票時には役割と担当者の対応を再確認します。単独決裁者の交代や委譲の撤回があれば、
  旧権限での決裁を止めます。新担当者への自動移管は行いません。
- 単独決裁で `decision: {rule: single, delegates: [reviewer]}` と設定すると、
  `agokit workflow delegate 1 --by secretary --to reviewer --reason "担当変更"`
  により対象ジョブの決裁を一度だけ移せます。委譲・投票の履歴は `job show` で確認します。
  委譲元は `agokit workflow revoke 1 --by secretary --reason "担当復帰"` で撤回できます。
  合議中に必須成果物が変わると、その内容に対して改めて投票します。
  更新前の台帳に残る投票途中の案件も、対象を確認して再投票してください。
- 結果不明のワークフローは投票・委譲を保留します。現在の責任者が実行先や出力を照合し、
  `agokit workflow reconcile 1 succeeded --by secretary --evidence "実行記録 run-42 と一致"`
  で承認待ちに戻せます。失敗が確定した場合は `failed` を指定します。確認できない間は
  `unknown` を維持します。未終了の子ジョブがあれば先に子の状態を確定します。

これらは単一ユーザーのワークフローで使う規則です。Python コードや直接の CLI 操作に対する
OS レベルの権限制御は行いません。品質試験は代理投票をせず、未決の合議は未合格として扱います。

## チームの配布・更新

組織内で `agokit package build demo ../demo-v1.zip` を実行します。対象はチーム、配置、
ランタイム定義、エージェント、依存先を含む共有 SKILL.md です。追加の資料、ワークフロー、
環境定義、テスト等は `packages/demo.yaml` の `include` に相対パスで列挙します。
実行バイナリとモデルは同梱しません。配布前にコマンドの絶対パスや設定値を確認してください。

```console
agokit package show ../demo-v1.zip
agokit package install ../demo-v1.zip
agokit package install ../demo-v2.zip --update
agokit package restore demo
```

導入先は別の初期化済み組織です。ZIP のファイル一覧、SHA-256、依存関係を検査します。
検査は提供者の身元を保証しません。導入時に内容を実行しません。
更新で管理対象から外れたファイルは、他パッケージとの共有やローカルの編集がなければ撤去します。
導入履歴と一つ前の構成は `.agokit/packages/` に保存します。更新中は他の書き込みを止めてください。

### 講習会チームの変換

本体のリポジトリで、講習会の配布元を指定します。出力先は空の別ディレクトリです。

```console
python examples/import_workshop.py ../kiro-crew-assets-ocae2026 ../WorkshopOrg
cd ../WorkshopOrg
agokit team show openfoam
agokit package build openfoam ../openfoam.zip
```

6名の指示と11件の共有スキルを取り込みます。元の Kiro Crew 固有の指示は残るため、
利用する実行基盤のコマンド、ツール権限、コンテナ、作業場所を実行前に調整してください。
`agokit environment check workshop --probe` で講習用 Docker イメージを確認できます。
Kiro の allowedTools は移行時の参考情報です。元の利用条件と出典は `licenses/openfoam/` に収録します。

## スキル変更時のテストと組織の比較

デモ組織では `agokit quality check review` が ACP での共有スキルの受け渡しを検査します。
講習会の変換先では次のように実行できます。試験用のコピーで変更を試してください。

```console
agokit quality impact openfoam-common-ops
agokit quality check openfoam-common-ops
agokit quality show 1
agokit quality run openfoam
agokit quality compare 1 2
```

- `impact` は共有スキルの直接・間接の参照と配置から、対象チーム、配布対象のワークフロー、
  試験定義の有無を示します。動的な Python 参照は解析しません。
- `check` は対象チームごとに試験を実行します。未実施、試験未定義の対象チーム、失敗が
  ある場合は終了コード 1 を返します。`run` はチームを直接指定します。
- `tests/<チーム>.yaml` で `variants` に比較名とワークフロー名、`cases` に各試験の
  入力文字列 `input` と期待文字列 `expected` を定義します。定義と関連する Python 手順は
  `packages/<チーム>.yaml` の `include` に登録します。試験は秘書が起案し、期待値との完全一致で
  採否を記録します。試験コードにも通常の業務と同じ実行権限があるため、信頼できる手順だけを使います。
- 各試行で新規の `qa-*` 案件を作ります。`--repeat 3` で3回ずつ試せます。構成の版、所要秒数、
  合格数、ジョブ数、ACP 依頼数、却下数を記録し、同じ入力と期待値の試験同士で比較します。
  試行回数が違うときは、集計時間を比較する前に試行数を確認してください。

講習会の例では、流入速度を10に固定した合成データを使います。単独の判定と、
計算担当がファイルを書き検証担当が読み直す分業方式について、正常・規定違反・報告不一致を試します。
この試験はファイルの受け渡しとスキルの必須記述を検査します。OpenFOAM の数値計算や
LLM の判断精度を評価するものではありません。

## 保存と共有

定義の正本は組織の `organization.yaml`、`agents/`、`skills/` にあります。
履歴は `.agokit/management.db`、案件のファイルは `workspaces/<案件ID>/` に保存します。
後者二つは組織側の `.gitignore` で除外されるため、必要に応じて別途バックアップしてください。
台帳は平文です。トークンなどの秘密情報を履歴に含めないでください。
