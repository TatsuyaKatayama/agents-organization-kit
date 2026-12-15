"""Bound ACP text before transport and before accepting any tool result."""

import asyncio
from contextlib import suppress
from decimal import ROUND_CEILING, Decimal, InvalidOperation

from acp.schema import TextContentBlock

from .budgets import BudgetManager, amount, names
from .ledger import connect, now
from .mediation import require


class BeforeSend(ValueError):
    pass


class ResponseOverflow(ValueError):
    pass


def configure(
    ledger, check, deployment, contract, send, receive, actor, reason, *, credits=0, tokens=0
):
    names(deployment, contract, actor, reason)
    if any(type(n) is not int or not 1 <= n <= 10**9 for n in (send, receive)):
        raise ValueError("送受信の上限には正の整数が必要です。")
    args = (deployment, contract, send, receive, str(amount(credits)), str(amount(tokens)))
    require(check, actor, "acp_budget", args)
    ledger.db.execute(
        "INSERT INTO acp_budgets VALUES(NULL,?,?,?,?,?,?,?,?,?)", (*args, actor, reason, now())
    )
    return profile(ledger, deployment)


def profile(ledger, deployment):
    p = ledger.db.execute(
        "SELECT * FROM acp_budgets WHERE deployment IN (?, '*') ORDER BY deployment=? DESC,id DESC LIMIT 1",
        (deployment, deployment),
    ).fetchone()
    return (
        dict(p)
        if p
        else {
            "id": 0,
            "contract": "default",
            "send": 65536,
            "receive": 16384,
            "credits": "0",
            "tokens": "0",
        }
    )


class Meter:
    def __init__(self):
        self.limit = 16384
        self.received = 0
        self.excess = 0
        self.sent = 0
        self.overflow = asyncio.Event()
        self.closed = False
        self.credit = None
        self.conflict = False

    def accept(self, text, chunks):
        if self.closed or self.overflow.is_set():
            return
        if self.received + len(text) > self.limit:
            self.excess = self.received + len(text) - self.limit
            chunks.clear()
            self.overflow.set()
            return
        self.received += len(text)
        if text:
            chunks.append(text)

    def metadata(self, meta, usage):
        if not isinstance(meta, dict) or self.closed:
            return
        credits = meta.get("credits")
        if isinstance(credits, dict) and credits.get("unit") == "credit":
            try:
                value = Decimal(str(credits["usage"])).quantize(
                    Decimal("0.000000000001"), rounding=ROUND_CEILING
                )
                amount(value)
            except (KeyError, ValueError, InvalidOperation):
                self.conflict = True
            else:
                self.conflict |= self.credit is not None and self.credit != value
                self.credit = value
            if self.conflict:
                usage.pop("credits", None)
            else:
                usage["credits"] = str(self.credit)
        data = meta.get("breakdown")
        if isinstance(data, dict):
            usage["context_breakdown"] = {
                k: data[k]["tokens"]
                for k in (
                    "tools",
                    "contextFiles",
                    "memory",
                    "kiroResponses",
                    "yourPrompts",
                    "sessionFiles",
                )
                if isinstance(data.get(k), dict)
                and type(data[k].get("tokens")) is int
                and data[k]["tokens"] >= 0
            }

    def begin(self, ledger, deployment, event, project, text):
        settings = profile(ledger, deployment)
        self.sent = len(text)
        self.limit = settings["receive"]
        if self.sent > settings["send"]:
            raise BeforeSend(f"送信上限を超えました（{self.sent}字、上限{settings['send']}字）。")
        needs = {
            "characters": self.sent + self.limit,
            "credit": settings["credits"],
            "tokens": settings["tokens"],
        }
        details = BudgetManager(ledger).reserve(
            event, settings["contract"], project, needs, guaranteed={"characters"}
        )
        return {
            "event": event,
            "profile": settings["id"],
            "sent": self.sent,
            "receive_limit": self.limit,
            "warnings": details["warnings"],
        }


async def bounded_prompt(client, conn, text, org, event):
    meter = client.meter
    info = client.usage["characters"]
    task = asyncio.create_task(
        conn.prompt(session_id=client.external_id, prompt=[TextContentBlock(text=text)])
    )
    overflow = asyncio.create_task(meter.overflow.wait())
    try:
        await asyncio.wait((task, overflow), return_when=asyncio.FIRST_COMPLETED)
        # Let queued ACP notifications run before trusting the terminal result.
        await asyncio.sleep(0)
        if meter.overflow.is_set():
            raise ResponseOverflow(f"受信上限{meter.limit}字を超えました。照合が必要です。")
        result = task.result()
        meter.closed = True
        actual = {"characters": meter.sent + meter.received}
        if meter.credit is not None and not meter.conflict:
            actual["credit"] = str(meter.credit)
        if result.usage is not None:
            client.usage["tokens"] = result.usage.model_dump(
                exclude={"field_meta"}, exclude_none=True
            )
            if result.usage.total_tokens is not None:
                actual["tokens"] = result.usage.total_tokens
        with connect(org) as ledger:
            BudgetManager(ledger).settle(event, actual, "acp")
        return result
    except BaseException:
        meter.closed = True
        client.chunks.clear()
        with connect(org) as ledger:
            BudgetManager(ledger).unknown(event)
        with suppress(Exception):
            await asyncio.wait_for(conn.cancel(session_id=client.external_id), timeout=1)
        raise
    finally:
        info.update(received=meter.received, overflow=meter.overflow.is_set(), excess=meter.excess)
        task.cancel()
        overflow.cancel()
        await asyncio.gather(task, overflow, return_exceptions=True)
