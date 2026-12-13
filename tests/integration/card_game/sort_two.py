"""Fixed procedure. Read only the public reports collected over ACP."""

import json
from pathlib import Path

reports = json.loads(Path("reports.json").read_text(encoding="utf-8"))
ordered = sorted(reports, key=lambda report: (-report["value"], report["player"]))
print(json.dumps([r["player"] for r in ordered[:2]]))
