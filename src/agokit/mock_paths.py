"""Scenario controls for an offline, single Python workflow."""

from collections import Counter
from copy import deepcopy


class Interrupted(BaseException):
    """Only the offline runner can catch this stop."""


class InjectedError(ValueError):
    """An exception deliberately requested by the scenario."""


def names(items):
    return isinstance(items, list) and all(isinstance(i, str) and i for i in items)


def check_case(case):
    if (
        not isinstance(case, dict)
        or case.keys() - {"task", "outcomes", "interrupt", "expect"}
        or not isinstance(case.get("task", "task"), str)
    ):
        raise ValueError("scenario は task, outcomes, interrupt, expect で指定してください")
    outcomes = case.get("outcomes", {})
    if not isinstance(outcomes, dict) or any(
        not names(v) or not v or set(v) - {"pass", "revise", "reject", "error"}
        for v in outcomes.values()
    ):
        raise ValueError("outcomes は工程別の結果列です")
    if "interrupt" in case:
        stop = case["interrupt"]
        if (
            not isinstance(stop, dict)
            or set(stop) != {"step", "at"}
            or not names([stop["step"]])
            or type(stop["at"]) is not int
            or stop["at"] < 1
        ):
            raise ValueError("interrupt には step と1以上の at が必要です")
    e = case.get("expect", {})
    if (
        not isinstance(e, dict)
        or e.keys() - {"order", "forbid", "counts", "terminal"}
        or not names(e.get("order", []))
        or not names(e.get("forbid", []))
        or not isinstance(e.get("terminal", ""), str)
    ):
        raise ValueError("expect は order, forbid, counts, terminal で指定してください")
    counts = e.get("counts", {})
    if not isinstance(counts, dict) or any(type(v) is not int or v < 0 for v in counts.values()):
        raise ValueError("counts には工程別の回数が必要です")


class PathTrace:
    def __init__(self, mode, case):
        check_case(case)
        self.mode = mode
        self.case = case
        self.steps = []
        self.history = []
        self.visits = Counter()
        self.position = 0
        self.replayed = 0
        self.resumed = False

    async def call(self, line, method, params, execute):
        data = params.get("inputs", params)
        if not isinstance(data, dict):
            raise TypeError(f"行{line} 入力は辞書です")
        role = next(
            (
                data[k]
                for k in ("reviewer", "approver", "chair", "recipient", "role", "author")
                if data.get(k)
            ),
            None,
        )
        name = params.get("name", method)
        step = params.get("key") or f"{line}:{name}:{role or '-'}"
        if not isinstance(step, str):
            raise TypeError(f"行{line} 工程キーが不正です")
        signature = (line, method, {k: v for k, v in params.items() if k != "self"})
        if self.position < len(self.history):
            saved, value = self.history[self.position]
            if signature != saved:
                raise ValueError("再開時の工程または入力が一致しません")
            self.position += 1
            self.replayed += 1
            if isinstance(value, InjectedError):
                raise value
            return deepcopy(value)
        at = self.visits[step] + 1
        if not self.resumed and self.case.get("interrupt") == {"step": step, "at": at}:
            self.resumed = True
            self.position = 0
            raise Interrupted
        self.visits[step] = at
        choices = self.case.get("outcomes", {}).get(step, [])
        default = (
            "revise"
            if self.mode == "revise" or (self.mode == "revise_then_pass" and at == 1)
            else "pass"
        )
        choice = choices[at - 1] if at <= len(choices) else default
        entry = {"line": line, "step": step, "method": method, "part": name, "role": role, "at": at}
        self.steps.append(entry)
        if choice == "error":
            entry["branch"] = "error"
            value = InjectedError(step)
        else:
            value = await execute(choice)
            entry["branch"] = value.get("branch")
            entry["state"] = value.get("state")
            if at <= len(choices) and choice != "pass" and entry["branch"] != choice:
                raise ValueError(f"{step} では {choice} を再現できません")
        self.history.append((deepcopy(signature), deepcopy(value)))
        self.position += 1
        if isinstance(value, InjectedError):
            raise value
        return value

    def finish(self, terminal, lines):
        if type(terminal) is not str:
            raise ValueError("戻り値には文字列が必要です")
        if "interrupt" in self.case and not self.resumed:
            raise ValueError("中断指定工程に未到達です")
        for step, choices in self.case.get("outcomes", {}).items():
            if self.visits[step] < len(choices):
                raise ValueError(f"{step} 結果列の未消化があります")
        expect = self.case.get("expect", {})
        order = [s["step"] for s in self.steps]
        if "order" in expect and order != expect["order"]:
            raise ValueError(f"工程順序が期待と異なります {order}")
        for s in expect.get("forbid", []):
            if self.visits[s]:
                raise ValueError(f"禁止工程 {s} を通過しました")
        for s, n in expect.get("counts", {}).items():
            if self.visits[s] != n:
                raise ValueError(f"{s} の回数は {self.visits[s]} (期待 {n})")
        if terminal != expect.get("terminal", terminal):
            raise ValueError("終端が期待と異なります")
        return {
            "steps": self.steps,
            "terminal": terminal,
            "unvisited_lines": sorted(lines - {s["line"] for s in self.steps}),
            "resumed": self.resumed,
            "replayed": self.replayed,
            "matched": True if expect else None,
        }
