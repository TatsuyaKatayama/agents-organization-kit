"""Per-organization intake. No daemon or network calls are needed for status."""

import json
import math
import time
from uuid import uuid4

from .execution import OnHold
from .ledger import connect, now


class OperationService:
    def __init__(self, ledger):
        self.ledger = ledger
        self.db = ledger.db

    def row(self):
        if self.ledger.version < 8:
            return None
        return self.db.execute("SELECT * FROM operation_state WHERE id=1").fetchone()

    def configure(self, config):
        row = self.row()
        if not row:
            self.db.execute(
                "INSERT INTO operation_state VALUES (1,?,0,1,'closed',?,'user',?)",
                (self.ledger.org.name, config, now()),
            )
        elif row["state"] != "closed" or row["organization"] != self.ledger.org.name:
            raise OnHold("構成変更の前に同じ組織の受付を終了してください。")
        elif row["config"] != config:
            self.db.execute(
                "UPDATE operation_state SET config=?,revision=revision+1,actor='user',at=? WHERE id=1",
                (config, now()),
            )

    def require_open(self, expected=None):
        row = self.row()
        if not row:
            return None
        if row["state"] != "open" or (expected is not None and row["generation"] != expected):
            raise OnHold(
                "受付が停止中または受付世代が変わっています。agokit status で確認してください。"
            )
        return row["generation"]

    def status(self):
        row = self.row()
        if not row:
            return {}
        pending = {
            "calls": self.ledger.rows(
                "SELECT id,kind,state,job FROM operation_calls WHERE state IN ('reserved','sending','unknown') ORDER BY started"
            ),
            "jobs": self.ledger.rows("""SELECT id,state,current_attempt AS attempt FROM jobs
                WHERE state NOT IN ('completed','failed','cancelled') ORDER BY id"""),
            "held": self.ledger.rows("SELECT id,job,attempt FROM reservations WHERE state='held'"),
            "external": self.ledger.rows("""SELECT request,job,attempt,state,transfer FROM external_work
                WHERE state NOT IN ('finished','stopped') OR transfer='waiting'"""),
        }
        actions = []
        for job in pending["jobs"]:
            job["reasons"] = self.ledger.reasons(job["id"], job["attempt"])
        if any(j["state"] == "unknown" for j in pending["jobs"]) or any(
            c["state"] == "unknown" for c in pending["calls"]
        ):
            actions.append("要照合の処理を確認")
        if any(j["reasons"] for j in pending["jobs"]):
            actions.append("承認・回答・待機条件を確認")
        if pending["held"]:
            actions.append("計算枠と停止状況を確認")
        actions.append(
            {
                "open": "業務受付中",
                "closed": "agokit start",
                "closing": "agokit stop --generation " + str(row["generation"]),
            }[row["state"]]
        )
        return {
            "organization_id": row["organization"],
            "generation": row["generation"],
            "state": row["state"],
            "revision": row["revision"],
            "config": row["config"],
            "pending": pending,
            "next_actions": actions,
        }

    def _move(self, row, state):
        cursor = self.db.execute(
            """UPDATE operation_state SET state=?,generation=generation+?,revision=revision+1,
          actor='user',at=? WHERE id=1 AND generation=? AND revision=?""",
            (state, int(state == "open"), now(), row["generation"], row["revision"]),
        )
        if cursor.rowcount != 1:
            raise OnHold("受付状態を再取得してください。")

    def finish_stop(self):
        row = self.row()
        if not row or row["state"] != "closing":
            return
        self.db.execute(
            "UPDATE operation_calls SET state='cancelled',updated=? WHERE generation=? AND state='reserved'",
            (now(), row["generation"]),
        )
        if not self.db.execute(
            "SELECT 1 FROM operation_calls WHERE state='sending' LIMIT 1"
        ).fetchone():
            self._move(row, "closed")

    def start(self, command_id=None):
        return self._command("start", None, command_id)

    def stop(self, generation=None, command_id=None):
        return self._command("stop", generation, command_id)

    def _command(self, action, generation, command_id):
        row = self.row()
        if not row:
            raise OnHold("単発運用の組織です。受付管理には setup での適用が必要です。")
        if command_id is None:
            command_id = uuid4().hex
        if not command_id.strip():
            raise ValueError("操作 ID が必要です。")
        request = json.dumps([action, generation, "user"])
        old = self.db.execute(
            "SELECT * FROM operation_commands WHERE id=?", (command_id,)
        ).fetchone()
        if old:
            if old["request"] != request:
                raise ValueError("操作 ID の内容が異なります。")
            return json.loads(old["result"])
        if generation is not None and generation != row["generation"]:
            raise OnHold("受付世代が変わっています。")
        if action == "start":
            if row["state"] == "closing":
                raise OnHold("終了処理中です。agokit stop を再実行してください。")
            if row["state"] == "closed":
                self._move(row, "open")
        else:
            if row["state"] == "open":
                self._move(row, "closing")
            self.finish_stop()
        result = {**self.status(), "command_id": command_id}
        self.db.execute(
            "INSERT INTO operation_commands VALUES (?,?,?,?)",
            (command_id, request, json.dumps(result), now()),
        )
        return result


def register(commands):
    for action, help_text in (
        ("start", "組織の業務受付を開始"),
        ("stop", "新規受付を閉じて持越しを確認"),
    ):
        cmd = commands.add_parser(action, help=help_text)
        cmd.set_defaults(action=action)
        cmd.add_argument("--command-id")
        if action == "stop":
            cmd.add_argument("--generation", type=int)
            cmd.add_argument("--wait", type=float, default=0)


def control(org, action, command_id, *, generation=None, wait=0):
    if not math.isfinite(wait) or wait < 0:
        raise ValueError("終了待ちには0以上の秒数を指定してください。")
    deadline = time.monotonic() + wait
    with connect(org) as ledger:
        service = OperationService(ledger)
        result = (
            service.start(command_id) if action == "start" else service.stop(generation, command_id)
        )
    while result["state"] == "closing" and time.monotonic() < deadline:
        time.sleep(min(0.1, max(0, deadline - time.monotonic())))
        with connect(org) as ledger:
            service = OperationService(ledger)
            if service.row()["generation"] != result["generation"]:
                raise OnHold("終了した世代の後に再起動されました。")
            service.finish_stop()
            result = {**service.status(), "command_id": result["command_id"]}
    return result
