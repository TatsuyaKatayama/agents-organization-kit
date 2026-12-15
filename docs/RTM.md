# agokit 要求トレーサビリティマトリクス（RTM）

2026-12-15。旧版の実装比較元は `develop` の `5a77bd7`。初版は [a0d8b4f](https://github.com/TatsuyaKatayama/agents-organization-kit/tree/a0d8b4f03c880e8ed09bb014d250881b713512c3)。実装判定とリリース時の機能保証を区別する。

**組織設計案の比較・採用に目標評価と消費予算を接続した。** [消費資源管理の詳細設計](消費資源管理の詳細設計.md)と[前回16件の詳細設計](rtm/実装差分の詳細設計.md)を参照。

[ACPモデル選択とマシン配布・待機の概要設計](ACPモデル選択とマシン配布・待機の概要設計.md) は MOD-01〜06 と RMT-04〜07・10〜15 に対応する。2026-12-16、[詳細設計](ACPモデル選択とマシン運用の詳細設計.md) と実装 `6f15ce4` を照合。

2026-12-16、[開発組織A案の配置記録](../operations/development/README.md)を追加。MINT-01〜09、ORG-03、MOD-01〜03、RMT-06・14の運用例。個別の配置結果と汎用機能の実装判定を区別し、集計は維持する。

## 追跡表

| 分冊・対象 | 行数 | 実装 | 部分 | 未実装 | 未検証 | 対象外 |
|---|---:|---:|---:|---:|---:|---:|
| [T 基本操作](rtm/基本操作.md) | 134 | 42 | 67 | 25 | 0 | 0 |
| [S 共通スキル](rtm/スキルと手順.md#共通スキル) | 37 | 0 | 2 | 35 | 0 | 0 |
| [W 標準ワークフロー](rtm/スキルと手順.md#標準ワークフロー) | 11 | 0 | 7 | 4 | 0 | 0 |
| [P 下位手順・運用手順](rtm/スキルと手順.md#下位手順運用手順) | 14 | 1 | 11 | 2 | 0 | 0 |
| [横断要件・受入条件・将来範囲](rtm/横断要件.md) | 137 | 54 | 72 | 6 | 2 | 3 |
| **合計** | **333** | **97** | **159** | **72** | **2** | **3** |

行数には同じ機能の部品、利用手順、受入条件を含む。合計から製品の完成率は算出しない。各行のIDでリポジトリ内を検索すると依存先と利用元を往復できる。

## 重点的に確認する差分

| 要求と追跡先 | 現在確認できること | 完了を判断するための条件 |
|---|---|---|
| [組織設計](rtm/横断要件.md#mint) ORG-03、MINT-01〜09、T007〜T011、S004、W001 | 同じ分析版で9項目の選択・理由・保留を比較。欠落、未割当、兼任違反、決裁者不在を検査し、採用履歴を保存 | S004の配布と、業務分析から案の比較・割当て・変更候補までを通すW001の標準手順を確認 |
| [消費資源](rtm/横断要件.md#bud) BUD-01〜20、T105・T106、S016 | 期間・契約・負担先別に予約、決裁、実績、組織案を照合。KASはターンの消費を計測 | 事後報告の上限保証、Codex自動取得、外部照合、CPU・GPU実測を別々に検証 |
| [ACP文字数](rtm/横断要件.md#acp) ACP-05〜07 | 最終送信、分割受信、期間合計を検査。受入超過で破棄・凍結 | 相談の参加者・ラウンドの横断制御、外部実行停止の確認 |
| [モデル](rtm/横断要件.md#mod) MOD-01〜06 | 候補を列挙し、配置ごとに指定し設定を照合 | KASとCodex ACPの対応可否を個別に確認。希望値・実効値・不明を区別し、変更時に影響する能力と予算を再評価 |
| [遠隔配置](rtm/横断要件.md#rmt) RMT-01〜15 | WindowsとWSL直接で定義配布・待機・受付開始終了。SSHは登録と設定検査まで | WSLをSSH先にする試験と実LAN試験の両方に独立した証跡を残す。実ファイルの受領・復旧も検証 |

**初版で検出した実装漏れ**　[第2章の設計案](共通ツール・スキル・ワークフロー設計.md#L117)と[第5章の比較工程](共通ツール・スキル・ワークフロー設計.md#L318)は[初期仕様](https://github.com/TatsuyaKatayama/agents-organization-kit/commit/7e1c8146956854cf546240f91733b19901f393e8)からの追跡対象。[詳細設計8.21](共通ツール・スキル・ワークフロー設計.md#L902)と[組織・目標の実装](https://github.com/TatsuyaKatayama/agents-organization-kit/commit/2c1c845977f70336ffbe69ecca3b9a9a52e478bb)では、部品の実装と複数案の比較を区別できていなかった。今回のT007〜T011とORG-03の実装後も、標準手順全体のW001は部分とする。

<a id="session"></a>

## 出典と対象範囲

- 「基」は[基本設計](設計書.md)の行番号。「共」は[共通ツール・スキル・ワークフロー設計](共通ツール・スキル・ワークフロー設計.md)の行番号。第3〜5章は将来分を含む候補。その他の章は要求・制約・受入例を機能単位にまとめた。調査資料、説明例の固有名詞、撤回済みの操作は追加の製品要件に数えない。
- 「会」は本セッションで得た要求・論点。発言の趣旨を以下に固定した。検討事項には採否を含めて未決定のものがある。個々のハーネスが対応する機能は実機確認まで前提としない。

| 出典 | セッションから抽出した内容 | 位置付け |
|---|---|---|
| 会1 | Mintzbergの9パラメータによる設計・比較が実装から落ちた経緯を追えるようにする | 既存仕様の再確認 |
| 会2 | LLMのトークン消費は組織設計のリソース管理に含め、コア層で制御する | 明示要求。単価・配分・予約方式は案 |
| 会3 | ACPの文字量やトークン消費の膨張を防ぐ制限があるか | 文字数は実装。トークンの制御は配置能力に依存 |
| 会4 | KAS・Codex ACPでバックエンドモデルを選べるか | 配置のモデル指定は既存設計。方式は詳細設計を参照 |
| 会5 | WSLをSSH経由のリモートとみなして試験できるか | 検証案。今回の実行対象外 |
| 会6 | インストール、組織設計、エージェント配置、本体起動、終了 | 第11章の業務実行を含む6段階に対応 |
| 会7 | 組織案に予算とソフト制約を反映し、複数目的、契約ごとの計測能力、期間別の使用実績を管理する | [承認済み概要](ACP文字数と消費資源の概要設計.md)に対応。BUD-12〜20を追加 |
| 会8 | 配置先のモデル候補を調べ、秘書からツールで担当・スキル・ツール定義を複数先へ配布する | T041・094、S036、MOD-01〜05、RMT-06・14・15 |

開発手順の指示は製品機能と分ける。詳細設計を先に作成し、新しいKASセッションでレビューし、必要な仕様反映とRTM更新を同じ作業ブランチで扱う。引継ぎ用の私的メモは追跡対象にしない。

## 判定と証跡の読み方

- **実装**は行に記載した処理を実装本体で確認。**部分**は一部の経路・部品のみ、または要求全体の条件が未確認。**未実装**は対象の機能や標準定義を確認できない状態。**未検証**は実環境での確認自体が必要な行。**対象外**は現行の前提外。実装判定と受入完了を分ける。
- 区分の「開発」は開発版で照合する範囲、「次期」は仕様書の目標、「要求」はセッションで明示された事項。「検討」「案」「将来」は採用や時期を確約しない。P0は仕様書第10章の優先度を維持する。
- 関連試験のリンクは試験関数の先頭を指す。部分判定では実装部分だけの試験を含む。「—」は対応する根拠を特定できていない。モックや関数単位の試験から実機結果、標準手順の配布、操作全体の利用可否を推定しない。
- 基本操作は同等のPython処理またはCLIで照合した。役割別に登録して呼び出す経路は[CORE-10](rtm/横断要件.md#core)が部分。共通スキルの配布、標準手順の実行はS・W・P行で別に判断する。

## 検証記録と更新方法

2026-12-15、実装基準版 5a77bd7。Windowsで全196試験、Ruff整形・静的検査を確認。KAS v3の新規ACPセッションで各詳細設計と既存コード抜粋をレビューし、[実通信でのクレジット精算](消費資源管理の詳細設計.md)も確認。Codexの実機使用率は未検証。

2026-12-14、Windows／Python 3.11.9、初版で `python -m unittest discover -s tests` を実行し **159件合格**。実LAN・WSLへのSSH・業務用実モデル試験は今回実施していない。過去の[実LLM試験](../tests/live/results.md)と[WSL直接接続の記録](共通ツール・スキル・ワークフロー設計.md#L1349)は記載された範囲に限る。

2026-12-14、同じ環境で `4ed1550` の全試験 **178件合格**（従来159件と差分試験19件）。Ruffの整形と静的検査も合格。差分01・09〜12は `f99aa38`、02〜07・16は `353a351`、08・13〜15は `673a0af`。続いて決裁者・独立性・遅延応答・旧指示の移行を検査した。各工程の設計と関連コードの抜粋を新規ACPセッションでKASに提示し、試験結果はローカルで確認した。

KASの初回レビューは表の設計案のみ。再レビューでは、取得した `origin/develop` の共通仕様、planning・resources・runtime・usage・dispatch・hosts・deployment の関数本体等と関連試験の抜粋をACPで渡した。モデル申告値・実ファイル転送・同時使用枠の判定範囲を明確化した。KASによる全リポジトリの独立監査は行っていない。

1. **詳細設計前**に該当する原仕様、会話、対象ID、依存ID、正常・異常の受入条件を特定。将来分も採番し、未決定事項は案とする。
2. **レビュー時**に原仕様からRTMへの欠落と、RTMから実装・試験への不足を両方向で確認する。要約だけで独立検証済みとしない。
3. **実装時**に各行の根拠・残課題と集計を更新する。IDを再利用せず、分割・廃止は旧IDと移行先・理由を変更履歴に残す。仕様やコードの移動時はリンク先の内容も再照合する。
4. **受入完了時**に実装・入口から結果までの経路・対象試験の結果・仕様との差分解消を確認する。対象ID、日付、コミット、環境、試験コマンドまたは実機記録をここに追記する。未確認項目が残る親要件は閉じない。
5. **マージ前**に下の検査とリンク確認を行う。数が同じでも項目の入れ替わりを許さない。文章の意味、試験の十分性、表外の新要件は人手でも確認する。

<details>
<summary>仕様書からの再抽出と照合手順（Python 3.11以上）</summary>

リポジトリ直下で次のPythonコードを実行する。初版の検査結果はT・S・W・P・MINT・P0の全区分で欠落0、余剰0、ID重複0、依存IDの参照切れ0。表形式が変わった場合は抽出規則も更新する。

```python
from pathlib import Path
from collections import Counter
import re

root = Path("docs")
spec = (root / "共通ツール・スキル・ワークフロー設計.md").read_text(encoding="utf-8")
rows = {}
for f in (root / "rtm").glob("*.md"):
    for line in f.read_text(encoding="utf-8").splitlines():
        if not line.startswith("| ") or line.startswith("| ID "):
            continue
        key, *cells = (x.strip() for x in line.strip("|").split("|"))
        assert key not in rows, key
        rows[key] = cells

def between(start, end):
    return spec.split(start, 1)[1].split(end, 1)[0].splitlines()

def compare(group, expected, actual):
    a, b = Counter(expected), Counter(actual)
    print(group, sum(a.values()), "欠落", dict(a-b), "余剰", dict(b-a))
    assert a and a == b and max(a.values()) == 1

tools = []
for line in between("### 3.1 ", "### 3.5 "):
    if line.startswith("| 管理対象 |"):
        section = line
    if line.startswith("| "):
        tools.extend(re.findall(r"`(\w+)`", "|".join(line.split("|")[2:4 if "定義管理の操作" in section else 3])))
    if line.startswith("共通操作"):
        tools.extend(re.findall(r"`(\w+)`", line.split("。配布済み")[0])[1:])
names = lambda g: [v[0].split("`")[1] for k,v in rows.items() if re.fullmatch(g+r"\d+", k)]
compare("T", tools, names("T"))
for group, start, end in [("S","## 4. ","## 5. "), ("W","### 5.1 ","### 5.2 ")]:
    compare(group, [s.split("`")[1] for s in between(start,end) if s.startswith("| `")], names(group))
compare("P", [s.split("|")[1].strip() for s in between("### 5.3 ","## 6. ")
              if s.startswith("| ") and not s.startswith("| 手順 |")],
        [v[0] for k,v in rows.items() if re.fullmatch(r"P\d+",k)])
mint = next(s for s in spec.splitlines() if s.startswith("2. **Mintzberg"))
compare("MINT", mint.split("**　")[1].split("を設計時")[0].split("、"),
        [v[0] for k,v in rows.items() if k.startswith("MINT-")])
pattern = r"[①②]-1 P0-\d+"
compare("P0", re.findall(pattern, "\n".join(s for s in spec.splitlines() if s.startswith("### 10."))),
        [re.match(pattern,v[0])[0] for k,v in rows.items() if k.startswith("P0-")])
for k, v in rows.items():
    if re.fullmatch(r"[SWP]\d+", k):
        for dep in v[4 if k.startswith("S") else 3].split():
            assert dep in rows, (k, dep)
print(len(rows), Counter(v[2] if re.fullmatch(r"[TSWP]\d+",k) else v[3] for k,v in rows.items()))
```

</details>
