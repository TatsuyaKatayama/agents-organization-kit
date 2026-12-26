# Codex のサブエージェント管理と agokit への示唆

調査日 2026-12-13。対象は [openai/codex の公開版 0.177.4](https://github.com/openai/codex/releases/tag/rust-v0.177.4) のローカル実装、同梱テスト、公式ドキュメント。特に MultiAgent V2 の経路を追った。以下の「確認」は公開資料の読解による。アプリ固有の内部動作や、ACP 接続先で同じ機能が利用できることまでは検証していない。

agokit の採用方針は [共通ツール・スキル・ワークフロー設計の第8章](共通ツール・スキル・ワークフロー設計.md) に記載する。

## 1. 子エージェントの管理単位

Codex のローカル実装では、同じルートに属する親子が共通の実行管理情報を参照する。個々のエージェントは自分のスレッドを持つ。次の三つは別々に確認できる。

| 観点 | 公開実装で確認したこと | agokit での対応 |
|---|---|---|
| 誰がいるか | ロードせずに識別情報と状態を参照でき、未ロードと未登録を区別する。[管理単位](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/core/src/agent/control.rs#L96-L129)・[状態照会](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/core/src/agent/control/inspection.rs) | 担当者、配置、セッション系列を台帳から参照する |
| どの実行環境が残っているか | V2 には、空きが必要なときに待機中の子の実行環境を解放する処理がある。[常駐管理](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/core/src/agent/control/residency.rs)・[テスト](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/core/src/agent/control/residency_tests.rs) | 現行の ACP 接続はターン単位で閉じる。常駐プールは導入しない |
| 誰が今処理中か | 子の実行中ターンを数え、使用権の解放時に減算する。ルートと V1 はこのカウンターの対象外。[実行制限](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/core/src/agent/control/execution.rs)・[上限と解放のテスト](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/core/src/agent/control/execution_tests.rs) | 実行中の ACP 呼び出しと外部処理に枠を割り当てる。待機中のジョブ数と分けて数える |

公式の [サブエージェント設定](https://developers.openai.com/codex/subagents/) では、セッション単位の上限を設定できる。上表はその公開設定と、内部で別々に管理される状態を区別している。

## 2. 起動から再開まで

| 局面 | Codex の仕組み | 設計への示唆 |
|---|---|---|
| 起動 | [起動処理](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/core/src/tools/handlers/multi_agents_v2/spawn.rs)で親の会話履歴の引き継ぎを選べる。[起動中の後始末](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/core/src/agent/control/spawn_guard.rs)では親子関係の書き込み途中で中止された場合も扱う | 依頼と親子関係を送信前に記録する。独立した意見収集では各人に同じ議題だけを渡す |
| 権限 | [子の設定処理](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/core/src/agent/child_config.rs#L202-L230)は親の有効な承認設定と実行環境の制限を維持する。履歴の引き継ぎとは別の処理 | 文脈を引き継いでも決裁権は渡らない。業務権限は担当者と案件で確認する |
| 連絡と再起動 | V2 の [メッセージ送信](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/core/src/tools/handlers/multi_agents_v2/send_message.rs)は通知をキューに入れる。[追加依頼](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/core/src/tools/handlers/multi_agents_v2/followup_task.rs)にはターン開始を要求する別の経路がある。V3 は送信時の起動条件が異なる | 活動通知の記録だけで親や秘書の LLM を毎回起動しない。判断が必要な節目で再開する |
| 待機 | [V2 の待機仕様](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/core/src/tools/handlers/multi_agents_spec.rs#L303-L311)では、新着通知、ユーザー入力、待ち時間の満了を区別する。[子の中断](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/core/src/tools/handlers/multi_agents_v2/interrupt_agent.rs)は別操作 | 親の待機終了と子の実行中止を分ける。再確認のために同じ仕事を再送しない |
| 結果の受け渡し | [完了処理](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/core/src/agent/control/completion.rs)が子の結果やエラーを通知する。[メールボックス](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/core/src/agent/control/mailbox.rs)は実行環境を解放している間の未読通知を扱う | 結果を先に記録し、受け取り状況を別に管理する。プロセスをまたぐ保存は agokit の台帳で担保する |
| 再開 | [親子関係の復元](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/core/src/agent/control/spawn.rs#L1110-L1169)と[祖先からのロード](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/core/src/agent/control/resume.rs)がある。[常駐管理のテスト](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/core/src/agent/control/residency_tests.rs#L144-L210)には中断後に復帰できない例もある | 親子関係と再開位置を台帳から復元する。バックエンドの会話復元ができない場合も考慮する |

## 3. サブエージェント以外の実行制御

- **承認**　[Auto-review](https://learn.chatgpt.com/docs/sandboxing/auto-review) は対象操作を別の審査役に回し、明示的な却下と審査の時間切れを区別する。[ツール実行処理](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/core/src/tools/orchestrator.rs)では、審査対象と実際に行使する権限の対応も扱う。業務の決裁権を秘書に委譲する規則は agokit が別に定義する。
- **タイムアウト**　[コマンド実行処理](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/core/src/exec.rs#L124-L174)では期限切れと中止要求を別の理由として返す。これは親の通知待ちの期限とも別に扱える。
- **並列実行**　[ツール実行処理](https://github.com/openai/codex/blob/rust-v0.177.4/codex-rs/core/src/tools/parallel.rs#L323-L350)は並列実行に対応する操作と排他が必要な操作でロックを使い分ける。子の同時実行数を制限するだけでは、同じ成果物への競合書き込みは防げない。
- **履歴と保留**　[App Server 仕様](https://developers.openai.com/codex/app-server/)では、スレッド履歴の照会、会話の再開、未処理の確認要求を区別する。`serverRequest/resolved` は回答時のほか、ターンの中断などで要求が破棄された際にも届く。通知だけで承認済みとは判断できない。これは Codex App Server の仕様であり、ACP に同じ通知があるという前提は置かない。

## 4. 参照範囲

公開実装の構成と挙動を設計の参考にした。ソースやテストコードの転載・組み込みは行っていない。将来コードを取り込んで配布する場合は、対象ファイルの由来、[LICENSE](https://github.com/openai/codex/blob/rust-v0.177.4/LICENSE)、[NOTICE](https://github.com/openai/codex/blob/rust-v0.177.4/NOTICE)、[Apache License 2.0 第4条](https://www.apache.org/licenses/LICENSE-2.0#redistribution) を確認する。
