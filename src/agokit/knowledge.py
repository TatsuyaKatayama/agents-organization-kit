"""Versioned reading guide. Primary sources and agokit examples stay separate."""

import json
from importlib.resources import files

from .organization import validate_id


def catalog():
    guide = files("agokit") / "templates" / "knowledge.json"
    return json.loads(guide.read_text(encoding="utf8"))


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
    return describe(item)


def describe(item):
    code = item["id"]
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
