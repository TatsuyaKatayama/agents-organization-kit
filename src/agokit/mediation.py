"""Trusted workflow boundaries. Only references cross the routing interface."""

import json
import unicodedata

from .execution import Access, OnHold, PermissionResult
from .jobs import JobManager
from .ledger import FINAL, now
from .reconciliation import has_unresolved_effects


class Denied(ValueError):
    """Explicit prohibition. An approval cannot release it."""


class ContactDenied(Denied):
    """Team coordination explicitly refused a contact before transport."""


def require(check, actor, operation, scope):
    verdict = check(actor, operation, scope) if check else None
    if isinstance(verdict, PermissionResult):
        verdict = verdict.access
    if verdict is Access.DENY:
        raise Denied("この操作または情報の利用は禁止されています。")
    if verdict is not Access.ALLOW:
        raise OnHold("操作または情報の利用許可を確認できません。")


def _scope(value):
    value = unicodedata.normalize("NFKC", value).strip().casefold()
    if not value:
        raise ValueError("対象を指定してください。")
    return value


class WorkflowManager(JobManager):
    def register_subtask(self, project, parent, child):
        parent, child = _scope(parent), _scope(child)
        ancestor = parent
        while ancestor != child:
            row = self.db.execute(
                "SELECT parent FROM task_edges WHERE project=? AND child=?", (project, ancestor)
            ).fetchone()
            if not row:
                self.db.execute("INSERT INTO task_edges VALUES (?,?,?)", (project, parent, child))
                return
            ancestor = row[0]
        raise ValueError("下位タスクが循環しています。")

    def check_path(self, project, parent, attempt, agent, name, subtask):
        scope = "root"
        path = set()
        while parent is not None:
            row = self.ledger._job(parent)
            if (
                row["current_attempt"] != attempt
                or row["project"] != project
                or row["state"] != "running"
            ):
                raise OnHold("親試行は実行中ではありません。")
            self.versions.check(parent, attempt)
            item = self.db.execute(
                "SELECT scope,agent,name FROM workflow_scopes WHERE job=?", (parent,)
            ).fetchone()
            if not item or tuple(item) in path or len(path) >= 11:
                raise ValueError("ワークフローの循環または階層上限")
            if not path:
                scope = item[0]
            path.add(tuple(item))
            parent, attempt = row["parent"], row["parent_attempt"]
        if subtask is not None:
            child = _scope(subtask)
            if not self.db.execute(
                "SELECT 1 FROM task_edges WHERE project=? AND parent=? AND child=?",
                (project, scope, child),
            ).fetchone():
                raise ValueError("未登録の下位タスクです。")
            scope = child
        if (scope, agent, name) in path:
            raise ValueError("ワークフローの循環")
        return scope

    def current(self, job, attempt):
        from .intake import gate

        gate(self.ledger)
        row = self.ledger._job(job)
        self._live(row)
        if (
            row["current_attempt"] != attempt
            or row["state"] in (*FINAL, "unknown", "suspended")
            or has_unresolved_effects(self.ledger, job)
        ):
            raise OnHold("有効な試行を確認してください。")
        self.versions.check(job, attempt)
        return row["project"]

    def step(self, job, attempt, name, refs, check, run):
        """Run only synchronous, transaction-local steps. External effects use ToolExecutor."""
        project = self.current(job, attempt)
        actor = self.attempt(job, attempt)["agent"]
        if self.ledger.reasons(job, attempt):
            raise OnHold("未解決の待機条件があります。")
        snapshot = self.versions.get_snapshot(job, attempt, refs)
        if not snapshot["verified"] or snapshot["diff"] or not name:
            raise OnHold("工程の入力または固定版を確認してください。")
        key = (job, attempt, name)
        require(check, actor, "step", (project, *key))
        old = self.db.execute(
            "SELECT result FROM completed_steps WHERE job=? AND attempt=? AND step=?", key
        ).fetchone()
        result = old[0] if old else run()
        if not isinstance(result, str) or not result.strip():
            raise ValueError("工程の結果参照が必要です。")
        require(check, actor, "read", (project, result))
        if not old:
            self.db.execute("INSERT INTO completed_steps VALUES (?,?,?,?)", (*key, result))
        return result


class SessionManager:
    def __init__(self, ledger, check):
        self.db = ledger.db
        self.check = check

    def sources(self, root):
        return tuple(
            r[0] for r in self.db.execute("SELECT ref FROM session_sources WHERE root=?", (root,))
        )

    def verify(self, project, agent, refs):
        for ref in refs:
            require(self.check, agent, "read", (project, ref))

    def protect(self, session, refs):
        row = self.db.execute(
            """SELECT s.agent,s.project,t.root FROM sessions s JOIN acp_turns t ON t.session=s.id
            WHERE s.id=?""",
            (session,),
        ).fetchone()
        if not row or not refs:
            raise ValueError("会話と情報源が必要です。")
        self.verify(row["project"], row["agent"], refs)
        self.db.executemany(
            "INSERT OR IGNORE INTO session_sources VALUES (?,?)",
            [(row["root"], ref) for ref in refs],
        )


class CommunicationManager(WorkflowManager):
    def __init__(self, ledger, check):
        super().__init__(ledger)
        self.check = check

    def _route(self, m):
        project = self.current(m["job"], m["attempt"])
        sender, recipient = m["sender"], m["recipient"]
        purpose = m["purpose"]
        require(self.check, sender, "consult", (project, recipient, purpose))
        for ref in json.loads(m["refs"]):
            require(self.check, sender, "read", (project, ref))
            require(self.check, sender, "share", (project, ref, recipient, purpose))
            require(self.check, recipient, "read", (project, ref))
        return project

    def send(self, request, job, attempt, sender, recipient, purpose, refs):
        if (
            not all((request, sender, recipient, purpose, refs))
            or not isinstance(refs, (tuple, list))
            or not all(isinstance(r, str) and r.strip() for r in refs)
        ):
            raise ValueError("依頼と元情報の参照を指定してください。")
        if self.attempt(job, attempt)["agent"] != sender:
            raise ValueError("依頼元の担当が異なります。")
        message = {
            "id": request,
            "job": job,
            "attempt": attempt,
            "sender": sender,
            "recipient": recipient,
            "purpose": purpose,
            "refs": json.dumps(refs),
        }
        self._route(message)
        old = self.db.execute("SELECT * FROM messages WHERE id=?", (request,)).fetchone()
        if old:
            if any(old[k] != v for k, v in message.items()):
                raise ValueError("同じ依頼 ID で内容を変更できません。")
            return
        self.db.execute(
            "INSERT INTO messages(id,job,attempt,sender,recipient,purpose,refs,sent) VALUES (?,?,?,?,?,?,?,?)",
            (*message.values(), now()),
        )

    def _message(self, request):
        m = self.db.execute("SELECT * FROM messages WHERE id=?", (request,)).fetchone()
        if not m:
            raise ValueError("不明な依頼です。")
        return m, self._route(m)

    def receive(self, request, actor, *, open_refs=False, answer=None):
        m, project = self._message(request)
        if m["recipient"] != actor:
            raise OnHold("宛先が一致しません。")
        if answer is not None:
            if not m["opened"] or not answer or m["answered"]:
                raise ValueError("未回答の閲覧済み依頼が必要です。")
            require(self.check, actor, "answer", (project, request, answer))
            require(self.check, actor, "share", (project, answer, m["sender"], m["purpose"]))
            require(self.check, m["sender"], "read", (project, answer))
            self.db.execute(
                "UPDATE messages SET answered=?,answer=? WHERE id=?", (now(), answer, request)
            )
        elif open_refs:
            if not m["received"]:
                raise ValueError("先に受領してください。")
            self.db.execute(
                "UPDATE messages SET opened=coalesce(opened,?) WHERE id=?", (now(), request)
            )
            return tuple(json.loads(m["refs"]))
        else:
            self.db.execute(
                "UPDATE messages SET received=coalesce(received,?) WHERE id=?", (now(), request)
            )

    def read_answer(self, request, actor):
        m, project = self._message(request)
        if m["sender"] != actor or not m["answered"]:
            raise OnHold("回答を確認できません。")
        require(self.check, m["recipient"], "share", (project, m["answer"], actor, m["purpose"]))
        require(self.check, actor, "read", (project, m["answer"]))
        return m["answer"]

    def _event(self, row, action, actor):
        self.db.execute(
            """INSERT INTO instruction_events(project,scope,identity,source,action,state,actor,at,expires)
            VALUES(?,?,?,?,?,?,?,?,?)""",
            (
                row["project"],
                row["scope"],
                row["identity"],
                row["source"],
                action,
                row["state"],
                actor,
                now(),
                row["expires"],
            ),
        )

    def _directives(self, key):
        return self.ledger.rows(
            "SELECT * FROM directives WHERE project=? AND scope=? ORDER BY rowid", *key
        )

    def _state(self, row, state, actor, action, judge=None):
        self.db.execute(
            "UPDATE directives SET state=?,judge=? WHERE project=? AND scope=? AND source=?",
            (state, judge, row["project"], row["scope"], row["source"]),
        )
        self._event({**row, "state": state}, action, actor)

    def _expire(self, key):
        for row in self._directives(key):
            if row["state"] in ("active", "held") and row["expires"] and row["expires"] <= now():
                self._state(row, "expired", "core", "expire")

    def instruction_history(self, project, target, identity, actor):
        key = (project, _scope(target), identity)
        require(self.check, actor, "instruction_history", key)
        return self.ledger.rows(
            """SELECT * FROM instruction_events
            WHERE project=? AND scope=? AND identity=? ORDER BY id""",
            *key,
        )

    def active_instruction(self, project, target, actor):
        key = (project, _scope(target))
        row = self.db.execute(
            """SELECT source FROM directives WHERE project=? AND scope=? AND state='active'
              AND (expires IS NULL OR expires>?)""",
            (*key, now()),
        ).fetchone()
        if not row:
            raise OnHold("有効な指示がありません。")
        m, _ = self._message(row[0])
        require(self.check, m["sender"], "instruct", (*key, row[0]))
        if actor != m["recipient"]:
            raise OnHold("指示の宛先が異なります。")
        return row[0]

    def instruct(self, request, target, *, expires=None):
        from .permissions import expiry

        m, project = self._message(request)
        key = (project, _scope(target))
        require(self.check, m["sender"], "instruct", (*key, request))
        if not m["opened"]:
            raise ValueError("指示は閲覧後に登録してください。")
        end = expiry(expires)
        self._expire(key)
        rows = self._directives(key)
        for row in rows:
            if row["source"] == request:
                if row["expires"] != end:
                    raise ValueError("指示の内容が異なります。")
                return row["identity"]
        conflict = False
        for row in rows:
            if row["state"] in ("active", "held"):
                conflict = True
                if row["state"] == "active":
                    self._state(row, "held", m["sender"], "conflict")
        self._issue(
            key, request, request, m["sender"], "held" if conflict else "active", end, "issue"
        )
        return request

    def _issue(self, key, identity, source, actor, state, end, action):
        self.db.execute(
            """INSERT INTO directives(project,scope,identity,source,state,expires)
            VALUES (?,?,?,?,?,?)""",
            (*key, identity, source, state, end),
        )
        self._event(self._directives(key)[-1], action, actor)

    def revise_instruction(
        self, project, target, identity, actor, expected, *, replacement=None, expires=None
    ):
        """A missing replacement explicitly withdraws the current revision."""
        from .permissions import expiry

        key = (project, _scope(target))
        self._expire(key)
        rows = self._directives(key)
        old = next(
            (
                r
                for r in rows
                if r["identity"] == identity
                and r["source"] == expected
                and r["state"] in ("held", "active")
            ),
            None,
        )
        if not old:
            raise OnHold("指示が失効、撤回または変更されています。")
        original = self.db.execute(
            "SELECT sender,recipient FROM messages WHERE id=?", (expected,)
        ).fetchone()
        if actor != original["sender"]:
            raise Denied("元の発行者と異なります。")
        require(self.check, actor, "instruct", (*key, expected))
        if replacement is None:
            self._state(old, "withdrawn", actor, "withdraw")
            return
        m, project_id = self._message(replacement)
        if (
            project_id != project
            or (m["sender"], m["recipient"]) != tuple(original)
            or not m["opened"]
            or any(r["source"] == replacement for r in rows)
        ):
            raise ValueError("変更依頼の案件、発行者、宛先、閲覧状態を確認してください。")
        require(self.check, actor, "instruct", (*key, replacement))
        end = expiry(expires) if expires else old["expires"]
        self._state(old, "superseded", actor, "replace")
        self._issue(key, identity, replacement, actor, old["state"], end, "revise")

    def arbitrate(self, request, target, judge):
        m, project = self._message(request)
        key = (project, _scope(target))
        require(self.check, judge, "arbitrate", (*key, request))
        require(self.check, m["sender"], "instruct", (*key, request))
        self._expire(key)
        held = [r for r in self._directives(key) if r["state"] == "held"]
        if not any(r["source"] == request for r in held):
            raise ValueError("未裁定の指示を指定してください。")
        for row in held:
            self._state(
                row, "active" if row["source"] == request else "rejected", judge, "arbitrate", judge
            )
