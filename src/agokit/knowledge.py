"""Versioned reading guide. Primary sources and agokit examples stay separate."""

from .organization import validate_id

BOOK = "H. Mintzberg, Structure in Fives, Prentice-Hall 1983"
PAPER = "H. Mintzberg & S. Glouberman, Health Care Management Review 26(1), 2001, p.73 Fig.1"
EDITION = "1"


def catalog():
    rows = {}

    def add(code, name, source, summary, question, example, related):
        rows[code] = {
            "id": code,
            "edition": EDITION,
            "name": name,
            "source": source,
            "summary": summary,
            "question": question,
            "example": example,
            "related": related.split(),
        }

    for i, (name, summary, question, example, links) in enumerate(PARAMETERS, 1):
        chapter = 2 if i <= 3 else 3 if i <= 5 else 4 if i <= 7 else 5
        add(
            f"MINT-{i:02}",
            name,
            f"{BOOK} Table 2-1, ch.{chapter}",
            summary,
            question,
            example,
            links,
        )
    for i, (name, summary, question, example, links) in enumerate(MECHANISMS, 1):
        add(
            f"COORD-{i:02}",
            name,
            BOOK + " ch.1" if i < 6 else PAPER,
            summary,
            question,
            example,
            links,
        )
    return rows


PARAMETERS = (
    (
        "職務専門化",
        "職務の幅と仕事を制御する裁量を区別する",
        "兼務させる仕事と本人に任せる判断は何か",
        "業務分析から作成と検証の担当を分ける",
        "MINT-03 MINT-09",
    ),
    (
        "行動の公式化",
        "職位、業務の流れ、規則を通じて行動を定める",
        "反復部分と例外時の裁量はどこか",
        "作成・検証・検収をqualityにまとめる",
        "COORD-03 MINT-07",
    ),
    (
        "訓練と教化",
        "知識や技能の習得と組織の規範の学習を扱う",
        "事前に必要な能力と共有価値は何か",
        "配置前の技能試験と事例の振り返りを分ける",
        "COORD-05 COORD-06",
    ),
    (
        "単位のグループ化",
        "組織単位を形成し共通の監督や資源を設ける",
        "専門別・成果別でどの依存が境界を越えるか",
        "解析と検証の部門編成を比較する",
        "MINT-05 MINT-07 COORD-02",
    ),
    (
        "単位の規模",
        "一つの単位にまとめる職位の数を扱う",
        "監督の負荷と当事者間の調整量を許容できるか",
        "部門規模ごとの相談件数と手戻りを比較する",
        "MINT-04 COORD-01 COORD-02",
    ),
    (
        "計画・統制システム",
        "達成すべき業績と具体的な行動を計画する",
        "どの成果を測定し何を事前に指定するか",
        "予算と実績を比較し受入基準を定める",
        "COORD-04 MINT-02",
    ),
    (
        "連絡調整手段",
        "組織単位を横断する接触を促す仕組みを設ける",
        "境界を越える調整を誰が担うか",
        "相談・会議の参加者を指定する",
        "COORD-01 MINT-04",
    ),
    (
        "垂直的分権化",
        "指揮系統に沿った意思決定権の分散を扱う",
        "どの階層まで何を委譲するか",
        "決裁者と増額の委譲上限を定める",
        "MINT-09 COORD-02",
    ),
    (
        "水平的分権化",
        "管理者以外への意思決定力の分散を扱う",
        "専門家や実務担当者にどの判断を任せるか",
        "助言・議長判断・正式決裁を区別する",
        "MINT-08 MINT-03",
    ),
)
MECHANISMS = (
    (
        "相互調整",
        "当事者同士の非公式な意思疎通で調整する",
        "依存関係が変わり協議が必要か",
        "部門間調整でconsultやmeetingを使う",
        "MINT-07",
    ),
    (
        "直接監督",
        "一人が他者の仕事に責任を持ち指示し監督する",
        "指示者が進捗を確認できるか",
        "instructionとreportを結ぶ",
        "MINT-04 MINT-05",
    ),
    (
        "作業過程の標準化",
        "作業内容をあらかじめ定める",
        "同じ順序や分岐を反復するか",
        "sequenceで工程を固定する",
        "MINT-02",
    ),
    (
        "成果の標準化",
        "期待される結果を定める",
        "方法に裁量を残し結果を測れるか",
        "reviewとacceptanceで基準に照らす",
        "MINT-06",
    ),
    (
        "技能の標準化",
        "仕事に必要な訓練や技能をそろえる",
        "配置前に技能を確認できるか",
        "担当要件と能力試験を照合する",
        "MINT-03",
    ),
    (
        "規範の標準化",
        "社会化を通じて共通の価値を形成する",
        "共有する価値が状況判断を助けるか",
        "事例を振り返り行動原則を確認する",
        "MINT-03",
    ),
)


def attributes(concept_ids, technical_uses):
    rows = catalog()
    for values, limit in ((concept_ids, 15), (technical_uses, 8)):
        if (
            not isinstance(values, (tuple, list))
            or len(values) > limit
            or not all(isinstance(v, str) and 0 < len(v) <= 40 and v.strip() == v for v in values)
            or len(set(values)) != len(values)
        ):
            raise ValueError("検索属性の型・件数・重複・文字列を確認してください")
    if not all(c in rows for c in concept_ids):
        raise ValueError("未知の概念ID")
    return {
        "concept_ids": list(concept_ids),
        "technical_uses": list(technical_uses),
        "concepts": [rows[c] for c in concept_ids],
    }


def reading(code):
    item = catalog().get(validate_id(code))
    if not item:
        raise ValueError("未知の概念ID")
    return "\n".join(
        [
            code + " " + item["name"],
            item["source"],
            item["summary"],
            "agokit " + item["question"],
            item["example"],
            "関連 " + " ".join(item["related"]),
        ]
    )
