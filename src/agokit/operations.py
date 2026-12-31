"""Per-organization intake. No daemon or network calls are needed for status."""

import json
import math
import time
from uuid import uuid4

from .execution import OnHold
from .ledger import connect, now


def check_idle_work(ledger):
    for table, condition in (
        ("operation_calls", "state IN ('reserved','sending','unknown')"),
        ("setup_tests", "state IN ('reserved','sending','unknown')"),
        ("jobs", "state IN ('running','unknown')"),
        ("acp_runs", "stop_reason IS NULL"),
        ("invocations", "state='unknown'"),
        ("approval_uses", "state='unknown'"),
        ("external_work", "state NOT IN ('finished','stopped')"),
    ):
        if ledger.db.execute(f"SELECT 1 FROM {table} WHERE {condition} LIMIT 1").fetchone():
            raise OnHold("実行中または未照合の処理があります。")


def check_construction(db, owner=None):
    active = None
    if db.db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='construction'"
    ).fetchone():
        active = db.db.execute("SELECT owner FROM construction").fetchone()
    if (active[0] if active else None) != owner:
        raise OnHold("構築中または構築記録が失効しました")


class OperationService:
    def __init__(self, ledger):
        self.ledger = ledger
        self.db = ledger.db

    def row(self):
        if self.ledger.version < 8:
            return None
        return self.db.execute("SELECT * FROM operation_state WHERE id=1").fetchone()

    def configure(self, config, *, reload_idle=False):
        row = self.row()
        if not row:
            self.db.execute(
                "INSERT INTO operation_state VALUES (1,?,0,1,'closed',?,'user',?)",
                (self.ledger.org.name, config, now()),
            )
        elif (row["state"] != "closed" and not (reload_idle and row["state"] == "open")) or row[
            "organization"
        ] != self.ledger.org.name:
            raise OnHold("構成変更の前に同じ組織の受付を終了してください。")
        else:
            self.db.execute(
                "UPDATE operation_state SET config=?,revision=revision+1,actor='user',at=? WHERE id=1",
                (config, now()),
            )

    def _verify(self, row):
        from .configuration import verify

        org = self.ledger.org
        if not org.home or row["organization"] != org.name or org.root.name != row["config"]:
            raise OnHold("有効な組織構成を再取得してください。")
        verify(org.root, row["config"])

    def require_open(self, expected=None):
        row = self.row()
        if not row:
            return None
        if row["state"] != "open" or (expected is not None and row["generation"] != expected):
            raise OnHold(
                "受付が停止中または受付世代が変わっています。agokit status で確認してください。"
            )
        self._verify(row)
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
        if self.ledger.version >= 12:
            pending["external"] = (
                self.ledger.rows("""SELECT e.request,e.job,e.attempt,e.state,e.transfer,
            e.deployment,e.generation,e.reservation,e.recovery,
            (SELECT owner FROM handoffs WHERE request=e.request ORDER BY id DESC LIMIT 1) owner
            FROM external_work e WHERE e.state NOT IN ('finished','stopped') OR e.transfer='waiting'""")
            )
        if self.ledger.version >= 9:
            pending["tests"] = self.ledger.rows(
                "SELECT id,deployment,state FROM setup_tests WHERE state IN ('reserved','sending','unknown')"
            )
        availability = {}
        if self.ledger.version >= 9:
            selected = self.db.execute(
                "SELECT report FROM setup_plans WHERE config=? AND approved IS NOT NULL ORDER BY approved DESC LIMIT 1",
                (row["config"],),
            ).fetchone()
            if selected:
                report = json.loads(selected[0])
                active = {
                    target[0] for target in self.db.execute("SELECT name FROM managed_targets")
                }
                unavailable = sorted(report["deployments"].keys() - active)
                held = report["held"]
                for team, members in report["teams"].items():
                    missing = sorted(set(members.values()) - active)
                    if missing:
                        held[team] = "未確認の配置 " + ", ".join(missing)
                from .delivery import status as machine_status

                availability = {
                    "machines": machine_status(self.ledger),
                    "activated": sorted(active),
                    "unavailable": unavailable,
                    "held": held,
                    "ready_teams": sorted(report["teams"].keys() - held.keys()),
                }
        actions = []
        for name, machine in availability.get("machines", {}).items():
            if machine["state"] != "ready":
                actions.append(f"agokit deployment standby {name}")
        if availability.get("unavailable"):
            actions.append("未確認の配置を setup で再検査")
        if pending.get("tests"):
            actions.append("候補の配置試験を確認")
        for job in pending["jobs"]:
            job["reasons"] = self.ledger.reasons(job["id"], job["attempt"])
        if any(j["state"] == "unknown" for j in pending["jobs"]) or any(
            c["state"] == "unknown" for c in pending["calls"]
        ):
            actions.append("要照合の処理を確認")
        if any(j["reasons"] for j in pending["jobs"]):
            actions.append("承認・回答・待機条件を確認")
        if any(
            not item.get("owner") and item["state"] not in ("finished", "stopped")
            for item in pending["external"]
        ):
            actions.append("外部処理の引継ぎ責任者を指定")
        if pending["held"]:
            actions.append("計算枠と停止状況を確認")
        actions.append(
            {
                "open": "業務受付中",
                "closed": "agokit start",
                "closing": "agokit stop --generation " + str(row["generation"]),
            }[row["state"]]
        )
        from .service_worker import status as worker_status

        return {
            "service": worker_status(self.db, row["generation"])
            if row["state"] != "closed"
            else {"state": "offline"},
            **availability,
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
        from .service_queue import Queue, installed

        if (
            installed(self.db)
            and self.db.execute("SELECT 1 FROM service_runs WHERE state='running'").fetchone()
        ):
            from .service_worker import alive, recover_runs

            if alive(self.ledger.org):
                return
            recover_runs(Queue(self.ledger))
        if (
            not self.db.execute(
                "SELECT 1 FROM operation_calls WHERE state='sending' LIMIT 1"
            ).fetchone()
            and not self.db.execute("""SELECT 1 FROM external_work e
              WHERE e.state NOT IN ('finished','stopped') AND
              (coalesce(trim(e.recovery),'')='' OR NOT EXISTS (SELECT 1 FROM handoffs h WHERE h.request=e.request)
               OR NOT EXISTS (SELECT 1 FROM reservations r WHERE r.id=e.reservation AND r.state='held')) LIMIT 1""").fetchone()
            and not self.db.execute("""SELECT 1 FROM jobs j WHERE j.state='running'
            AND NOT EXISTS (SELECT 1 FROM external_work e WHERE e.job=j.id AND e.attempt=j.current_attempt
            AND e.state IN ('running','stopping') AND e.recovery!='') LIMIT 1""").fetchone()
        ):
            if installed(self.db):
                q = Queue(self.ledger)
                for run in self.db.execute(
                    "SELECT * FROM service_runs WHERE state IN ('waiting','approval','held','unknown')"
                ).fetchall():
                    req = json.loads(run["request"])
                    q.emit(
                        run["id"],
                        "handoff",
                        {
                            "owner": self.ledger.org.secretary,
                            "generation": row["generation"],
                            "state": run["state"],
                            "due": run["due"],
                            "monitor": req.get("monitor"),
                            "recovery": "start"
                            if run["state"] == "waiting" and run["due"] is not None
                            else "service show",
                            "reservation_run": run["id"],
                            "last": json.loads(run["result"] or "{}"),
                        },
                    )
            self._move(row, "closed")

    def start(self, command_id=None):
        return self._command("start", None, command_id)

    def stop(self, generation=None, command_id=None):
        return self._command("stop", generation, command_id)

    def _command(self, action, generation, command_id, *, force=False):
        if action in ("start", "restart"):
            check_construction(self.ledger)
        row = self.row()
        if not row:
            raise OnHold("単発運用の組織です。受付管理には setup での適用が必要です。")
        if command_id is None:
            command_id = uuid4().hex
        if not command_id.strip():
            raise ValueError("操作 ID が必要です。")
        request = json.dumps([action, generation, "user"] + (["force"] if force else []))
        old = self.db.execute(
            "SELECT * FROM operation_commands WHERE id=?", (command_id,)
        ).fetchone()
        if old:
            if old["request"] != request:
                raise ValueError("操作 ID の内容が異なります。")
            return json.loads(old["result"])
        if generation is not None and generation != row["generation"]:
            raise OnHold("受付世代が変わっています。")
        from .intake import recover

        recover(self.ledger)
        if action == "restart":
            from .service_queue import installed

            self.require_open(generation)
            if force:
                if installed(self.db):
                    self.db.execute(
                        "UPDATE service_worker SET token='force:' || token WHERE generation=?",
                        (row["generation"],),
                    )
            else:
                check_idle_work(self.ledger)
            if (
                not force
                and installed(self.db)
                and self.db.execute(
                    "SELECT 1 FROM service_runs WHERE state IN ('queued','running') OR (state='waiting' AND due IS NOT NULL)"
                ).fetchone()
            ):
                raise OnHold("受付済み・実行中・時間待ちの依頼があります。再起動を保留しました。")
            # The existing coordinator exits on a generation change. Its process
            # lock prevents the next coordinator from taking work before exit.
            self._move(row, "open")
        elif action == "start":
            self._verify(row)
            if row["state"] == "closing":
                raise OnHold("終了処理中です。agokit stop を再実行してください。")
            from .service_queue import installed
            from .service_worker import alive

            if row["state"] == "closed":
                self._move(row, "open")
            elif (
                installed(self.db)
                and self.db.execute(
                    "SELECT 1 FROM service_worker WHERE generation=?", (row["generation"],)
                ).fetchone()
                and not alive(self.ledger.org)
            ):
                if self.db.execute(
                    "SELECT 1 FROM operation_calls WHERE state IN ('sending','reserved')"
                ).fetchone():
                    raise OnHold("旧世代の通信を照合してください")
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
    recovery = commands.add_parser("reconcile", help="中断した呼出しを根拠付きで照合")
    recovery.add_argument("key")
    recovery.add_argument("--outcome", choices=("succeeded", "failed"), required=True)
    recovery.add_argument("--evidence", required=True)
    recovery.add_argument("--test", action="store_true")
    recovery.set_defaults(action="reconcile_call")
    for action, help_text in (
        ("start", "組織の業務受付を開始"),
        ("stop", "新規受付を閉じて持越しを確認"),
        ("restart", "適用中の構成で待機中の本体を再起動"),
    ):
        cmd = commands.add_parser(action, help=help_text)
        cmd.set_defaults(action=action)
        cmd.add_argument("--command-id")
        if action in ("stop", "restart"):
            cmd.add_argument("--generation", type=int)
        if action == "restart":
            cmd.add_argument(
                "--force",
                action="store_true",
                help="本体と実行中の管理下WFを中断。外部処理の停止は保証しません",
            )
        if action == "stop":
            cmd.add_argument("--wait", type=float, default=0)


def control(org, action, command_id, *, generation=None, wait=0, force=False, guard=None):
    if not math.isfinite(wait) or wait < 0:
        raise ValueError("終了待ちには0以上の秒数を指定してください。")
    deadline = time.monotonic() + wait
    with connect(org) as ledger:
        service = OperationService(ledger)
        if guard:
            guard(ledger)
        result = service._command(action, generation, command_id, force=force)
    from .service_worker import alive, ensure

    if action in ("start", "restart") and result["state"] == "open":
        ensure(org, result["generation"])
    while result["state"] == "closing" and time.monotonic() < deadline:
        time.sleep(min(0.1, max(0, deadline - time.monotonic())))
        with connect(org) as ledger:
            from .intake import recover

            recover(ledger)
            service = OperationService(ledger)
            if service.row()["generation"] != result["generation"]:
                raise OnHold("終了した世代の後に再起動されました。")
            service.finish_stop()
            result = {**service.status(), "command_id": result["command_id"]}
            if result["state"] == "closed":
                ledger.db.execute(
                    "UPDATE operation_commands SET result=? WHERE id=?",
                    (json.dumps(result), result["command_id"]),
                )
    if action in ("start", "restart"):
        with connect(org) as db:
            srv = OperationService(db)
            if srv.row()["generation"] == result["generation"]:
                result["service"] = srv.status()["service"]
    elif result["state"] == "closed":
        end = time.monotonic() + 3
        while alive(org) and time.monotonic() < end:
            with connect(org) as db:
                if OperationService(db).row()["generation"] != result["generation"]:
                    break
            time.sleep(0.05)
    return result
