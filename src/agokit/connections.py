"""Session-owned connections guarded by the same lock as configuration changes."""

import json
import re
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime

from .intake import claim_file
from .ledger import now, read_only


@contextmanager
def configuration_lock(org, machine, name):
    with claim_file(org, ("configuration", machine, name)):
        yield


def audit(org, operation, started, **fields):
    directory = org.base / ".agokit" / "setup-audit"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / (uuid.uuid4().hex + ".json")).open("x", encoding="utf8") as stream:
        json.dump(
            dict(operation=operation, started=started, ended=now(), **fields),
            stream,
            ensure_ascii=False,
        )


class ConstructionApprovals:
    def __init__(self, org):
        self.org = org

    def latest_active(self, machine, name):
        with read_only(self.org) as db:
            if not db.db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='construction_events'"
            ).fetchone():
                return None
            row = db.db.execute(
                "SELECT state,actor FROM construction_events WHERE deployment=? AND item=? AND actor LIKE 'common:%' ORDER BY rowid DESC LIMIT 1",
                (machine, name),
            ).fetchone()
        if not row or row[0] != "ok":
            return None
        record = json.loads(row[1][7:])
        if datetime.fromisoformat(record["expires"]) <= datetime.now(UTC):
            return None
        return record


def hold(reason):
    return {"decision": "hold", "reason": reason}


class ConnectionRegistry:
    """The driver owns the transport. The caller supplies the authenticated session."""

    def __init__(self, org, driver):
        self.org = org
        self.driver = driver
        self._registry = {}
        self._seen = set()

    def reconnect(self, machine, item, session, approval_reader):
        started = now()
        try:
            with claim_file(self.org, "setup-application"):
                result = self._open(machine, item, session, approval_reader)
        except OSError:
            result = hold("conflict")
        audit(
            self.org,
            "reconnect",
            started,
            machine=machine,
            item=item.name,
            version=item.version,
            sha256=item.sha256,
            session=session,
            lock=result["reason"] != "conflict",
            result=result,
        )
        return result

    def _open(self, machine, item, session, approval_reader):
        if (
            not session
            or not machine
            or not item.name
            or getattr(item, "phase", "common") != "common"
        ):
            return hold("denied")
        try:
            with configuration_lock(self.org, machine, item.name):
                try:
                    approval = approval_reader.latest_active(machine, item.name)
                    if approval is None:
                        return hold("missing")
                    if not item.version or approval["version"] != item.version:
                        return hold("version_mismatch")
                    if (
                        not re.fullmatch("[0-9a-f]{64}", item.sha256 or "")
                        or approval["sha256"] != item.sha256
                    ):
                        return hold("sha256_mismatch")
                    connection_id = str(uuid.uuid4())
                    handle = self.driver.open(machine, item)
                    if handle is None:
                        return hold("unreadable")
                except (OSError, RuntimeError, ValueError, TypeError, LookupError, AttributeError):
                    return hold("unreadable")
                self._registry[connection_id] = (machine, item.name, session, handle)
                kind = "reconnect" if (machine, item.name) in self._seen else "first"
                self._seen.add((machine, item.name))
                return {
                    "decision": "pass",
                    "reason": "ok",
                    "connection_id": connection_id,
                    "kind": kind,
                }
        except OSError:
            return hold("conflict")

    def cancel(self, machine, item, session, connection_id):
        """The driver must close only the supplied transport handle."""
        started = now()
        result = self._cancel(machine, item, session, connection_id)
        audit(
            self.org,
            "cancel",
            started,
            machine=machine,
            item=item.name,
            session=session,
            connection_id=connection_id,
            result=result,
        )
        return result

    def _cancel(self, machine, item, session, connection_id):
        try:
            with configuration_lock(self.org, machine, item.name):
                record = self._registry.get(connection_id)
                if not record or record[:3] != (machine, item.name, session):
                    return hold("denied")
                try:
                    self.driver.close(record[3])
                except (OSError, RuntimeError, ValueError, TypeError, LookupError, AttributeError):
                    return hold("unconfirmed")
                del self._registry[connection_id]
                return {"decision": "pass", "reason": "ok"}
        except OSError:
            return hold("conflict")
