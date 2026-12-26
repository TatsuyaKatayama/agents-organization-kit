"""Consumption reservations. One ledger transaction per state change, never across a call."""

import json
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from .execution import OnHold
from .ledger import now
from .mediation import Denied, require
from .planning import canonical


def amount(value):
    try:
        n = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("不正な消費量です。") from exc
    if not n.is_finite() or n < 0 or n >= 10**15 or n.as_tuple().exponent < -12:
        raise ValueError("数量は非負、小数12桁以内で指定してください。")
    return n


def stamp(t):
    if not isinstance(t, datetime) or t.utcoffset() is None:
        raise ValueError("時刻にタイムゾーンが必要です。")
    return t.astimezone(UTC).isoformat(timespec="microseconds")


def names(*fields):
    if not all(isinstance(s, str) and s.strip() for s in fields):
        raise ValueError("識別子、主体、根拠を指定してください。")


def quantities(values):
    return {k: str(amount(v)) for k, v in values.items()}


class BudgetManager:
    def __init__(self, ledger, check=None):
        self.ledger = ledger
        self.db = ledger.db
        self.check = check

    def assign_team(self, project, team, actor, reason):
        names(project, team, actor, reason)
        require(self.check, actor, "budget_team", (project, team))
        if self.db.execute(
            "SELECT 1 FROM spending WHERE project=? AND team<>?", (project, team)
        ).fetchone():
            raise OnHold("既に負担先の異なる消費があります。")
        self.db.execute("INSERT INTO budget_teams VALUES(?,?,?,?)", (project, team, actor, reason))

    def team(self, project):
        row = self.db.execute(
            "SELECT team FROM budget_teams WHERE project=?", (project,)
        ).fetchone()
        return row[0] if row else ""

    def define(
        self,
        contract,
        unit,
        start,
        end,
        actor,
        reason,
        *,
        scope="organization",
        subject="*",
        soft=None,
        normal=None,
        hard=None,
    ):
        names(contract, unit, subject, actor, reason)
        start, end = stamp(start), stamp(end)
        if (
            scope not in ("organization", "team", "project")
            or (scope == "organization") != (subject == "*")
            or start >= end
            or (normal is not None and hard is None)
        ):
            raise ValueError("予算の期間・対象か厳守上限が不正です。")
        limits = [amount(v) for v in (soft, normal, hard) if v is not None]
        if not limits or limits != sorted(limits):
            raise ValueError("目標、通常決裁額、厳守上限の順で指定してください。")
        args = (
            contract,
            unit,
            scope,
            subject,
            start,
            end,
            *(None if v is None else str(amount(v)) for v in (soft, normal, hard)),
        )
        require(self.check, actor, "budget_define", args)
        if self.db.execute(
            "SELECT 1 FROM spending WHERE contract=? AND at>=? AND at<?", (contract, start, end)
        ).fetchone():
            raise OnHold("使用開始済み期間への遡及登録はできません。")
        return self.db.execute(
            "INSERT INTO budget_limits VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?)", (*args, actor, reason)
        ).lastrowid

    def policy(self, key):
        row = self.db.execute("SELECT * FROM budget_limits WHERE id=?", (key,)).fetchone()
        if not row:
            raise ValueError("対象予算がありません。")
        return row

    def approve(self, key, total, expires, actor, reason):
        names(actor, reason)
        p = self.policy(key)
        total = amount(total)
        expires = stamp(expires)
        require(self.check, actor, "budget_approve", (key, str(total), expires))
        if (
            p["normal"] is None
            or not Decimal(p["normal"]) < total <= Decimal(p["hard"])
            or not max(p["start"], now()) < expires <= p["end"]
        ):
            raise Denied("決裁可能な金額・期間の範囲外です。")
        return self.db.execute(
            "INSERT INTO budget_grants VALUES(NULL,?,?,?,?,?,?,NULL,NULL,NULL)",
            (key, str(total), expires, actor, reason, now()),
        ).lastrowid

    def revoke(self, grant, actor, reason):
        names(actor, reason)
        require(self.check, actor, "budget_revoke", grant)
        if not self.db.execute(
            "UPDATE budget_grants SET revoked=?,revoke_actor=?,revoke_reason=? WHERE id=? AND revoked IS NULL",
            (now(), actor, reason, grant),
        ).rowcount:
            raise ValueError("有効な決裁がありません。")

    def balance(self, key, at=None):
        p = self.policy(key)
        at = at or now()
        held = used = Decimal(0)
        frozen = False
        missing = 0
        charged = {}
        for event in self.db.execute(
            "SELECT * FROM spending WHERE contract=? AND at>=? AND at<?",
            (p["contract"], p["start"], p["end"]),
        ):
            item = json.loads(event["details"])["limits"].get(str(key))
            if not item:
                continue
            if event["state"] in ("unknown", "breach"):
                frozen = frozen or p["hard"] is not None or event["state"] == "breach"
            actual = json.loads(event["actual"] or "{}")
            charge = Decimal(
                actual.get(p["unit"], item["reserved"] if event["state"] != "closed" else "0")
            )
            charged[event["project"]] = charged.get(event["project"], Decimal(0)) + charge
            if p["unit"] in actual:
                used += Decimal(actual[p["unit"]])
            elif event["state"] != "closed":
                held += Decimal(item["reserved"])
            else:
                missing += 1
        assigned = {
            r["project"]: r["total"]
            for r in self.db.execute("SELECT project,total FROM allocations WHERE policy=?", (key,))
        }
        earmarked = {
            name: str(max(Decimal(0), Decimal(total) - charged.get(name, 0)))
            for name, total in assigned.items()
        }
        approved = p["normal"] or p["hard"]
        grant = None
        for g in self.db.execute(
            "SELECT * FROM budget_grants WHERE policy=? AND expires>? AND revoked IS NULL",
            (key, at),
        ):
            if Decimal(g["amount"]) > Decimal(approved):
                approved, grant = g["amount"], g["id"]
        return {
            **dict(p),
            "used": str(used),
            "charged": {k: str(v) for k, v in charged.items()},
            "allocated_remaining": earmarked,
            "free": None
            if approved is None
            else str(Decimal(approved) - used - held - sum(Decimal(x) for x in earmarked.values())),
            "unreported": missing,
            "over_target": str(max(Decimal(0), used - Decimal(p["soft"])))
            if p["soft"] is not None
            else None,
            "reserved": str(held),
            "frozen": frozen,
            "approved": approved,
            "grant": grant,
            "remaining": None if approved is None else str(Decimal(approved) - held - used),
        }

    def applicable(self, contract, project, units, at):
        team = self.team(project)
        rows = self.ledger.rows("SELECT * FROM budget_limits WHERE contract=?", contract)
        if not team and any(p["scope"] == "team" and p["unit"] in units for p in rows):
            raise OnHold("負担チームを指定してください。")
        groups = {}
        for p in rows:
            if (
                p["unit"] not in units
                or p["subject"]
                != {"organization": "*", "project": project, "team": team}[p["scope"]]
            ):
                continue
            group = groups.setdefault((p["unit"], p["scope"]), [])
            if p["start"] <= at < p["end"]:
                group.append(p)
        if any(not group for group in groups.values()):
            raise OnHold("適用期間内の予算がありません。")
        return [p for group in groups.values() for p in group]

    def forecast(self, contract, project, needs, *, guaranteed=(), at=None, planning=False):
        names(contract, project, *needs)
        # Keep uncertainty visible without freezing unrelated advisory work.
        pending = False
        for event in self.db.execute(
            "SELECT state,details FROM spending WHERE contract=? AND state IN ('unknown','breach')",
            (contract,),
        ):
            limits = json.loads(event["details"])["limits"]
            if event["state"] == "breach" or any("headroom" in v for v in limits.values()):
                raise OnHold("厳守枠の消費が未照合のため契約を凍結中です。")
            pending = True
        if not needs:
            raise ValueError("予算対象がありません。")
        at = at or now()
        self.check_windows(contract, at)
        needs = quantities(needs)
        plan = None if planning else self.active_plan(project)
        if plan and contract not in plan["contracts"]:
            raise OnHold("採用案の契約と異なります。")
        limits = {}
        warnings = [{"contract": contract, "reason": "unreconciled"}] if pending else []
        holds = []
        for p in self.applicable(contract, project, needs, at):
            key = p["id"]
            info = self.balance(key, at)
            unit = p["unit"]
            cost = Decimal(needs[unit])
            others = sum(Decimal(v) for k, v in info["allocated_remaining"].items() if k != project)
            own = Decimal(info["charged"].get(project, "0"))
            if planning:
                cost = max(Decimal(0), cost - own)
            elif project in info["allocated_remaining"]:
                if cost > Decimal(info["allocated_remaining"][project]):
                    holds.append(f"枠{key} 案件への再配分が必要です。")
            elif plan and p["hard"] is not None:
                holds.append(f"枠{key} 新期間の配分が必要です。")
            projected = Decimal(info["used"]) + Decimal(info["reserved"]) + cost + others
            limits[str(key)] = {"reserved": needs[unit], "unit": unit, "grant": info["grant"]}
            if info["approved"] is not None:
                limits[str(key)]["headroom"] = str(Decimal(info["approved"]) - projected)
            if planning:
                limits[str(key)].update(charged=str(own), hard=p["hard"] is not None)
            if info["frozen"]:
                holds.append(f"枠{key} 未照合")
            if p["hard"] is not None:
                if unit not in guaranteed:
                    holds.append(f"枠{key} 上限保証なし")
                elif projected > Decimal(p["hard"]):
                    raise Denied(f"枠{key} 厳守上限超過 {projected - Decimal(p['hard'])} {unit}")
                elif projected > Decimal(info["approved"]):
                    holds.append(f"枠{key} 要承認 {projected - Decimal(info['approved'])} {unit}")
            if p["soft"] is not None and projected > Decimal(p["soft"]):
                warnings.append(
                    {"policy": key, "unit": unit, "excess": str(projected - Decimal(p["soft"]))}
                )
        if holds:
            raise OnHold("、".join(holds))
        return {"needs": needs, "limits": limits, "warnings": warnings}

    def reserve(self, event, contract, project, needs, *, guaranteed=()):
        names(event)
        if self.db.execute("SELECT 1 FROM spending WHERE id=?", (event,)).fetchone():
            raise Denied("同一試行の再送はできません。")
        at = now()
        details = self.forecast(contract, project, needs, guaranteed=guaranteed, at=at)
        self.db.execute(
            "INSERT INTO spending VALUES(?,?,?,?,?,?,'reserved',NULL,NULL,NULL)",
            (event, contract, project, self.team(project), at, canonical(details)),
        )
        return details

    def event(self, event):
        row = self.db.execute("SELECT * FROM spending WHERE id=?", (event,)).fetchone()
        if not row:
            raise ValueError("消費記録がありません。")
        return dict(row)

    def unknown(self, event, *, minimum=None, excess=0):
        row = self.event(event)
        details = json.loads(row["details"])
        details.update(minimum=quantities(minimum or {}), excess=excess)
        self.db.execute(
            "UPDATE spending SET state='unknown',details=? WHERE id=? AND state='reserved'",
            (canonical(details), event),
        )

    def settle(self, event, actual, source):
        row = self.event(event)
        names(source)
        values = quantities(actual)
        if row["state"] != "reserved":
            if row["actual"] and json.loads(row["actual"]) == values:
                return row
            raise OnHold("精算済みまたは照合が必要な消費です。")
        return self._close(row, values, source)

    def _close(self, row, values, source):
        details = json.loads(row["details"])
        if not values.keys() <= details["needs"].keys():
            raise ValueError("予約外の単位です。")
        state = "closed"
        for key, item in details["limits"].items():
            if self.policy(key)["hard"] is None:
                continue
            value = values.get(item["unit"])
            if value is None and state != "breach":
                state = "unknown"
            elif value is not None and Decimal(value) > Decimal(item["reserved"]):
                state = "breach"
        self.db.execute(
            "UPDATE spending SET state=?,actual=?,source=?,closed=? WHERE id=?",
            (state, canonical(values), source, now(), row["id"]),
        )
        return self.event(row["id"])

    def reconcile(self, event, actual, actor, evidence):
        names(actor, evidence)
        row = self.event(event)
        values = quantities(actual)
        require(self.check, actor, "budget_reconcile", (event, values))
        if (
            event.startswith("acp:")
            and self.db.execute(
                "SELECT 1 FROM sessions WHERE id=? AND closed_at IS NULL", (event[4:],)
            ).fetchone()
        ):
            raise OnHold("実行中の予約は照合できません。")
        if (
            event.startswith("probe:")
            and self.db.execute(
                "SELECT 1 FROM setup_tests WHERE id=? AND state='sending'", (event[6:],)
            ).fetchone()
        ):
            raise OnHold("実行中の配置試験です。")
        if event.startswith(("acp:", "probe:")) and "characters" not in values:
            raise ValueError("文字数の照合結果が必要です。")
        minimum = json.loads(row["details"]).get("minimum", {})
        if any(Decimal(values.get(k, "-1")) < Decimal(v) for k, v in minimum.items()):
            raise ValueError("確認済みの消費量を下回っています。")
        if row["state"] not in ("reserved", "unknown", "breach") or any(
            Decimal(values.get(k, "-1")) != Decimal(v)
            for k, v in json.loads(row["actual"] or "{}").items()
        ):
            raise ValueError("未確認の試行と確定済み実績を確認してください。")
        result = self._close(
            row, values, canonical({"actor": actor, "evidence": evidence, "prior": row["source"]})
        )
        if (
            row["state"] == "breach"
            and result["state"] == "breach"
            and values.keys() >= json.loads(row["details"])["needs"].keys()
        ):
            self.db.execute("UPDATE spending SET state='closed' WHERE id=?", (event,))
        return self.event(event)

    def totals(self, project, events):
        if not isinstance(events, (list, tuple)) or not events or len(events) != len(set(events)):
            raise ValueError("消費実績の参照が空または重複しています。")
        totals = {}
        for key in events:
            row = self.event(key)
            if row["project"] != project or row["state"] != "closed":
                raise OnHold("案件または精算状況を確認してください。")
            values = json.loads(row["actual"])
            for unit in json.loads(row["details"])["needs"]:
                if unit not in values:
                    totals[unit] = None
                elif totals.get(unit, 0) is not None:
                    totals[unit] = totals.get(unit, Decimal(0)) + Decimal(values[unit])
        return {k: float(v) if v is not None else None for k, v in totals.items()}

    def report_windows(self, contract, observed, expires, windows, actor, evidence):
        """Record a trusted, complete set of provider windows without charging a project."""
        names(contract, actor, evidence)
        observed, expires = stamp(observed), stamp(expires)
        if not windows or not observed <= now() < expires:
            raise ValueError("取得時刻・有効期限・制限窓が不正です。")
        data = {}
        for label, (used, reset) in windows.items():
            names(label)
            if amount(used) > 100 or stamp(reset) <= observed:
                raise ValueError("使用率・更新時刻が不正です。")
            data[label] = {"used_percent": str(amount(used)), "reset": stamp(reset)}
        require(self.check, actor, "budget_windows", (contract, observed, expires, data))
        prior = self.last_report(contract)
        if prior and (observed <= prior["observed"] or not prior["windows"].keys() <= data.keys()):
            raise OnHold("古い情報または制限窓の欠落です。")
        return self.db.execute(
            "INSERT INTO quota_reports VALUES(NULL,?,?,?,?,?,?)",
            (contract, observed, expires, canonical(data), actor, evidence),
        ).lastrowid

    def last_report(self, contract):
        row = self.db.execute(
            "SELECT * FROM quota_reports WHERE contract=? ORDER BY id DESC LIMIT 1", (contract,)
        ).fetchone()
        if row:
            return dict(row) | {"windows": json.loads(row["windows"])}

    def check_windows(self, contract, at):
        report = self.last_report(contract)
        if report:
            if not report["observed"] <= at < report["expires"]:
                raise OnHold("契約使用率の再確認が必要です。")
            for key, w in report["windows"].items():
                if at >= w["reset"] or amount(w["used_percent"]) >= 100:
                    raise OnHold(f"契約枠 {key} は失効または枯渇しています。")

    def active_plan(self, project):
        return self.active_design(project).get("resources")

    def active_design(self, project):
        row = self.db.execute(
            """SELECT d.body FROM adoptions a JOIN organization_designs d
            ON a.name=d.name AND a.revision=d.revision WHERE a.project=? ORDER BY a.id DESC LIMIT 1""",
            (project,),
        ).fetchone()
        return json.loads(row[0]) if row else {}
