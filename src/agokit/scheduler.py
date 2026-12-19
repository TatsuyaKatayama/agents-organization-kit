"""UTC occurrence arithmetic. Calendar rules are evaluated in their civil zone."""

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def instant(value):
    check(isinstance(value, str), "日時が必要です")
    dt = datetime.fromisoformat(value)
    check(dt.utcoffset() is not None, "日時にUTCオフセットが必要です")
    return dt.timestamp()


def validate(rule):
    check(isinstance(rule, dict), "rule が必要です")
    kind = rule.get("kind")
    check(kind in ("once", "interval", "weekly", "monthly"), "予定の種類が不正です")
    check(
        rule.get("missed", "latest") in ("skip", "latest", "sequential"), "停止中の扱いが不正です"
    )
    limit = rule.get("limit", 10)
    check(type(limit) is int and 1 <= limit <= 100, "順次上限は1〜100です")
    if kind in ("once", "interval"):
        instant(rule.get("at"))
        if kind == "interval":
            n = rule.get("seconds")
            check(type(n) is int and 1 <= n <= 31536000, "秒間隔が不正です")
    else:
        try:
            ZoneInfo(rule["zone"])
            t = time.fromisoformat(rule["time"])
        except (KeyError, TypeError, ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("時刻・タイムゾーンが不正です") from exc
        days = rule.get("days")
        allowed = range(7) if kind == "weekly" else range(1, 32)
        check(
            t.tzinfo is None
            and isinstance(days, list)
            and days
            and all(type(d) is int and d in allowed for d in days),
            "曜日または日が不正です",
        )


def calendar(rule, stamp, direction=1):
    zone = ZoneInfo(rule["zone"])
    day = datetime.fromtimestamp(stamp, UTC).astimezone(zone).date()
    wall = time.fromisoformat(rule["time"])
    for _ in range(400):
        if (day.weekday() if rule["kind"] == "weekly" else day.day) in rule["days"]:
            local = datetime.combine(day, wall, zone).replace(fold=0)
            ts = local.timestamp()
            if (ts - stamp) * direction >= 0 and datetime.fromtimestamp(ts, zone) == local:
                return ts
        day += timedelta(days=direction)
    raise ValueError("次の予定を算出できません")


def first(rule, now):
    validate(rule)
    if "at" in rule and rule["kind"] in ("once", "interval"):
        return instant(rule["at"])
    return calendar(rule, now)


def occurrences(rule, due, now, *, interrupted=False):
    """Return oldest through newest admitted slots and next cursor, even on long outages."""
    if due is None or due > now:
        return [], due
    kind = rule["kind"]
    policy = rule.get("missed", "latest")
    limit = rule.get("limit", 10) if policy == "sequential" else 1
    if kind == "once":
        slots, nxt = [due], None
    elif kind == "interval":
        seconds = rule["seconds"]
        count = int((now - due) // seconds) + 1
        slots = [due + i * seconds for i in range(max(0, count - limit), count)]
        nxt = due + count * seconds
    else:
        slots = []
        last = calendar(rule, now, -1)
        nxt = calendar(rule, last + 1)
        while last >= due and len(slots) < limit:
            slots.insert(0, last)
            last = calendar(rule, last - 1, -1)
    if policy == "skip" and (interrupted or now - due > 2):
        return [], nxt
    return slots, nxt
