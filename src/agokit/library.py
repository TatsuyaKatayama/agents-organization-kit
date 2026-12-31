"""Composable standard workflows. Only trusted Python callers install operations."""

import asyncio
import inspect
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from . import conversation, diagnostics, dialogue
from .execution import OnHold
from .mediation import ContactDenied, Denied
from .output_probe import valid_path
from .run_store import FINAL, RunStore, Unknown, digest, encode

Operation = Callable[[dict, str], Awaitable[dict]]
VERSION = "1"
# Built-in children are part of the immutable release. No latest-version lookup.
PINNED = MappingProxyType(
    {
        name: "1"
        for name in (
            "review",
            "acceptance",
            "wait",
            "adjustment",
            "machine",
            "meeting",
            "retrospective",
            "change",
        )
    }
)
RELEASE = digest(
    [
        Path(__file__).with_name(n).read_text(encoding="utf8")
        for n in ("library.py", "library_adapters.py", "run_store.py")
    ]
)


def require(ok, message):
    if not ok:
        raise OnHold(message)


def field(data, key):
    val = data.get(key)
    require(isinstance(val, str) and val.strip(), f"{key} が必要です")
    return val


def members(data, key):
    items = data.get(key)
    require(
        isinstance(items, list)
        and items
        and all(isinstance(x, str) and x.strip() for x in items)
        and len(set(items)) == len(items),
        f"{key} が空または重複しています",
    )
    return items


@dataclass(frozen=True)
class Step:
    library: "WorkflowLibrary"
    key: str
    data: dict

    def check(self, op, params, actor=None):
        self.library.check(actor or self.library.actor, op, {"run": self.key, "params": params})

    async def read(self, op, **params):
        self.check(op, params)
        fn = self.library.operations.get(op)
        require(fn, f"{op} の照会先がありません")
        try:
            result = await fn(params, digest([self.key, op, params]))
        except (Denied, OnHold):
            raise
        except Exception as exc:
            raise OnHold(f"{op} 照会失敗") from exc
        require(isinstance(result, dict), f"{op} を確認できません")
        return result

    async def effect(self, step, op, *, statuses=None, **params):
        self.check(op, params)
        lib = self.library
        fn = lib.operations.get(op)
        require(fn, f"{op} の実行先がありません")
        try:
            old = lib.store.reserve(self.key, step, op, params)
        except Unknown:
            if op not in lib.interrupted_acp:
                raise
            # reserve already verified the original input fingerprint.
            lib.store.log_interruption(self.key, step)
            params = {**params, "_interrupted": True}
            old = None
        if old is not None:
            return old
        try:
            with dialogue.stage(step, op), diagnostics.stage(op):
                result = await fn(params, digest([self.key, step]))
            if not isinstance(result, dict):
                raise TypeError("操作結果がありません")
            if result.get("status") == "unknown" or (
                statuses and result.get("status") not in statuses
            ):
                raise Unknown(step)
            encode(result)
        except (OnHold, Denied):
            # These two exceptions are reserved for confirmed pre-dispatch refusals.
            lib.store.resolve(self.key, step, None, "refused before dispatch")
            raise
        except Exception as exc:
            raise Unknown(step) from exc
        lib.store.resolve(self.key, step, result, "response")
        return result

    async def child(self, step, name, inputs, version=None):
        if version is None:
            version = PINNED[name]
        require(version == PINNED.get(name, VERSION), "子の固定版が不一致")
        key = "@" + digest([self.key, step])
        return await self.library._run(key, self.key, name, inputs, version)

    async def parallel(self, requests):
        results = await asyncio.gather(*requests, return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        return results


def dependencies(name, data, version, _budget=None, _depth=0):
    if _budget is None:
        _budget = [256]
    _budget[0] -= 1
    require(_budget[0] >= 0 and _depth < 32, "依存検査上限")
    require(
        version == VERSION and name in DEFINITIONS and isinstance(data, dict),
        "手順または版が未対応です",
    )
    if name == "sequence":
        specs = data.get("steps")
    elif name == "distribute":
        assignments = data.get("assignments")
        require(isinstance(assignments, dict), "担当がありません")
        specs = list(assignments.values())
    elif name == "funded":
        specs = [data.get("work")]
    else:
        return
    require(isinstance(specs, list) and specs, "工程がありません")
    for item in specs:
        require(isinstance(item, dict), "工程が不正です")
        dependencies(item.get("name"), item.get("inputs"), item.get("version"), _budget, _depth + 1)


def combine(results):
    states = {item["state"] for item in results.values()}
    state = next(
        (v for v in ("unknown", "cancel_requested", "held", "failed", "cancelled") if v in states),
        "completed",
    )
    out = {"state": state, "parts": results}
    due = [r["due"] for r in results.values() if "due" in r]
    if due:
        out["due"] = min(due)
    return out


def overrides(org):
    """Read only trusted organization files. Discovery never executes user code."""
    if org is None:
        return {}
    folder = org.root / "workflows" / "standard"
    if folder.resolve() != folder or (folder.exists() and not folder.is_dir()):
        raise ValueError("標準手順の上書き先が不正です")
    sources = {}
    for path in sorted(folder.glob("*.py")):
        if path.resolve() != path or not path.is_file() or path.stem not in DEFINITIONS:
            raise ValueError(f"標準手順の上書き名またはパスが不正です {path.name}")
        sources[path.stem] = path.read_text(encoding="utf8")
    return sources


def library_version(sources):
    return digest([RELEASE, sources]) if sources else RELEASE


class InvalidOverride(OnHold):
    """Public error with no exception payload from user code."""


def implementation(name, sources):
    if name not in sources:
        return DEFINITIONS[name]
    filename = f"workflows/standard/{name}.py"
    namespace = {"__name__": "standard." + name}
    try:
        exec(compile(sources[name], filename, "exec"), namespace)  # noqa: S102 - trusted, pinned Python
        fn = namespace["run"]
        inspect.signature(fn).bind(None)
        require(inspect.iscoroutinefunction(fn), "async def run(ctx) が必要です")
        return fn
    except Exception as exc:
        raise InvalidOverride(
            f"{filename} の読み込み失敗。async def run(ctx) を確認してください"
        ) from exc


class WorkflowLibrary:
    def __init__(
        self,
        directory,
        *,
        actor: str,
        authorize,
        operations: dict[str, Operation],
        clock=time.time,
        org=None,
        journal=None,
    ):
        self.journal = journal
        self.org = org
        self.sources = overrides(org)
        self.release = library_version(self.sources)
        self.actor = field({"actor": actor}, "actor")
        self.authorize = authorize
        self.operations = dict(operations)
        self.store = RunStore(directory)
        self.clock = clock
        self.interrupted_acp = frozenset()
        self.dispatch_error = None
        self.failure = None

    def check(self, actor, op, data):
        require(
            self.authorize(actor, op, json.loads(encode(data))) is True, f"{op} の権限がありません"
        )

    def history(self, key):
        self.check(self.actor, "history", {"run": key})
        with self.store.transaction() as db:
            return self.store.history(db, key)

    async def run(self, key, name, inputs, *, version=VERSION):
        if not isinstance(key, str) or not key.strip() or key.startswith("@"):
            raise ValueError("実行IDが不正です")
        try:
            dependencies(name, inputs, version)
            require(
                self.release == library_version(overrides(self.org)),
                "実行主体・入力・定義版の不一致",
            )
            with self.store.exclusive(key):
                return await self._run(key, None, name, json.loads(encode(inputs)), version)
        except (OnHold, Denied) as exc:
            return {"state": "held", "reason": str(exc)}

    async def _run(self, key, parent, name, inputs, version):
        try:
            require(
                isinstance(inputs, dict) and version == VERSION and name in DEFINITIONS,
                "手順または版が未対応です",
            )
            self.check(
                self.actor, "run", {"run": key, "parent": parent, "name": name, "inputs": inputs}
            )
            old = self.store.begin(key, parent, self.actor, name, version, inputs, self.release)
        except (OnHold, Denied) as exc:
            return {"state": "held", "reason": str(exc)}
        if old is not None:
            return old
        with conversation.context(
            source_type="user" if name in self.sources else "builtin",
            run=key,
            parent_run=parent,
            workflow=name,
            actor=self.actor,
            description=dialogue.PURPOSES[name],
            step=None,
            operation=None,
            stage=None,
        ):
            conversation.workflow(self.journal, "start")
            try:
                with diagnostics.stage(name):
                    result = await self._perform(key, name, inputs)
            except (Exception, asyncio.CancelledError):
                conversation.workflow(self.journal, "finish", state="unknown")
                raise
            branch = result.get("branch")
            conversation.workflow(
                self.journal,
                "finish",
                state="denied" if result.get("dispatch") == "denied" else result["state"],
                **(
                    {"sent": False, "reason": result["reason"]}
                    if result.get("dispatch") == "denied"
                    else {}
                ),
                **(
                    {"reason": "format", "format_reason": result["format_reason"]}
                    if result.get("reason") == "format"
                    and result.get("format_reason")
                    in ("missing", "invalid_json", "not_object", "schema")
                    else {}
                ),
                branch=branch if isinstance(branch, str) else None,
            )
            return result

    async def _perform(self, key, name, inputs):
        ctx = Step(self, key, inputs)
        failure = None
        try:
            result = await implementation(name, self.sources)(ctx)
            require(isinstance(result, dict), "標準手順の戻り値には辞書が必要です")
            require(
                result.get("state", "completed") in FINAL | {"held", "unknown", "cancel_requested"},
                "標準手順の状態が不正です",
            )
            encode(result)
            result.setdefault("state", "completed")
        except Unknown as exc:
            failure = exc
            result = {"state": "unknown", "step": str(exc)}
        except (OnHold, OSError) as exc:
            failure = exc
            result = {"state": "held", "reason": str(exc)}
            from .continuity import ContinuationError

            if isinstance(exc, ContinuationError):
                result["code"] = exc.code
        except ContactDenied as exc:
            result = {"state": "failed", "reason": str(exc), "dispatch": "denied"}
        except (Denied, ValueError, TypeError, KeyError, AttributeError) as exc:
            failure = exc
            result = {"state": "failed", "reason": str(exc)}
        if (
            failure is not None
            and name in self.sources
            and "reason" in result
            and not isinstance(failure, InvalidOverride)
        ):
            result["reason"] = diagnostics.protected_message(failure) or type(failure).__name__
        if failure is not None and self.journal:
            from .ledger import connect

            self.failure = failure
            with connect(self.journal[0]) as ledger:
                diagnostics.record(ledger, failure, "standard")
        if "run" in result and result["run"] != key:
            result["child"] = result["run"]
        result["run"] = key
        return self.store.finish(key, result)

    async def until_ready(self, key, name, inputs, *, sleep=asyncio.sleep, version=VERSION):
        while True:
            result = await self.run(key, name, inputs, version=version)
            if result["state"] != "held" or "due" not in result:
                return result
            await sleep(max(0, result["due"] - self.clock()))

    def reconcile(self, key, step, *, evidence, result):
        field({"proof": evidence}, "proof")
        self.check(
            self.actor,
            "reconcile",
            {"run": key, "step": step, "evidence": evidence, "result": result},
        )
        with self.store.transaction() as db:
            root = key
            while parent := self.store.row(db, root)["parent"]:
                root = parent
        with self.store.exclusive(root):
            self.store.resolve(key, step, result, evidence)

    async def cancel(self, key):
        try:
            return await self._cancel(key)
        except (Denied, OnHold) as exc:
            return {"state": "held", "reason": str(exc)}

    async def _cancel(self, key):
        with self.store.transaction() as db:
            row = self.store.row(db, key)
            require(row["parent"] is None, "親から取消してください")
            self.check(self.actor, "cancel", dict(row))
            if row["state"] in FINAL:
                return json.loads(row["result"])
            ids = [key]
            for k in ids:
                ids.extend(r[0] for r in db.execute("SELECT id FROM runs WHERE parent=?", (k,)))
                if self.store.row(db, k)["state"] not in FINAL:
                    db.execute("UPDATE runs SET cancel=1,state='cancel_requested' WHERE id=?", (k,))
                    self.store.log(db, k, "cancel_requested", actor=self.actor)
        try:
            with self.store.exclusive(key):
                return await self._stop(ids)
        except (OnHold, Unknown, OSError, Denied):
            return {"state": "cancel_requested"}

    async def _stop(self, ids):
        for k in reversed(ids):
            with self.store.transaction() as db:
                row = self.store.row(db, k)
                if row["state"] in FINAL:
                    continue
                partial = json.loads(row["result"] or "{}")
                if db.execute(
                    "SELECT 1 FROM effects WHERE run=? AND state='unknown'", (k,)
                ).fetchone():
                    return {"state": "cancel_requested", "run": k}
            if row["name"] == "wait" and not partial.get("job"):
                partial["job"] = self.history(k)[0]["job"]
            if row["name"] == "wait" and partial.get("job"):
                step = Step(self, k, {})
                await step.effect("stop", "stop", job=partial["job"])
                check = await step.read("status", job=partial["job"])
                if check.get("job") != partial["job"] or check.get("status") not in (
                    "stopped",
                    "finished",
                    "failed",
                ):
                    return {"state": "cancel_requested", "run": k}
            if row["name"] == "funded":
                with self.store.transaction() as db:
                    reserved = db.execute(
                        "SELECT 1 FROM effects WHERE run=? AND step='reserve' AND state='done'",
                        (k,),
                    ).fetchone()
                if reserved:
                    step = Step(self, k, {})
                    event = digest(["budget", k])
                    actual = await step.read(
                        "usage", event=event, work={"state": "cancelled", "partial": partial}
                    )
                    partial["settlement"] = await step.effect(
                        "settle",
                        "settle",
                        event=event,
                        actual=actual["actual"],
                        source=field(actual, "source"),
                    )
            data = {"state": "cancelled", "partial": partial, "accepted": False, "run": k}
            with self.store.transaction() as db:
                db.execute(
                    "UPDATE runs SET state='cancelled',result=? WHERE id=?", (encode(data), k)
                )
                self.store.log(db, k, "cancelled", hash=digest(data))
        return data


async def sequence(ctx):
    steps = ctx.data["steps"]
    require(isinstance(steps, list) and steps, "工程がありません")
    previous = None
    results = []
    for i, spec in enumerate(steps):
        require(spec.get("version") == VERSION, "子の版が不一致")
        args = dict(spec["inputs"])
        if spec.get("receive"):
            require(previous is not None, "前工程がありません")
            args["previous"] = previous
        part = await ctx.child(str(i), spec["name"], args, spec["version"])
        results.append(part)
        if part["state"] != "completed" or part.get("branch") in ("revise", "reject"):
            return {**part, "parts": results}
        previous = part
    return {"parts": results, "output": previous}


async def distribute(ctx):
    assignments = ctx.data["assignments"]
    require(isinstance(assignments, dict) and assignments, "担当がありません")
    require(all(s.get("version") == VERSION for s in assignments.values()), "子の版が不一致")
    calls = [
        ctx.child(person, spec["name"], dict(spec["inputs"], assignee=person), spec["version"])
        for person, spec in assignments.items()
    ]
    return combine(dict(zip(assignments, await ctx.parallel(calls), strict=True)))


async def approval(ctx):
    d = ctx.data
    target = field(d, "target")
    sha = field(d, "sha256")
    role = field(d, "approver")
    purpose = d.get("purpose", "approval")
    require(len(sha) == 64 and all(c in "0123456789abcdef" for c in sha), "sha256 が不正です")
    ctx.check("request_decision", d)
    params = {"target": target, "sha256": sha, "approver": role, "purpose": purpose}
    if "formal_decision" in ctx.library.operations:
        reply = await ctx.effect("decision", "formal_decision", **params)
    else:
        reply = await ctx.read("decision", **params)
    for k, v in {"target": target, "sha256": sha, "actor": role, "purpose": purpose}.items():
        require(reply.get(k) == v, f"判断記録の {k} が不一致")
    field(reply, "evidence")
    ctx.check("decide", reply, role)
    require(reply.get("choice") in ("approve", "revise", "reject"), "判断待ち")
    if reply["choice"] != "approve":
        field(reply, "reason")
    return {"branch": reply["choice"], "receipt": reply}


async def handoff(ctx):
    d = ctx.data
    requested = {k: field(d, k) for k in ("target", "sha256", "approver")}
    checked = await approval(Step(ctx.library, ctx.key, requested))
    if checked["branch"] != "approve":
        return checked
    if "previous" in d:
        require(d["previous"].get("receipt") == checked["receipt"], "証跡が一致しません")
    stage = field(d, "stage")
    events = await ctx.read("instructions", target=d["target"], sha256=d["sha256"], stage=stage)
    latest = {}
    for event in events["entries"]:
        name = field(event, "id")
        require(event.get("stage") == stage, "適用工程が不一致")
        ctx.check("issue", event, field(event, "issuer"))
        if event.get("action") == "revoke":
            ctx.check("revoke", event, event["issuer"])
        require(
            event["target"] == d["target"] and event["sha256"] == d["sha256"], "指示の版が不一致"
        )
        require(type(event["version"]) is int and event["version"] > 0, "指示の版が不正")
        old = latest.get(name)
        if old and old["version"] == event["version"]:
            require(old == event, "指示が競合しています")
        require(not old or old["version"] <= event["version"], "指示順が不正です")
        if not old or old["version"] < event["version"]:
            latest[name] = event
    active = []
    for event in latest.values():
        if event.get("expires") is not None and event["expires"] <= ctx.library.clock():
            continue
        action = event["action"]
        if action == "revoke":
            ctx.check("revoke", event, event["issuer"])
            continue
        if action == "await_approval" and event.get("approver") == d["approver"]:
            continue
        require(action == "proceed", "独立の停止命令が有効です")
        active.append(event)
    require(len(active) == 1, "指示が欠落または競合しています")
    ctx.check(
        "receive", {"instruction": active[0], "receipt": checked["receipt"]}, field(d, "recipient")
    )
    delivery = await ctx.effect(
        "deliver",
        "deliver",
        instruction=active[0],
        receipt=checked["receipt"],
        recipient=field(d, "recipient"),
    )
    return {**checked, "instruction": active[0], "delivery": delivery}


def submission(data):
    """Validate file contracts before contacting any participant."""
    result = {}
    for key in ("inputs", "outputs"):
        if key not in data:
            continue
        files = data[key]
        require(isinstance(files, list), f"{key} にはパスの配列を指定してください")
        seen = set()
        for entry in files:
            name = entry
            if key == "outputs" and isinstance(entry, dict):
                name = entry.get("path")
                require(
                    set(entry) <= {"path", "target_chars", "target_bytes"}
                    and len(entry) <= 2
                    and all(type(v) is int and v > 0 for k, v in entry.items() if k != "path"),
                    "サイズ目安は文字数かバイト数の正の整数で指定してください",
                )
            require(
                valid_path(name) and name not in seen,
                "案件内の重複しない正規の相対パスを指定してください",
            )
            seen.add(name)
        if files:
            result[key] = files
    if "resubmit" in data:
        require(type(data["resubmit"]) is bool, "resubmit は真偽値です")
        if result.get("outputs"):
            result["resubmit"] = data["resubmit"]
    return result


def references(files):
    return {"inputs": files["inputs"]} if "inputs" in files else {}


def output_names(data):
    return [item if isinstance(item, str) else item["path"] for item in data.get("outputs", [])]


def submitted(data, reply, key="response"):
    """Match declarations only. Never open an agent-supplied path."""
    expected = output_names(data)
    if not expected:
        return reply
    if key == "outputs":
        paths = reply.get(key)
        names = {p for p in paths if isinstance(p, str)} if isinstance(paths, list) else set()
    else:
        body = reply.get(key)
        names = (
            {line[3:].strip() for line in body.splitlines() if line.startswith(("提出:", "提出："))}
            if isinstance(body, str)
            else set()
        )
    collected = reply.get("collection")
    found = (
        {row["path"] for row in collected["files"] if row["state"] in ("created", "updated")}
        if collected is not None
        else set()
    )
    return {
        **reply,
        "outputs": [p for p in expected if p in found],
        "uncollected_outputs": [p for p in expected if p not in found],
        "unreported_outputs": [p for p in expected if p not in names],
    }


async def consult(ctx):
    return {
        "answer": submitted(
            ctx.data,
            await ctx.effect(
                "ask",
                "consult",
                role=field(ctx.data, "role"),
                question=field(ctx.data, "question"),
                **submission(ctx.data),
            ),
        )
    }


async def gated_meeting(ctx):
    """Two rounds for every member, then chair, recorder, organizer and optional approval."""
    d = ctx.data
    files = submission(d)
    opened = await ctx.effect("open", "meeting_gate", data=d)

    async def act(step, role):
        return await ctx.effect(
            step + ":" + role,
            "meeting_turn",
            gate=opened,
            stage=step,
            role=role,
            **(files if step == "minutes" else references(files) if step != "select" else {}),
        )

    for stage in ("opinions", "proposals"):
        for role in d["members"]:
            await act(stage, role)
    for stage, key in (
        ("chair_decision", "chair"),
        ("minutes", "recorder"),
        ("select", "organizer"),
    ):
        turn = await act(stage, d[key])
        if stage == "minutes":
            evidence = {k: v for k, v in turn.items() if k == "collection"}
    record = await ctx.effect("finish", "meeting_finish", gate=opened)
    result = {
        "record": record,
        "minutes": submitted(
            d, {"ref": digest(record), "text": record["minutes"], **evidence}, "text"
        ),
        "branch": "report",
    }
    if record["choice"] != "report":
        return {**result, "branch": record["choice"]}
    if d.get("decision_maker"):
        decision = await ctx.child(
            "decision",
            "approval",
            {
                "target": encode(
                    {"topic": d["topic"], "minutes": record["minutes"], "action": record["choice"]}
                ),
                "sha256": digest(record),
                "approver": d["decision_maker"],
            },
            "1",
        )
        return {**result, **decision}
    return result


async def meeting(ctx):
    d = ctx.data
    if "meeting_gate" in ctx.library.operations:
        return await gated_meeting(ctx)
    files = submission(d)
    people = members(d, "members")
    chair = field(d, "chair")
    topic = field(d, "topic")
    opinions = {}
    for p in people:
        opinion = await ctx.effect(
            "opinion:" + p,
            "opinion",
            role=p,
            topic=topic,
            actuals=d.get("actuals"),
            **references(files),
        )
        opinions[p] = field(opinion, "text")
    proposals = {}
    for p in people:
        proposal = await ctx.effect(
            "proposal:" + p, "proposal", role=p, topic=topic, opinions=opinions, **references(files)
        )
        text = field(proposal, "text")
        require(
            text.strip().lower() not in ("yes", "no", "賛成", "反対", "同意"), "統合案が必要です"
        )
        proposals[p] = text
    ctx.check("chair", d, chair)
    summary = await ctx.effect(
        "chair",
        "chair",
        role=chair,
        topic=topic,
        opinions=opinions,
        proposals=proposals,
        **references(files),
    )
    if not all(
        isinstance(summary.get(k), str) and summary[k].strip() for k in ("conclusion", "reason")
    ):
        return format_failure(summary)
    record = {
        "topic": topic,
        "chair": chair,
        "opinions": opinions,
        "proposals": proposals,
        "summary": summary,
    }
    minutes = await ctx.effect(
        "minutes", "minutes", record=record, organizer=field(d, "organizer"), **files
    )
    field(minutes, "ref")
    return {"minutes": submitted(d, minutes, "text"), "record": record, "branch": "report"}


async def instruction(ctx):
    d = ctx.data
    recipient = field(d, "recipient")
    issued = await ctx.effect(
        "issue", "issue", recipient=recipient, instruction=d["instruction"], **submission(d)
    )
    ref = field(issued, "ref")
    report = issued.get("report") or await ctx.read(
        "report_status", recipient=recipient, instruction=ref
    )
    require(report.get("instruction") == ref and report.get("actor") == recipient, "報告未着")
    ctx.check("report", report, recipient)
    field(report, "ref")
    report = submitted(d, report)
    return {"instruction": issued, "report": report}


async def report(ctx):
    return {
        "report": await ctx.effect(
            "report",
            "report",
            recipient=field(ctx.data, "recipient"),
            instruction=field(ctx.data, "instruction"),
            result=ctx.data["result"],
        )
    }


def format_failure(answer):
    problem = answer.get("format_reason") if answer.get("error") == "format" else None
    return {
        "state": "failed",
        "reason": "format",
        "response": answer,
        "format_reason": problem
        if problem in ("missing", "invalid_json", "not_object")
        else "schema",
    }


async def review(ctx):
    d = ctx.data
    reviewer = field(d, "reviewer")
    require(reviewer != field(d, "author"), "作成者は自己検証できません")
    conditions = members(d, "conditions")
    ctx.check("review", d, reviewer)
    params = {"role": reviewer, "artifact": d["artifact"], "conditions": conditions}
    if "previous" in d:
        params.update(previous=d["previous"], diff=d["diff"], impact=d["impact"])
    answer = await ctx.effect("review", "review", **params, **submission(d))
    checks = answer.get("checks", {})
    if (
        not isinstance(checks, dict)
        or set(checks) != set(conditions)
        or any(v not in ("pass", "fail", "unknown") for v in checks.values())
    ):
        return format_failure(answer)
    if "previous" in d:
        old = {k for k, v in d["previous"]["checks"].items() if v != "pass"}
        require(old <= set(answer.get("disposition", {})), "前回指摘の回答不足")
    return {
        "branch": "pass" if all(v == "pass" for v in checks.values()) else "revise",
        "review": submitted(d, answer, "outputs"),
    }


async def quality(ctx):
    d = ctx.data
    author = field(d, "author")
    require(author != field(d, "reviewer") and author != field(d, "inspector"), "独立性が必要です")
    created = await ctx.effect(
        "create",
        "create",
        author=author,
        task=d["task"],
        previous=d.get("artifact"),
        feedback=d.get("previous"),
    )
    artifact = {k: field(created, k) for k in ("target", "sha256")}
    params = {
        "artifact": artifact,
        "author": author,
        "reviewer": d["reviewer"],
        "conditions": d["conditions"],
    }
    if "previous" in d:
        params.update(
            previous=d["previous"], diff=field(created, "diff"), impact=field(created, "impact")
        )
    result = await ctx.child("review", "review", params)
    if result["state"] != "completed" or result["branch"] != "pass":
        return {**result, "artifact": artifact}
    receipt = await ctx.child("inspect", "acceptance", dict(**artifact, approver=d["inspector"]))
    return {**receipt, "artifact": artifact, "review": result["review"], "branch": "pass"}


async def acceptance(ctx):
    return await approval(Step(ctx.library, ctx.key, dict(ctx.data, purpose="acceptance")))


async def wait(ctx):
    job = field(ctx.data, "job")
    with ctx.library.store.transaction() as db:
        last = json.loads(ctx.library.store.row(db, ctx.key)["result"] or "{}")
    if last.get("due", 0) > ctx.library.clock():
        return last
    status = await ctx.read("status", job=job)
    state = status.get("status")
    require(status.get("job") == job, "照会対象が不一致")
    if state == "running":
        delay = status.get("after")
        require(type(delay) in (int, float) and 0 < delay < 1e10, "次回照会時刻が不正です")
        return {"state": "held", "job": job, "due": ctx.library.clock() + delay, "progress": status}
    if state == "finished":
        return {"job": job, "output": status}
    if state in ("failed", "stopped"):
        return {"state": "failed", "job": job, "output": status}
    return {"state": "unknown", "job": job, "progress": status}


async def recover(ctx):
    ref = field(ctx.data, "request")
    status = await ctx.read("lookup", request=ref)
    require(status.get("request") == ref and status.get("evidence"), "照合根拠が必要です")
    if status["status"] == "absent":
        return {"output": await ctx.effect("retry", "retry", request=ref, task=ctx.data["task"])}
    if status["status"] == "finished":
        return {"output": status}
    if status["status"] == "running":
        return await ctx.child("wait", "wait", {"job": field(status, "job")})
    return {"state": "unknown", "request": ref}


async def budget(ctx):
    needs = ctx.data["needs"]
    return {"forecast": await ctx.read("forecast", needs=needs)}


async def adjustment(ctx):
    request = ctx.data["request"]
    kind = request["kind"]
    require(kind in ("transfer", "grant"), "配分操作が不正です")
    if kind == "transfer":
        from .budgets import amount

        require(
            field(request, "source") != field(request, "destination")
            and amount(request["amount"]) > 0,
            "配分額・配分先が不正です",
        )
        field(request, "unit")
    decision = await approval(
        Step(
            ctx.library,
            ctx.key,
            {
                "target": field(request, "contract"),
                "sha256": digest(request),
                "approver": field(ctx.data, "approver"),
                "purpose": kind,
            },
        )
    )
    if decision["branch"] != "approve":
        return decision
    return {
        **decision,
        "adjustment": await ctx.effect(
            "adjust", kind, request=request, receipt=decision["receipt"]
        ),
    }


async def funded(ctx):
    d = ctx.data
    event = digest(["budget", ctx.key])
    if "request" in d:
        result = await ctx.child(
            "adjust", "adjustment", {"request": d["request"], "approver": d["approver"]}
        )
        if result["state"] != "completed" or result["branch"] != "approve":
            return result
    reservation = await ctx.effect("reserve", "reserve", event=event, needs=d["needs"])
    spec = d["work"]
    work = await ctx.child("work", spec["name"], spec["inputs"], spec["version"])
    if work["state"] not in FINAL:
        return {**work, "reservation": reservation}
    actual = await ctx.read("usage", event=event, work=work)
    settlement = await ctx.effect(
        "settle", "settle", event=event, actual=actual["actual"], source=field(actual, "source")
    )
    return {**work, "reservation": reservation, "settlement": settlement}


MACHINE_PHASES = ("diagnose", "base", "connect", "definitions", "common", "individual", "test")


def machine_steps(agents, through="test"):
    """The local installer and the standard workflow share the phase order."""
    require(through in MACHINE_PHASES, "未知の段階")
    for stage in MACHINE_PHASES:
        for role in agents if stage == "individual" else (None,):
            yield stage, role
        if stage == through:
            break


async def machine(ctx):
    d = ctx.data
    machine = field(d, "machine")
    agents = members(d, "agents")
    stages = {}

    async def perform(stage, role):
        params = {"machine": machine, "plan": d["plan"], "agents": agents, "role": role}
        if role:
            ctx.check(stage, params, role)
        key = stage if not role else stage + ":" + role
        answer = await ctx.effect(key, stage, statuses=("ok", "failed"), **params)
        stages[key] = answer
        if answer.get("status") not in ("ok", "failed"):
            raise Unknown(key)
        return answer["status"] == "ok"

    for stage, role in machine_steps(agents):
        if not await perform(stage, role):
            return {"state": "failed", "phase": stage, "stages": stages}
    return {"state": "completed", "stages": stages}


async def deploy(ctx):
    machines = ctx.data["machines"]
    require(isinstance(machines, dict) and machines, "対象がありません")
    plan = field(ctx.data, "plan")
    calls = [
        ctx.child(m, "machine", {"machine": m, "agents": agents, "plan": plan})
        for m, agents in machines.items()
    ]
    result = combine(dict(zip(machines, await ctx.parallel(calls), strict=True)))
    if result["state"] == "completed":
        applied = await ctx.effect("apply", "apply", plan=plan, machines=machines)
        result["applied"] = applied
        require(applied.get("plan") == plan, "適用版が一致しません")
    return result


async def bootstrap(ctx):
    return {"deployment": await ctx.effect("bootstrap", "bootstrap", plan=field(ctx.data, "plan"))}


async def retrospective(ctx):
    d = ctx.data
    actuals = await ctx.read("actuals", period=field(d, "period"))
    ref = field(actuals, "ref")
    discussion = await ctx.child("discuss", "meeting", dict(d["meeting"], actuals=ref))
    if discussion["state"] != "completed" or discussion.get("branch") in (
        "reject",
        "revise",
        "escalate",
    ):
        return discussion
    proposal = await ctx.effect("proposal", "draft", actuals=ref, minutes=discussion["minutes"])
    field(proposal, "target")
    field(proposal, "sha256")
    return {"proposal": proposal, "minutes": discussion["minutes"], "baseline": ref}


async def change(ctx):
    d = ctx.data
    proposal = d["proposal"]
    result = await approval(
        Step(
            ctx.library,
            ctx.key,
            {
                "target": proposal["target"],
                "sha256": proposal["sha256"],
                "approver": d["approver"],
                "purpose": "change",
            },
        )
    )
    if result["branch"] != "approve":
        return result
    applied = await ctx.effect("change", "change", proposal=proposal, receipt=result["receipt"])
    require(all(applied.get(k) == proposal[k] for k in ("target", "sha256")), "変更適用版の不一致")
    return {**result, "applied": applied}


async def improve(ctx):
    d = ctx.data
    draft = await ctx.child("collect", "retrospective", d["retrospective"])
    if draft["state"] != "completed" or draft.get("branch") in ("reject", "revise", "escalate"):
        return draft
    decision = await ctx.child(
        "apply", "change", {"proposal": draft["proposal"], "approver": d["approver"]}
    )
    if decision["state"] != "completed" or decision["branch"] != "approve":
        return decision
    evaluation = await ctx.read("measure", baseline=draft["baseline"], applied=decision["applied"])
    field(evaluation, "ref")
    return {"draft": draft, "decision": decision, "evaluation": evaluation}


async def external_job(ctx):
    job = field(ctx.data, "job")
    launch = await ctx.effect("submit", "submit", job=job, task=ctx.data["task"])
    require(launch.get("job") == job, "投入先IDが一致しません")
    result = await ctx.child("monitor", "wait", {"job": job}, "1")
    return {**result, "launch": launch}


async def prepare_monitor(ctx):
    d = ctx.data
    role = field(d, "role")
    tool = field(d, "tool")
    ctx.check("prepare_monitor", d, role)
    identity = {"role": role, "tool": tool, "requirements": d["requirements"]}
    probe = await ctx.effect("inspect", "inspect_monitor", **identity)
    revision = probe.get("revision")
    if not revision or d.get("repair"):
        made = await ctx.effect("build", "build_monitor", **identity, previous=revision)
        revision = field(made, "revision")
    for case in ("normal", "missing", "invalid"):
        test = await ctx.effect(case, "test_monitor", **identity, revision=revision, case=case)
        require(test.get("passed") is True and test.get("revision") == revision, "監視試験に未合格")
    registration = await ctx.effect("register", "register_monitor", **identity, revision=revision)
    require(registration.get("revision") == revision, "登録版不一致")
    return {"candidate": registration}


async def user_workflow(ctx):
    result = await ctx.effect("child", "workflow", **ctx.data)
    if result.get("state") in (
        "waiting",
        "suspended",
        "approval",
        "owner_pending",
        "running",
    ) and result.get("job"):
        current = await ctx.read("workflow_status", job=result["job"])
        require(current.get("job") == result["job"], "子手順IDが不一致")
        if current.get("state") not in ("completed", "failed", "cancelled"):
            return {"state": "held", "job": result["job"], "reason": "子手順の完了待ち"}
        result = current
    return {
        **result,
        "state": "held"
        if result.get("state") in ("waiting", "suspended", "approval")
        else result.get("state", "completed"),
    }


DEFINITIONS = {
    fn.__name__: fn
    for fn in (
        sequence,
        distribute,
        approval,
        handoff,
        consult,
        meeting,
        instruction,
        report,
        review,
        quality,
        acceptance,
        wait,
        recover,
        budget,
        adjustment,
        funded,
        machine,
        deploy,
        bootstrap,
        retrospective,
        change,
        improve,
        external_job,
        prepare_monitor,
        user_workflow,
    )
}

DEFINITIONS = MappingProxyType(DEFINITIONS)
